# Sourced inside the rm-tools container by image.sh and simulator-machine.sh: the steps that make the device's
# root file system, shared so the simulator boots the same tree as the microSD card.
# Needs /build/rootfs.tar, /overlay and /service mounted.

# copy_overlay <overlay directory> <root directory>
copy_overlay() {
  cp -a "$1/." "$2/"
  # cp -a also gave the root directory itself the overlay directory's owner and mode (the builder's checkout).
  chown 0:0 "$2"
  chmod 755 "$2"
  # overlay files come from the builder's machine (any uid); everything in the root filesystem must belong to root.
  # find hands the names over as arguments, so no file name (spaces, newlines) can break or redirect the pass.
  find "$1" -mindepth 1 -exec sh -c 'overlay=$1; root=$2; shift 2; for path do chown -h 0:0 "$root/${path#"$overlay"/}"; done' sh "$1" "$2" {} +
}

# enable_units <root directory> <unit file path as seen on the device>...
enable_units() {
  wants=$1/etc/systemd/system/multi-user.target.wants
  shift
  install -d -m 755 "$wants"
  for unit_path do
    ln -sf "$unit_path" "$wants/${unit_path##*/}"
  done
}

# populate_root <root directory>
populate_root() {
  [ -d /service/hosepipe ] || { echo "root-tree.sh: /service/hosepipe is missing, mount the service directory" >&2; exit 1; }
  install -d -m 755 "$1"
  tar -xpf /build/rootfs.tar -C "$1"
  copy_overlay /overlay "$1"
  # The service code belongs to root and is not writable by the service users: a compromised daemon must not
  # be able to change the code that systemd starts again. Tests and bytecode caches stay out of the image.
  install -d -m 755 "$1/opt/hosepipe/service"
  tar -cf - --exclude=__pycache__ --exclude='*.pyc' -C /service hosepipe | tar -xf - --no-same-owner -C "$1/opt/hosepipe/service"
  chown -R 0:0 "$1/opt/hosepipe"
  chmod -R u=rwX,go=rX "$1/opt/hosepipe"
  # The root filesystem tarball carries host keys shared by every image built from it: drop them, the unit
  # hosepipe-ssh-host-keys.service generates new ones at the first boot.
  rm -f "$1"/etc/ssh/ssh_host_*
  enable_units "$1" /usr/lib/systemd/system/systemd-networkd.service /usr/lib/systemd/system/systemd-resolved.service \
    /etc/systemd/system/hosepipe-valved.service /etc/systemd/system/hosepipe-irrigationd.service \
    /etc/systemd/system/hosepipe-mqtt.service /etc/systemd/system/hosepipe-display.service \
    /etc/systemd/system/hosepipe-system.service /etc/systemd/system/hosepipe-ota-rollback.service \
    /etc/systemd/system/hosepipe-ota-confirm.service /etc/systemd/system/hosepipe-ota-apply.path
  # The splash animation starts in sysinit.target (its unit has no default dependencies), long before multi-user.target.
  install -d -m 755 "$1/etc/systemd/system/sysinit.target.wants"
  ln -sf /etc/systemd/system/hosepipe-splash.service "$1/etc/systemd/system/sysinit.target.wants/hosepipe-splash.service"
  # The text console must never draw on the screen (login prompt, cursor): the screen belongs to the splash and the display.
  ln -sf /dev/null "$1/etc/systemd/system/getty@tty1.service"
  # DNS servers come from DHCP through systemd-resolved; the stub file replaces the root filesystem's static one.
  ln -sf ../run/systemd/resolve/stub-resolv.conf "$1/etc/resolv.conf"
  make_read_only_ready "$1"
}

# make_read_only_ready <root directory>
# The root file system is mounted read only (fstab): whatever systemd would write to it at boot is done here.
make_read_only_ready() {
  # The service users: systemd-sysusers would write /etc/passwd at the first boot. The armhf binary runs
  # through the container's qemu-user, as for mmdebstrap.
  chroot "$1" /usr/bin/systemd-sysusers
  # Marks /etc and /var as up to date, so the units with ConditionNeedsUpdate= (hwdb, sysusers, ldconfig) do not
  # try to rebuild files on the read-only root at every boot.
  touch "$1/etc/.updated" "$1/var/.updated"
  # Empty: systemd makes a new machine id in memory at every boot, without first-boot setup.
  : > "$1/etc/machine-id"
  # Units that would write to the read-only root: package updates, the random seed file (the board has a
  # hardware random number generator), networkd's lease store (the leases stay in /run) and the saved radio
  # switch state (the board has no radio switch; the unit fails on its state directory in /var/lib), the daily
  # dpkg database backup (/var/backups) and the login manager (no seats or user sessions; it starts once
  # systemd-resolved brings in D-Bus and then fails on its state directory in /var/lib).
  for unit in apt-daily.timer apt-daily-upgrade.timer systemd-random-seed.service \
      systemd-networkd-persistent-storage.service systemd-rfkill.service systemd-rfkill.socket \
      dpkg-db-backup.timer dpkg-db-backup.service systemd-logind.service; do
    ln -sf /dev/null "$1/etc/systemd/system/$unit"
  done
  # Mount points of the data partition and of the directories bound from it (fstab).
  install -d -m 755 "$1/data" "$1/var/lib/hosepipe" "$1/var/lib/hosepipe-splash" "$1/var/lib/systemd/timesync"
  rm -rf "$1/var/log/journal"
}
