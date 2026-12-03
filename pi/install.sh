#!/bin/bash
# install.sh: runs ON THE PI as root. Installs only what changed, then restarts only
# what needs it. Safe to run again: a second run changes nothing.
#
# Normally pb-install runs it (pi/deploy.sh sends a signed bundle; pb-install checks it,
# unpacks it into /var/lib/projectboard/stage, root only, and runs this in its own systemd
# unit, pb-install-run, so a dropped ssh session can't stop it halfway: review PI-06).
# By hand, a fresh card (pi/firstboot) or the way back (`bash pi/deploy.sh --password`):
#
#   sudo bash ~/pb-deploy/install.sh [--dry-run]
#
# Where things go:
#   listener/*.py      /opt/projectboard/listener/ (and listener/patterns/*.py). Since 15 Nov 2026
#                      (review PI-06) that's a symlink to a version folder, listener-<time>: a
#                      new version is built beside the live one, then swapped in with one rename,
#                      so a listener (re)start never loads half of one version and half of another.
#                      The two versions before it are kept.
#   ops/board-cam.sh   /opt/projectboard/ops/
#   ops/pb-*           /usr/local/bin/ (pb-touchwatch and pb-healthlog too; pb-console-helper, pb-install, pb-netwatch.sh: /usr/local/sbin/, root only)
#   conf/pb-console.sudoers  /etc/sudoers.d/pb-console (checked with visudo -cf first)
#   conf/pb-deploy.signers   /etc/projectboard/deploy-signers (the laptop's public signing key)
#   conf/pb-deploy.sudoers   /etc/sudoers.d/pb-deploy (the visudo check): pb-install without a password
#   ledmap/            /opt/projectboard/ledmap/ (the LED mapping tool: installed, never enabled)
#   systemd/*          /etc/systemd/system/ (kiosk.service as installed 26 Oct)
#   conf/              journald + system.conf.d drop-ins, NetworkManager conf, tmpfiles.d
#   conf/kiosk.pam     /etc/pam.d/kiosk (the kiosk's login session)
#   conf/chromium-kiosk.json  /etc/chromium/policies/managed/projectboard-kiosk.json (the kiosk's
#                      Chromium policy: no DevTools, no other sites, no downloads; 12 Nov 2026)
#
# Also, when missing (a fresh card, 31 Oct 2026): the kiosk's packages (cage, chromium),
# the kiosk user and its blank cursor theme; and the SD-card wear settings (the apt
# timers and any swap file off; the journal and Chromium's cache are in the files above).
#   config.env         /etc/projectboard/config.env, if deploy.sh sent the laptop's copy; the old
#                      one is backed up to /var/lib/projectboard/config-backups first
#   conf/pb-rescue.nmconnection  the rescue hotspot's settings (no password: the Pi's own psk
#                      line is kept), into /etc/NetworkManager/system-connections (15 Nov 2026)
#
# Rollback: git revert on the laptop, then deploy (pi/README.md -> Deploying). In a hurry,
# the listener alone, on the Pi: point the symlink back at the previous version folder,
#   ls -dt /opt/projectboard/listener-*        (the newest is live)
#   sudo ln -sfnT listener-<older> /opt/projectboard/listener.swap
#   sudo mv -T /opt/projectboard/listener.swap /opt/projectboard/listener
#   sudo systemctl restart pb-listener
# The next deploy puts the repo's version back.

set -euo pipefail
export LC_ALL=C

[ "$(id -u)" -eq 0 ] || { echo "Run it with sudo"; exit 1; }
SRC=$(cd "$(dirname "$0")" && pwd)
DRY=0
[ "${1:-}" = "--dry-run" ] && DRY=1
CHANGED=()

put() {   # put SRC DEST MODE
    local src="$SRC/$1" dest="$2" mode="$3"
    [ -f "$src" ] || { echo "!! missing $1 in $SRC"; exit 1; }
    if [ -f "$dest" ] && cmp -s "$src" "$dest" \
       && [ "$(stat -c %a "$dest")" = "${mode#0}" ]; then
        return
    fi
    CHANGED+=("$dest")
    if [ $DRY -eq 1 ]; then
        echo "   would update $dest"
    else
        install -D -o root -g root -m "$mode" "$src" "$dest"
        echo "   updated $dest"
    fi
}
changed() {   # changed PATTERN...: did anything matching change?
    local c p
    for c in "${CHANGED[@]+"${CHANGED[@]}"}"; do
        for p in "$@"; do [[ "$c" == $p ]] && return 0; done
    done
    return 1
}
run() { if [ $DRY -eq 1 ]; then echo "   would run: $*"; else echo "   $*"; "$@"; fi; }

