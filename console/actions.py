"""Everything the console can do, as a fixed table. Each action checks its
arguments against lists or patterns here (and pb-console-helper checks them
again on the Pi), says whether it needs a confirm and the busy guard, and says
how it runs: one remote command, one local program, or a Python function. Plus
the audit log and the config.env sync.

The page never sends a command, only an action name and its arguments.
"""
import datetime
import difflib
import importlib.machinery
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
import types

import drift
import gitops
import procs
import reports
from remote import helper_cmd

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
LAPTOP_CONFIG = os.path.join(REPO, 'pi', 'config.env')
AUDIT = os.path.join(HERE, 'audit.log')

UNITS = ('pb-listener', 'kiosk', 'board-cam', 'pb-netwatch', 'pb-health.timer', 'pb-mode.timer')
VERBS = ('start', 'stop', 'restart')
HHMM = re.compile(r'^([01][0-9]|2[0-3]):[0-5][0-9]$')


class Invalid(Exception):
    pass


def pattern_names():
    """[(name, about)] from the repo's pi/listener/patterns (the same list pb-idle has)."""
    sys.path.append(os.path.join(REPO, 'pi', 'listener'))     # last: the console's own modules win
    sys.dont_write_bytecode = True
    try:
        import patterns
        return [(n, patterns.PATTERNS[n].about) for n in patterns.NAMES]
    except Exception:                   # the helper's copy (pi/tests checks the two match)
        return [(n, '') for n in helper().PATTERNS]


_helper = None


def helper():
    """pi/ops/pb-console-helper as a module: its config key checks are the console's too."""
    global _helper
    if _helper is None:
        if 'syslog' not in sys.modules:
            try:
                import syslog  # noqa: F401
            except ImportError:             # Windows: the helper only logs on the Pi
                sys.modules['syslog'] = types.SimpleNamespace(openlog=lambda *a: None, syslog=lambda *a: None,
                                                              LOG_NOTICE=5)
        path = os.path.join(REPO, 'pi', 'ops', 'pb-console-helper')
        loader = importlib.machinery.SourceFileLoader('pb_console_helper', path)
        mod = importlib.util.module_from_spec(importlib.util.spec_from_loader('pb_console_helper', loader))
        loader.exec_module(mod)
        _helper = mod
    return _helper


PATTERNS = [n for n, _ in pattern_names()]
IDLE_CMDS = PATTERNS + ['cycle', 'tour', 'default', 'now', 'off']
TRY_NOW = ('Lasts until the listener next restarts (a Pi deploy, a settings change or the Monday reboot), '
           'then back to IDLE_PATTERN. Make default keeps it.')


def idle_describe(cmd):
    """What the idle action says before it runs (the output then says what the board did)."""
    if cmd in PATTERNS or cmd in ('cycle', 'tour'):
        return ('Show %s now (at the next idle if a problem is lit, when the board lights if it is night). %s'
                % ({'cycle': 'the cycle (IDLE_CYCLE)', 'tour': 'every pattern for 60 s'}.get(cmd, cmd), TRY_NOW))
    return {'default': 'Back to the default pattern (IDLE_PATTERN in config.env)',
            'now': 'Go idle now (clears a lit problem; not at night)',
            'off': 'LEDs off now and when idle (casts still light), until Default or the listener restarts'}[cmd]


def config_keys():
    """For the Config form: [{key, group, help, restart, choices?, range?}] in config.env.example's order."""
    h = helper()
    out = []
    for k, (check, group, what) in h.KEYS.items():
        row = {'key': k, 'group': group, 'help': what, 'restart': h.needs_restart(k)}
        if getattr(check, 'choices', None):
            row['choices'] = list(check.choices)
        if getattr(check, 'range', None):
            row['range'] = list(check.range)
        out.append(row)
    return out


