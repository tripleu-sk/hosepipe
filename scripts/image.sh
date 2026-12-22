#!/bin/sh
# Runs inside rm-tools container (privileged not needed): assembles the microSD image without loop mounts.
# Env: HOSEPIPE_RELEASE (git describe of the tree, set by build-image.sh).
# Inputs in /build: rootfs.tar, zImage, uInitrd, am335x-rainmachine.dtb, splash.raw and boot-bar.raw (scripts/make_splash.py); /boot-src/uEnv.txt; /overlay; /service;
# /secrets (authorized_keys, wpa_supplicant-wlan0.conf, optionally mqtt.toml).
# Outputs: /build/rainmachine-sd.img (A/B card, docs/ota.md) and /build/ota/ (what scripts/ota.sh uploads).
# Started by scripts/build-image.sh, which mounts all of them.
set -eu
# The image embeds the builder's Wi-Fi passphrase and SSH keys: every file this script creates is private to
# the builder unless a mode is set explicitly below.
umask 077
IMG=/build/rainmachine-sd.img
OTA=/build/ota
BOOT_MB=128
# Size of each of the two system slots. hosepipe.ota.ROOT_IMAGE_BYTES must match.
ROOT_MB=1000
# What must survive a reboot (database, Wi-Fi, SSH host keys, the clock's last time): the root is read only.
DATA_MB=128
: "${HOSEPIPE_RELEASE:?image.sh: HOSEPIPE_RELEASE is empty, run scripts/build-image.sh}"
. /scripts/root-tree.sh
rm -rf /work && install -d -m 755 /work
populate_root /work/root
# The device reports this as its version (docs/ota.md, Contract).
printf '%s\n' "$HOSEPIPE_RELEASE" > /work/root/etc/hosepipe-release
chmod 644 /work/root/etc/hosepipe-release
install -d -m 700 /work/root/root/.ssh
install -m 600 /secrets/authorized_keys /work/root/root/.ssh/authorized_keys
# The data partition (fstab binds its directories into place). The Wi-Fi directory is root-only too: the file
# wpa_supplicant rewrites there later holds the key.
[ -f /build/boot-bar.raw ] || { echo "image.sh: /build/boot-bar.raw is missing, make it with scripts/make_splash.py" >&2; exit 1; }
install -d -m 755 -o 0 -g 0 /work/data /work/data/hosepipe /work/data/hosepipe-splash /work/data/timesync
install -m 644 /build/boot-bar.raw /work/data/hosepipe-splash/frames.raw
# Update state of scripts/ota.sh and hosepipe-ota; empty on a new card.
install -d -m 700 -o 0 -g 0 /work/data/ota
install -d -m 700 -o 0 -g 0 /work/data/wpa_supplicant
install -m 600 /secrets/wpa_supplicant-wlan0.conf /work/data/wpa_supplicant/wpa_supplicant-wlan0.conf
install -d -m 700 -o 0 -g 0 /work/root/etc/wpa_supplicant
# The bridge's settings: the display changes them later, so they live on the data partition (the bind hides the
# root's copy of the example). Set-group-id: a file the root helper writes there gets the bridge's group.
mqtt_gid=$(awk -F: '$1 == "hosepipe-mqtt" { print $3 }' /work/root/etc/group)
[ -n "$mqtt_gid" ] || { echo "image.sh: group hosepipe-mqtt is missing in the root tree (usr/lib/sysusers.d/hosepipe.conf)" >&2; exit 1; }
install -d -m 2750 -o 0 -g "$mqtt_gid" /work/data/hosepipe-mqtt
install -m 644 -o 0 -g 0 /overlay/etc/hosepipe/mqtt.toml.example /work/data/hosepipe-mqtt/mqtt.toml.example
install -d -m 755 -o 0 -g 0 /work/root/etc/hosepipe  # mount point
enable_units /work/root /usr/lib/systemd/system/ssh.service /etc/systemd/system/hosepipe-ssh-host-keys.service
# Optional: the MQTT bridge's config (broker address and login) turns the Home Assistant link on from the first
# boot. Root may change it, the bridge's user may read it (overlay/etc/hosepipe/mqtt.toml.example).
if [ -f /secrets/mqtt.toml ]; then
  install -m 640 -o 0 -g "$mqtt_gid" /secrets/mqtt.toml /work/data/hosepipe-mqtt/mqtt.toml