# Every listener module must be on one of the two lists below (circuit.py was missed
# once, 30 Oct 2026, and the listener didn't start): refuse a deploy that misses one.
for f in "$SRC"/listener/*.py; do
    case "$(basename "$f")" in
        board.py|circuit.py|duel.py|supa.py|power.py|renderer.py|pb_listener.py|leds.py|mode.py) ;;
        *) echo "!! listener/$(basename "$f") isn't in install.sh's file lists: add it"; exit 1 ;;
    esac
done

echo "== Files"
# The listener (review PI-06): built in a new version folder (a copy of the live one, then
# the changed files), swapped in below with one rename. A dry run compares with the live one.
LIVE=/opt/projectboard/listener
CUR=""
if [ -L "$LIVE" ]; then CUR=$(readlink -f "$LIVE"); elif [ -d "$LIVE" ]; then CUR=$LIVE; fi
LCHANGED=0
if [ $DRY -eq 1 ]; then
    LDEST=${CUR:-$LIVE}
else
    LDEST=/opt/projectboard/listener-$(date +%Y%m%d-%H%M%S)
    if [ -e "$LDEST" ]; then LDEST="$LDEST-$$"; fi     # two runs in one second: never the live one
    mkdir -p "$LDEST/patterns"
    if [ -n "$CUR" ]; then
        cp -a "$CUR/." "$LDEST/"
        find "$LDEST" -name __pycache__ -prune -exec rm -rf {} +
    fi
fi
lput() {   # lput NAME MODE: listener/NAME into the version being built
    local n=${#CHANGED[@]}
    put "listener/$1" "$LDEST/$1" "$2"
    if [ ${#CHANGED[@]} -gt "$n" ]; then LCHANGED=1; CHANGED+=("$LIVE/$1"); fi
}
for f in board.py circuit.py duel.py supa.py power.py renderer.py; do lput "$f" 0644; done
# patterns: /opt/projectboard/listener/patterns/*.py
for f in "$SRC"/listener/patterns/*.py; do lput "patterns/$(basename "$f")" 0644; done
# glisten.py moved into listener/patterns/ (28 Oct 2026): remove the old copy.
if [ -f "$LDEST/glisten.py" ]; then
    LCHANGED=1
    CHANGED+=("$LIVE/glisten.py")
    if [ $DRY -eq 1 ]; then echo "   would remove $LIVE/glisten.py (moved)"
    else rm -f "$LDEST/glisten.py"; echo "   removed glisten.py (moved to patterns/)"; fi
fi
for f in pb_listener.py leds.py mode.py; do lput "$f" 0755; done
if [ $DRY -eq 0 ]; then
    if [ $LCHANGED -eq 1 ] || [ ! -L "$LIVE" ]; then
        touch "$LDEST"
        ln -sfnT "$(basename "$LDEST")" "$LIVE.swap"
        if [ -d "$LIVE" ] && [ ! -L "$LIVE" ]; then
            # Once, on a Pi from before 15 Nov 2026: the real folder becomes a version folder.
            mv -T "$LIVE" "/opt/projectboard/listener-before-$(date +%Y%m%d-%H%M%S)"
        fi
        mv -T "$LIVE.swap" "$LIVE"
        echo "   $LIVE -> $(basename "$LDEST")"
        CHANGED+=("$LIVE")
        # Keep the live version and the two before it.
        ls -1dt /opt/projectboard/listener-* 2>/dev/null | { grep -vxF "$LDEST" || true; } | tail -n +3 | while read -r old; do
            rm -rf "$old"
            echo "   removed the old version $(basename "$old")"
        done
    else
        rm -rf "$LDEST"
    fi
fi
put ops/board-cam.sh /opt/projectboard/ops/board-cam.sh 0755
put ops/kiosk-prestart.sh /opt/projectboard/ops/kiosk-prestart.sh 0755
# The Wi-Fi watchdog (v2, 28 Oct 2026): kicks Hangout, the rescue hotspot, guarded reboots.
# The hotspot's profile (pb-rescue) holds a password, so setup.sh writes it from secrets.env.
put ops/pb-netwatch.sh /usr/local/sbin/pb-netwatch.sh 0755
for f in pb-health pb-mode pb-status pb-idle pb-ledmap pb-bootcheck pb-weekly-reboot pb-touchwatch pb-healthlog; do put "ops/$f" "/usr/local/bin/$f" 0755; done
# PB Console's root helper, and the sudoers rule that lets pi run it (only it) without
# a password. The rule goes in only if visudo accepts it: a broken file would lock sudo.
put ops/pb-console-helper /usr/local/sbin/pb-console-helper 0755
if visudo -cf "$SRC/conf/pb-console.sudoers" >/dev/null; then
    put conf/pb-console.sudoers /etc/sudoers.d/pb-console 0440
else
    echo "!! conf/pb-console.sudoers failed visudo -cf: not installed"
fi
# The deploy installer (14 Nov 2026, review PI-03): the rule below lets pi run it, and only it,
# without a password; it installs only bundles signed by the key in deploy-signers. Both go
# in before the rule, so the rule never points at a missing program.
put ops/pb-install /usr/local/sbin/pb-install 0755
put conf/pb-deploy.signers /etc/projectboard/deploy-signers 0644
if visudo -cf "$SRC/conf/pb-deploy.sudoers" >/dev/null; then
    put conf/pb-deploy.sudoers /etc/sudoers.d/pb-deploy 0440
else
    echo "!! conf/pb-deploy.sudoers failed visudo -cf: not installed"
fi
for f in "$SRC"/systemd/*.service "$SRC"/systemd/*.timer; do
    put "systemd/$(basename "$f")" "/etc/systemd/system/$(basename "$f")" 0644
done
put ledmap/pb_ledmap.py /opt/projectboard/ledmap/pb_ledmap.py 0755
for f in index.html board.jpg hold_map.json; do put "ledmap/$f" "/opt/projectboard/ledmap/$f" 0644; done
put systemd/kiosk.service.d/cursor.conf /etc/systemd/system/kiosk.service.d/cursor.conf 0644
put conf/pb-journal.conf /etc/systemd/journald.conf.d/pb-journal.conf 0644
put conf/pb-watchdog.conf /etc/systemd/system.conf.d/pb-watchdog.conf 0644
put conf/projectboard.tmpfiles /etc/tmpfiles.d/projectboard.conf 0644
put conf/98-projectboard-no-rand-mac.conf /etc/NetworkManager/conf.d/98-projectboard-no-rand-mac.conf 0644
put conf/kiosk.pam /etc/pam.d/kiosk 0644
# The rescue hotspot's profile (15 Nov 2026, TODO 5): its settings come from
# conf/pb-rescue.nmconnection, which has no password; the Pi's own psk line is kept (setup.sh
# wrote it from secrets.env, and it's never read out or printed). No profile on the Pi yet:
# there's no password to keep, so setup.sh makes it (pi/firstboot).
RESCUE=/etc/NetworkManager/system-connections/pb-rescue.nmconnection
if [ -f "$RESCUE" ]; then
    r=$(python3 - "$SRC/conf/pb-rescue.nmconnection" "$RESCUE" "$DRY" <<'PY'
import os, sys
tpl, live, dry = sys.argv[1], sys.argv[2], sys.argv[3] == '1'
with open(live, encoding='utf-8') as f:
    old = f.read()
kept = [l for l in old.splitlines() if l.strip().startswith('psk=')]   # the Pi's own password line
if len(kept) != 1:
    print('nopsk'); sys.exit()
with open(tpl, encoding='utf-8') as f:
    lines = f.read().splitlines()
if any(l.strip().startswith('psk=') for l in lines) or '[wifi-security]' not in lines:
    print('badtemplate'); sys.exit()
i = lines.index('[wifi-security]') + 1
while i < len(lines) and lines[i].strip() and not lines[i].startswith('['):
    i += 1
new = '\n'.join(lines[:i] + kept + lines[i:]) + '\n'
if new == old:
    print('same'); sys.exit()
if not dry:
    tmp = live + '.pb-new'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        f.write(new)
    os.chmod(tmp, 0o600)
    os.replace(tmp, live)
print('updated')
PY
) || r=error
    case "$r" in
        same) ;;
        updated)
            CHANGED+=("$RESCUE")
            if [ $DRY -eq 1 ]; then echo "   would update $RESCUE (its settings; the password kept)"
            else echo "   updated $RESCUE (its settings; the password kept)"; nmcli connection reload || true; fi ;;
        *) echo "!! $RESCUE: not updated ($r): check it by hand" ;;
    esac
else
    echo "   no pb-rescue profile on this Pi: setup.sh makes it from RESCUE_PSK (pi/firstboot)"
fi
# The kiosk's Chromium policy (review WALL-01, 12 Nov 2026). Only if it's valid JSON:
# Chromium ignores a broken file silently, which would leave DevTools on.
if python3 -c 'import json,sys; json.load(open(sys.argv[1]))' "$SRC/conf/chromium-kiosk.json"; then
    put conf/chromium-kiosk.json /etc/chromium/policies/managed/projectboard-kiosk.json 0644
else
    echo "!! conf/chromium-kiosk.json isn't valid JSON: not installed"
fi
put config.env.example /etc/projectboard/config.env.example 0644
if [ -f "$SRC/config.env" ]; then
    # Back the Pi's copy up before replacing it (review PI-08): PB Console's edits live there.
    # pb-install has already done it (PB_CONFIG_BACKED_UP=1); a by-hand run does it here.
    if [ $DRY -eq 0 ] && [ "${PB_CONFIG_BACKED_UP:-}" != 1 ] && [ -f /etc/projectboard/config.env ] \
       && ! cmp -s "$SRC/config.env" /etc/projectboard/config.env; then
        mkdir -p /var/lib/projectboard/config-backups
        B=/var/lib/projectboard/config-backups/config.env.$(date +%Y%m%d-%H%M%S)-deploy
        cp /etc/projectboard/config.env "$B" && chmod 0644 "$B"
        echo "   backed up the Pi's config.env to $B"
    fi
    put config.env /etc/projectboard/config.env 0644
elif [ ! -f /etc/projectboard/config.env ]; then
    if [ $DRY -eq 0 ]; then
        install -D -m 0644 "$SRC/config.env.example" /etc/projectboard/config.env
    fi
    echo "!! /etc/projectboard/config.env didn't exist: created from the template."
    echo "!! Fill in SUPABASE_URL and SUPABASE_ANON_KEY (sudo nano /etc/projectboard/config.env),"
    echo "!! or put a filled-in pi/config.env on the laptop, and deploy again."
    exit 1
fi
# The kiosk (kiosk.service): cage + Chromium as the user kiosk, with no visible pointer.
# Set up by hand on 26 Oct 2026; here since 31 Oct 2026 so a fresh card gets it.
echo "== Kiosk"
KIOSK_PKGS=""
for p in cage chromium; do command -v "$p" >/dev/null || KIOSK_PKGS="$KIOSK_PKGS $p"; done
if [ -n "$KIOSK_PKGS" ]; then
    CHANGED+=(/usr/bin/cage)
    run env DEBIAN_FRONTEND=noninteractive apt-get install -y -o DPkg::Lock::Timeout=300 $KIOSK_PKGS
fi
if ! id kiosk >/dev/null 2>&1; then
    CHANGED+=(/home/kiosk)
    KIOSK_GROUPS=$(for g in video render input audio; do getent group "$g" >/dev/null && printf '%s,' "$g"; done)
    run useradd --create-home --shell /usr/sbin/nologin --groups "${KIOSK_GROUPS%,}" kiosk
fi
CURSORS=/usr/share/kiosk-cursors
if [ ! -f "$CURSORS/kiosk-blank/cursors/left_ptr" ]; then
    CHANGED+=("$CURSORS")
    if [ $DRY -eq 1 ]; then
        echo "   would create the blank cursor theme in $CURSORS"
    else
        # One fully transparent 1x1 Xcursor image under every common cursor name.
        python3 - "$CURSORS" <<'PY'
import os, struct, sys
root = sys.argv[1]
d = os.path.join(root, 'kiosk-blank', 'cursors')
os.makedirs(d, exist_ok=True)
img = struct.pack('<9I', 36, 0xfffd0002, 24, 1, 1, 1, 0, 0, 0) + struct.pack('<I', 0)
data = b'Xcur' + struct.pack('<3I', 16, 0x10000, 1) + struct.pack('<3I', 0xfffd0002, 24, 28) + img
with open(os.path.join(d, 'left_ptr'), 'wb') as f:
    f.write(data)
names = ('default arrow top_left_arrow pointer hand1 hand2 text xterm crosshair wait watch progress '
         'left_ptr_watch grab grabbing fleur move all-scroll not-allowed col-resize row-resize '
         'sb_h_double_arrow sb_v_double_arrow ew-resize ns-resize nwse-resize nesw-resize help '
         'question_arrow context-menu cell copy alias vertical-text zoom-in zoom-out').split()
for n in names:
    p = os.path.join(d, n)
    if not os.path.lexists(p):
        os.symlink('left_ptr', p)
with open(os.path.join(root, 'kiosk-blank', 'index.theme'), 'w') as f:
    f.write('[Icon Theme]' + chr(10) + 'Name=kiosk-blank' + chr(10))
os.makedirs(os.path.join(root, 'default'), exist_ok=True)
with open(os.path.join(root, 'default', 'index.theme'), 'w') as f:
    f.write('[Icon Theme]' + chr(10) + 'Inherits=kiosk-blank' + chr(10))
PY
        echo "   created the blank cursor theme in $CURSORS"
    fi
fi

# The wall key (db/35): the wall screen sends it with a problem made on the kiosk, so
# only the wall can make one. 32 random bytes, made here once, readable by root and
# the kiosk user only; never copied off the Pi, printed or committed. kiosk.service
# hands it to the page in the URL's #fragment (which never leaves the browser). The
# database keeps only its SHA-256, printed below (a hash, not the key). To replace it:
# delete the file on the Pi, deploy, and put the new hash in wall_keys (db/README.md).
WALL_KEY=/etc/projectboard/wall-key
if [ ! -s "$WALL_KEY" ]; then
    CHANGED+=("$WALL_KEY")
    if [ $DRY -eq 1 ]; then
        echo "   would create $WALL_KEY"
    else
        ( umask 077; head -c 32 /dev/urandom | base64 -w0 | tr '+/' '-_' | tr -d '=' > "$WALL_KEY.new" )
        chown "root:$(id -gn kiosk)" "$WALL_KEY.new"
        chmod 0640 "$WALL_KEY.new"
        mv "$WALL_KEY.new" "$WALL_KEY"
        echo "   created $WALL_KEY"
    fi
fi
# A key put there by a fresh card's setup.sh (from secrets.env) gets the same owner and mode.
if [ -s "$WALL_KEY" ] && [ $DRY -eq 0 ] && id kiosk >/dev/null 2>&1    && [ "$(stat -c '%U:%G %a' "$WALL_KEY")" != "root:$(id -gn kiosk) 640" ]; then
    chown "root:$(id -gn kiosk)" "$WALL_KEY"
    chmod 0640 "$WALL_KEY"
    echo "   set $WALL_KEY to root:$(id -gn kiosk) 0640"
fi
if [ -s "$WALL_KEY" ]; then
    echo "   wall key sha256: $(tr -d '\n' < "$WALL_KEY" | sha256sum | cut -d' ' -f1)"
fi
[ ${#CHANGED[@]} -eq 0 ] && echo "   nothing changed"

# Fail before touching services if the config can't run the listener.
if [ $DRY -eq 0 ]; then
    for k in SUPABASE_URL SUPABASE_ANON_KEY; do
        grep -Eq "^$k=.+" /etc/projectboard/config.env || { echo "!! $k is empty in /etc/projectboard/config.env"; exit 1; }
    done
fi

echo "== System"
if changed '/etc/tmpfiles.d/*'; then run systemd-tmpfiles --create /etc/tmpfiles.d/projectboard.conf; fi
if [ $DRY -eq 0 ] && [ ! -d /run/projectboard ]; then systemd-tmpfiles --create /etc/tmpfiles.d/projectboard.conf; fi
if changed '/etc/systemd/journald.conf.d/*'; then run systemctl restart systemd-journald; fi
# Raspberry Pi OS ships 40-rpi-volatile-storage.conf (journal in RAM only); pb-journal.conf
# overrides it, but journald only moves to /var/log/journal after a flush (or a boot).
if [ -z "$(ls -A /var/log/journal 2>/dev/null)" ]; then run journalctl --flush; fi
if changed '/etc/systemd/system.conf.d/*'; then
    run systemctl daemon-reexec          # picks up RuntimeWatchdogSec
elif changed '/etc/systemd/system/*'; then
    run systemctl daemon-reload
fi
if changed '/etc/NetworkManager/*'; then
    echo "   NetworkManager conf changed: it applies at the next reboot (not restarting the network now)"
fi

echo "== SD card"
# Cut writes (the first card died on 31 Oct 2026). The journal's limits are in
# conf/pb-journal.conf, Chromium's cache in kiosk.service. apt's daily timers only
# refresh package lists (nothing installs itself here), so they go; a swap file
# (dphys-swapfile, if the image has one) goes too: 2 GB is plenty for the board.
for t in apt-daily.timer apt-daily-upgrade.timer man-db.timer; do
    if [ "$(systemctl is-enabled "$t" 2>/dev/null)" = enabled ] || [ "$(systemctl is-active "$t" 2>/dev/null)" = active ]; then
        run systemctl disable --now "$t"
    fi
done
if [ "$(systemctl is-enabled dphys-swapfile 2>/dev/null)" = enabled ]; then
    run dphys-swapfile swapoff
    run systemctl disable --now dphys-swapfile
fi

echo "== Services"
if [ "$(systemctl is-enabled cast-listener 2>/dev/null)" = enabled ] || [ "$(systemctl is-active cast-listener 2>/dev/null)" = active ]; then
    run systemctl disable --now cast-listener
    echo "   (the old stopgap unit, disabled; a rollback is a git revert + deploy: pi/README.md -> Deploying)"
fi
# leds-off-at-boot runs at the next boot; running it now would only clear the strip.
# pb-ledmap is deliberately not in this list: it only runs when started by hand.
for u in leds-off-at-boot.service pb-listener.service board-cam.service pb-netlog.service kiosk.service; do
    [ "$(systemctl is-enabled "$u" 2>/dev/null)" = enabled ] || run systemctl enable "$u"
done
for t in pb-health.timer pb-mode.timer pb-weekly-reboot.timer; do
    if [ "$(systemctl is-enabled "$t" 2>/dev/null)" != enabled ] || [ "$(systemctl is-active "$t")" != active ]; then
        run systemctl enable --now "$t"
    elif changed "/etc/systemd/system/$t"; then
        run systemctl restart "$t"      # a new schedule (pb-mode.timer runs on the minute since 7 Nov 2026)
    fi
done
if [ "$(systemctl is-enabled pb-netwatch 2>/dev/null)" != enabled ] || [ "$(systemctl is-active pb-netwatch 2>/dev/null)" != active ]; then
    run systemctl enable --now pb-netwatch.service
elif changed /usr/local/sbin/pb-netwatch.sh /etc/systemd/system/pb-netwatch.service; then
    run systemctl restart pb-netwatch
fi
# The wall screen's last touch, for the deploy busy check (10 Nov 2026): runs as pi, never grabs input.
if [ "$(systemctl is-enabled pb-touchwatch 2>/dev/null)" != enabled ] || [ "$(systemctl is-active pb-touchwatch 2>/dev/null)" != active ]; then
    run systemctl enable --now pb-touchwatch.service
elif changed /usr/local/bin/pb-touchwatch /etc/systemd/system/pb-touchwatch.service; then
    run systemctl restart pb-touchwatch
fi
# The health log (10 Nov 2026): temperature, under-voltage, Wi-Fi and disk every 5 min, 7 days kept,
# for PB Console's Health charts (the laptop isn't always on, so the Pi keeps the record).
if [ "$(systemctl is-enabled pb-healthlog 2>/dev/null)" != enabled ] || [ "$(systemctl is-active pb-healthlog 2>/dev/null)" != active ]; then
    run systemctl enable --now pb-healthlog.service
elif changed /usr/local/bin/pb-healthlog /etc/systemd/system/pb-healthlog.service; then
    run systemctl restart pb-healthlog
fi
# Enabled only: it fires 3 min after the next boot (starting it now would log a misleading boot line).
[ "$(systemctl is-enabled pb-bootcheck.timer 2>/dev/null)" = enabled ] || run systemctl enable pb-bootcheck.timer

# A running pb-ledmap session ends here: pb-listener Conflicts= with it.
if [ "$(systemctl is-active pb-ledmap 2>/dev/null)" = active ]; then
    echo "   pb-ledmap was running: starting pb-listener ends that mapping session"
fi
if changed '/opt/projectboard/listener/*' '/etc/projectboard/config.env' '/etc/systemd/system/pb-listener.service' \
   || [ "$(systemctl is-active pb-listener)" != active ]; then
    run systemctl restart pb-listener
fi
if changed '/opt/projectboard/ops/board-cam.sh' '/etc/systemd/system/board-cam.service'; then
    run systemctl restart board-cam
fi
if changed '/etc/systemd/system/kiosk.service' '/etc/systemd/system/kiosk.service.d/*' "$WALL_KEY" \
   '/etc/chromium/policies/managed/*' /opt/projectboard/ops/kiosk-prestart.sh; then
    echo "   kiosk unit changed: it applies the next time pb-mode starts it (not restarting the screen now)"
fi

if [ $DRY -eq 1 ]; then
    echo "== Dry run: nothing changed"
    exit 0
fi
echo "== Waiting 10 s for the listener to join"
sleep 10
/usr/local/bin/pb-status
