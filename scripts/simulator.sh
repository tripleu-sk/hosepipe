#!/usr/bin/env bash
# Boots the appliance in QEMU and serves the simulator page on http://localhost:<port>. See docs/simulator.md.
# Usage: HOSEPIPE_BUILD_DIRECTORY=<dir> [HOSEPIPE_SIMULATOR_PORT=8080] [HOSEPIPE_SIMULATOR_NAME=hosepipe-simulator]
#        scripts/simulator.sh
#
# <build dir> must hold rootfs.tar (scripts/rootfs.sh). Every start builds a fresh disk from it and from the
# working tree, so the simulator always runs the current code and starts with an empty database.
# Stop it with Ctrl-C or `docker stop <name>`. A second simulator beside a running one (for a test run while
# someone uses the first) needs its own name and port; each name has its own disk under the build directory.
set -euo pipefail

: "${HOSEPIPE_BUILD_DIRECTORY:?set HOSEPIPE_BUILD_DIRECTORY to the directory with rootfs.tar}"
PORT=${HOSEPIPE_SIMULATOR_PORT:-8080}
NAME=${HOSEPIPE_SIMULATOR_NAME:-hosepipe-simulator}
case $NAME in ''|*[!a-z0-9-]*) echo "simulator.sh: HOSEPIPE_SIMULATOR_NAME may hold only a-z, 0-9 and -, got '$NAME'" >&2; exit 1 ;; esac
case $PORT in ''|*[!0-9]*) echo "simulator.sh: HOSEPIPE_SIMULATOR_PORT must be a port number, got '$PORT'" >&2; exit 1 ;; esac
REPO=$(cd "$(dirname "$0")/.." && pwd)
[ -f "$HOSEPIPE_BUILD_DIRECTORY/rootfs.tar" ] || { echo "simulator.sh: $HOSEPIPE_BUILD_DIRECTORY/rootfs.tar is missing; build it with scripts/rootfs.sh" >&2; exit 1; }
# Absolute: docker takes a relative -v source for the name of a volume.
BUILD=$(cd "$HOSEPIPE_BUILD_DIRECTORY" && pwd)
mkdir -p "$BUILD/$NAME"
# A terminal gets the guest's console and Ctrl-C; without one (a test run) the container still runs.
terminal_flags=()
[ -t 0 ] && terminal_flags=(-it)

echo "simulator: http://localhost:$PORT"
# Published on the loopback address only: the page can reset and reconfigure the guest.
# Of the build directory the container gets only rootfs.tar and its own subdirectory: a personal microSD
# image with its secrets may lie next to them.
# The ${…+…} form: bash before 4.4 (macOS ships 3.2) takes an empty array under set -u for an unset variable.
docker run --rm --name "$NAME" ${terminal_flags[@]+"${terminal_flags[@]}"} \
  -p "127.0.0.1:$PORT:8080" \
  -v "$BUILD/rootfs.tar:/build/rootfs.tar:ro" \
  -v "$BUILD/$NAME:/build/simulator" \
  -v "$REPO/overlay:/overlay:ro" \
  -v "$REPO/simulator/overlay:/simulator-overlay:ro" \
  -v "$REPO/service:/service:ro" \
  -v "$REPO/scripts:/scripts:ro" \
  rm-tools:bookworm sh /scripts/simulator-machine.sh