class Action:
    """name: the audit name. describe: what the confirm says. start(app) returns a running
    process (procs.local, procs.func or Remote.start). shown: the command shown in the
    output. confirm: needs the page's confirm. busy: the 5-minute cast check first.
    config: 'keep' (refused when the two config.env copies differ; the laptop's follows
    the Pi's after) or 'sync' (the laptop's follows the Pi's after). preview: extra
    things for the confirm dialog (a diff, a log)."""

    def __init__(self, name, describe, start, shown='', confirm=False, busy=False, config=None, timeout=180,
                 preview=None):
        self.name, self.describe, self.start, self.shown = name, describe, start, shown
        self.confirm, self.busy, self.config, self.timeout = confirm, busy, config, timeout
        self.preview = preview or {}


def remote_action(name, cmd, describe, stdin=None, **kw):
    return Action(name, describe, lambda app: app.remote.start(cmd, stdin=stdin), shown=cmd, **kw)


def local_action(name, argv, describe, stdin=None, shown=None, **kw):
    return Action(name, describe, lambda app: procs.local(argv, stdin=stdin), shown=shown or ' '.join(argv), **kw)


def func_action(name, fn, describe, shown='', **kw):
    """fn(app, out) -> exit code."""
    return Action(name, describe, lambda app: procs.func(lambda out: fn(app, out)), shown=shown or name, **kw)


def _fetch_ok(out):
    code, o, e = gitops.git('fetch', 'origin', timeout=120)
    out('$ git fetch origin\n%s%s' % (o, e))
    return code == 0


def _gate(out):
    """The deploy gate: build.sh --check, as Cloudflare runs it."""
    code, text = gitops.build_check()
    out('$ bash build.sh --check\n' + text)
    if code:
        out('Stopped: build.sh --check failed, nothing pushed.')
    return code == 0


def _commit(files, msg, out):
    """Stage exactly these files and commit them (the pre-commit secret scan runs). Exit code."""
    code, o, e = gitops.git('add', '--', *files)
    out(o + e)
    if code:
        return code
    p = subprocess.run(['git', 'commit', '-F', '-', '--', *files], cwd=REPO, input=msg.encode(),
                       capture_output=True, creationflags=procs.NO_WINDOW)
    out(p.stdout.decode('utf-8', 'replace') + p.stderr.decode('utf-8', 'replace'))
    return p.returncode


def _push(argv, out):
    p = subprocess.run(argv, cwd=REPO, capture_output=True, timeout=180, creationflags=procs.NO_WINDOW)
    out('$ %s\n%s' % (' '.join(argv), (p.stdout + p.stderr).decode('utf-8', 'replace')))
    return p.returncode


