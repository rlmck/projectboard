"""Laptop tests for the duel (duel.py, the renderer's duel state, the listener's cast_duel and
duel_out; contract section 11).

    python -m unittest discover -s pi/tests      (from the repo root)

The mirroring (the right half is the sequence through holds.mirror), the centre line
(hand holds that are their own partner, from the holds rows) and the divider lit white
through the countdown, the run and the result; lockstep (the same move on both halves at
every frame); the out sequences (left, right, both); the renderer ignoring every other
cast while a duel runs, a stop with no run, SIGUSR1's idle; its own stop, duel_out, night
and the time limit ending it; then the listener refusing and logging casts, circuits,
views and previews during a duel, and checking cast_duel and duel_out.
"""
import asyncio
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, 'pi', 'listener'))
sys.dont_write_bytecode = True
import board  # noqa: E402
import circuit  # noqa: E402
import duel  # noqa: E402
import renderer  # noqa: E402
from circuit import BLUE, COUNTDOWN, GREEN  # noqa: E402

# A made-up board: left holds and their right partners, and a centre line. The hold
# numbers mean nothing here (the side comes from the holds table, never the number).
MIRROR = {'hold40': 'hold56', 'hold60': 'hold74', 'hold81': 'hold95', 'hold100': 'hold114',
          'hold120': 'hold133', 'hold141': 'hold153'}
MIRROR.update({v: k for k, v in list(MIRROR.items())})
CENTRE = {'hold48', 'hold67', 'hold86', 'hold105'}
for h in CENTRE:
    MIRROR[h] = h
SEQ = ['hold40', 'hold60', 'hold81', 'hold100', 'hold120', 'hold141', 'hold120', 'hold100']   # it loops back down
ROWS = ([{'id': h, 'kind': 'hand', 'mirror': m} for h, m in MIRROR.items()]
        + [{'id': 'foot3', 'kind': 'foot', 'mirror': 'foot3'},          # a foothold that's its own partner
           {'id': 'hold2', 'kind': 'feet_sign', 'mirror': 'hold2'}])    # and a feet sign: not the divider
CFG = {'IDLE_AFTER_S': '60', 'IDLE_ANIMATION': 'on', 'IDLE_FPS': '30', 'IDLE_MAX_AMPS': '2.0',
       'IDLE_BRIGHTNESS': '1.0', 'MA_PER_CHANNEL': '20', 'BRIGHTNESS': '0.5', 'POWER_BUDGET_MA': '8000'}
WHITE_HALF = tuple(v * 0.5 for v in duel.WHITE)
LED = board.led_index


def led(h):
    return LED(board.hold_number(h))


def make(interval=3, token='d1', level=0.5):
    return duel.Duel('Xmas', SEQ, 2, interval, MIRROR, duel.centre_holds(ROWS), token, ' [wall, guest]',
                     divider_level=level)


