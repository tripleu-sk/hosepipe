# Architecture

How the daemons of Hosepipe talk to each other, and which safety rules the code enforces.
Terms: a *zone* is one valve output. A *program* is a schedule that waters zones. A *socket* is a Unix
domain socket, a file used for local communication.

## Sockets, users and groups

| Service | Runs as | Socket (owner:group, mode) | Who may connect |
|---|---|---|---|
| `hosepipe-valved` | root, group `hosepipe-valves` | `/run/hosepipe-valves/valved.sock` (root:hosepipe-valves, 0660) in a 0750 directory | members of `hosepipe-valves`: only user `hosepipe` |
| `hosepipe-irrigationd` | user `hosepipe`, group `hosepipe`, plus `hosepipe-valves` | `/run/hosepipe/irrigationd.sock` (hosepipe:hosepipe, 0660) | members of `hosepipe`: users `hosepipe`, `hosepipe-mqtt` and `hosepipe-display` |
| `hosepipe-system` | root, group `hosepipe-system` | `/run/hosepipe-system/system.sock` (root:hosepipe-system, 0660) in a 0750 directory | members of `hosepipe-system`: only user `hosepipe-display`; the daemon also checks the peer's uid (root or `hosepipe-display`) |
| `hosepipe-display` | user `hosepipe-display`, group `hosepipe-display`, plus `hosepipe`, `video` and `input` | none (it is a client) | needs the API socket through the group `hosepipe`, `/dev/fb0` and the touch device |
| `hosepipe-mqtt` | user `hosepipe-mqtt`, group `hosepipe-mqtt`, plus `hosepipe` | none (it is a client) | needs `/etc/hosepipe/mqtt.toml` (root:hosepipe-mqtt, 0640) |

The users and groups come from `overlay/usr/lib/sysusers.d/hosepipe.conf`; the image build creates them, because
the root file system is read only on the device. The database lives in `/var/lib/hosepipe` (0700, user
`hosepipe`); the database file and its `-wal` and `-shm` files are 0600. Only the irrigation daemon reads it: the
group `hosepipe` grants the API socket, not the database. The service code is in `/opt/hosepipe/service`, owned by
root and not writable by any service user.

## Storage on the microSD card

The card has four partitions and two systems, A and B (`scripts/image.sh`, `overlay/etc/fstab`,
`docs/ota.md`):

- `RMBOOT` (FAT, 128 MB): splash, `uEnv.txt` for the boot loader, `SLOT.TXT` (which system boots) and one
  directory per system, `a/` and `b/`, each with kernel, initramfs and device tree.
- `rmroot` (ext4, 1000 MB) twice, partition 2 (system A) and partition 4 (system B): the system and the service
  code, mounted **read only**. A power cut cannot damage what nothing writes. `scripts/deploy.sh` makes the
  running one writable for a deploy and read only again at the end. `scripts/ota.sh` stages a new system
  in the other one over the network (the boot files go to the device, which copies them to the FAT partition itself); the display or Home Assistant installs it.
- `rmdata` (ext4, 128 MB) at `/data`: what must survive a reboot, bound into place by fstab: the database
  (`/var/lib/hosepipe`), the boot bar's blocks and last running time (`/var/lib/hosepipe-splash`), the Wi-Fi
  configuration (`/etc/wpa_supplicant`), the clock's last known time (`/var/lib/systemd/timesync`) and the SSH
  host keys (`/data/etc/ssh`, made at the first boot), and the Home Assistant settings (`/etc/hosepipe`, below).

**Update units.** Three units on the system run the update steps as root (`python3 -m hosepipe.ota`, `docs/ota.md`).
`hosepipe-ota-rollback.service` runs at every boot before the irrigation daemon: it puts the database copy back
after a failed trial and writes the status file. `hosepipe-ota-confirm.service` confirms a tried system once its
services have run for a while. `hosepipe-ota-apply.path` watches `/run/hosepipe-ota/request/apply` and starts
`hosepipe-ota-apply.service`, which installs a staged update unless a zone is watering. The display and the MQTT
bridge may only create that request file; they are members of the group `hosepipe-update` for it.

**The status file.** `/run/hosepipe-ota/status.json` lives in memory, so progress written every second does not
wear the card. Only `hosepipe.ota` writes it, as root. The display and the bridge read it through
`hosepipe.update_status`; at every boot the rollback unit writes it again from what is on the data partition.

`/etc/hosepipe` holds the MQTT bridge's settings (`mqtt.toml`) and the pinned broker certificate
(`broker-certificate.pem`). The display changes them, and the root is read only, so the directory is a bind of
`/data/hosepipe-mqtt`. Its mode is 2750, owner root, group `hosepipe-mqtt` (`overlay/usr/lib/tmpfiles.d/hosepipe.conf`).
The set-group-id bit gives every file the root system helper writes there the bridge's group, because the helper
cannot change owners. Only that group may read the directory, because `mqtt.toml` holds the broker password.

