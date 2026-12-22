# Notes (forward-looking)

## Home Assistant settings: deferred hardening
- The system helper restarts the bridge with `systemctl` through PID 1's private socket. If the helper were ever
  exploited, that socket lets root start any unit outside the helper's sandbox. Better: a `hosepipe-mqtt.path`
  unit that restarts the bridge when `/etc/hosepipe/mqtt.toml` or the pinned certificate changes, and
  `InaccessiblePaths=/run/systemd/private` for the helper. Check first that the path unit fires on `os.replace`.
- The bridge probes the broker on its main loop after every failed connect (up to 5 s, 10 s with pinning). While
  the broker is down this delays polling the irrigation daemon; rate-limit the probe (about once in 30 s).
- An expired pinned certificate (same fingerprint) shows as "certificate changed", and Trust does nothing then.
  A state of its own would say what to do.

## Open from the board tests
- On 2026-12-14 the board froze once during the zone test and two boots stopped before the root was mounted;
  ext4 recorded checksum errors on the old 2 GB card from 2009, which is retired. Cause unknown. The new 32 GB
  card (2026-12-20) booted cleanly three times, including after a power cut. Watch for another freeze.
  The two stalls on 2026-12-20 after installing v1.0.0 and v1.0.1 were not boot stalls but cancelled reboots (the
  apply unit's ExecStopPost start in replace mode), fixed in v1.0.2; the 2026-12-14 freeze on the old card stays
  unexplained. The 10-minute boot timeout stays as a safety net.

## Updates (A/B): open
- Tested on the board 2026-12-20: update A -> B confirmed, fallback from an all-zero root with the database
  restored, and a staged update installed from the display (v1.0.2). Not tested: a power cut during the trial, the
  watchdog itself on a hung kernel (a failed root ends in a panic and `panic=10` reboots first), the U-Boot
  trial read-back of `boot/uEnv.txt` from 2026-12-20 18:46 (installed by hand on the card, booted once), and
  Install from Home Assistant.
- `boot/uEnv.txt` sits on the shared FAT partition and no update rewrites it: a change to it needs a manual copy
  (backup first) or a new card.
- A web interface (the old RainMachine had one): decided 2026-12-20 to leave it for later; Home Assistant and the
  display cover the update.

## Home Assistant: open board checks

- Seen on the broker, not yet in Home Assistant itself: the six discovery topics and `hosepipe/status online`.
- A wrong password shows a clear failure on the screen and the bridge keeps retrying without a crash loop.
- A device in a separate network reaches the broker only by its IP address, so the certificate must be pinned: it
  names a host. A Let's Encrypt certificate is renewed about every 60 days, and each renewal asks for a new
  confirmation on the display. Better: an option to connect to an
  address while checking the certificate against a host name (`server_hostname`), so no pin is needed.
- A card made before the `/etc/hosepipe` bind: after the new fstab, the directory is the bind and the old
  `mqtt.toml` (if any) is copied into `/data/hosepipe-mqtt`.

## Not done from the image review

- The valve daemon's device policy is open on purpose: `DevicePolicy=closed` with `DeviceAllow=char-gpiochip rw`
  was not added yet. The board's `/proc/devices` lists `254 gpiochip` (2026-12-20), so the name is right; add
  it to `hosepipe-valved.service` and check on the board that the valves still switch.
- `hosepipe-valved.service` still has `Conflicts=rainmachined.service` and `After=rainmachined.service`. Delete
  both once no device runs the old daemon.
- The first-boot generation of SSH host keys relies on `ssh.service` not creating keys itself.
- Hardening could go further (`SystemCallFilter`, `CapabilityBoundingSet`, `ProtectKernelModules`,
  `LockPersonality`, `MemoryDenyWriteExecute`): needs measuring on the device so a unit does not break.
- `scripts/build-image.sh` reuses `rootfs.tar` as it is. After a change to the package list in
  `scripts/rootfs.sh`, rebuild the tarball first: on 2026-12-20 an image from a stale tarball had no
  `systemd-resolved`, so no DNS, no clock sync and no MQTT.
- `scripts/deploy.sh` does not install the MQTT config: the image build does (optional `mqtt.toml` in the secrets
  directory). Writing it later by hand needs `mount -o remount,rw /` first, the root is read only.

## Not wired yet

- The bezel key lights (`/sys/class/leds/{help,control,settings,back,home,water,menu}`) light at GPIO low, so the
  device tree declares them `GPIO_ACTIVE_LOW`: brightness 1 = lit. Five keys boot lit (`default-state "on"`);
  `water` boots dark and `hosepipe-valved` lights it exactly while a valve is open. The polarity change needs
  the new device tree on the card: build `build/am335x-rainmachine.dtb` with `scripts/dtb.sh` and copy it over.
  Without it the old tree still has the inverted polarity (the daemon's 1 then darkens the light).
- The Help screen (`screens/help_tips.py`) shows two or three tips for the screen below it; not yet seen on the
  board, and the setup pages have none (Help does nothing during the first-run setup).
- `service/hosepipe/hardware/backlight.py` (with its tests) is kept for the new display; no daemon uses it.
- The display process knows no backlight and no sleep: the screen stays lit and awake. `hardware/backlight.py`
  is the piece to wire in.
- `scripts/bench-display.sh` still stops a running `rainmachine-ui` service before the benchmark; drop that name
  once no device runs the old display.

## Still carries the old name (not renamed: the bootloader configuration depends on it, or it is a user's key)

- Image file `rainmachine-sd.img` (`scripts/image.sh`, `scripts/build-image.sh`).
- Partition labels `RMBOOT` and `rmroot`, the disk id `0x52414d31` and the `PARTUUID=52414d31-02` in
  `boot/uEnv.txt` and `overlay/etc/fstab`.
- Device tree files `dts/am335x-rainmachine*.dts` and `am335x-rainmachine.dtb`, loaded by `boot/uEnv.txt`.
- The build container `rm-tools:bookworm`.
- The SSH key file names `id_ed25519_rainmachine` and `known_hosts_rainmachine` expected by the scripts.

## Before an image is made public

- First-boot provisioning (Wi-Fi, SSH key) instead of baking them into the image: today every image is
  personal and must never be published.
- Re-read the licence of everything in the image (Debian packages keep their own), and of the kernel
  device tree includes used by `scripts/dtb.sh`.

## Simulator (docs/simulator.md): next steps

- Touch: once the display application exists, inject touches from the page through `uinput` with the events of
  the board's panel (`edt-ft5x06`, multitouch protocol B); the kernel module and `python3-evdev` are in the image.
- The virtual screen is 32 bits per pixel; compare with the board's format when the drawing layer is written.
- The simulated lines stop at `LineDriver`: `GpiodLineDriver`, the device tree and the wiring stay unchecked.
- `scripts/simulator_smoke.py` is run by hand; it needs Docker and half a gigabyte of `rootfs.tar`, so no CI runs it.

## Device-side verifications still open

- A smaller initramfs (MODULES=list: sdhci_omap, omap_hsmmc, ext4 and their dependencies, 9 MB instead of
  25 MB) did not boot on 2026-12-14; the logo stood still and the old uInitrd had to be copied back. The working
  boot loads exactly these modules for the SD card (lsmod), so the cause is unknown without a serial console.
  Next try: MODULES=dep, built on the device itself (dep mode looks at the running system, so it cannot be
  built in the container), keeping the old uInitrd on the boot partition as a fallback.
- Boot takes about 61 s (kernel 16.5 s, mmcblk0p2 device ready at 17.9 s, display ready at about 61 s): a candidate
  for shortening.
- `fbcon=map:9` in `boot/uEnv.txt` should keep the boot loader's logo on the screen (the console maps to a
  framebuffer that does not exist); not verified on the board.
- Valve outputs: the shift-register line roles were wrong until 2026-12-13 (zone 1 energised terminal 9). They now
  follow the vendor's `rainmachine-valves.ko`, and the device tree pulls output enable (gpio3_14) up during boot.
  Measured with a multimeter on 2026-12-13 without load (off 0.2 V, on 30 V AC): zones 1, 9 and 12 on their own
  terminals only; the output goes off when hosepipe-valved or hosepipe-irrigationd is killed and after a power
  cut, and nothing switches on while the board boots. On 2026-12-14 all twelve zones were measured the same way
  (30 s manual start, each on its own terminal only); both C terminals are the same common. Not measured:
  behaviour under a real valve's load.
- The image has no D-Bus: `systemctl reboot` and `poweroff` fail ("Failed to connect to system scope bus").
  `systemctl start reboot.target` works. Any future reboot from the display or the helper must use the latter
  or the image must gain `dbus`.
- The panel is a TN type: seen from above, dark tones turn blue and fade (measured on video 2026-12-13). The dark
  theme was not adjusted for it; check the colours where the device will hang before tuning the theme.
- Screen flicker on the board (2026-12-13): fixed by the second frame buffer in `boot/uEnv.txt`, backlight PWM at
  1000 Hz, no kernel log on the screen and a 75 Hz refresh (pixel clock 12 MHz). By eye one-pixel lines now hardly
  flicker; a phone camera still shows it. 12 MHz is a guess at the panel's upper limit (its type is unknown):
  watch for a picture that breaks up when it is warm or cold outdoors, and go back to 62 Hz (`0x505`) then.
- The display ran on the board under its sandboxed unit on 2026-12-13 (framebuffer, touch device, API socket,
  first-run setup; a frame takes 20 to 40 ms to draw and 22 ms to show). Not checked there: whether the
  `vtconsole` unbinding in `ExecStartPre` matched this kernel's console names (no console text was reported
  over the frames).
