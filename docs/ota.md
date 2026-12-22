# Updates over the network (A/B)

<!-- The sections below "Contract" are written by the units that implement it. -->

## Contract

Everything in this section is fixed: the image build, the boot script, the device service, `scripts/ota.sh` and
the display rely on it. Change it only here and in all of them at once.

### The microSD card

| Partition | Label | Size | Content |
|---|---|---|---|
| 1 | `RMBOOT` (FAT32) | 128 MB | `uEnv.txt`, `splash.raw`, `SLOT.TXT`, and one directory per slot: `a/` and `b/`, each with `zImage`, `uInitrd`, `am335x-rainmachine.dtb` |
| 2 | `rmroot` (ext4) | 1000 MB | system A, mounted read only |
| 3 | `rmdata` (ext4) | 128 MB | the data, shared by both systems (unchanged from the single-system card) |
| 4 | `rmroot` (ext4) | 1000 MB | system B, mounted read only |

The disk id stays `0x52414d31`, so the partitions are `PARTUUID=52414d31-02`, `-03` and `-04`. A new image
writes the same system to both slots and boots slot `a`. Both root partitions carry the label `rmroot`, so one
root file system image fits either slot.

### `SLOT.TXT` on the FAT partition

Plain text, one `name=value` per line, ending in `\n`; U-Boot may leave NUL bytes after the last line (its
`env export` writes them), and every reader ignores them.

- `slot=a` or `slot=b`: the system to boot. A missing or unreadable file means `a`.
- `try=a` or `try=b` (optional): boot this system once. Before it boots it, U-Boot rewrites the file to
  `slot=<slot>` alone, so any failure of the tried system (a hang caught by the watchdog, a power cut, a crash)
  boots `slot` again.

Writers: U-Boot (the rewrite above), `hosepipe-ota` on the device (confirms a tried system by writing
`slot=<booted>`), and `hosepipe.ota apply` (writes `slot=<active>` and `try=<other>` before the reboot). Linux writes
it as a new file `SLOT.NEW` followed by a rename.

### Kernel command line

`boot/uEnv.txt` sets `root=PARTUUID=52414d31-02 hosepipe.slot=a` or `root=PARTUUID=52414d31-04 hosepipe.slot=b`,
`ro`, `panic=10`, and `omap_wdt.early_enable=1 omap_wdt.timer_margin=120`. `service/hosepipe/release.py` reads
the slot (`booted_slot`).

### Files on the device

- `/etc/hosepipe-release`: one line, `git describe --tags --dirty` of the tree the system was built or deployed
  from (`release.RELEASE_FILE`). The image build and `scripts/deploy.sh` write it.
- `/data/ota/` (root, 0700) on the data partition:
  - `pending`: written by `hosepipe.ota apply` before the reboot into a tried system: `from=<slot>`, `to=<slot>`,
    `version=<release>`, one per line.
  - `hosepipe.db.before-update`: a copy of `/var/lib/hosepipe/hosepipe.db` made by `hosepipe.ota apply` (with the
    irrigation daemon stopped) before the reboot.
  - `result`: written by `hosepipe-ota` when it settles a pending update: `confirmed <release>` or
    `rolled-back <release>` (the release that was tried), one line.

### Units on the device

- `hosepipe-ota-rollback.service` (oneshot, `Before=hosepipe-irrigationd.service`): when `pending` names
  `from=<booted slot>`, the tried system failed: it puts `hosepipe.db.before-update` back, writes `result`
  and removes `pending`.
- `hosepipe-ota-confirm.service` (oneshot, after the Hosepipe services have run for a while): when `pending`
  names `to=<booted slot>`, it writes `slot=<booted>` to `SLOT.TXT`, writes `result`, removes `pending` and
  the database copy.
- Both run `python3 -m hosepipe.ota rollback` and `python3 -m hosepipe.ota confirm`.

### Staging and installing an update (installed only after someone confirms it)

`scripts/ota.sh` only stages: the old system keeps running, watering included, until someone installs the update
on the display or in Home Assistant.

1. `scripts/ota.sh` streams `root.img.gz` into `python3 -m hosepipe.ota write <slot> <root.img sha256> <release>`
   on the device. It decompresses into the inactive slot's partition, hashes while it writes, and updates the
   status every second (phase `writing`, percent, seconds left). A wrong hash ends in exit 1 and phase `idle`.
