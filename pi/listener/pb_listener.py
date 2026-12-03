#!/usr/bin/env python3
"""Project Board cast listener (pb-listener.service).

Supabase Realtime broadcasts on board:<wall> -> the WS2801 strip: `cast_problem`
lights a problem, `cast_circuit` runs a circuit (circuit.py), `stop` ends it,
`show_circuit` lights a circuit's holds all at once, as a problem (contract 8.7),
`preview_holds` lights the holds someone is setting on Create/Edit (contract 9),
`cast_duel` runs a duel on both halves at once and `duel_out` ends it with its
result (duel.py, contract 11: while a duel runs every other cast is ignored).
Built to docs/cast-contract.md; the resilience rules are in the local
docs/pi4-listener-kiosk-plan.md, section R1:

- systemd Type=notify: READY once the strip is cleared (before any network),
  WATCHDOG every 10 s while the event loop runs, connected or not.
- Reconnect backoff 1 s doubling to 60 s with jitter; Phoenix heartbeat every
  25 s; no heartbeat reply for 60 s = dead socket.
- Every cast is checked; a bad one is logged (its body clipped to CLIP
  characters) and skipped, and so is a malformed envelope: the socket stays up.
  Latest cast wins.
- A stop is remembered for STOPPED_KEEP s (its run token, or "any run" with the
  time), so a circuit whose stop arrived while it was being fetched, or before
  its cast, never starts (review PI-01, 14 Nov 2026).
- Night mode (mode.py: outside the opening hours, HOURS_MON..HOURS_SUN, unless
  PB Console's stay-on override or a cast's wake is going): the strip fades out
  and the socket stays joined. A cast at night (a problem, a circuit, a circuit
  view) wakes the board for CAST_WAKE_MIN minutes (mode.py's WAKE_FILE, so the
  screen comes on too) and is shown; every cast while woken pushes the wake on.
  With CAST_WAKE_MIN=0, or NIGHT_FORCE=night, casts at night are ignored.
- The strip belongs to the LED thread (renderer.py): a cast is lit at once,
  IDLE_AFTER_S after the last cast the idle pattern (patterns/, IDLE_PATTERN)
  fades in, and at night the strip fades to black. SIGUSR1 = idle now.
  SIGUSR2 = read pb-idle's choice from /run/projectboard/idle-pattern (the
  file is removed at start, so a restart goes back to config.env).
- The benchmark problems (for the teaser pattern) are read every half hour.
- Each hold's LED and mirror partner come from the holds table (db/41, contract
  6.4), read on each join and every 10 min, cached in
  /var/lib/projectboard/cache/holds.json for a boot with no network; with
  neither, the formula lights the holds and mirrored casts are skipped.
- Status in /run/projectboard/listener.json for pb-health and pb-status.

    pb_listener.py [--dry-run] [--config FILE] [--status FILE]
"""
import asyncio
import json
import os
import random
import signal
import socket
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import board  # noqa: E402
import circuit  # noqa: E402
import duel as duellib  # noqa: E402
import leds as ledlib  # noqa: E402
import mode as modelib  # noqa: E402
import renderer  # noqa: E402
import supa  # noqa: E402
from patterns import common as patcommon, teaser  # noqa: E402

from websockets.asyncio.client import connect  # noqa: E402

HEARTBEAT_EVERY = 25
HEARTBEAT_DEAD = 60
JOIN_TIMEOUT = 15
BACKOFF_MAX = 60
STABLE_AFTER = 60          # a connection joined this long resets the backoff
TICK = 10                  # watchdog ping and status write
MODE_EVERY = 10             # day/night (mode.py): the opening hours switch within 10 s
HOLDS_EVERY = 600           # the holds table (each hold's LED and mirror partner, db/41)
HOLDS_ASK_GAP = 60          # a cast naming a hold id the table hasn't got re-reads it, at most this often (PI-10)
BENCHMARKS_EVERY = 1800    # the teaser's problems: one small read
IDLE_FILE = 'idle-pattern'  # pb-idle writes it next to the status file, then sends SIGUSR2
LED_STALL = 20             # the LED thread silent this long = stuck: exit, systemd restarts us
MAX_FRAME = 1 << 16        # bytes: a bigger frame drops the socket (a preview of 100 holds is about 2 KB)
CLIP = 200                 # characters of a refused body that are logged (review PI-12)
STOPPED_KEEP = 120         # s a stop is remembered, for a circuit still being fetched (review PI-01)
STOPPED_MAX = 50


def log(msg, level=6):
    # <N> prefix: journald reads it as the priority (3 err, 4 warning, 6 info).
    print('<%d>%s' % (level, msg), flush=True)


def warn(msg):
    log(msg, 4)


def err(msg):
    log(msg, 3)


def clip(body):
    """A refused body for the journal: repr, at most CLIP characters (a junk payload can be
    64 KB, and whole ones would rotate the cast lines PB Console reads out of the journal)."""
    r = repr(body)
    return r if len(r) <= CLIP else '%s... (%d characters)' % (r[:CLIP], len(r))


def sd_notify(msg):
    addr = os.environ.get('NOTIFY_SOCKET')
    if not addr:
        return
    if addr[0] == '@':
        addr = '\0' + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(addr)
            s.sendall(msg.encode())
    except OSError as e:
        warn('sd_notify failed: %s' % e)