- The bezel key zones (`BEZEL_KEY_ZONES`, `service/hosepipe/display/touch_input.py`) come from one tap per key
  on the board; the screen's touch calibration is still the vendor system's and not re-measured.
- A draw error is logged with its traceback once per distinct error text (again when the text changes or a draw
  succeeds in between) and the screen keeps its last frame; the unit is not restarted. Missing fonts are the
  exception: they stop the process at start (exit code 1, one log line). Decide whether another permanently
  failing screen should make the unit fail instead.

- The display unit's membership in `hosepipe-system` taking effect (the display opens the helper's socket at its
  first Wi-Fi or clock read; before that, "the helper does not answer" is logged once and the screens say unknown).
- The display unit's 90 s watchdog (`WatchdogSec=90`) against a connect of up to 30 s: the loop sends no ping
  while a slow command is sent (the client waits up to 30 s). Check on the board that a real connect, and a scan
  right after it, do not restart the display.
- All units on a real systemd (`systemd-analyze verify`, `systemd-analyze security`): this review had no
  systemd and no Docker, so the units and `image.sh` were only syntax-read.
- Opening and closing real valves through `/dev/gpiochip*` under `ProtectSystem=strict`, `PrivateNetwork=yes`
  and `ProtectKernelTunables=yes`.
