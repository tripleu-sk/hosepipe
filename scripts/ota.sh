#!/usr/bin/env bash
# Stages an update on a running device: writes the new system into the inactive system slot, uploads its boot files
# for the device to copy (python3 -m hosepipe.ota stage), then stops. The old system keeps running (watering included); installing is done on the display or in Home
# Assistant. The layout and the files on the device are described in docs/ota.md.
# Usage: HOSEPIPE_HOST=root@<device address> HOSEPIPE_SSH_KEYS_DIRECTORY=<dir> HOSEPIPE_OTA_DIRECTORY=<dir> scripts/ota.sh
# The keys directory holds id_ed25519_rainmachine (private key) and known_hosts_rainmachine (pinned host key).
# The update directory holds root.img.gz, zImage, uInitrd, am335x-rainmachine.dtb, release and SHA256SUMS (the
# sums name the uncompressed root.img and the three boot files).
set -euo pipefail

if [[ -z ${HOSEPIPE_HOST:-} || -z ${HOSEPIPE_SSH_KEYS_DIRECTORY:-} || -z ${HOSEPIPE_OTA_DIRECTORY:-} ]]; then
  echo "usage: HOSEPIPE_HOST=root@<device address> HOSEPIPE_SSH_KEYS_DIRECTORY=<dir> HOSEPIPE_OTA_DIRECTORY=<dir> $0" >&2
  echo "  <keys dir> must contain id_ed25519_rainmachine and known_hosts_rainmachine" >&2
  echo "  <ota dir> must contain root.img.gz zImage uInitrd am335x-rainmachine.dtb release SHA256SUMS" >&2
  exit 2
fi
# ssh would read a destination starting with '-' as an option (e.g. -oProxyCommand=...).
if [[ $HOSEPIPE_HOST == -* ]]; then
  echo "HOSEPIPE_HOST must not start with '-'" >&2
  exit 2
fi

KEYS=$HOSEPIPE_SSH_KEYS_DIRECTORY
OTA=$HOSEPIPE_OTA_DIRECTORY
SSH=(ssh -F /dev/null -o IdentitiesOnly=yes -o IdentityAgent=none -o BatchMode=yes -o ConnectTimeout=10
     -o ServerAliveInterval=5 -o ServerAliveCountMax=3
     -o "UserKnownHostsFile=$KEYS/known_hosts_rainmachine" -i "$KEYS/id_ed25519_rainmachine")
# Runs a command on the device; "--" ends ssh's options, so the destination is never taken for one.
remote() { "${SSH[@]}" -- "$HOSEPIPE_HOST" "$@"; }
# The same without standard input, for commands that read none.
remote_without_input() { "${SSH[@]}" -n -- "$HOSEPIPE_HOST" "$@"; }

BOOT_FILES=(zImage uInitrd am335x-rainmachine.dtb)
INCOMING=/run/hosepipe-ota/incoming
OTA_STATE=/data/ota
STATUS_FILE=/run/hosepipe-ota/status.json
DEVICE_SERVICE=/opt/hosepipe/service
PROGRESS_SECONDS=5

fail() { echo "ota.sh: $*" >&2; exit 1; }

# This script never switches anything on the device: a failure only has to stop the progress loop.
progress_pid=''
stop_progress() {
  [[ -n $progress_pid ]] || return 0
  kill "$progress_pid" 2>/dev/null || true
  wait "$progress_pid" 2>/dev/null || true
  progress_pid=''
}
cleanup() {
  local exit_status=$?
  trap - EXIT
  stop_progress
  exit "$exit_status"
}
trap cleanup EXIT

# The hash a name has in SHA256SUMS (sha256sum format, an optional '*' before the name).
expected_hash() {
  local hash
  hash=$(awk -v name="$1" '{ file = $2; sub(/^\*/, "", file); if (file == name) print $1 }' "$OTA/SHA256SUMS")
  [[ $hash =~ ^[0-9a-f]{64}$ ]] || fail "SHA256SUMS has no valid sha256 for $1"
  echo "$hash"
}

echo "== check the update files"
for name in root.img.gz "${BOOT_FILES[@]}" release SHA256SUMS; do
  [[ -f $OTA/$name ]] || fail "missing $OTA/$name"
done
# root.img itself is not here (only its compressed form): the device checks its hash while it writes.
for name in "${BOOT_FILES[@]}"; do
  [[ $(shasum -a 256 "$OTA/$name" | awk '{ print $1 }') == "$(expected_hash "$name")" ]] \
    || fail "$name does not match SHA256SUMS"
