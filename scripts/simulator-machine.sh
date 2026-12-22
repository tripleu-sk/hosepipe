#!/bin/sh
# Runs inside the rm-tools container, started by scripts/simulator.sh: builds a fresh root disk from the
# device's root file system plus simulator/overlay, then boots it in QEMU. See docs/simulator.md.
set -eu
. /scripts/root-tree.sh
ROOT_MB=1000
DATA_MB=128
rm -rf /work && install -d -m 755 /work
populate_root /work/root
copy_overlay /simulator-overlay /work/root
install -d -m 755 /work/root/var/lib/hosepipe-fake-wifi  # mount point (simulator/overlay/etc/fstab)
# The real helper is enabled by populate_root; the pretend supplicant it talks to exists only here.
enable_units /work/root /etc/systemd/system/hosepipe-simulator-web.service /etc/systemd/system/hosepipe-fake-wifi.service
# The kernel and its initramfs as Debian packaged them: the board-specific ones in /build need the board.
cp /work/root/boot/vmlinuz-* /build/simulator/vmlinuz
cp /work/root/boot/initrd.img-* /build/simulator/initrd
rm -f /build/simulator/root.img /build/simulator/data.img
mke2fs -q -t ext4 -L simroot -d /work/root /build/simulator/root.img ${ROOT_MB}M
# The data partition as on the card (scripts/image.sh), empty: the simulator starts from a fresh device.
install -d -m 755 /work/data /work/data/hosepipe /work/data/hosepipe-splash /work/data/timesync /work/data/hosepipe-fake-wifi
install -d -m 700 /work/data/wpa_supplicant
# The bridge's settings: the display changes them later, so they live on the data partition (the bind hides the
# root's copy of the example). Set-group-id: a file the root helper writes there gets the bridge's group.
mqtt_gid=$(awk -F: '$1 == "hosepipe-mqtt" { print $3 }' /work/root/etc/group)
[ -n "$mqtt_gid" ] || { echo "simulator-machine.sh: group hosepipe-mqtt is missing in the root tree (usr/lib/sysusers.d/hosepipe.conf)" >&2; exit 1; }
install -d -m 2750 -o 0 -g "$mqtt_gid" /work/data/hosepipe-mqtt
install -m 644 -o 0 -g 0 /overlay/etc/hosepipe/mqtt.toml.example /work/data/hosepipe-mqtt/mqtt.toml.example
mke2fs -q -t ext4 -L simdata -d /work/data /build/simulator/data.img ${DATA_MB}M
rm -rf /work
echo "simulator: booting; the page answers on the forwarded port in about half a minute"
# force-legacy=false: the virtual screen needs the modern virtio transport, QEMU's default here is the old one.
# No -no-reboot: the page's power cut resets the machine and it must boot again.
# Two processors although the board has one: an emulated processor is several times slower than the real one,
# and the page's own polling (state, journal, frames) runs in the guest too.
exec qemu-system-arm -M virt -cpu cortex-a15 -smp 2 -m 512 -global virtio-mmio.force-legacy=false \
  -kernel /build/simulator/vmlinuz -initrd /build/simulator/initrd \
  -append "console=ttyAMA0 root=LABEL=simroot ro net.ifnames=0 panic=5 quiet" \
  -drive if=none,file=/build/simulator/root.img,format=raw,id=root -device virtio-blk-device,drive=root \
  -drive if=none,file=/build/simulator/data.img,format=raw,id=data -device virtio-blk-device,drive=data \
  -device virtio-gpu-device,xres=480,yres=272 \
  -netdev user,id=net,hostfwd=tcp::8080-:8080 -device virtio-net-device,netdev=net \
  -display none -serial stdio