class Pure(unittest.TestCase):
    def setUp(self):
        board.set_holds(None)           # the formula's LEDs

    def test_centre_line_is_the_hand_holds_that_are_their_own_partner(self):
        self.assertEqual(duel.centre_holds(ROWS), frozenset(CENTRE))
        self.assertEqual(duel.centre_holds([]), frozenset())
        self.assertEqual(duel.centre_holds(None), frozenset())

    def test_mirroring(self):
        d = make()
        self.assertEqual(d.left.seq, SEQ)
        self.assertEqual(d.right.seq, [MIRROR[h] for h in SEQ])
        self.assertTrue(d.left.endless and d.right.endless)
        self.assertEqual(d.L, len(SEQ))
        self.assertEqual(set(d.divider), CENTRE)
        with self.assertRaises(ValueError):
            duel.Duel('X', SEQ, 2, 3, None, CENTRE, 't')         # no mirror map, no right half

    def test_lockstep_frames(self):
        d = make(interval=2)
        for t in [0.0, 0.5, 2.3, 4.99, 5.0, 5.2, 7.1, 9.0, 13.4, 5 + 2 * len(SEQ) + 0.7, 61.3]:
            frame, done = d.frame(t)
            self.assertFalse(done)
            left, _ = d.left.layers(t)
            right, _ = d.right.layers(t)
            self.assertEqual(len(left), len(right), t)
            for h, rgb in left.items():                           # the right half is the left, mirrored
                self.assertEqual(right[MIRROR[h]], rgb, (t, h))
                if max(rgb) > 0:
                    self.assertEqual(frame[led(h)], rgb, (t, h))
                    self.assertEqual(frame[led(MIRROR[h])], rgb, (t, h))
            for h in CENTRE:
                self.assertEqual(frame[led(h)], WHITE_HALF, (t, h))
        # The hold to go to is green on both halves, partners of each other, on the same move.
        t = COUNTDOWN + 3 * 2 + 0.6
        left, _ = d.left.layers(t)
        greens = [h for h, rgb in left.items() if rgb == GREEN]
        self.assertEqual(greens, [SEQ[2 + 3]])
        right, _ = d.right.layers(t)
        self.assertEqual([h for h, rgb in right.items() if rgb == GREEN], [MIRROR[SEQ[2 + 3]]])
        # Endless: the wrap move goes from the last hold back to the first.
        k = len(SEQ) - 2                                         # lap 2's first move
        t = COUNTDOWN + k * 2 + 0.6
        self.assertEqual(d.left.hold(d.left.target(k)), SEQ[0])
        self.assertEqual(d.moves_at(t), k)

    def test_divider_level_and_options(self):
        d = make(level=1.0)
        self.assertEqual(d.frame(1)[0][led('hold48')], (255.0, 255.0, 255.0))
        warned = []
        self.assertEqual(duel.options({}, warned.append), {'divider_level': 0.5, 'max_s': 1200.0})
        self.assertEqual(duel.options({'DUEL_DIVIDER_LEVEL': '0.8', 'DUEL_MAX_S': '600'}),
                         {'divider_level': 0.8, 'max_s': 600.0})
        self.assertEqual(duel.options({'DUEL_DIVIDER_LEVEL': '2', 'DUEL_MAX_S': 'x'}, warned.append),
                         {'divider_level': 0.5, 'max_s': 1200.0})
        self.assertEqual(len(warned), 2)

    def out(self, side):
        d = make()
        t0 = COUNTDOWN + 3 * 7 + 1.0
        self.assertTrue(d.end(side, t0))
        self.assertFalse(d.end('both', t0 + 0.5))               # only the first counts
        return d, t0

    def test_left_off(self):
        d, t0 = self.out('left')
        left = {led(h) for h in set(SEQ)}
        right = {led(MIRROR[h]) for h in set(SEQ)}
        for blink in range(3):
            f, done = d.frame(t0 + blink + 0.01)                  # each blink at full
            self.assertFalse(done)
            for i in left:
                self.assertEqual(f[i], duel.RED)
            for i in right:
                self.assertEqual(f[i], duel.GREEN)
            gap, _ = d.frame(t0 + blink + 0.95)                  # off between blinks: the halves dark
            self.assertFalse(left & set(gap) or right & set(gap))
            self.assertEqual({gap[led(h)] for h in CENTRE}, {WHITE_HALF})
        f, _ = d.frame(t0 + 3.5)                                  # dark halves, the divider fading
        self.assertEqual(set(f), {led(h) for h in CENTRE})
        self.assertLess(max(f[led('hold48')]), max(WHITE_HALF))
        self.assertEqual(d.frame(t0 + 4.01), ({}, True))
        self.assertEqual(d.moves_at(t0 + 30), 7)                 # frozen at the out
        line = d.ended_line('left off', t0)
        self.assertEqual(line, "duel ended: 'Xmas' left off after 7 moves (27 s), 3 s a move, run d1 [wall, guest]")

    def test_right_off_and_both(self):
        d, t0 = self.out('right')
        f, _ = d.frame(t0 + 0.02)
        self.assertEqual(f[led('hold40')], duel.GREEN)
        self.assertEqual(f[led(MIRROR['hold40'])], duel.RED)
        d, t0 = self.out('both')
        f, _ = d.frame(t0 + 1.02)
        self.assertEqual(f[led('hold40')], duel.AMBER)
        self.assertEqual(f[led(MIRROR['hold40'])], duel.AMBER)
        with self.assertRaises(ValueError):
            make().end('middle', 3)

    def test_started_line(self):
        self.assertEqual(make().started_line(), "duel started 'Xmas': 8 holds a side, 3 s a move, run d1 [wall, guest]")


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Strip:
    def __init__(self):
        self.writes = []

    def write(self, leds, pixels=None):
        self.writes.append((dict(leds), pixels))


