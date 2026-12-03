"""PB Console and the idle pattern (3 Dec 2026): one list of patterns, Show now vs Make
default, and the Board tile saying plainly what will happen.

    python -m unittest discover -s console/tests      (from the repo root)

What was wrong: the console had three copies of the pattern names (the listener's,
pb-console-helper's, and a fallback in actions.py), so a new pattern could be tried
but not saved as IDLE_PATTERN; Show (pb-idle) said "done" while the choice only
lasted until the next listener restart (every Pi deploy), and showed nothing when a
problem was lit or at night; and the Board tile's pattern box was put back to what
the Pi showed on every refresh, so a picked pattern could be sent as the old one;
and after Show now or Make default the tile went back to the old pattern for up to
half a minute: a poll that had read the Pi before the action, then waited behind the
refresh's laptop checks, landed last (the server now re-reads the Pi, and the page
draws only the newest answer).
"""
import json
import os
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
CONSOLE = os.path.dirname(HERE)
REPO = os.path.dirname(CONSOLE)
sys.path.insert(0, CONSOLE)
sys.path.insert(0, HERE)
sys.dont_write_bytecode = True
import actions  # noqa: E402
import tiles  # noqa: E402
from test_console import FakeRemote, ServerBase  # noqa: E402


def listener_names():
    sys.path.append(os.path.join(REPO, 'pi', 'listener'))
    import patterns
    return list(patterns.NAMES)


class OneList(unittest.TestCase):
    def test_console_helper_and_listener_agree(self):
        names = listener_names()
        self.assertIn('tree', names)
        self.assertEqual(actions.PATTERNS, names)
        self.assertEqual(list(actions.helper().PATTERNS), names)
        self.assertEqual([n for n, _ in actions.pattern_names()], names)

    def test_tree_can_be_tried_and_made_the_default(self):
        self.assertIn('tree', actions.IDLE_CMDS)
        self.assertEqual(actions.build('idle', {'cmd': 'tree'}).shown, 'pb-idle tree')
        choices = {k['key']: k.get('choices') for k in actions.config_keys()}
        self.assertIn('tree', choices['IDLE_PATTERN'])
        a = actions.build('config-set', {'values': {'IDLE_PATTERN': 'tree'}})
        self.assertIn('IDLE_PATTERN=tree', a.shown)
        self.assertTrue(a.confirm and a.busy)                   # the listener restarts: the busy guard first
        self.assertEqual(a.config, 'keep')                      # the laptop's pi/config.env follows
        actions.build('config-set', {'values': {'IDLE_CYCLE': 'wave tree'}})
        with self.assertRaises(actions.Invalid):
            actions.build('config-set', {'values': {'IDLE_PATTERN': 'strobe'}})


class SaysWhatHappens(unittest.TestCase):
    def test_show_now_says_until_a_restart(self):
        d = actions.build('idle', {'cmd': 'tree'}).describe
        self.assertIn('until the listener next restarts', d)
        self.assertIn('Pi deploy', d)
        self.assertIn('Make default', d)
        self.assertIn('a problem is lit', d)

    def test_make_default_says_it_lasts_and_restarts(self):
        d = actions.build('config-set', {'values': {'IDLE_PATTERN': 'tree'}}).describe
        self.assertIn('after every restart too', d)
        self.assertIn('listener restarts', d)
        self.assertIn('lit problem is cleared', d)

    def note(self, cfg='wave', schedule=None, **listener):
        return tiles.pattern_note(listener, {'IDLE_PATTERN': cfg}, schedule)

    def test_note_default(self):
        t = self.note(leds='wave', idle_pattern='wave (IDLE_PATTERN)')
        self.assertEqual(t, 'Default: wave (IDLE_PATTERN), kept after restarts.')

    def test_note_trying_one(self):
        t = self.note(leds='tree', idle_override='tree')
        self.assertIn('Trying tree, only until the listener restarts', t)
        self.assertIn('back to the default, wave', t)
        self.assertNotIn('Not showing', t)

    def test_note_lit_problem(self):
        t = self.note(leds='cast', idle_override='tree')
        self.assertIn('Not showing yet: a problem is lit', t)
        self.assertIn('next idle', t)

    def test_note_night(self):
        t = self.note(leds='night', idle_override='tree',
                      schedule={'now': '2026-12-03T14:00', 'next_change': '2026-12-03T15:30', 'next_mode': 'day'})
        self.assertIn("it's night, the board lights 15:30", t)
        t = self.note(leds='night', schedule={'now': '2026-12-04T23:00', 'next_change': '2026-12-05T09:30',
                                              'next_mode': 'day'})
        self.assertIn('Sat 09:30', t)

    def test_note_off_and_the_default_itself(self):
        self.assertIn('LEDs off by hand', self.note(leds='off', idle_override='off'))
        self.assertIn('kept after restarts', self.note(cfg='tree', leds='tree', idle_override='tree'))
        self.assertIn('Default: glisten', tiles.pattern_note({}, {}, None))


class OverviewCarriesTheNote(ServerBase):
    def test_board_has_the_note(self):
        def probe(mode=''):
            return dict(FakeRemote.probe(self.remote), config_env='IDLE_PATTERN=wave\nNIGHT_FORCE=\n',
                        listener={'leds': 'cast', 'idle_override': 'tree', 'state': 'joined'})
        self.remote.probe = probe
        status, body, _ = self.req('GET', '/api/overview?refresh=1')
        self.assertEqual(status, 200)
        note = json.loads(body)['board']['pattern_note']
        self.assertIn('Trying tree', note)
        self.assertIn('a problem is lit', note)


class OverviewAfterAnAction(ServerBase):
    """A poll that read the Pi before an action, then waited on the laptop checks, must not draw
    the old state after the action (the pattern just shown seemed to go back)."""

    def test_a_waiting_overview_reads_the_pi_again(self):
        import threading
        state = {'override': None}
        gate = threading.Event()

        def probe(mode=''):
            return dict(FakeRemote.probe(self.remote), config_env='IDLE_PATTERN=wave\nNIGHT_FORCE=\n',
                        listener={'leds': 'wave', 'idle_override': state['override'], 'state': 'joined'})
        self.remote.probe = probe
        self.app.laptop = lambda realtime: (gate.wait(5), {'live': {}, 'supabase': {}, 'realtime': None})[1]
        out = {}
        t = threading.Thread(target=lambda: out.setdefault('ov', self.app.overview(True)))
        t.start()
        time.sleep(0.3)                                 # it has read the Pi (no override) and waits
        state['override'] = 'tree'
        status, _, _ = self.req('POST', '/api/action', {'action': 'idle', 'args': {'cmd': 'tree'}})
        self.assertEqual(status, 200)
        gate.set()
        t.join(10)
        self.assertEqual(out['ov']['board']['override'], 'tree')
        self.assertIn('Trying tree', out['ov']['board']['pattern_note'])

    def test_after_an_action_only_the_pi_is_read_again(self):
        calls = []
        self.app.laptop = lambda realtime: (calls.append(realtime), {'live': {}, 'supabase': {}, 'realtime': {'ok': True}})[1]
        self.req('GET', '/api/overview')
        n, probes = len(calls), []
        real = self.remote.probe
        self.remote.probe = lambda mode='': (probes.append(mode), real(mode))[1]
        status, _, _ = self.req('GET', '/api/overview?refresh=pi')
        self.assertEqual(status, 200)
        self.assertEqual(probes, [''])                  # the Pi, afresh
        self.assertEqual(len(calls), n)                 # the laptop checks from the cache


if __name__ == '__main__':
    unittest.main()