**Home Assistant link.** The broker URL is `mqtts://` (TLS) or `mqtt://`. With `mqtts://` the broker's certificate
is checked against the system store, or against a pinned certificate: the display shows the certificate's
fingerprint and pins it only after the user confirms it. The bridge writes how the link is doing to
`/run/hosepipe-mqtt/status.json`, and the system helper reads that file for the display.

The journal, `/var/log` and `/var/tmp` are in memory and lost at a reboot. The machine id is new at every boot,
so the DHCP client identifies itself by its MAC address.

The valve socket has a group of its own on purpose: everything that needs the API socket (the bridge, the display, later
the web page) must not reach the valves directly, past the checks of the irrigation daemon.

## Safety rules the code enforces

- **The valve daemon owns the deadline.** Every open request carries a duration. The daemon closes the zone
  itself when it runs out, even if the irrigation daemon is gone. The duration is capped at 60 minutes.
- **Fail closed.** If opening a zone fails, all outputs are closed. When the valve daemon starts, all valves
  are closed. A hung daemon is restarted by the systemd watchdog, which closes them again.
- **Claim before open.** A scheduled start is recorded as claimed in the database before any valve opens.
  A start that cannot be claimed does not run, and a restart cannot water the same start twice.
- **One zone at a time.** The valve daemon has one current run; opening a zone replaces it. A scheduled
  program never interrupts what runs: it queues behind it.
- **The valve daemon has no configuration file.** Its duration cap comes from the shared contract (60 minutes),
  the same limit the irrigation daemon checks; the cap in the daemon is a last line of defence.
- **Close is retried and always obeyed.** A close that failed is owed. The irrigation daemon sends it again
  every 5 seconds until the valve daemon accepts it. The valve daemon executes every close, even one whose id
  it has seen: closing is always safe, and a late duplicate that arrives after a newer open must not leave that
  run open.
- **Retried opens are safe.** Every request has an id. A retried open with the same id gets the earlier reply
  and acts once; the same id with a different request is refused.
- **No client starves the deadlines.** The socket servers answer at most one line per client in each loop round
  and run their tick (which closes expired zones) between rounds, so clients with many buffered lines cannot
  hold it off.