done
root_hash=$(expected_hash root.img)
release=$(head -n 1 "$OTA/release")
# The release goes into a shell command and a file on the device.
[[ $release =~ ^[A-Za-z0-9._+-]+$ ]] || fail "the release file does not hold a plain version name"
echo "update $release"

echo "== read the active slot from the device"
command_line=$(remote_without_input 'cat /proc/cmdline')
if [[ $command_line =~ (^|[[:space:]])hosepipe\.slot=([ab])([[:space:]]|$) ]]; then
  active=${BASH_REMATCH[2]}
else
  fail "the device has no hosepipe.slot= on its command line: it runs a card built before A/B, flash a new image once (docs/ota.md)"
fi
if [[ $active == a ]]; then
  target=b; target_device=/dev/mmcblk0p4; active_device=/dev/mmcblk0p2
else
  target=a; target_device=/dev/mmcblk0p2; active_device=/dev/mmcblk0p4
fi
[[ $(remote_without_input "if [ -e '$OTA_STATE/pending' ]; then echo yes; else echo no; fi") == no ]] \
  || fail "an earlier update is unfinished ($OTA_STATE/pending exists): let the device settle first (docs/ota.md)"
[[ $(remote_without_input "if grep -q '^$target_device ' /proc/mounts; then echo yes; else echo no; fi") == no ]] \
  || fail "$target_device is mounted on the device"
echo "running slot $active, staging into slot $target ($target_device)"
if [[ $(remote_without_input "if [ -e '$OTA_STATE/staged' ]; then echo yes; else echo no; fi") == yes ]]; then
  echo "an update is already staged: this one replaces it"
fi

# The device's own status every PROGRESS_SECONDS, as the display shows it. A failed read only skips a line.
show_progress() {
  local status percent seconds_left
  while sleep "$PROGRESS_SECONDS"; do
    status=$(remote_without_input "cat '$STATUS_FILE'" 2>/dev/null) || continue
    [[ $status == *'"phase": "writing"'* ]] || continue
    percent=$(sed -n 's/.*"percent": \([0-9]*\).*/\1/p' <<< "$status")
    seconds_left=$(sed -n 's/.*"seconds_left": \([0-9]*\).*/\1/p' <<< "$status")
    [[ -n $percent && -n $seconds_left ]] || continue
    echo "writing $percent %, about $(( (seconds_left + 59) / 60 )) min left"
  done
}

echo "== write the system to $target_device"
image_bytes=$(wc -c < "$OTA/root.img.gz" | tr -d ' ')
echo "sending $image_bytes bytes (root.img.gz)"
[[ $target != "$active" && $target_device != "$active_device" ]] || fail "internal error: refusing to write the active partition"
show_progress &
progress_pid=$!
write_status=0
remote "cd '$DEVICE_SERVICE' && python3 -m hosepipe.ota write '$target' '$root_hash' '$release'" < "$OTA/root.img.gz" \
  || write_status=$?
stop_progress
[[ $write_status -eq 0 ]] \
  || fail "the write failed on the device (exit $write_status, see its message above): SLOT.TXT is untouched, nothing was switched"
echo "sent $image_bytes bytes (root.img.gz), the device checked the sha256 of $target_device"

echo "== upload the kernel, initramfs and device tree"
# The device checks these against the sums and copies them to the FAT partition itself; this script never mounts it.
remote_without_input "rm -rf '$INCOMING' && install -d -m 700 '$INCOMING'"
boot_bytes=0
for name in "${BOOT_FILES[@]}"; do
  remote "cat > '$INCOMING/$name'" < "$OTA/$name"
  boot_bytes=$(( boot_bytes + $(wc -c < "$OTA/$name" | tr -d ' ') ))
done
for name in "${BOOT_FILES[@]}"; do
  printf '%s  %s\n' "$(expected_hash "$name")" "$name"
done | remote "cat > '$INCOMING/SHA256SUMS'"
echo "sent $boot_bytes bytes (${BOOT_FILES[*]})"

echo "== stage the update"
remote_without_input "cd '$DEVICE_SERVICE' && python3 -m hosepipe.ota stage '$target' '$release'" \
  || fail "the device refused to stage the update (see its message above): nothing was switched"

echo "STAGED: $release in slot $target. Install it on the display or in Home Assistant (Software)."
echo "To read the outcome later: ssh -i '$KEYS/id_ed25519_rainmachine' -o 'UserKnownHostsFile=$KEYS/known_hosts_rainmachine' '$HOSEPIPE_HOST' 'cat $OTA_STATE/result $STATUS_FILE'"
