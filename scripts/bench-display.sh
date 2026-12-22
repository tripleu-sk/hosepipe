#!/usr/bin/env bash
# Runs the display speed test on the device over SSH and saves the report on this machine.
# Usage: HOSEPIPE_HOST=root@<device address> HOSEPIPE_SSH_KEYS_DIRECTORY=<dir> scripts/bench-display.sh [report directory, default: current]
# The keys directory holds id_ed25519_rainmachine (private key) and known_hosts_rainmachine (pinned host key).
# It copies the script and the hosepipe package to a temp directory on the device and removes it again.
# If a display service (hosepipe-display or rainmachine-ui) is running it is stopped for the test and started afterwards.
set -euo pipefail

REPO=$(cd "$(dirname "$0")/.." && pwd)
if [[ -z ${HOSEPIPE_HOST:-} || -z ${HOSEPIPE_SSH_KEYS_DIRECTORY:-} ]]; then
  echo "usage: HOSEPIPE_HOST=root@<device address> HOSEPIPE_SSH_KEYS_DIRECTORY=<dir> $0 [report directory]" >&2
  echo "  <dir> must contain id_ed25519_rainmachine and known_hosts_rainmachine" >&2
  exit 2
fi
# ssh would read a destination starting with '-' as an option (e.g. -oProxyCommand=...).
if [[ $HOSEPIPE_HOST == -* ]]; then
  echo "HOSEPIPE_HOST must not start with '-'" >&2
  exit 2
fi
KEYS=$HOSEPIPE_SSH_KEYS_DIRECTORY
REPORT_DIRECTORY=${1:-.}
SSH=(ssh -F /dev/null -o IdentitiesOnly=yes -o IdentityAgent=none -o BatchMode=yes -o ConnectTimeout=10
     -o "UserKnownHostsFile=$KEYS/known_hosts_rainmachine" -i "$KEYS/id_ed25519_rainmachine")
# Runs a command on the device; "--" ends ssh's options, so the destination is never taken for one.
remote() { "${SSH[@]}" -- "$HOSEPIPE_HOST" "$@"; }
# The same without standard input, for commands that read none.
remote_without_input() { "${SSH[@]}" -n -- "$HOSEPIPE_HOST" "$@"; }
# The benchmark needs under two minutes; the limit also restores the screen if the connection drops.
BENCHMARK_TIMEOUT_SECONDS=150

remote_directory=
stopped_display_service=

cleanup() {
  if [[ -n $remote_directory ]]; then
    remote_without_input "rm -rf '$remote_directory'" || echo "warning: could not remove $remote_directory on the device" >&2
  fi
  if [[ -n $stopped_display_service ]]; then
    echo "== starting $stopped_display_service again"
    remote_without_input "systemctl start $stopped_display_service" || echo "warning: $stopped_display_service did not start, start it by hand" >&2
  fi
}
trap cleanup EXIT

mkdir -p "$REPORT_DIRECTORY"
report_path="$REPORT_DIRECTORY/$(date +%Y%m%d-%H%M)-bench-display-device.txt"

echo "== copy the benchmark to the device"
remote_directory=$(remote_without_input 'mktemp -d /tmp/bench-display.XXXXXX')
tar czf - --exclude __pycache__ -C "$REPO/service" hosepipe -C "$REPO/scripts" bench_display.py \
  | remote "tar xzf - -C '$remote_directory'"

for display_service in hosepipe-display rainmachine-ui; do
  if remote_without_input "systemctl is-active --quiet $display_service"; then
    echo "== $display_service is running and would fight over the screen: stopping it for the test"
    stopped_display_service=$display_service
    remote_without_input "systemctl stop $display_service"
    break
  fi
done

echo "== run the benchmark (about one minute)"
remote_without_input "cd '$remote_directory' && timeout $BENCHMARK_TIMEOUT_SECONDS python3 bench_display.py" | tee "$report_path"
echo "== report saved to $report_path"