- **Weather sources.** Each source keeps its own reading: the irrigation daemon fetches `internet` itself, and
  that name is reserved (the API refuses it); API clients write `station` by default (the MQTT bridge forwards
  Home Assistant's sensors as one). A usable station reading wins over the internet one. The two well-known
  sources are always admitted; at most 8 other names are kept. A reading measured more than a minute after the
  daemon's clock is refused, from the API and from the weather service alike. Ages are measured between UTC
  instants, so the repeated hour of a fall-back night does not confuse them.
- **Weather windows.** Open-Meteo's hourly precipitation stamped t is the rain of the hour before it, (t - 1 h, t].
  Rain in the last 24 hours sums the stamps in (now - 24 h, now]; forecast rain those in (now, now + 24 h].
- **Starts are rate-limited.** The API refuses a `start_zone`, a `run_program` or a `skip_step` that opens the
  next zone when it comes less than 2 seconds after the last accepted one, so no client can switch valves many
  times a second. A stop (and a skip of the last step, which only stops) is never limited.
- **One time zone.** The core owns the device zone; status and history use it. Saving settings switches the
  core first and saves the zone last; if saving fails, the core is switched back.
- **Weather rules.** A program starts with a dose in percent (40 to 130). Frost (at or below the program's limit),
  rain in the last 24 hours or forecast rain (at or above the program's thresholds) skip the start. Near the thresholds the dose is reduced; a
  hot day (28 degrees Celsius or more) adds 20 percent. Weather older than 3 hours, incomplete or implausible
  (negative rain) counts as unknown.
- **Without network.** Programs run on time with the full dose: unknown weather never skips watering. The
  weather is fetched again when a network appears. A clock before 2026 has never been set (no network and
  an empty RTC, the battery-backed clock), and nothing is scheduled until it is.
- **Without database.** If the database fails, nothing starts, neither by schedule nor by hand. A stop still
  works. The service has to be restarted.
- **A valve run that cannot be recorded is closed.** The history write is part of the run.
- **The bridge logs no broker text.** A broker knows the password from the login and could send it back, so a
  refused MQTT message is logged as a fixed reason and the class of its topic only, never its payload or topic.

## Code layout

All three daemons share the line framing (`line_protocol.py`), the line server (`line_server.py`), the client
transport (`line_client.py`) and the systemd notification (`systemd_notify.py`) in `service/hosepipe/`.
The valve hardware is in `hardware/`: register lines, the valve bank, the zone controller and, not wired to
anything yet, the backlight. `display/` is the touch display, described next.

## The display process

`hosepipe-display.service` (`python3 -m hosepipe.display.app`) shows the status on the 480x272 screen and takes
touches. It is a client of the irrigation daemon like the MQTT bridge: it reads status, zones, programs, settings
and history through the API socket, and sends only the commands a tap means (start a zone, stop, skip a step,
extend, save a zone, save, delete and run a program). It never touches a valve or the database.

Screens are pure functions: `draw(canvas, data, ui, translator)` paints the whole frame from a snapshot of the
device (`DeviceData`) and the interface state (`UiState`) and returns where it may be touched (`Layout`). A touch
becomes an `Action`; the controller turns an action into a new `UiState` plus `Command`s. Because nothing in
that chain does I/O, every screen and every gesture is tested without a device and the simulator can render the
same frames.

The split between the two modules that run it: `session.py` is the testable heart (touch bytes in, commands and
frames out, with the reader, the sender, the screen and the clocks passed in as ports); `app.py` opens the real
framebuffer, finds the touch panel (it may appear late or vanish, so it is searched for again every two
seconds), builds the API client and runs the loop. The loop polls the daemon twice a second and draws only when
the state shown has changed. On exit the screen is filled black, so a frozen status never looks alive.
A screen that fails to draw is logged and skipped; the display keeps running.

The display has two partners. Irrigation commands (start a zone, stop, skip a step, extend, save a zone, save,
delete and run a program, save settings) go to the irrigation daemon through `ApiClient`. Wi-Fi and clock commands
(scan, connect, forget, set the clock) go to the system helper through `SystemClient`; `app.send_command` picks the
partner by the command's kind. The helper's Wi-Fi and clock state is read next to the daemon's: `DeviceReader` asks
it at most every 5 seconds (at once after a command to it), and a helper that is down only leaves those fields
unknown, never the device unreachable.

Slow commands (scan, connect: up to about half a minute) follow the rule "draw first, then send". The controller sets
`UiState.busy`, the session draws that frame, and only then sends; nothing can be drawn while the helper works. Touch
input queued during the wait is read and dropped afterwards, so it is not replayed as taps on a screen the user never
saw. Whatever the outcome, `busy` is cleared when the send ends.

## The system helper

`hosepipe-system.service` (`python3 -m hosepipe.system_daemon`) is the only way from the unprivileged display to
root. It does exactly four kinds of work, as six operations: look at the Wi-Fi network (`wifi_status`,
`wifi_scan`), change it (`wifi_connect`, `wifi_forget`), look at the clock (`clock_status`) and set it
(`set_clock`). The wire format is in `system_protocol.py`; the display's side is `system_client.py`.

**Who may call it.** The socket belongs to the group `hosepipe-system`, whose only member is `hosepipe-display`.
That is the first line. The second is in the daemon: on every accepted connection it reads the peer's uid
(`SO_PEERCRED`) and serves only root and `hosepipe-display`. A refused peer gets no reply, only a closed
connection, and one warning per uid per minute in the log.

**Why Wi-Fi goes through the control socket.** The daemon talks to wpa_supplicant's control interface, a Unix
datagram socket (`/run/wpa_supplicant/wlan0`), and never runs `wpa_cli`. A passphrase on a command line is
readable by every local user through `/proc`. The SSID is sent as hex and the passphrase as its 256-bit key
(PBKDF2 over the SSID, computed in the daemon), so nothing the person typed is ever placed inside quotes and no
character in it can change the command. No log line, error text or reply holds a passphrase.

**The transactional connect.** The network in use stays stored until the new one works. The daemon adds the new
network, selects it and waits up to 20 s for `COMPLETED` with an IP address (DHCP is done by systemd-networkd).
Only then does it enable the new network, save, remove the other networks and save again. On a failure it removes
the new network and selects the old one again, so a mistyped passphrase never leaves the appliance offline. A
wrong passphrase cannot be read from wpa_supplicant without attaching to its events; it is reported as
`wrong_passphrase` ("probably") when the handshake stalled or association failed repeatedly, else as `timeout`.

**One network.** The appliance keeps exactly one stored network: joining a new one forgets the old one once the new
one works. That is a decision, not an accident: there is no list of networks to manage on a 7-inch touch screen, and
a network that is no longer in range would only slow every start. Recovery from a wrong choice is on the display:
the Network page offers Change network and Disconnect, and Disconnect asks for a confirmation first, because without
a network there is no SSH and no MQTT and someone has to come to the device.

**Pacing.** A request of an operation that arrives sooner than its minimum interval after the end of the previous one
(connect and forget 3 s, scan 2 s, set_clock 0.2 s) is answered with kind `busy` and does nothing; status reads are
never limited. It protects the flash (every connect and forget rewrites the configuration) and the radio.

**The clock.** `set_clock` runs `date -u -s @<seconds>` (no shell) and is refused with kind `synchronised` while
systemd-timesyncd reports a synchronised clock: a hand-set time would be undone and would look like a clock step
to the irrigation daemon.

**One thread.** Requests are served one at a time on the loop's thread, so a request during a 20 s connect waits.
The pauses inside the Wi-Fi work ping the systemd watchdog, so a long connect is not taken for a hang.
Without a Wi-Fi stick the daemon still starts; Wi-Fi operations answer `unavailable`, the clock works.

## Hardening of the units

The units restrict file system, devices, network and address families; the reason is written next to each
line in `overlay/etc/systemd/system/hosepipe-*.service`. The valve daemon and the system helper have no network at all; the helper keeps only the capability to set the clock.