def build(kind, args):
    """An Action from the page's {action, args}, or Invalid."""
    args = args if isinstance(args, dict) else {}
    # -- services and the board (phases 2-3) --------------------------------------------
    if kind == 'service':
        unit, verb = args.get('unit'), args.get('verb')
        if unit not in UNITS or verb not in VERBS:
            raise Invalid('service: unit one of %s, verb one of %s' % (', '.join(UNITS), ', '.join(VERBS)))
        what = '%s %s' % (verb.capitalize(), unit)
        if unit == 'pb-listener' and verb != 'start':
            what += ': the board goes dark for a moment' + (' and stays off until you start it' if verb == 'stop' else '')
        if unit == 'kiosk' and verb == 'restart':
            what += ': the wall screen reloads the latest app'
        return remote_action('service %s %s' % (verb, unit), helper_cmd('unit', verb, unit), what,
                             confirm=True, busy=verb in ('stop', 'restart'))
    if kind == 'reboot':
        return remote_action('reboot', helper_cmd('reboot'),
                             'Reboot the Pi: the board and the wall screen are off for about 2 minutes',
                             confirm=True, busy=True, timeout=30)
    if kind == 'idle':
        cmd = args.get('cmd')
        if cmd not in IDLE_CMDS:
            raise Invalid('idle: one of %s' % ', '.join(IDLE_CMDS))
        return remote_action('idle %s' % cmd, 'pb-idle %s' % cmd, idle_describe(cmd), timeout=30)
    if kind == 'brightness':
        try:
            v = round(float(args.get('value')), 2)
        except (TypeError, ValueError):
            v = -1
        if not 0.05 <= v <= 1:
            raise Invalid('brightness: a value from 0.05 to 1')
        return remote_action('brightness %g' % v, 'pb-idle brightness %g' % v, 'brightness x%g' % v, timeout=30)
    if kind == 'night':
        mode = args.get('mode')
        if mode not in ('auto', 'day', 'night'):
            raise Invalid('night: auto, day or night')
        what = {'auto': 'Day and night by the opening hours (NIGHT_FORCE empty)',
                'day': 'Force day (NIGHT_FORCE=day): LEDs and screen stay on through the night until set back to auto '
                       '(for one evening, Stay on until is better: it ends itself)',
                'night': 'Force night (NIGHT_FORCE=night): LEDs off, casts ignored, screen off, until set back to auto'}[mode]
        return remote_action('night %s' % mode, helper_cmd('night', mode),
                             what + '. Writes config.env on the Pi and pi/config.env here.', confirm=True, config='keep')
    if kind == 'stay-on':
        until = args.get('until')
        if until == 'end':
            return remote_action('stay-on end', helper_cmd('stay-on', 'end'),
                                 'End the stay-on override: back to the opening hours now (if they say night, '
                                 'the LEDs fade out and the wall screen goes off)', confirm=True)
        if not (isinstance(until, str) and HHMM.match(until)):
            raise Invalid('stay-on: HH:MM, or end')
        return remote_action('stay-on %s' % until, helper_cmd('stay-on', until),
                             'Stay on until %s: day mode (LEDs, casts, the wall screen) whatever the opening hours say, '
                             'until the next %s (tonight, or after midnight if that has passed today). It ends by itself '
                             'and shows on the overview until it does. Not in config.env.' % (until, until), confirm=True)
    if kind == 'screen':
        state = args.get('state')
        if state not in ('on', 'off'):
            raise Invalid('screen: on or off')
        what = ('Turn the wall screen off (stops the kiosk) until "screen on" or a reboot' if state == 'off'
                else 'Turn the wall screen back on (starts the kiosk; not at night)')
        return remote_action('screen %s' % state, helper_cmd('screen', state), what, confirm=True)

    # -- phase 5: config ----------------------------------------------------------------------
    if kind == 'config-set':
        values = args.get('values')
        if not isinstance(values, dict) or not values:
            raise Invalid('config-set: {values: {KEY: value}}')
        h = helper()
        try:
            for k, v in values.items():
                if not isinstance(v, str):
                    raise h.Refused('%s: a text value' % k)
                h.check_value(k, v)
        except h.Refused as e:
            raise Invalid(str(e))
        restart = sorted(k for k in values if h.needs_restart(k))
        what = 'Set %s in config.env on the Pi (backed up first) and pi/config.env here.' % ', '.join(
            '%s=%s' % (k, values[k]) for k in sorted(values))
        what += (' The listener restarts (the board goes dark for a moment) for %s.' % ', '.join(restart) if restart
                 else ' No restart: these are re-read.')
        if 'IDLE_PATTERN' in values:
            what += (' From then on idle shows %s, after every restart too; a lit problem is cleared, and a '
                     'pattern tried with Show now ends.' % values['IDLE_PATTERN'])
        return remote_action('config-set %s' % ' '.join(sorted(values)),
                             helper_cmd('config-set', *('%s=%s' % (k, values[k]) for k in sorted(values))),
                             what, confirm=True, busy=bool(restart), config='keep')
    if kind == 'config-restore':
        name = args.get('name')
        if not isinstance(name, str) or not re.match(r'^config\.env\.\d{8}-\d{6}(-\d+)?$', name):
            raise Invalid('config-restore: a backup name')
        return remote_action('config-restore %s' % name, helper_cmd('config-restore', name),
                             'Put back config.env from %s (the current one is backed up first). The listener restarts '
                             'if a key it reads at start changes.' % name, confirm=True, busy=True, config='keep')
    if kind == 'config-push':
        text = laptop_config()
        if text is None:
            raise Invalid('there is no pi/config.env on the laptop')
        h = helper()
        try:
            h.check_text(text)
        except h.Refused as e:
            raise Invalid('pi/config.env: %s' % e)
        return remote_action('config-push', helper_cmd('config-put'),
                             "Make the Pi's config.env the same as the laptop's pi/config.env (the Pi's is backed up "
                             'first). The listener restarts if a key it reads at start changes.',
                             stdin=text, confirm=True, busy=True, config='sync')
    if kind == 'config-pull':
        def pull(app, out):
            p = app.pi(refresh=True)
            if not p.get('ok') or p.get('config_env') is None:
                out("couldn't read the Pi's config.env")
                return 1
            save_laptop_config(p['config_env'])
            out("pi/config.env on the laptop now matches the Pi's")
            return 0
        return func_action('config-pull', pull, "Make the laptop's pi/config.env the same as the Pi's (only the "
                           'laptop file changes).', confirm=True)

    # -- phase 6: Pi deploy ----------------------------------------------------------------------
    if kind == 'deploy':
        # No password: deploy.sh signs a bundle and pb-install installs it (pi/conf/pb-deploy.sudoers,
        # 14 Nov 2026). The same lock and fingerprint record as autodeploy (PB_DEPLOY_DATA); a
        # config.env that differs from the Pi's is refused (exit 3): Config keeps one copy first.
        dry = args.get('dry_run') is True
        argv = [procs.find_bash(), 'pi/deploy.sh'] + (['--dry-run'] if dry else [])
        what = ('Dry run: copy pi/ to the Pi and list what would change (nothing installed).' if dry else
                'Deploy pi/ to the Pi: install what changed and restart what needs it. If listener files or '
                "config.env changed, the listener restarts and the board goes dark for a moment. The laptop's "
                'pi/config.env is installed as the Pi\'s.')
        return Action('deploy%s' % (' --dry-run' if dry else ''), what,
                      lambda app: procs.local(argv, env={'PB_HOST': app.remote.host, 'PB_DEPLOY_SOURCE': 'console',
                                                          'PB_DEPLOY_DATA': os.path.join(HERE, 'data')}),
                      shown='bash pi/deploy.sh%s' % (' --dry-run' if dry else ''),
                      confirm=True, busy=not dry, timeout=600)
    if kind == 'pull-file':
        # Review CON-01: a normal path straight inside one of the three folders, listed by the drift
        # check (read again from the Pi when it runs), into a repo file that doesn't exist yet.
        path = args.get('path')
        target = drift.pull_target(path)
        if not target:
            raise Invalid('pull-file: a Pi-only unit or script the drift check listed')
        why = _target_taken(target)
        if why:
            raise Invalid('pull-file: %s' % why)

        def pull_file(app, out):
            listed = drift.extras(app.remote)
            if path not in listed:
                out('refused: %s is not in the drift check\'s "not in the repo" list now' % path)
                return 1
            why = _target_taken(target)
            if why:
                out('refused: %s' % why)
                return 1
            code, text, err = app.remote.run('cat -- %s' % shlex.quote(path))
            if code != 0:
                out('reading %s failed: %s' % (path, err.strip()))
                return 1
            if drift.has_secret(text):
                out('refused: %s has a password-like line, a private key or a long token-like line; '
                    'copy it by hand without it' % path)
                return 1
            _write_repo(target, text)
            out('%s -> %s (%d bytes). Add its install line to pi/install.sh before the next deploy.'
                % (path, target, len(text)))
            return 0
        return func_action('pull %s' % path, pull_file, 'Copy %s from the Pi into the repo as %s.' % (path, target),
                           confirm=True)
    if kind == 'pull-nm':
        name = args.get('name')
        if not isinstance(name, str) or not re.match(r'^[A-Za-z0-9 _.:-]{1,64}$', name):
            raise Invalid('pull-nm: a NetworkManager connection name')
        target = drift.nm_target(name)

        def pull_nm(app, out):
            code, text, err = app.remote.run(helper_cmd('nm-export', name))
            if code != 0:
                out('nm-export failed: %s' % (err or text).strip())
                return 1
            if drift.has_secret(text):
                out('refused: a secret line came through; nothing written')
                return 1
            _write_repo(target, text)
            out('%s -> %s, secrets stripped on the Pi and checked again here. Review it before committing.'
                % (name, target))
            return 0
        return func_action('pull-nm %s' % name, pull_nm, 'Copy the NetworkManager profile %r into the repo as %s, '
                           'with every password/psk/secret line removed on the Pi.' % (name, target), confirm=True)

    # -- phase 8: LED mapping ------------------------------------------------------------------------
    if kind == 'ledmap':
        state = args.get('state')
        if state not in ('start', 'stop'):
            raise Invalid('ledmap: start or stop')
        what = ('Start the LED mapping tool: the listener pauses (casts don\'t light) until you stop it, or after 30 '
                'minutes without a click.' if state == 'start' else 'Stop the LED mapping tool: the strip clears and '
                'the listener starts again.')
        return remote_action('ledmap %s' % state, helper_cmd('ledmap', state), what, confirm=True,
                             busy=state == 'start', timeout=90)

    # -- phase 9: test cast ---------------------------------------------------------------------------
    if kind == 'test-cast':
        name, mirror = args.get('name'), args.get('mirror') is True
        if not isinstance(name, str) or not 1 <= len(name) <= 60:
            raise Invalid('test-cast: a problem name')

        def cast(app, out):
            import supabase_api as supa
            status, ms, sent, body = supa.cast(name, mirror, app.env)
            out('sent %r%s at %s: HTTP %s in %d ms %s' % (name, ' mirrored' if mirror else '',
                                                       time.strftime('%H:%M:%S', time.localtime(sent)), status, ms,
                                                       '' if status == 202 else body))
            if status != 202:
                return 1
            out('waiting for the listener (up to 15 s)…')
            got = None
            for _ in range(8):
                time.sleep(2)
                code, text, _ = app.remote.run("journalctl -u pb-listener --since @%d --no-pager -q "
                                               "-o json --output-fields=MESSAGE" % int(sent - 1), timeout=20)
                got = _receipt(text, name, sent)
                if got.get('lit') or got.get('ignored') or got.get('unknown'):
                    break
            for k in ('received', 'lit', 'ignored', 'unknown'):
                if got.get(k):
                    out('%-9s %s' % (k, got[k]))
            if not got.get('received'):
                out("no 'cast received' line from the listener: is it running and joined? (night ignores casts)")
                return 1
            return 0
        return func_action('test cast %s%s' % (name, ' mirrored' if mirror else ''), cast,
                           'Cast %r%s to the real board, exactly as the app does. Whoever is climbing sees it.'
                           % (name, ' mirrored' if mirror else ''), confirm=True, busy=True, timeout=60)

    # -- phase 11: acceptance tests --------------------------------------------------------------------
    if kind == 'test-step':
        targs = args.get('args')
        if not isinstance(targs, list) or tuple(targs) not in reports.R8_TESTS:
            raise Invalid('test-step: one of the checklist steps')
        return remote_action('test %s' % ' '.join(targs), helper_cmd('test', *targs),
                             'Acceptance test step: %s. It deliberately breaks something on the Pi and checks it '
                             'heals; the board may go dark or offline for a while.' % ' '.join(targs),
                             confirm=True, busy=True, timeout=60)

    # -- phase 12: backups (console/backups.py; weekly by itself since 10 Nov 2026) --------------------
    if kind in ('backup-now', 'backup-pi', 'backup-db'):
        import backups
        parts = {'backup-now': ('pi', 'db'), 'backup-pi': ('pi',), 'backup-db': ('db',)}[kind]

        def backup(app, out):
            return backups.run(app.remote, app.env, out, parts=parts)
        db = ('a dump of every table in the database (members\' data too: profiles, ticks, favourites, circuit '
              'runs, challenge attempts, the cast log, board versions, ...) over db/.env, read-only, each table\'s '
              'rows checked against its count, into backups/ (gitignored, this laptop only; the newest %d kept)'
              % backups.KEEP_DUMPS)
        return func_action(kind.replace('-', ' '), backup,
                           {'backup-now': "Back up the Pi's settings (secrets stripped on the Pi) and make " + db +
                                          '. This happens weekly by itself.',
                            'backup-pi': "Back up the Pi's settings into backups/ (gitignored).",
                            'backup-db': 'Make ' + db + '.'}[kind])
    # -- holds: outlines, footholds, foothold pairs (db/42, db/44; console/holds.py) ---------------------
    if kind == 'holds-publish':
        import holds
        edits, version = args.get('edits'), args.get('version')
        if not isinstance(version, str) or not 10 <= len(version) <= 40:
            raise Invalid('holds-publish: version, the board version the page loaded')
        try:
            lines = holds.preview(edits, version)     # admin_edit_holds() run and rolled back (db/48)
        except holds.Refused as e:
            raise Invalid('holds-publish: %s' % e)
        except Exception as e:          # noqa: BLE001 (the database or the network)
            raise Invalid('holds-publish: checking it with the database: %s' % e)
        if not lines:
            raise Invalid('holds-publish: nothing to publish (the draft matches the live board)')

        def publish(app, out):
            holds.publish(edits, version, out)       # stops only before the RPC, never after the commit
            out('phones and the wall show it on their next load; the Pi reads holds at each cast.')
            out('Next: Ship the snapshot (the app\'s offline copy of the board), here on the Holds tab.')
            return 0
        return func_action('holds publish', publish,
                           'Publish %d change(s) to the LIVE board through admin_edit_holds(), as the super admin '
                           '(a new board version: everyone sees it on their next load). Once it has committed, the '
                           'old rows go to console/data/undo/, and "Undo the last publish" puts the board back.'
                           % len(lines),
                           shown='admin_edit_holds() over direct Postgres (db/.env)', confirm=True, timeout=120,
                           preview={'diff': '\n'.join(lines)})
    if kind == 'holds-undo-publish':
        import holds

        def undo(app, out):
            holds.undo_last(out)
            out('Next: Ship the snapshot, so the app\'s offline copy matches.')
            return 0
        return func_action('holds undo publish', undo,
                           'Undo the last board publish (from the phone or here): admin_undo_board() puts the board '
                           'saved before it back (outlines, footholds, pairs, image), as the super admin. The board '
                           'it replaces is kept too, so this can be undone the same way. Once it has committed, the '
                           'rows it replaced go to console/data/undo/.',
                           shown='admin_undo_board() over direct Postgres (db/.env)', confirm=True, timeout=120)
    if kind == 'holds-ship-snapshot':
        branch = gitops.out('rev-parse', '--abbrev-ref', 'HEAD')
        if branch != 'main':
            raise Invalid('holds-ship-snapshot: work on main (on %s)' % branch)
        return func_action('holds ship snapshot', lambda app, out: ship_snapshot(out),
                           'Copy the live board into the app (tools/snapshot_board.py: the board image, hold map, '
                           'mirror map and outlines the app falls back to offline), check it (tools/check_holds.py), '
                           'commit those files alone and push main: THIS DEPLOYS TO REAL USERS. Then the Pi\'s '
                           'automatic deploy.', shown='python tools/snapshot_board.py && bash build.sh --check && '
                           'git commit -- app/<4 snapshot files> && git push origin HEAD:main', confirm=True, timeout=600)
    raise Invalid('no action called %r' % kind)


