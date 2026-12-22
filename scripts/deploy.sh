#!/usr/bin/env bash
# Deploys the Hosepipe services to a running device over SSH (root filesystem on the microSD card, read only
# while the device runs: made writable for the deploy).
# Usage: HOSEPIPE_HOST=root@<device address> HOSEPIPE_SSH_KEYS_DIRECTORY=<dir> scripts/deploy.sh
# The keys directory holds id_ed25519_rainmachine (private key) and known_hosts_rainmachine (pinned host key).
set -euo pipefail

if [[ -z ${HOSEPIPE_HOST:-} || -z ${HOSEPIPE_SSH_KEYS_DIRECTORY:-} ]]; then
  echo "usage: HOSEPIPE_HOST=root@<device address> HOSEPIPE_SSH_KEYS_DIRECTORY=<dir> $0" >&2
  echo "  <dir> must contain id_ed25519_rainmachine and known_hosts_rainmachine" >&2
  exit 2
fi
# ssh would read a destination starting with '-' as an option (e.g. -oProxyCommand=...).
if [[ $HOSEPIPE_HOST == -* ]]; then
  echo "HOSEPIPE_HOST must not start with '-'" >&2
  exit 2
fi

REPO=$(cd "$(dirname "$0")/.." && pwd)
KEYS=$HOSEPIPE_SSH_KEYS_DIRECTORY
# ServerAlive: a dropped link ends a step instead of hanging it (also the final remount to read only).
SSH=(ssh -F /dev/null -o IdentitiesOnly=yes -o IdentityAgent=none -o BatchMode=yes -o ConnectTimeout=10
     -o ServerAliveInterval=5 -o ServerAliveCountMax=3
     -o "UserKnownHostsFile=$KEYS/known_hosts_rainmachine" -i "$KEYS/id_ed25519_rainmachine")
# Runs a command on the device; "--" ends ssh's options, so the destination is never taken for one.
remote() { "${SSH[@]}" -- "$HOSEPIPE_HOST" "$@"; }
# The same without standard input, for commands that read none.
remote_without_input() { "${SSH[@]}" -n -- "$HOSEPIPE_HOST" "$@"; }
SERVICES=(hosepipe-valved hosepipe-irrigationd hosepipe-system hosepipe-display)
# Time for the daemons to start and for a crash loop to show up before the status is read.
SETTLE_SECONDS=8
# Stops macOS tar from adding ._ files with extended attributes.
export COPYFILE_DISABLE=1

# The root file system is read only while the device runs (overlay/etc/fstab). The deploy makes it writable and
# puts it back when the script ends, also after a failed step. A device with a writable root stays as it is.
root_options=$(remote_without_input 'findmnt -n -o OPTIONS /')
if [[ $root_options == ro,* || $root_options == ro ]]; then
  echo "== make the read-only root file system writable for the deploy"
  remote_without_input 'mount -o remount,rw /'
  # A root left writable would lose the power-cut protection unnoticed: the deploy then fails.
  trap 'remote_without_input "sync && mount -o remount,ro /" \
    || { echo "deploy.sh: the root file system stays WRITABLE until the next reboot: reboot the device" >&2; exit 1; }' EXIT
fi

echo "== copy the service code to /opt/hosepipe/service (owned by root)"
tar czf - --exclude __pycache__ --exclude '*.pyc' -C "$REPO/service" hosepipe \
  | remote 'install -d -m 755 /opt/hosepipe/service && rm -rf /opt/hosepipe/service/hosepipe \
      && tar xzf - --no-same-owner -C /opt/hosepipe/service && chmod -R u=rwX,go=rX /opt/hosepipe'

echo "== record the release in /etc/hosepipe-release"
# Settings shows it; hosepipe.release reads this one line. Written through a temporary file so a cut link leaves no
# half-written release.
release=$(git -C "$REPO" describe --tags --dirty --always)
printf '%s\n' "$release" \
  | remote 'cat > /etc/hosepipe-release.new && chmod 0644 /etc/hosepipe-release.new \
      && mv /etc/hosepipe-release.new /etc/hosepipe-release'