2. `scripts/ota.sh` uploads the boot files and their `SHA256SUMS` lines into `/run/hosepipe-ota/incoming/`
   (root 0700, in memory), then runs `python3 -m hosepipe.ota stage <slot> <release>`: it checks the boot files
   against the sums, copies them into `<slot>/` on the FAT partition (temporary names, then renames), empties
   `incoming`, writes `/data/ota/staged` (`to=<slot>`, `version=<release>`, root 0600) and sets phase `staged`.
   Only the device writes the FAT partition. A staged update survives a reboot.
3. Installing: the display or the bridge creates `/run/hosepipe-ota/request/apply`. The path unit
   `hosepipe-ota-apply.path` starts `hosepipe-ota-apply.service` (root): `python3 -m hosepipe.ota apply` removes the
   request, refuses while a zone waters (phase stays `staged`, message `watering`) or when nothing is staged
   (phase `idle`, message `nothing-staged`), and otherwise sets phase `applying`, stops the irrigation daemon, copies the database
   (`hosepipe.db.before-update`), writes `pending` (`from`, `to`, `version`), writes `SLOT.TXT` with
   `slot=<active>` and `try=<staged slot>`, removes `staged` and reboots (`systemctl start --no-block reboot.target`).
4. From here the trial, confirm and rollback above apply. The status shows `verifying` (with the seconds until
   the confirm check) on the tried system, then `confirmed`, or `rolled-back` on the old one.

### Rules every device command keeps

- `write`, `stage`, `apply`, `confirm` and `rollback` hold an exclusive lock (`flock` on
  `/run/hosepipe-ota/lock`), so a staging and an install never overlap.
- `write` and `stage` refuse the booted slot and refuse while `pending` exists (a trial runs: the inactive slot
  is the fallback). `write` removes a `staged` record that names its slot before it writes the first byte, so a
  half-written slot is never offered.
- `confirm` commits a trial only when the four services are active AND the irrigation daemon answers its API
  with `store_failed` false and `close_pending` false. If writing `SLOT.TXT` fails (after a retry), the trial
  counts as unhealthy: the device reboots into the old slot.
- `rollback` puts the database copy back with a rename (the copy and the database are on the data partition), so
  it needs no free space.
- `hosepipe-ota-apply.service` starts the irrigation daemon again when `apply` ends without a reboot
  (`ExecStopPost`), also when `apply` itself is killed, with `--job-mode=fail`, so it can never cancel the
  reboot that apply requested.
- A request path that is not a regular file (a directory, a link) is removed and refused.
- U-Boot switches to the tried slot only after it wrote `slot=<old>` and read `SLOT.TXT` back without a `try`
  line; otherwise it boots the old slot.
- A boot that does not reach multi-user.target within 10 minutes reboots
  (overlay/etc/systemd/system/multi-user.target.d/boot-timeout.conf): a trial that stalls with systemd alive falls back too.

### Known limit

`SLOT.TXT` sits in the FAT root directory next to `uEnv.txt`. A power cut in the milliseconds while U-Boot or
`confirm` rewrites it could, on a card that tears a sector, damage that directory; the card would then need to
be rewritten. Both writes happen once per update.

### The status file

`/run/hosepipe-ota/status.json` (`hosepipe.update_status`: `render_status`, `parse_status`), written only by
`hosepipe.ota` as root through a temporary file and a rename. It is in memory, so at every boot the rollback
command (`hosepipe-ota-rollback.service`) writes it first: `rolled-back` after a rollback; `verifying` when
`pending` names the booted slot; `staged` when `/data/ota/staged` exists; otherwise `idle`. The confirm command
writes `confirmed` (or, with failed services, `rolled-back` is written by the next boot).

The request directory `/run/hosepipe-ota/request` is `root:hosepipe-update` 0770; the users `hosepipe-display`
and `hosepipe-mqtt` are members of the group `hosepipe-update`, so they can ask for an install and nothing more.

## Update a running device

One command on the computer updates the device over the network:

    HOSEPIPE_HOST=root@<device address> HOSEPIPE_SSH_KEYS_DIRECTORY=<keys directory> \
      HOSEPIPE_OTA_DIRECTORY=<update directory> scripts/ota.sh

The keys directory is the one `scripts/deploy.sh` uses. The update directory comes from the image build and holds
`root.img.gz`, `zImage`, `uInitrd`, `am335x-rainmachine.dtb`, `release` and `SHA256SUMS`. The sums name the
uncompressed `root.img` (1000 MB) and the three boot files.