fi
# A template unit: the link carries the interface name, so enable_units (same name as the file) does not fit.
ln -sf /usr/lib/systemd/system/wpa_supplicant@.service /work/root/etc/systemd/system/multi-user.target.wants/wpa_supplicant@wlan0.service
# boot partition (FAT32): shared files on top, one directory per slot; no SLOT.TXT means slot a
truncate -s ${BOOT_MB}M /work/boot.img
mkfs.vfat -F 32 -n RMBOOT /work/boot.img >/dev/null
[ -f /build/splash.raw ] || { echo "image.sh: /build/splash.raw is missing, make it with scripts/make_splash.py" >&2; exit 1; }
mcopy -i /work/boot.img /build/splash.raw /boot-src/uEnv.txt ::
mmd -i /work/boot.img ::a ::b
for slot in a b; do
  mcopy -i /work/boot.img /build/zImage /build/uInitrd /build/am335x-rainmachine.dtb ::$slot/
done
# root (one image for both slots, hence the shared label) and data partitions (ext4 populated from directories)
mke2fs -q -t ext4 -L rmroot -d /work/root /work/root.img ${ROOT_MB}M
mke2fs -q -t ext4 -L rmdata -d /work/data /work/data.img ${DATA_MB}M
# disk image: 1 MiB alignment, fixed disk id so PARTUUID=52414d31-02, -03 and -04 are stable; slot B is last
# so the data partition's number stays 3, as on the single-system card
DATA_START=$(( (1 + BOOT_MB + ROOT_MB) * 2048 ))
ROOT_B_START=$(( (1 + BOOT_MB + ROOT_MB + DATA_MB) * 2048 ))
truncate -s $((1 + BOOT_MB + ROOT_MB + DATA_MB + ROOT_MB))M $IMG
sfdisk -q $IMG <<PART
label: dos
label-id: 0x52414d31
start=2048, size=$((BOOT_MB * 2048)), type=c, bootable
start=$(( (1 + BOOT_MB) * 2048 )), size=$((ROOT_MB * 2048)), type=83
start=$DATA_START, size=$((DATA_MB * 2048)), type=83
start=$ROOT_B_START, size=$((ROOT_MB * 2048)), type=83
PART
dd if=/work/boot.img of=$IMG bs=1M seek=1 conv=notrunc status=none
dd if=/work/root.img of=$IMG bs=1M seek=$((1 + BOOT_MB)) conv=notrunc status=none
dd if=/work/data.img of=$IMG bs=1M seek=$((1 + BOOT_MB + ROOT_MB)) conv=notrunc status=none
dd if=/work/root.img of=$IMG bs=1M seek=$((1 + BOOT_MB + ROOT_MB + DATA_MB)) conv=notrunc status=none
sfdisk -l $IMG
ls -l $IMG
# OTA artifacts for scripts/ota.sh: the root image is checksummed uncompressed (the device verifies after
# decompressing). They embed the builder's keys like the image, so the directory is private (umask 077).
rm -rf $OTA && install -d -m 700 $OTA
gzip -c /work/root.img > $OTA/root.img.gz
cp /build/zImage /build/uInitrd /build/am335x-rainmachine.dtb $OTA/
printf '%s\n' "$HOSEPIPE_RELEASE" > $OTA/release
{
  (cd /work && sha256sum root.img)
  (cd $OTA && sha256sum zImage uInitrd am335x-rainmachine.dtb)
} > $OTA/SHA256SUMS
ls -l $OTA