# -- Ship the snapshot (Holds) ---------------------------------------------------
# Review CON-02 and CON-03 (15 Nov 2026): it pushes its own commit and nothing else, the build
# gate checks exactly what is pushed (a tree clean apart from the snapshot files), and once the
# commit is made it always pushes: a closed tab stops it only before the commit, and a ship
# whose push never happened is pushed by the next one.

SNAPSHOT_SUBJECT = 'Board snapshot after a holds publish (PB Console)'


def _dirty_outside(allowed):
    """Paths git status lists (staged, changed or untracked) other than `allowed`."""
    rows = gitops.git('status', '--porcelain=v1', '-uall')[1].splitlines()
    paths = [r[3:].strip().strip('"').split(' -> ')[-1] for r in rows if len(r) > 3]
    return [p for p in paths if p not in allowed]


def _is_snapshot_commit(ref, files):
    """ref is a commit this console made: the snapshot subject and only snapshot files."""
    if gitops.out('log', '-1', '--format=%s', ref) != SNAPSHOT_SUBJECT:
        return False
    touched = gitops.out('diff-tree', '--no-commit-id', '--name-only', '-r', ref).splitlines()
    return bool(touched) and set(touched) <= set(files)


def _push_snapshot(out):
    """Push HEAD to main, only when it is exactly one snapshot commit ahead of origin/main."""
    import holds
    if gitops.count('origin/main', 'HEAD') != 1 or gitops.count('HEAD', 'origin/main') != 0 \
            or not _is_snapshot_commit('HEAD', holds.SNAPSHOT_FILES):
        out('Stopped: HEAD is not exactly one snapshot commit ahead of origin/main, so nothing was pushed.')
        return 1
    code = _push(['git', 'push', 'origin', 'HEAD:main'], out)
    if code:
        out('The snapshot commit is made but not pushed: Ship the snapshot again pushes it.')
        return code
    import autodeploy
    autodeploy.start_background()
    out('pushed: Cloudflare builds it (a new CACHE); the Pi gets hold_map.json from the automatic deploy '
        '(started now; it waits for a quiet board in the opening hours).')
    return 0