class DeadSocket(Exception):
    pass


class Listener:
    def __init__(self, cfg_path, dry_run, status_path):
        self.cfg_path = cfg_path
        self.cfg = modelib.load_config(cfg_path)
        for k in ('SUPABASE_URL', 'SUPABASE_ANON_KEY'):
            if not self.cfg.get(k):
                raise SystemExit('%s is empty in %s' % (k, cfg_path or modelib.CONFIG))
        self.strip = ledlib.make_strip(self.cfg, dry_run)
        self.status_path = status_path
        self.topic = 'realtime:board:' + self.cfg['BOARD_WALL']
        host = self.cfg['SUPABASE_URL'].rstrip('/').replace('https://', 'wss://', 1)
        self.ws_url = '%s/realtime/v1/websocket?apikey=%s&vsn=1.0.0' % (host, self.cfg['SUPABASE_ANON_KEY'])
        self.pending = None
        self.stopped_runs = {}        # run token -> when its stop arrived (monotonic)
        self.stop_any_at = None       # when a stop with no token last arrived
        self.cast_ready = asyncio.Event()
        self.holds_wanted = asyncio.Event()
        self.holds_asked_at = None    # when a cast's unknown hold id last asked for the holds (monotonic)
        self.holds_cache = supa.HOLDS_CACHE
        self.benchmarks_wanted = asyncio.Event()
        self.idle_file = os.path.join(os.path.dirname(status_path), IDLE_FILE) if status_path else None
        self.stop = asyncio.Event()
        self.mirror_map = None
        self.holds_source = None      # where the LEDs come from: supabase | cache | formula
        self.hold_pos = None          # the hand holds' places for the patterns (patterns/common.hold_positions)
        self.mode, self.mode_reason = modelib.mode_now(self.cfg)
        self.leds = renderer.Renderer(self.strip, self.cfg, self.mode == 'night', log, warn, err)
        self.circuit_opts = circuit.options(self.cfg, warn)     # the map and finish levels (contract 8.3)
        self.duel_opts = duellib.options(self.cfg, warn)        # the divider's level, the time limit (contract 11)
        self.centre = frozenset()     # the centre line: hand holds that are their own mirror partner (the duel's divider)
        self.duel_previews = set()    # preview sessions already logged as ignored during this duel
        now = time.time()
        self.status = {
            'pid': os.getpid(), 'started_at': now, 'mode': self.mode, 'mode_reason': self.mode_reason,
            'state': 'starting', 'connected_since': None, 'disconnected_since': now,
            'last_message_at': None, 'last_cast_at': None, 'last_cast_name': None,
            'casts_shown': 0, 'circuits_shown': 0, 'duels_shown': 0, 'casts_ignored_night': 0,
            'casts_ignored_duel': 0, 'error_count': 0, 'last_error': None,
            'mirror_map_at': None, 'holds': None, 'holds_source': None, 'last_preview_at': None, 'updated_at': now,
            'leds': None, 'idle_pattern': None, 'idle_plan': None, 'idle_override': None, 'benchmarks': None,
            'idle_fps': None, 'idle_frame_ms': None, 'idle_capped_frames': 0, 'led_write_errors': 0,
            'led_write_error': None,
        }

    # -- status -------------------------------------------------------------

    def set(self, **kw):
        self.status.update(kw)
        self.write_status()

    def error(self, msg):
        err(msg)
        self.status['error_count'] += 1
        self.status['last_error'] = '%s %s' % (time.strftime('%Y-%m-%d %H:%M:%S'), msg[:200])
        self.write_status()

    def write_status(self):
        if not self.status_path:
            return
        self.status['updated_at'] = time.time()
        tmp = self.status_path + '.tmp'
        try:
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(self.status, f)
            os.replace(tmp, self.status_path)
        except OSError as e:
            warn('status file not written: %s' % e)

    def set_state(self, state):
        if state == self.status['state']:
            return
        now = time.time()
        if state == 'joined':
            self.set(state=state, connected_since=now, disconnected_since=None)
        elif self.status['state'] == 'joined':
            self.set(state=state, connected_since=None, disconnected_since=now)
        else:
            self.set(state=state)

    # -- the strip ----------------------------------------------------------

    async def clear(self, why):
        """Only before the LED thread starts and after it stops: it owns the strip in between."""
        try:
            await asyncio.to_thread(self.strip.clear)
            log('strip cleared (%s)' % why)
        except Exception as e:
            self.error('clearing the strip failed (%s): %s' % (why, e))

    def idle_now(self):
        log('SIGUSR1: idle now')
        self.leds.idle_now()

    def idle_pattern(self):
        """SIGUSR2 from pb-idle: its choice is in the idle file."""
        try:
            with open(self.idle_file, encoding='utf-8') as f:
                spec = f.read(200).strip()
        except (OSError, TypeError) as e:
            warn('SIGUSR2 but no idle pattern to read: %s' % e)
            return
        log('SIGUSR2: idle pattern %r' % spec)
        self.leds.set_pattern(spec)
        # Show it in listener.json straight away (pb-idle reads it back), not at the next tick.
        asyncio.get_running_loop().call_later(0.5, self.refresh_leds_status)

    def refresh_leds_status(self):
        self.status.update(self.leds.stats(reset=False))
        self.write_status()

    # -- background tasks ---------------------------------------------------

    async def ticker(self):
        """The watchdog ping proves the event loop is running, connected or not."""
        last_mode = 0.0
        while True:
            if not self.leds.is_alive():
                raise RuntimeError('the LED thread died')
            if time.monotonic() - self.leds.beat > LED_STALL:
                raise RuntimeError('the LED thread is stuck (%d s)' % (time.monotonic() - self.leds.beat))
            self.status.update(self.leds.stats())
            sd_notify('WATCHDOG=1')
            if time.monotonic() - last_mode >= MODE_EVERY:
                last_mode = time.monotonic()
                await self.check_mode()
            self.write_status()
            await asyncio.sleep(TICK)

    async def check_mode(self):
        try:
            self.cfg = modelib.load_config(self.cfg_path)   # the hours can change without a restart
        except OSError as e:
            warn('config unreadable, keeping the last one: %s' % e)
        mode, reason = modelib.mode_now(self.cfg)
        self.status['mode_reason'] = reason
        if mode == self.mode:
            return
        log('mode %s -> %s (%s)' % (self.mode, mode, reason))
        self.mode = mode
        self.set(mode=mode)
        if mode == 'night':
            self.pending = None
        self.leds.set_night(mode == 'night')

    def use_holds(self, rows, source):
        """Each hold's LED and mirror partner (db/41, contract 6.4) from now on. Raises ValueError."""
        leds, mm = board.check_holds(rows)
        changed = leds != board._LEDS or mm != self.mirror_map
        board.set_holds(leds)
        self.mirror_map = mm
        self.centre = duellib.centre_holds(rows)
        self.holds_source = source
        pos, hands = patcommon.hold_positions(rows)
        moved = pos != self.hold_pos
        if moved:                   # only when they change: tree.py re-lays itself out on a new set
            self.hold_pos = pos
            self.leds.set_positions(pos, hands)
        if changed or moved or source != self.status.get('holds_source'):
            log('holds loaded from %s: %d (%d with an LED), %d mirror pairs, %d placed for the idle patterns' % (
                source, len(leds), sum(1 for v in leds.values() if v is not None), len(mm), len(pos)))
        self.set(holds=len(leds), holds_source=source, mirror_map_at=time.time(), hold_positions=len(pos))
        return changed

    def holds_unknown(self, what, ids):
        """A cast naming hold ids the loaded table hasn't got: the board was published since
        the last read, so re-read it now rather than at the next HOLDS_EVERY (review PI-10).
        This cast is shown as it is (those holds dark); the next one has them. At most once
        a HOLDS_ASK_GAP, so a problem naming a hold that's really gone can't hammer Supabase."""
        unknown = board.unknown_ids(ids)
        if not unknown:
            return
        now = time.monotonic()
        last = getattr(self, 'holds_asked_at', None)
        if last is not None and now - last < HOLDS_ASK_GAP:
            return
        self.holds_asked_at = now
        log('%s names hold ids not in the holds table (%s): re-reading the holds' % (
            what, ', '.join(unknown[:5]) + (' …' if len(unknown) > 5 else '')))
        self.holds_wanted.set()

    async def holds_loop(self):
        """The holds table: the cached copy at once (a boot with no network still lights
        every hold and mirrors), then Supabase on each join and every HOLDS_EVERY.
        Never loaded at all: the formula lights the holds and mirrored casts are skipped."""
        try:
            cached = await asyncio.to_thread(supa.load_cache, self.holds_cache)
            if cached is not None:
                self.use_holds(cached, 'cache')
        except ValueError as e:
            self.error('cached holds unusable (%s): waiting for Supabase' % e)
        if self.holds_source is None:
            self.status['holds_source'] = 'formula'
        while True:
            try:
                await asyncio.wait_for(self.holds_wanted.wait(), HOLDS_EVERY)
            except asyncio.TimeoutError:
                pass
            self.holds_wanted.clear()
            try:
                rows = await asyncio.to_thread(supa.fetch_holds, self.cfg)
                if self.use_holds(rows, 'supabase') or self.status.get('holds_cached') is None:
                    try:
                        await asyncio.to_thread(supa.save_cache, self.holds_cache, rows)
                        self.status['holds_cached'] = time.time()
                    except OSError as e:
                        warn('holds not cached (%s): a boot with no network will use the formula' % e)
            except Exception as e:
                self.error('holds not loaded (%s): %s: %s' % (
                    'keeping the %s copy' % self.holds_source if self.holds_source else
                    'the formula lights the holds, mirrored casts skipped', type(e).__name__, e))

    async def benchmarks_loop(self):
        while True:
            try:
                await asyncio.wait_for(self.benchmarks_wanted.wait(), BENCHMARKS_EVERY)
            except asyncio.TimeoutError:
                pass
            self.benchmarks_wanted.clear()
            try:
                found = teaser.from_rows(await asyncio.to_thread(supa.fetch_benchmarks, self.cfg))
            except Exception as e:      # only the teaser needs them: a warning, not an error
                warn('benchmarks not loaded (the teaser keeps the last ones): %s: %s' % (type(e).__name__, e))
                continue
            if len(found) != self.status['benchmarks']:
                log('benchmarks loaded: %d' % len(found))
            self.status['benchmarks'] = len(found)
            self.leds.set_benchmarks(found)

    async def worker(self):
        while True:
            await self.cast_ready.wait()
            self.cast_ready.clear()
            job, self.pending = self.pending, None
            if job:
                kind, args = job[0], job[1:]
                fn, what = {'circuit': (self.show_circuit, 'circuit'),
                            'view': (self.show_circuit_view, 'circuit view'),
                            'duel': (self.show_duel, 'duel')}.get(kind, (self.show, 'cast'))
                try:
                    await fn(*args)
                except Exception as e:
                    self.error('%s %r failed: %s: %s' % (what, args[0], type(e).__name__, e))

    async def show(self, name, mirror, t0):
        row = await asyncio.to_thread(supa.fetch_problem, self.cfg, name)
        if self.pending:
            log('cast %r superseded by %r before it was shown' % (name, self.pending[1]))
            return
        if row is None:
            warn('unknown problem %r: board left as it is' % name)
            return
        if mirror and self.mirror_map is None:
            self.error('mirrored cast %r skipped: no mirror map loaded' % name)
            return
        leds, dropped = board.frame(row, mirror, self.mirror_map)
        if dropped:
            warn('cast %r: hold ids with no LED ignored: %s' % (name, dropped))
            self.holds_unknown('cast %r' % name, board.problem_order(row))
        out, cap, ma = board.scale(leds, self.cfg['BRIGHTNESS'], float(self.cfg['POWER_BUDGET_MA']),
                                   float(self.cfg['MA_PER_CHANNEL']))
        if self.mode == 'night':
            log('cast %r ignored: night began while it was fetched' % name)
            return
        self.leds.cast(out)         # the LED thread writes it at once, cutting into any animation
        self.status['casts_shown'] += 1
        self.set(last_cast_at=time.time(), last_cast_name=name)
        log('lit %r%s: %d LEDs, ~%d mA%s in %d ms' % (
            name, ' mirrored' if mirror else '', len(out), ma,
            ' (capped x%.2f)' % cap if cap < 1 else '', (time.monotonic() - t0) * 1000))

    async def show_circuit_view(self, name, t0):
        """show_circuit (contract 8.7): the circuit's holds, all lit at once, shown exactly as a
        problem cast (latest wins, idle after IDLE_AFTER_S, it takes over a preview)."""
        row = await asyncio.to_thread(supa.fetch_circuit, self.cfg, name)
        if self.pending:
            log('circuit view %r superseded by %r before it was shown' % (name, self.pending[1]))
            return
        if row is None:
            warn('unknown circuit %r: board left as it is' % name)
            return
        leds, dropped = circuit.static_frame(row.get('hold_sequence'), row.get('start_count'))
        if dropped:
            warn('circuit view %r: hold ids with no LED ignored: %s' % (name, sorted(dropped)))
            self.holds_unknown('circuit view %r' % name, row.get('hold_sequence'))
        out, cap, ma = board.scale(leds, self.cfg['BRIGHTNESS'], float(self.cfg['POWER_BUDGET_MA']),
                                   float(self.cfg['MA_PER_CHANNEL']))
        if self.mode == 'night':
            log('circuit view %r ignored: night began while it was fetched' % name)
            return
        self.leds.cast(out)
        self.status['casts_shown'] += 1
        self.set(last_cast_at=time.time(), last_cast_name='circuit: ' + name)
        log('lit circuit %r: %d LEDs, ~%d mA%s in %d ms' % (
            name, len(out), ma, ' (capped x%.2f)' % cap if cap < 1 else '', (time.monotonic() - t0) * 1000))

    async def show_circuit(self, name, interval, laps, loop, mirror, token, tag, t0):
        row = await asyncio.to_thread(supa.fetch_circuit, self.cfg, name)
        if self.pending:
            log('circuit %r superseded by %r before it started' % (name, self.pending[1]))
            return
        if self.was_stopped(token, t0):
            log('circuit %r not started: stopped while it was fetched, run %s' % (name, token or '-'))
            return
        if row is None:
            warn('unknown circuit %r: board left as it is' % name)
            return
        if mirror and self.mirror_map is None:
            self.error('mirrored circuit %r skipped: no mirror map loaded' % name)
            return
        laps = circuit.resolve_laps(laps, loop, row.get('loops'))      # contract 8.1
        opts = getattr(self, 'circuit_opts', None) or circuit.options(self.cfg, warn)
        run = circuit.Run(name, row.get('hold_sequence'), row.get('start_count'), interval, laps, token,
                          self.mirror_map if mirror else None, tag, **opts)
        if run.dropped:
            warn('circuit %r: hold ids with no LED ignored: %s' % (name, sorted(run.dropped)))
            self.holds_unknown('circuit %r' % name, row.get('hold_sequence'))
        if self.mode == 'night':
            log('circuit %r ignored: night began while it was fetched' % name)
            return
        self.leds.circuit(run)      # the countdown starts now
        self.status['circuits_shown'] += 1
        self.set(last_cast_at=time.time(), last_cast_name='circuit: ' + name)
        log('circuit started %r%s: %d holds, %s, %g s a move, %s, run %s, in %d ms' % (
            name, ' mirrored' if mirror else '', run.L, 'moves until stopped' if run.endless else '%d moves' % run.moves,
            interval, circuit.laps_text(laps), token or '-', (time.monotonic() - t0) * 1000))

    async def show_duel(self, name, interval, token, tag, t0):
        """cast_duel (contract 11): the circuit by name, left as stored, right mirrored through
        the holds table, the centre line as the divider; both halves on one clock."""
        row = await asyncio.to_thread(supa.fetch_circuit, self.cfg, name)
        if self.pending:
            log('duel %r superseded by %r before it started' % (name, self.pending[1]))
            return
        if token in self.recent_stops():
            log('duel %r not started: stopped while it was fetched, run %s' % (name, token))
            return
        if row is None:
            warn('unknown circuit %r: board left as it is (duel)' % name)
            return
        if self.mirror_map is None:
            self.error('duel %r skipped: no mirror map loaded (the right half needs it)' % name)
            return
        if self.leds.duel_running():
            log('duel %r ignored: duel running%s' % (name, tag))
            return
        centre = getattr(self, 'centre', frozenset())
        if not centre:
            warn('duel %r: no centre-line holds loaded: no divider' % name)
        opts = getattr(self, 'duel_opts', None) or duellib.options(self.cfg, warn)
        copts = getattr(self, 'circuit_opts', None) or circuit.options(self.cfg, warn)
        d = duellib.Duel(name, row.get('hold_sequence'), row.get('start_count'), interval, self.mirror_map,
                         centre, token, tag, map_level=copts['map_level'], divider_level=opts['divider_level'])
        if d.dropped:
            warn('duel %r: hold ids with no LED ignored: %s' % (name, d.dropped))
            self.holds_unknown('duel %r' % name, row.get('hold_sequence'))
        if self.mode == 'night':
            log('duel %r ignored: night began while it was fetched' % name)
            return
        self.duel_previews = set()
        self.leds.duel(d)           # the countdown starts now
        self.status['duels_shown'] = self.status.get('duels_shown', 0) + 1
        self.set(last_cast_at=time.time(), last_cast_name='duel: ' + name)
        log(d.started_line())

    # -- casts --------------------------------------------------------------

    def duel_ignores(self, what, tag=''):
        """While a duel runs every other cast is ignored and logged (contract 11): a phone's cast
        at the party mustn't wipe out a duel. True if it's ignored."""
        leds = getattr(self, 'leds', None)
        if leds is None or not hasattr(leds, 'duel_running') or not leds.duel_running():
            return False
        self.status['casts_ignored_duel'] = self.status.get('casts_ignored_duel', 0) + 1
        log('%s ignored: duel running%s' % (what, tag))
        return True

    def cast_wake(self, what):
        """A cast at night wakes the board for CAST_WAKE_MIN minutes, and a cast while it's
        woken keeps it awake that long again (Ross, 16 Nov 2026). Returns True if it's day
        now. mode.py works the mode out from the wake file, so pb-mode turns the screen on
        within a minute and check_mode() agrees with what's done here."""
        cfg = getattr(self, 'cfg', None)
        if cfg is None:
            return self.mode != 'night'
        now = modelib.london_now()
        if self.mode != 'night' and modelib.read_wake(cfg, now) is None:
            return True                     # an ordinary day: nothing to keep awake
        try:
            until = modelib.write_wake(cfg, now)
        except OSError as e:
            self.error('%s: could not wake the board: %s' % (what, e))
            return self.mode != 'night'
        if until is None or self.mode != 'night':
            return self.mode != 'night'
        mode, reason = modelib.mode_now(cfg)
        self.status['mode_reason'] = reason
        if mode != 'day':
            return False                    # NIGHT_FORCE=night, say: it stays dark
        log('mode night -> day (%s; %s)' % (reason, what))
        self.mode = 'day'
        self.set(mode='day')
        self.leds.set_night(False)
        return True

    def on_cast(self, body):
        if not isinstance(body, dict):
            warn('cast_problem with a non-object payload ignored: %s' % clip(body))
            return
        name = body.get('problem_name')
        mirror = body.get('mirror', False)
        if not isinstance(name, str) or not 1 <= len(name) <= 60:
            warn('cast_problem with a bad problem_name ignored: %s' % clip(body))
            return
        if mirror not in (True, False):
            warn('cast_problem with a bad mirror ignored: %s' % clip(body))
            return
        tag = board.origin(body)            # ' [wall, guest]': PB Console's Activity reads it
        if self.duel_ignores('cast %r%s' % (name, ' mirrored' if mirror else ''), tag):
            return
        if not self.cast_wake('cast %r' % name):
            self.status['casts_ignored_night'] += 1
            log('cast %r%s ignored: night mode%s' % (name, ' mirrored' if mirror else '', tag))
            self.write_status()
            return
        log('cast received: %r%s%s' % (name, ' mirrored' if mirror else '', tag))
        self.pending = ('problem', name, mirror, time.monotonic())
        self.cast_ready.set()

    def on_circuit(self, body):
        """cast_circuit (contract 8.1): circuit_name, interval (s a move), laps (0 = endless, 1-10;
        absent: loop true = 0, false = 1, absent = the circuit's loops), loop, mirror, run token.
        trace_s (the old route trace) is ignored. A circuit whose loops is false runs 1 lap."""
        if not isinstance(body, dict):
            warn('cast_circuit with a non-object payload ignored: %s' % clip(body))
            return
        name, interval = body.get('circuit_name'), body.get('interval')
        loop, mirror, token = body.get('loop'), body.get('mirror', False), body.get('run')
        if not isinstance(name, str) or not 1 <= len(name) <= 60:
            warn('cast_circuit with a bad circuit_name ignored: %s' % clip(body))
            return
        if isinstance(interval, bool) or not isinstance(interval, (int, float)) \
                or not circuit.MIN_INTERVAL <= interval <= circuit.MAX_INTERVAL:
            warn('cast_circuit with a bad interval ignored: %s' % clip(body))
            return
        if loop not in (True, False, None) or mirror not in (True, False):
            warn('cast_circuit with a bad loop or mirror ignored: %s' % clip(body))
            return
        if token is not None and (not isinstance(token, str) or not 1 <= len(token) <= 64):
            warn('cast_circuit with a bad run token ignored: %s' % clip(body))
            return
        laps = body.get('laps')             # 0 = endless, 1-10 laps; absent: from loop (contract 8.1)
        if laps is not None and (isinstance(laps, bool) or not isinstance(laps, int)
                                 or not 0 <= laps <= circuit.MAX_LAPS):
            warn('cast_circuit with a bad laps ignored: %s' % clip(body))
            return
        if laps is None and loop is not None:
            laps = 0 if loop else 1
        tag = board.origin(body)
        if self.duel_ignores('circuit %r' % name, tag):
            return
        if token is not None and token in self.recent_stops():
            log('circuit %r not started: its stop arrived first, run %s%s' % (name, token, tag))
            return
        if not self.cast_wake('circuit %r' % name):
            self.status['casts_ignored_night'] += 1
            log('circuit %r ignored: night mode%s' % (name, tag))
            self.write_status()
            return
        how = circuit.laps_text(laps) if laps is not None else "the circuit's loop setting"
        log('circuit received: %r%s, %g s a move, %s%s' % (name, ' mirrored' if mirror else '', interval, how, tag))
        self.pending = ('circuit', name, float(interval), laps, loop, mirror, token, tag, time.monotonic())
        self.cast_ready.set()

    def on_show_circuit(self, body):
        """show_circuit (contract 8.7): circuit_name, plus source/signed_in. Lit like a problem."""
        if not isinstance(body, dict):
            warn('show_circuit with a non-object payload ignored: %s' % clip(body))
            return
        name = body.get('circuit_name')
        if not isinstance(name, str) or not 1 <= len(name) <= 60:
            warn('show_circuit with a bad circuit_name ignored: %s' % clip(body))
            return
        tag = board.origin(body)
        if self.duel_ignores('circuit view %r' % name, tag):
            return
        if not self.cast_wake('circuit view %r' % name):
            self.status['casts_ignored_night'] += 1
            log('circuit view %r ignored: night mode%s' % (name, tag))
            self.write_status()
            return
        log('circuit view received: %r%s' % (name, tag))
        self.pending = ('view', name, time.monotonic())
        self.cast_ready.set()

    def recent_stops(self):
        """The run tokens stopped in the last STOPPED_KEEP s (older ones forgotten here)."""
        now = time.monotonic()
        for t in [t for t, at in self.stopped_runs.items() if now - at > STOPPED_KEEP]:
            del self.stopped_runs[t]
        return self.stopped_runs

    def was_stopped(self, token, t0):
        """A circuit cast received at t0 (monotonic) has had its stop: one with its token, or one
        with no token since it arrived (review PI-01: the stop landed while it was fetched)."""
        if token is not None and token in self.recent_stops():
            return True
        return self.stop_any_at is not None and self.stop_any_at >= t0

    def on_stop(self, body):
        """stop (contract 8.2): ends the circuit run with this run token, or any run without one.
        Remembered for STOPPED_KEEP s, so a circuit still being fetched (or whose cast comes in
        after its stop) never starts."""
        body = body if isinstance(body, dict) else {}
        token = body.get('run')
        if token is not None and (not isinstance(token, str) or not 1 <= len(token) <= 64):
            warn('stop with a bad run token ignored: %s' % clip(body))
            return
        leds = getattr(self, 'leds', None)
        if token is None and leds is not None and hasattr(leds, 'duel_running') and leds.duel_running():
            log('stop received: run any%s: ignored, duel running (a duel needs its own run)' % board.origin(body))
            return
        if token is None:
            self.stop_any_at = time.monotonic()
        else:
            runs = self.recent_stops()
            runs[token] = time.monotonic()
            while len(runs) > STOPPED_MAX:
                del runs[min(runs, key=runs.get)]
        if self.pending and self.pending[0] == 'circuit' and token in (None, self.pending[6]):
            self.pending = None             # stopped before it was even fetched
        log('stop received: run %s%s' % (token or 'any', board.origin(body)))
        self.leds.stop_circuit(token)

    def on_preview(self, body):
        """preview_holds (contract 9): the whole selection being set, lit at once; `end` ends it.

        Not logged per message (one arrives on every tap): the LED thread logs a
        session starting, being taken over and ending."""
        if not isinstance(body, dict):
            warn('preview_holds with a non-object payload ignored')
            return
        token = body.get('session')
        if not isinstance(token, str) or not 1 <= len(token) <= 64:
            warn('preview_holds with a bad session ignored')
            return
        if body.get('end') is True:
            self.leds.preview_end(token)
            return
        if hasattr(self.leds, 'duel_running') and self.leds.duel_running():
            seen = getattr(self, 'duel_previews', None)
            if seen is None:
                seen = self.duel_previews = set()
            if token not in seen and len(seen) < 50:     # once a session: they come on every tap
                seen.add(token)
                self.duel_ignores('preview %s' % token)
            return
        try:
            sel = board.check_preview(body)
        except ValueError as e:
            warn('preview_holds %s ignored: %s' % (token, e))
            return
        if self.mode == 'night':
            self.leds.preview(token, {}, False)     # the LED thread logs it once per session
            return
        leds, dropped = board.preview_frame(*sel)
        if dropped:
            self.holds_unknown('preview %s' % token, [h for part in sel[:3] for h in part])
        out, _, _ = board.scale(leds, self.cfg['BRIGHTNESS'], float(self.cfg['POWER_BUDGET_MA']),
                                float(self.cfg['MA_PER_CHANNEL']))
        self.leds.preview(token, out, body.get('show') is True)
        self.status['last_preview_at'] = time.time()

    def on_duel(self, body):
        """cast_duel (contract 11): circuit_name, interval (1-10 s a move, as cast_circuit), run
        (required: duel_out and stop name it), plus source/signed_in."""
        if not isinstance(body, dict):
            warn('cast_duel with a non-object payload ignored: %s' % clip(body))
            return
        name, interval, token = body.get('circuit_name'), body.get('interval'), body.get('run')
        if not isinstance(name, str) or not 1 <= len(name) <= 60:
            warn('cast_duel with a bad circuit_name ignored: %s' % clip(body))
            return
        if isinstance(interval, bool) or not isinstance(interval, (int, float)) \
                or not circuit.MIN_INTERVAL <= interval <= circuit.MAX_INTERVAL:
            warn('cast_duel with a bad interval ignored: %s' % clip(body))
            return
        if not isinstance(token, str) or not 1 <= len(token) <= 64:
            warn('cast_duel with a bad run token ignored: %s' % clip(body))
            return
        tag = board.origin(body)
        if self.duel_ignores('duel %r' % name, tag):
            return
        if token in self.recent_stops():
            log('duel %r not started: its stop arrived first, run %s%s' % (name, token, tag))
            return
        if not self.cast_wake('duel %r' % name):
            self.status['casts_ignored_night'] += 1
            log('duel %r ignored: night mode%s' % (name, tag))
            self.write_status()
            return
        log('duel received: %r, %g s a move%s' % (name, interval, tag))
        self.pending = ('duel', name, float(interval), token, tag, time.monotonic())
        self.cast_ready.set()

    def on_duel_out(self, body):
        """duel_out (contract 11): run (the duel's token), side 'left' | 'right' | 'both' off."""
        if not isinstance(body, dict):
            warn('duel_out with a non-object payload ignored: %s' % clip(body))
            return
        token, side = body.get('run'), body.get('side')
        if not isinstance(token, str) or not 1 <= len(token) <= 64 or side not in duellib.SIDES:
            warn('duel_out with a bad run or side ignored: %s' % clip(body))
            return
        log('duel_out received: %s off, run %s%s' % (side, token, board.origin(body)))
        if not self.leds.duel_out(token, side):
            log('duel_out for run %s ignored: not the duel going' % token)

    EVENTS = {'cast_problem': on_cast, 'cast_circuit': on_circuit, 'stop': on_stop, 'preview_holds': on_preview,
              'show_circuit': on_show_circuit, 'cast_duel': on_duel, 'duel_out': on_duel_out}

    # -- the socket ---------------------------------------------------------

    def handle(self, raw):
        """One frame. Returns 'heartbeat' for a heartbeat reply; raises DeadSocket on channel errors."""
        self.status['last_message_at'] = time.time()
        try:
            m = json.loads(raw)
        except ValueError:
            warn('non-JSON frame ignored: %r' % raw[:200])
            return None
        if not isinstance(m, dict):
            return None
        topic, event = m.get('topic'), m.get('event')
        if topic == 'phoenix' and event == 'phx_reply':
            return 'heartbeat'
        if topic != self.topic:
            return None
        if event in ('phx_error', 'phx_close'):
            raise DeadSocket('channel %s' % event)
        if event == 'broadcast':
            p = m.get('payload')
            kind = p.get('event') if isinstance(p, dict) else None
            if not isinstance(kind, str):       # review PI-05: never let junk drop the socket
                warn('broadcast with a malformed envelope ignored: %s' % clip(p))
                return None
            fn = self.EVENTS.get(kind)
            if fn:
                try:
                    fn(self, p.get('payload'))
                except Exception as e:          # a handler bug: log it, keep the socket
                    self.error('%s not handled: %s: %s' % (kind, type(e).__name__, e))
        elif event == 'system':
            p = m.get('payload')
            if isinstance(p, dict) and p.get('status') not in (None, 'ok'):
                warn('Realtime system message: %s' % clip(p))
        return None

    async def join(self, ws):
        await ws.send(json.dumps({'topic': self.topic, 'event': 'phx_join', 'ref': '1', 'payload': {
            'config': {'broadcast': {'self': False, 'ack': False}, 'presence': {'key': ''}, 'private': False},
            'access_token': self.cfg['SUPABASE_ANON_KEY']}}))
        deadline = time.monotonic() + JOIN_TIMEOUT
        while True:
            raw = await asyncio.wait_for(ws.recv(), max(0.1, deadline - time.monotonic()))
            self.status['last_message_at'] = time.time()
            try:
                m = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(m, dict):
                continue
            if m.get('topic') == self.topic and m.get('event') == 'phx_reply' and m.get('ref') == '1':
                payload = m.get('payload')
                status = payload.get('status') if isinstance(payload, dict) else None
                if status != 'ok':
                    raise DeadSocket('join refused: %s' % clip(payload))
                return

    async def pump(self, ws):
        ref = 100
        sent = replied = time.monotonic()
        while True:
            wait = max(0.1, sent + HEARTBEAT_EVERY - time.monotonic())
            try:
                raw = await asyncio.wait_for(ws.recv(), wait)
            except asyncio.TimeoutError:
                raw = None
            if raw is not None and self.handle(raw) == 'heartbeat':
                replied = time.monotonic()
            now = time.monotonic()
            if now - replied > HEARTBEAT_DEAD:
                raise DeadSocket('no heartbeat reply for %d s' % (now - replied))
            if now - sent >= HEARTBEAT_EVERY:
                ref += 1
                await ws.send(json.dumps({'topic': 'phoenix', 'event': 'heartbeat', 'payload': {}, 'ref': str(ref)}))
                sent = now

    async def connection(self):
        attempt = 0
        while True:
            self.set_state('connecting')
            joined_at = None
            try:
                async with connect(self.ws_url, open_timeout=15, ping_interval=None, close_timeout=5,
                                   max_size=MAX_FRAME) as ws:
                    await self.join(ws)
                    joined_at = time.monotonic()
                    self.set_state('joined')
                    log('joined %s' % self.topic)
                    self.holds_wanted.set()
                    if self.status['benchmarks'] is None:
                        self.benchmarks_wanted.set()
                    await self.pump(ws)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.error('connection lost: %s: %s' % (type(e).__name__, e))
            if joined_at is not None and time.monotonic() - joined_at >= STABLE_AFTER:
                attempt = 0
            delay = min(BACKOFF_MAX, 2 ** attempt) * random.uniform(0.5, 1.0)
            attempt += 1
            self.set_state('backoff')
            log('reconnecting in %.1f s' % delay)
            await asyncio.sleep(delay)

    # -- main ---------------------------------------------------------------

    async def run(self):
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, self.stop.set)
            except (NotImplementedError, AttributeError):
                pass                      # Windows, when testing on the laptop
        if hasattr(signal, 'SIGUSR1'):
            loop.add_signal_handler(signal.SIGUSR1, self.idle_now)
            loop.add_signal_handler(signal.SIGUSR2, self.idle_pattern)
        if self.idle_file:
            try:
                os.remove(self.idle_file)       # pb-idle's choice lasts until a restart
            except FileNotFoundError:
                pass
            except OSError as e:
                warn('could not remove %s: %s' % (self.idle_file, e))
        log('starting: %s, mode %s (%s)' % (self.topic, self.mode, self.mode_reason))
        await self.clear('start')
        self.leds.start()
        self.write_status()
        sd_notify('READY=1')
        tasks = [asyncio.create_task(c) for c in
                 (self.ticker(), self.holds_loop(), self.benchmarks_loop(), self.worker(), self.connection())]
        stopper = asyncio.create_task(self.stop.wait())
        done, _ = await asyncio.wait(tasks + [stopper], return_when=asyncio.FIRST_COMPLETED)
        for t in done:
            if t is not stopper and t.exception():
                err('task died: %r' % t.exception())
        sd_notify('STOPPING=1')
        for t in tasks + [stopper]:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.pending = None
        self.leds.stop()
        await asyncio.to_thread(self.leds.join, 5)
        await self.clear('stop')
        self.set_state('stopped')
        log('stopped')
        # A task dying is a bug: exit non-zero so systemd restarts us.
        return 0 if self.stop.is_set() else 1


def main(argv):
    path = argv[argv.index('--config') + 1] if '--config' in argv else None
    status = argv[argv.index('--status') + 1] if '--status' in argv else '/run/projectboard/listener.json'
    if '--no-status' in argv:
        status = None
    listener = Listener(path, '--dry-run' in argv, status)
    try:
        return asyncio.run(listener.run())
    except KeyboardInterrupt:
        return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