- GPIO device policy (see above).
- `hosepipe-mqtt.service`: `TemporaryFileSystem=/var/tmp` together with `PrivateTmp=yes` (the bridge must start,
  and its `/var/tmp` must be a tmpfs); check that tmpfs pages written by the bridge count against its `MemoryMax`.
- `hosepipe-valved.service`: `After=rainmachined.service` next to `Conflicts=` on a device that still has the
  old daemon (the old daemon has stopped before the new one initialises the outputs).
- On a device deployed before this round: `systemd-sysusers` does not change an existing user, so the home of
  `hosepipe` stays `/var/lib/hosepipe` until it is changed by hand (`usermod -d / hosepipe`). The database
  file keeps its old mode 0640; the state directory, now 0700, closes it to the group. Check both, and that
  systemd applies `StateDirectoryMode=0700` to the existing directory.
- `AllowUsers root` in `sshd_config.d/10-keys-only.conf` reaches a device only with a new image; `deploy.sh`
  does not install the SSH configuration.
- The watchdog: kill the daemons' loops and see that the valves close and the unit restarts.
- The RTC: the clock after a power loss without a network (the core schedules nothing before 2026).
- First boot of a fresh image: host keys generated before `ssh.service`, `systemd-resolved` taking DNS from
  DHCP, `/etc/resolv.conf` stub link, users from `sysusers.d` present before the units start.

## System helper (hosepipe-system): not verified without the board