def ship_snapshot(out):
    import holds
    files = holds.SNAPSHOT_FILES
    if not _fetch_ok(out):
        return 1
    ahead, behind = gitops.count('origin/main', 'HEAD'), gitops.count('HEAD', 'origin/main')
    if ahead is None or behind is None:
        out("Stopped: couldn't compare main with origin/main.")
        return 1
    dirty = _dirty_outside(files)
    if dirty:
        out('Stopped: the repo has changes outside the snapshot files, and the build gate must check exactly '
            'what is pushed:\n  ' + '\n  '.join(dirty[:15]) + ('\n  …' if len(dirty) > 15 else '') +
            '\nAsk Claude Code to commit or park them, then ship the snapshot.')
        return 1
    if ahead == 1 and behind == 0 and _is_snapshot_commit('HEAD', files):
        # An earlier ship committed but never pushed (a closed tab, a failed push): push that first.
        out('An earlier Ship the snapshot committed %s but never pushed it: pushing it now.'
            % gitops.out('rev-parse', '--short', 'HEAD'))
        if gitops.git('diff', '--quiet', 'HEAD')[0]:
            out('Stopped: the snapshot files changed since that commit; ship again after this is sorted.')
            return 1
        if not _gate(out):
            return 1
        code = _push_snapshot(out)
        if code:
            return code
        ahead = 0
    elif ahead:
        log = gitops.out('log', 'origin/main..HEAD', '--format=  %h %s')
        out('Stopped: main has %d local commit(s) that are not on GitHub:\n%s\nShip the snapshot pushes only '
            'its own commit. Ask Claude Code to push or park them first.' % (ahead, log))
        return 1
    if behind and not ahead:
        code, o, e = gitops.git('pull', '--ff-only', timeout=120)
        out('$ git pull --ff-only\n%s%s' % (o, e))
        if code:
            out("main on GitHub has commits this copy lacks and they didn't pull in cleanly: "
                'ask Claude Code to sort it out, then ship the snapshot.')
            return 1
    procs.check_cancelled(out)                      # safe: nothing written yet
    out('$ python tools/snapshot_board.py')
    if holds.run_tool(['tools/snapshot_board.py'], out):
        return 1
    out('$ python tools/check_holds.py')
    if holds.run_tool(['tools/check_holds.py'], out):
        out('! the hold check found a mismatch (above): the snapshot is still shipped, since it is a copy of live')
    changed = [f for f in files if gitops.git('diff', '--quiet', '--', f)[0]]
    if not changed:
        out('the snapshot already matches the live board: nothing more to ship')
        return 0
    procs.check_cancelled(out)                      # safe: only the snapshot files changed, nothing committed
    if not _gate(out):
        return 1
    procs.check_cancelled(out)                      # the last safe point: after the commit it always pushes
    if _commit(changed, SNAPSHOT_SUBJECT + '\n\ntools/snapshot_board.py: the app\'s offline copy of the live board.\n',
               out):
        return 1
    return _push_snapshot(out)