class Renderer(unittest.TestCase):
    def setUp(self):
        board.set_holds(None)

    def make(self, night=False, **cfg):
        self.clock, self.logs = Clock(), []
        self.strip = Strip()
        self.r = renderer.Renderer(self.strip, dict(CFG, **cfg), night, self.logs.append, self.logs.append,
                                   self.logs.append, clock=self.clock, seed=3)
        self.r.step(self.clock.t)
        return self.r

    def go(self, seconds, dt=1 / 30):
        end = self.clock.t + seconds
        while self.clock.t < end:
            self.r.step(self.clock.t)
            self.clock.t += dt

    def test_a_duel_runs_and_ignores_everything_else(self):
        r = self.make()
        r.duel(make())
        self.assertTrue(r.duel_running())                        # at once, before the thread takes it
        self.go(COUNTDOWN + 4)
        self.assertEqual(r.state, renderer.DUEL)
        frame = self.strip.writes[-1][0]
        self.assertEqual(frame[led('hold48')], (64, 64, 64))     # the divider: white x 0.5, at cast brightness 0.5
        r.cast({54: (0, 127, 0)})
        r.circuit(circuit.Run('Other', SEQ, 2, 3, 0, 'r9'))
        r.preview('pv1', {54: (0, 127, 0)})
        r.stop_circuit(None)
        r.stop_circuit('other')
        r.idle_now()
        self.go(1)
        self.assertEqual(r.state, renderer.DUEL)
        for m in ('LEDs: cast not shown, duel running', 'LEDs: circuit not shown, duel running',
                  'LEDs: stop with no run ignored: duel running', 'LEDs: stop for another run ignored',
                  'LEDs: idle asked for, ignored: duel running'):
            self.assertIn(m, self.logs)
        self.assertTrue(r.duel_running())

    def test_its_own_stop_ends_it(self):
        r = self.make()
        r.duel(make())
        self.go(COUNTDOWN + 7)
        r.stop_circuit('d1')
        self.go(0.1)
        self.assertEqual(r.state, renderer.IDLE)
        self.assertFalse(r.duel_running())
        self.assertTrue(any(m.startswith("duel ended: 'Xmas' stopped after 2 moves") for m in self.logs))

    def test_duel_out_shows_the_result_then_idle(self):
        r = self.make()
        r.duel(make())
        self.go(COUNTDOWN + 10)
        self.assertFalse(r.duel_out('other', 'left'))           # not this duel's
        self.assertTrue(r.duel_out('d1', 'left'))
        self.assertFalse(r.duel_out('d1', 'right'))             # the first only
        self.assertFalse(r.duel_running())                      # the result: casts may come again
        self.go(0.05)
        self.assertTrue(any(m.startswith("duel ended: 'Xmas' left off after 3 moves (15 s)") for m in self.logs))
        frame = self.strip.writes[-1][0]
        self.assertEqual(frame[led('hold40')], (128, 0, 0))     # the loser's half red
        self.assertEqual(frame[led(MIRROR['hold40'])], (0, 128, 0))
        self.assertEqual(r.state, renderer.DUEL)
        self.go(4.2)
        self.assertEqual(r.state, renderer.IDLE)
        self.assertIsNone(r.duel_token)

    def test_a_rematch_or_a_cast_cuts_into_the_result(self):
        r = self.make()
        r.duel(make())
        self.go(COUNTDOWN + 4)
        r.duel_out('d1', 'both')
        self.go(1)
        r.duel(make(token='d2'))                               # Rematch on the screen
        self.go(0.1)
        self.assertEqual(r.state, renderer.DUEL)
        self.assertEqual(r.dl.token, 'd2')
        self.assertTrue(r.duel_running())
        r.duel_out('d2', 'right')
        self.go(0.5)
        r.cast({54: (0, 127, 0)})
        self.go(0.1)
        self.assertEqual(r.state, renderer.CAST)
        self.assertIsNone(r.duel_token)

    def test_time_limit(self):
        r = self.make(DUEL_MAX_S='60')
        r.duel(make())
        self.go(61, dt=0.25)
        self.assertEqual(r.state, renderer.IDLE)
        self.assertTrue(any(m.startswith("duel ended: 'Xmas' time limit after") for m in self.logs))
        self.assertFalse(r.duel_running())

    def test_night_ends_it(self):
        r = self.make()
        r.duel(make())
        self.go(6)
        r.set_night(True)
        self.go(4)
        self.assertEqual(r.state, renderer.NIGHT)
        self.assertTrue(any(m.startswith("duel ended: 'Xmas' night after") for m in self.logs))
        self.assertFalse(r.duel_running())
        r = self.make(night=True)
        r.duel(make())
        self.go(0.1)
        self.assertEqual(r.state, renderer.NIGHT)
        self.assertFalse(r.duel_running())

    def test_a_duel_takes_over_a_circuit(self):
        r = self.make()
        r.circuit(circuit.Run('Run', SEQ, 2, 3, 0, 'r1'))
        self.go(7)
        r.duel(make())
        self.go(0.1)
        self.assertEqual(r.state, renderer.DUEL)
        self.assertTrue(any(m.startswith("circuit ended: 'Run' replaced") for m in self.logs))


