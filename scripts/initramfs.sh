#!/bin/sh
# Runs inside rm-tools container (armhf via qemu binfmt): regenerates the initramfs with the overlay's module list.
set -eu
rm -rf /work && mkdir -p /work/root
tar -xpf /build/rootfs.tar -C /work/root
cp -r /overlay/etc/initramfs-tools/. /work/root/etc/initramfs-tools/
chown -R 0:0 /work/root/etc/initramfs-tools
chroot /work/root update-initramfs -u -k all
cp /work/root/boot/initrd.img-* /build/initrd.img
ls -l /build/initrd.img