echo "== install units, users and directories"
tar czf - -C "$REPO/overlay" \
    etc/systemd/system/hosepipe-valved.service etc/systemd/system/hosepipe-irrigationd.service \
    etc/systemd/system/hosepipe-mqtt.service etc/systemd/system/hosepipe-display.service \
    etc/systemd/system/hosepipe-splash.service \
    etc/systemd/system/hosepipe-ota-rollback.service etc/systemd/system/hosepipe-ota-confirm.service \
    etc/systemd/system/hosepipe-ota-apply.service etc/systemd/system/hosepipe-ota-apply.path \
    etc/systemd/system.conf.d/watchdog.conf etc/systemd/system/multi-user.target.d/boot-timeout.conf \
    etc/systemd/system/hosepipe-system.service etc/systemd/system/wpa_supplicant@wlan0.service.d/umask.conf \
    usr/lib/sysusers.d/hosepipe.conf usr/lib/tmpfiles.d/hosepipe.conf \
  | remote 'tar xzf - --no-same-owner -C / && systemd-sysusers && systemd-tmpfiles --create /usr/lib/tmpfiles.d/hosepipe.conf \
      && chmod 700 /etc/wpa_supplicant && systemctl daemon-reload'

echo "== retire the old services, if present"
remote_without_input 'for unit in rainmachined rainmachine-ui; do
  if systemctl cat "$unit.service" >/dev/null 2>&1; then systemctl disable --now "$unit.service"; fi
done'

status=0
echo "== prepare the boot progress bar's rows (drawn once here: boot_bar.sh only copies bytes)"
remote_without_input 'install -d -m 755 /var/lib/hosepipe-splash \
  && cd /opt/hosepipe/service && python3 -c "import os; from hosepipe.display import splash; \
from hosepipe.display.framebuffer import read_pixel_format; \
splash.load_frames(\"/var/lib/hosepipe-splash\", read_pixel_format(os.open(\"/dev/fb0\", os.O_RDONLY)))" \
  && chown -R root:root /var/lib/hosepipe-splash' || status=1

echo "== enable and restart"
# Every step runs even when an earlier one failed, and each failure is remembered in restart_status: with `&&`, a
# display unit that fails to start skipped the bridge's try-restart and left it on old code. The restart status
# is also kept past the settle time, which must not hide a failed restart.
remote_without_input "restart_status=0
systemctl enable -q ${SERVICES[*]} hosepipe-splash hosepipe-mqtt || restart_status=1
# Enabled only: they act at the next boot. The watchdog setting (system.conf.d/watchdog.conf) and the boot timeout
# (multi-user.target.d/boot-timeout.conf) also take effect then,
# so no daemon-reexec here.
systemctl enable -q hosepipe-ota-rollback hosepipe-ota-confirm || restart_status=1
# The path unit starts at once: it is what makes Install on the display or in Home Assistant work.
systemctl enable -q --now hosepipe-ota-apply.path || restart_status=1
systemctl mask -q getty@tty1.service || restart_status=1
systemctl restart ${SERVICES[*]} || restart_status=1
systemctl try-restart hosepipe-mqtt || restart_status=1
sleep $SETTLE_SECONDS; exit \$restart_status" \
  || status=$?

echo "== status"
# One unit at a time: systemctl is-active on a list succeeds as soon as one of them is active.
remote_without_input "failed=0; for unit in ${SERVICES[*]}; do systemctl is-active \"\$unit\" || failed=1; done; exit \$failed" \
  || status=1
remote_without_input 'journalctl -u hosepipe-valved -u hosepipe-irrigationd -u hosepipe-system -u hosepipe-display -n 30 --no-pager -o cat'

cat <<'HINT'

The MQTT bridge (Home Assistant) is optional and stays off without its config file. Set it up on the display
(Settings, Home Assistant), or write /etc/hosepipe/mqtt.toml on the device (template:
overlay/etc/hosepipe/mqtt.toml.example) and run:
  chown root:hosepipe-mqtt /etc/hosepipe/mqtt.toml && chmod 0640 /etc/hosepipe/mqtt.toml
  systemctl restart hosepipe-mqtt
HINT
exit $status