class Listener(unittest.TestCase):
    """pb_listener: cast_duel, duel_out, and every other cast ignored while a duel runs."""

    def setUp(self):
        try:
            import pb_listener
        except ImportError as e:                 # websockets isn't installed on this machine
            self.skipTest('pb_listener not importable: %s' % e)
        board.set_holds(None)
        self.pb = pb_listener
        self.L = pb_listener.Listener.__new__(pb_listener.Listener)
        self.L.cfg = {'BRIGHTNESS': '0.5', 'POWER_BUDGET_MA': '8000', 'MA_PER_CHANNEL': '20'}
        self.L.mode, self.L.pending, self.L.status_path = 'day', None, None
        self.L.status = {'circuits_shown': 0, 'casts_ignored_night': 0}
        self.L.mirror_map = MIRROR
        self.L.centre = duel.centre_holds(ROWS)
        self.L.circuit_opts, self.L.duel_opts = circuit.options({}), duel.options({})
        self.L.stopped_runs, self.L.stop_any_at = {}, None
        self.L.cast_wake = lambda what: True
        self.duels, self.outs, self.stops = [], [], []
        self.running = False

        class Ready:
            def set(_):
                pass

        test = self

        class LedThread:
            def duel(_, d):
                test.duels.append(d)

            def duel_out(_, token, side):
                test.outs.append((token, side))
                return token == 'd1'

            def duel_running(_):
                return test.running

            def stop_circuit(_, token=None):
                test.stops.append(token)

            def circuit(_, run):
                raise AssertionError('a circuit started during a duel')

            def preview(_, *a):
                raise AssertionError('a preview shown during a duel')

            def preview_end(_, token):
                pass
        self.L.cast_ready, self.L.leds = Ready(), LedThread()
        self.warned, self.logged = [], []
        self._warn, self._log = pb_listener.warn, pb_listener.log
        pb_listener.warn = self.warned.append
        pb_listener.log = lambda msg, level=6: self.logged.append(msg)

    def tearDown(self):
        self.pb.warn, self.pb.log = self._warn, self._log

    def cast_duel(self, **fields):
        self.L.pending = None
        body = dict({'circuit_name': 'Xmas', 'interval': 3, 'run': 'd1', 'source': 'wall', 'signed_in': False},
                    **fields)
        self.L.on_duel({k: v for k, v in body.items() if v is not ...})
        return self.L.pending

    def test_cast_duel_is_checked(self):
        p = self.cast_duel(interval=2.5)
        self.assertEqual(p[:5], ('duel', 'Xmas', 2.5, 'd1', ' [wall, guest]'))
        self.assertIn("duel received: 'Xmas', 2.5 s a move [wall, guest]", self.logged)
        for bad in (dict(interval=0.5), dict(interval=11), dict(interval=True), dict(interval='3'),
                    dict(run=...), dict(run=''), dict(run=5), dict(circuit_name=''), dict(circuit_name=...)):
            self.warned.clear()
            self.assertIsNone(self.cast_duel(**bad), bad)
            self.assertEqual(len(self.warned), 1, bad)

    def test_show_duel_builds_both_halves(self):
        p = self.cast_duel()
        self.L.pending = None
        old = self.pb.supa.fetch_circuit
        self.pb.supa.fetch_circuit = lambda cfg, name: {'name': 'Xmas', 'hold_sequence': SEQ, 'start_count': 2,
                                                        'loops': True}
        try:
            asyncio.run(self.L.show_duel(*p[1:]))
        finally:
            self.pb.supa.fetch_circuit = old
        d = self.duels[-1]
        self.assertEqual(d.right.seq, [MIRROR[h] for h in SEQ])
        self.assertEqual(set(d.divider), CENTRE)
        self.assertIn("duel started 'Xmas': 8 holds a side, 3 s a move, run d1 [wall, guest]", self.logged)
        self.assertEqual(self.L.status['last_cast_name'], 'duel: Xmas')

    def test_everything_else_is_ignored_while_a_duel_runs(self):
        self.running = True
        self.L.on_cast({'problem_name': 'Good Bug', 'source': 'phone', 'signed_in': True})
        self.L.on_circuit({'circuit_name': 'Pat Burner', 'interval': 3, 'laps': 0, 'run': 'c1'})
        self.L.on_show_circuit({'circuit_name': 'Pat Burner', 'source': 'wall', 'signed_in': False})
        for _ in range(3):                                         # a preview: logged once a session
            self.L.on_preview({'session': 'pv1', 'start': ['hold40'], 'hold': [], 'finish': []})
        self.assertIsNone(self.cast_duel(run='d9'))               # another duel too
        self.assertIsNone(self.L.pending)
        for m in ("cast 'Good Bug' ignored: duel running [phone, member]",
                  "circuit 'Pat Burner' ignored: duel running",
                  "circuit view 'Pat Burner' ignored: duel running [wall, guest]",
                  "preview pv1 ignored: duel running",
                  "duel 'Xmas' ignored: duel running [wall, guest]"):
            self.assertIn(m, self.logged)
        self.assertEqual(sum('preview pv1' in m for m in self.logged), 1)
        self.assertEqual(self.L.status['casts_ignored_duel'], 5)
        self.L.on_stop({'source': 'phone'})                        # a stop with no run: not a duel's
        self.assertEqual(self.stops, [])
        self.L.on_stop({'run': 'd1'})                              # its own stop goes through
        self.assertEqual(self.stops, ['d1'])

    def test_duel_out(self):
        self.L.on_duel_out({'run': 'd1', 'side': 'left', 'source': 'wall', 'signed_in': False})
        self.assertEqual(self.outs, [('d1', 'left')])
        self.L.on_duel_out({'run': 'zz', 'side': 'both'})
        self.assertTrue(any('duel_out for run zz ignored' in m for m in self.logged))
        for bad in ({'run': 'd1', 'side': 'middle'}, {'run': 'd1'}, {'side': 'left'}, {'run': 3, 'side': 'left'}, []):
            self.warned.clear()
            self.L.on_duel_out(bad)
            self.assertEqual(len(self.warned), 1, bad)
        self.assertEqual(len(self.outs), 2)

    def test_not_running_casts_go_through(self):
        self.L.on_cast({'problem_name': 'Good Bug'})
        self.assertEqual(self.L.pending[:2], ('problem', 'Good Bug'))


class Config(unittest.TestCase):
    def test_defaults_and_example(self):
        import mode
        self.assertEqual(mode.DEFAULTS['DUEL_MAX_S'], '1200')
        self.assertEqual(mode.DEFAULTS['DUEL_DIVIDER_LEVEL'], '0.5')
        with open(os.path.join(ROOT, 'pi', 'config.env.example'), encoding='utf-8') as f:
            example = f.read()
        self.assertIn('DUEL_MAX_S=1200', example)
        self.assertIn('DUEL_DIVIDER_LEVEL=0.5', example)
        with open(os.path.join(ROOT, 'pi', 'ops', 'pb-console-helper'), encoding='utf-8') as f:
            helper = f.read()
        self.assertIn("'DUEL_MAX_S'", helper)
        self.assertIn("'DUEL_DIVIDER_LEVEL'", helper)


if __name__ == '__main__':
    unittest.main()