def _receipt(json_lines, name, sent):
    """From the listener's journal after a test cast: when it was received, lit (with its ms), or ignored."""
    got = {}
    q = repr(name)
    for line in json_lines.splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        msg = str(r.get('MESSAGE') or '')
        at = int(r.get('__REALTIME_TIMESTAMP', 0)) / 1e6
        lag = '%s (%+d ms after sending)' % (time.strftime('%H:%M:%S', time.localtime(at)), round((at - sent) * 1000))
        if msg.startswith('cast received: ' + q) and 'received' not in got:
            got['received'] = lag
        elif msg.startswith('lit ' + q) and 'lit' not in got:
            got['lit'] = '%s; %s' % (lag, msg)
        elif msg.startswith('cast ' + q) and 'ignored' in msg:
            got['ignored'] = '%s; %s' % (lag, msg)
        elif msg.startswith('unknown problem ' + q):
            got['unknown'] = msg
    return got


def _target_taken(rel):
    """Why a pull may not write rel, or None: git tracks it, or a file is already there (CON-01)."""
    if gitops.git('ls-files', '--error-unmatch', '--', rel)[0] == 0:
        return '%s is already in the repo (git tracks it): a pull never overwrites one' % rel
    if os.path.exists(os.path.join(REPO, *rel.split('/'))):
        return '%s already exists on the laptop: move it away first' % rel
    return None