The script runs these steps and prints a `==` heading for each:

1. It checks the files. The three boot files must match `SHA256SUMS`. `root.img` exists only compressed, so its
   hash is read from the sums and checked on the device later.
2. It reads `hosepipe.slot=` from the device's `/proc/cmdline`. It refuses when the slot is missing (see "First
   switch"), when `/data/ota/pending` exists (an update is unfinished), or when the other partition is mounted.
   The target is the other slot: `/dev/mmcblk0p2` for `a`, `/dev/mmcblk0p4` for `b`. The script never writes the
   partition of the running system.
3. It streams `root.img.gz` over SSH into `gzip -dc | dd` on the target partition and prints the bytes sent. Then
   the device computes the sha256 of the first 1000 MiB of the partition. A different hash stops the script
   with exit 1. `SLOT.TXT` is not touched at that point, so the device keeps booting as before.
4. It mounts the FAT partition at `/run/hosepipe-ota/boot`, copies the three boot files into the target's
   directory under temporary names, checks their sha256 on the device and renames them.
5. It stops `hosepipe-irrigationd`, copies the database with SQLite's online backup to
   `/data/ota/hosepipe.db.before-update`, deletes an old `result` and writes `/data/ota/pending`.
6. It writes `SLOT.NEW` with `slot=<active>` and `try=<target>`, syncs, renames it to `SLOT.TXT`, syncs and
   unmounts.
7. It reboots with `systemctl start --no-block reboot.target` (a plain `systemctl reboot` hangs on this device).
8. It waits up to 5 minutes for SSH, then up to 6 minutes until `pending` is gone. It reads `result`, the booted
   slot and `/etc/hosepipe-release` and prints one last line:
   - `UPDATED: running <release> on slot <x>` (exit 0): the result is `confirmed` and the new slot booted.
   - `FELL BACK: ...` (exit 1): the device went back to the old system and its result says `rolled-back`.
   - `NOT SETTLED: ...` (exit 1): anything else; the line says what was found.

If a step fails before the reboot, the script undoes what it changed on the device: it removes `pending`, puts
`SLOT.TXT` back to `slot=<active>`, unmounts the FAT partition and starts the irrigation daemon again. The
irrigation daemon is stopped from step 5 until the reboot, so run the update when no watering is due.

### When something goes wrong

- **The new system hangs or crashes while booting:** the watchdog resets the device. U-Boot had already rewritten
  `SLOT.TXT` to `slot=<old>`, so the next boot is the old system. Its rollback unit puts the database copy back,
  writes `rolled-back <release>` to `result` and removes `pending`.
- **Power is cut at any time:** before step 6 finishes, `SLOT.TXT` still names the old system and the card boots
  it. A leftover `pending` then names `from=<booted slot>`, and the rollback unit clears it. After step 6 the
  rule above applies: one trial, then the old system.
- **The new system boots but its services are unhealthy:** the confirm unit does not run, or fails to confirm.
  The trial ends at the next reboot or watchdog reset with the old system. The script reports `NOT SETTLED`
  after 6 minutes. Check `/data/ota/pending` and `journalctl` on the device.
- **The checksum of the written partition is wrong:** the script stops at step 3. Nothing was switched. Run it
  again; the partition is rewritten in full.
- **The device does not answer after 5 minutes:** the script reports `NOT SETTLED`. Look at the display. The
  device either boots the old system by itself after the watchdog resets it, or needs a power cycle.

### Roll back by hand

To go back to the other system after a confirmed update, write the old slot into `SLOT.TXT` on the FAT partition
and reboot:

    mount -t vfat /dev/mmcblk0p1 /mnt
    printf 'slot=<x>\n' > /mnt/SLOT.NEW && sync && mv /mnt/SLOT.NEW /mnt/SLOT.TXT && sync
    umount /mnt
    systemctl start --no-block reboot.target

The old system must still hold a complete system: it does until the next update overwrites it. The database
keeps the changes made since the update, and the older system must be able to read it.

### First switch

A card built before A/B has one root partition, no `hosepipe.slot=` on its command line and a 64 MB boot
partition. `scripts/ota.sh` refuses it. Flash a new image (`scripts/build-image.sh`) once, as in the README.
The settings in the old card's data partition are not carried over: note the Wi-Fi and Home Assistant settings
first. From then on, updates run over the network.
