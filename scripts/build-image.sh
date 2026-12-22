#!/usr/bin/env bash
# Assembles the microSD image in the rm-tools container (built from scripts/tools-image.Dockerfile).
# Usage: HOSEPIPE_BUILD_DIRECTORY=<dir> HOSEPIPE_SECRETS_DIRECTORY=<dir> scripts/build-image.sh
#
# <build dir> must already hold rootfs.tar (scripts/rootfs.sh), zImage, uInitrd and am335x-rainmachine.dtb.
# <secrets dir> must hold authorized_keys and wpa_supplicant-wlan0.conf. They are baked into the image,
# so the result is PERSONAL: never publish it.
# Also writes <build dir>/ota/ (root.img.gz, kernel files, release, SHA256SUMS) for scripts/ota.sh.
set -euo pipefail

: "${HOSEPIPE_BUILD_DIRECTORY:?set HOSEPIPE_BUILD_DIRECTORY to the directory with rootfs.tar, zImage, uInitrd and the dtb}"
: "${HOSEPIPE_SECRETS_DIRECTORY:?set HOSEPIPE_SECRETS_DIRECTORY to the directory with authorized_keys and wpa_supplicant-wlan0.conf}"
REPO=$(cd "$(dirname "$0")/.." && pwd)
# The device reports this as its version (/etc/hosepipe-release); git is not in the container.
release=$(git -C "$REPO" describe --tags --dirty --always) || { echo "build-image.sh: git describe failed in $REPO" >&2; exit 1; }

docker run --rm \
  -e HOSEPIPE_RELEASE="$release" \
  -v "$HOSEPIPE_BUILD_DIRECTORY:/build" \
  -v "$REPO/boot:/boot-src:ro" \
  -v "$REPO/overlay:/overlay:ro" \
  -v "$REPO/service:/service:ro" \
  -v "$REPO/scripts:/scripts:ro" \
  -v "$HOSEPIPE_SECRETS_DIRECTORY:/secrets:ro" \
  rm-tools:bookworm sh /scripts/image.sh
