"""A duel: two climbers, one on each half of the board, on the same route mirrored, in
lockstep (Symmetry Board Duel, 3 Dec 2026; contract section 11). Pure, no I/O.

- The route is a circuit (circuits.duel_level, db/52), read by name as a circuit is.
  The LEFT run is its hold_sequence as stored (climbing order, not inverted); the
  RIGHT run is the same sequence mirrored through holds.mirror. Both are
  circuit.Run objects (endless: laps 0, the wrap move from the last hold to the
  first), so each half has a circuit's "map and next hold" look and its 5 s
  countdown (the start holds blinking green). Both read one clock, so the move
  index is the same on both halves at every frame: lockstep. circuit.py is unchanged.
- The divider: every centre-line hand hold (its mirror partner is itself, from the
  holds table; centre_holds()) lit WHITE at DUEL_DIVIDER_LEVEL (0.1-1.0, 0.5) for the
  whole duel: the countdown, the run and the result.
- The result (duel_out, end()): for 'left' or 'right' the loser's half (its route's
  holds) blinks red three times and goes dark, while the winner's half blinks green
  three times (the countdown's blink, one a second, off between); then the divider
  fades out over 1 s and the duel is done (4 s in all); the listener then fades into
  idle. For 'both' (a draw) both halves blink amber, then the same fade.
- Brightness and the current cap are a problem cast's (BRIGHTNESS, POWER_BUDGET_MA):
  the renderer scales every frame with board.scale(); the levels here come before it.

Tested by pi/tests/test_duel.py.
"""
import board
import circuit
from circuit import blink

WHITE, GREEN, RED, AMBER = (255, 255, 255), (0, 255, 0), (255, 0, 0), (255, 150, 0)
OUT_BLINKS, OUT_FADE = 3, 1.0               # the result: three blinks (one a second), then the divider fades
SIDES = ('left', 'right', 'both')

OPTION_DEFAULTS = {'divider_level': 0.5, 'max_s': 1200.0}
OPTION_KEYS = (('DUEL_DIVIDER_LEVEL', 'divider_level', 0.1, 1.0), ('DUEL_MAX_S', 'max_s', 60, 7200))


def options(cfg, warn=None):
    """The duel keys from config.env (mode.py DEFAULTS), checked: a bad value is warned
    about and the default used. -> {'divider_level', 'max_s'}."""
    out = dict(OPTION_DEFAULTS)
    for key, name, lo, hi in OPTION_KEYS:
        raw = (cfg.get(key) or '').strip()
        if not raw:
            continue
        try:
            v = float(raw)
            if not lo <= v <= hi:
                raise ValueError
            out[name] = v
        except ValueError:
            if warn:
                warn('%s=%r is not %g-%g: using %g' % (key, raw, lo, hi, out[name]))
    return out


def centre_holds(rows):
    """The centre line from rows of the holds table: the hand holds whose mirror partner is
    themselves (never worked out from hold numbers). A frozenset of hold ids."""
    return frozenset(r.get('id') for r in rows or ()
                     if isinstance(r, dict) and r.get('kind') == 'hand' and r.get('id') and r.get('mirror') == r.get('id'))


class Duel:
    """One duel. `seq` is the circuit's hold sequence in climbing order; `mirror_map` the
    holds table's partners (the right half); `centre` the divider's hold ids."""

    def __init__(self, name, seq, start_count, interval, mirror_map, centre, token, tag='',
                 map_level=0.2, divider_level=0.5):
        if mirror_map is None:
            raise ValueError('no mirror map: the right half needs the holds table')
        self.name, self.token, self.tag = name, token, tag
        self.interval = float(interval)
        self.left = circuit.Run(name, seq, start_count, interval, 0, token, None, tag, map_level=map_level)
        self.right = circuit.Run(name, seq, start_count, interval, 0, token, mirror_map, tag, map_level=map_level)
        self.L = self.left.L
        self.dropped = sorted(set(self.left.dropped) | set(self.right.dropped))
        self.divider_level = max(0.0, min(1.0, float(divider_level)))
        self.divider = {}               # hold id -> LED, the centre line
        for h in sorted(centre or ()):
            i = board.hold_led(h)
            if i is not None:
                self.divider[h] = i
        self.out = None                 # (side, t) once duel_out came

    # -- the result ---------------------------------------------------------------

    def end(self, side, t):
        """duel_out: 'left', 'right' or 'both' off, t seconds after the cast. Only the first counts."""
        if side not in SIDES:
            raise ValueError('side %r' % (side,))
        if self.out is None:
            self.out = (side, float(t))
            return True
        return False

    def result_length(self):
        return OUT_BLINKS + OUT_FADE

    def phase(self, t):
        """'count', 'run', 'out' or 'done' at t seconds after the cast."""
        if self.out is not None:
            return 'out' if t - self.out[1] < self.result_length() else 'done'
        return 'count' if t < circuit.COUNTDOWN else 'run'

    def moves_at(self, t):
        """Moves made by t (one per beat, the same on both halves)."""
        return self.left.moves_at(t if self.out is None else min(t, self.out[1]))

    # -- frames -------------------------------------------------------------------

    def _divider(self, k=1.0):
        rgb = tuple(v * self.divider_level * k for v in WHITE)
        return {i: rgb for i in self.divider.values()}

    def frame(self, t):
        """({led: (r, g, b) floats, before the cast brightness}, done) at t seconds after the cast."""
        ph = self.phase(t)
        if ph == 'done':
            return {}, True
        if ph != 'out':
            leds, _ = self.left.frame(t)
            right, _ = self.right.frame(t)
            for i, rgb in right.items():       # the halves never share an LED (db/52's side rule)
                leds[i] = tuple(max(a, b) for a, b in zip(leds.get(i, (0.0, 0.0, 0.0)), rgb))
            leds.update(self._divider())
            return leds, False
        side, t_out = self.out
        x = t - t_out
        if x >= OUT_BLINKS:                    # the halves are dark; the divider fades out
            k = max(0.0, 1.0 - (x - OUT_BLINKS) / OUT_FADE)
            return ({i: rgb for i, rgb in self._divider(k).items() if max(rgb) > 0}, False)
        a = blink(x)
        if side == 'both':
            colours = ((self.left, AMBER), (self.right, AMBER))
        elif side == 'left':
            colours = ((self.left, RED), (self.right, GREEN))
        else:
            colours = ((self.left, GREEN), (self.right, RED))
        leds = {}
        if a > 0:
            for run, colour in colours:
                rgb = tuple(v * a for v in colour)
                for i in run.led.values():
                    leds[i] = rgb
        leds.update(self._divider())
        return leds, False

    # -- the journal --------------------------------------------------------------

    def started_line(self):
        return 'duel started %r: %d holds a side, %g s a move, run %s%s' % (
            self.name, self.L, self.interval, self.token or '-', self.tag)

    def ended_line(self, how, t):
        """The line PB Console's Activity reads (console/probe.py DUEL_LINE)."""
        return 'duel ended: %r %s after %d moves (%d s), %g s a move, run %s%s' % (
            self.name, how, self.moves_at(t), max(0, t), self.interval, self.token or '-', self.tag)