- The real wpa_supplicant: the reply formats (`STATUS`, `SCAN_RESULTS`, `LIST_NETWORKS`, `SIGNAL_POLL`), the
  `FAIL-BUSY` answer, large scan results in one datagram, and that a raw 64-digit `psk` is accepted.
- DHCP timing: the 20 s wait for `COMPLETED` plus an address is a guess; measure it on the home network.
- `SAVE_CONFIG` with the image's configuration file (`update_config=1`, written by `scripts/wifi_config.py`).
  An image built before this change has `update_config=0` and cannot save a network chosen on the display.
- The peer check under systemd (`SO_PEERCRED`, uid of `hosepipe-display`), the group `hosepipe-system` reaching
  the display (it is in `sysusers.d`; the display unit lists its groups with `SupplementaryGroups=`: add
  `hosepipe-system` there if the group is not picked up from `/etc/group`), and `systemd-analyze verify` of the
  unit, in particular `CapabilityBoundingSet=CAP_SYS_TIME` with `PrivateNetwork=yes` and `ProtectSystem=strict`.
- After the first connect on the board check the saved config stays root-only: `stat -c '%a %U' /etc/wpa_supplicant/wpa_supplicant-wlan0.conf`
  must print `600 root` (and `700 root` for the directory). `deploy.sh` changes the directory mode at once, but the
  new `UMask=0077` drop-in of `wpa_supplicant@wlan0` applies only after that service restarts.
- Add `SystemCallFilter=@system-service` for `hosepipe-system` on the board: it could not be tried without systemd, and
  `date -s` needs `@clock` (`SystemCallFilter=@system-service @clock`); check with `systemd-analyze security` and a
  real `set_clock`. `ProtectClock=yes` stays out, the daemon sets the clock.
- A heuristic tells `wrong_passphrase` from `timeout`: check it with a really wrong passphrase and a weak signal.

## System helper: not done

- No write to a hardware clock: the image has no `hwclock`, so a time set on the display does not survive a power
  cut on a board whose RTC would keep it.
- No hidden networks, no enterprise Wi-Fi (802.1X), no WPA3-only (SAE) networks (the key is a WPA-PSK key).
- The time zone stays an application setting of the irrigation daemon, not a system one.
- A network is checked against the last scan before an attempt: a never-scanned appliance (empty results) just tries.

## Open after the final verification (2026-12-10)

- A failed `save_settings` that had already switched the core's time zone switches it back, but the start
  guards cleared by the switch stay cleared. No more powerful than a successful zone change by the same
  caller; restore them or clear them only after the save succeeded.
- `save_settings` writes latitude and longitude as two separate transactions: a failure between them
  leaves a mixed pair until the request is repeated. Save both in one transaction.
- The MQTT bridge drops the second of two zone starts that arrive within the API's 2-second start limit;
  the switch in Home Assistant snaps back, but the person gets no message. Queue the second start in the
  bridge or shorten the limit after trying it on real valves.
- The test suite is run on the developer's Python (3.15); the device has Python 3.13. Run the suite on
  3.13 in CI (one test depended on the JSON parser of 3.14+ and was fixed).

## Known limits from the reviews (2026-12-10)

- The start guard is checked when a scheduled start is queued, not when its first valve opens. With many hours
  of queued work and repeated clock steps, a program can start more often than twice in 24 hours. Fix: enforce
  the guard when the first valve of the start opens.
- The guard interval is a flat 12 hours. It is not derived from the program's schedule.
- The MQTT bridge must trust the broker's RETAIN and DUP flags. A hostile broker can replay an old command as
  fresh. Only TLS and the broker's access control protect against that; end-to-end signing of commands would
  be needed to close it.
- The API socket gives every client every operation, so a compromised bridge can edit programs. Per-client
  permissions (by peer credentials) or a restricted socket for the bridge are needed before the phone page
  exists.
- A broker password with `tls = false` is only warned about, not refused.
- Station weather over MQTT can be replayed: the bridge uses the arrival time as the measurement time.
- Translation files have no size bounds.
- The total deadline of the weather fetch covers the body only; the response headers are not under it.
- A time zone change does not check the previous local date for repeated starts inside the grace window.
- `Store.programs()` reads two tables without one snapshot. This is harmless while the irrigation daemon is the
  database's only writer.