def _write_repo(rel, text):
    path = os.path.join(REPO, *rel.split('/'))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8', newline='\n') as f:
        f.write(text.replace('\r\n', '\n'))


# -- config.env: the laptop's copy and the Pi's stay the same -----------------

def laptop_config():
    try:
        with open(LAPTOP_CONFIG, 'rb') as f:
            return f.read().decode('utf-8')
    except OSError:
        return None


def config_drift(pi_text):
    """None if the laptop's pi/config.env matches the Pi's (or doesn't exist), else a diff."""
    mine = laptop_config()
    if mine is None or pi_text is None or mine == pi_text:
        return None
    return ''.join(difflib.unified_diff(mine.splitlines(True), pi_text.splitlines(True),
                                        'pi/config.env (laptop)', '/etc/projectboard/config.env (Pi)'))


def save_laptop_config(pi_text):
    """After the Pi's config.env changed: the laptop's copy follows, LF line endings (deploy.sh refuses CRLF)."""
    with open(LAPTOP_CONFIG + '.tmp', 'wb') as f:
        f.write(pi_text.replace('\r\n', '\n').encode('utf-8'))
    os.replace(LAPTOP_CONFIG + '.tmp', LAPTOP_CONFIG)


def text_diff(a, b, name_a, name_b):
    return ''.join(difflib.unified_diff((a or '').splitlines(True), (b or '').splitlines(True), name_a, name_b))


# -- the audit log -------------------------------------------------------------

_audit_lock = threading.Lock()


def audit(action, result, detail='', ms=None, path=None):
    """One JSON line: time, action, result (ok, failed, refused, cancelled), detail."""
    row = {'time': datetime.datetime.now().isoformat(timespec='seconds'), 'action': action, 'result': result}
    if detail:
        row['detail'] = str(detail)[:500]
    if ms is not None:
        row['ms'] = ms
    with _audit_lock:
        with open(path or AUDIT, 'a', encoding='utf-8') as f:
            f.write(json.dumps(row) + '\n')


def audit_tail(n=50, path=None):
    try:
        with open(path or AUDIT, encoding='utf-8') as f:
            lines = f.readlines()[-n:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out
