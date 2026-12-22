# Simulator

The simulator runs the whole appliance without the board: the device's root file system and kernel boot in
QEMU, systemd starts the real units, and a web page shows the valve outputs and drives the device.

## Running it

It needs Docker and the tools image (`docker build -t rm-tools:bookworm -f scripts/tools-image.Dockerfile scripts`),
and `rootfs.tar` in the build directory (`scripts/rootfs.sh`, the same one the microSD image is made from).

```sh
HOSEPIPE_BUILD_DIRECTORY=<build directory> scripts/simulator.sh
```

Then open `http://localhost:8080` (another port: `HOSEPIPE_SIMULATOR_PORT=<port>`). The page answers about
half a minute after the start. Every start builds fresh disks from `rootfs.tar` and the working tree (a read-only root
disk and a data disk, as on the card), so the simulator runs the current code and starts like a new device: an
empty database, no zone marked as used.
Mark a zone as used on the page before starting it. Stop with Ctrl-C or `docker stop hosepipe-simulator`.

A second simulator beside a running one, for example for a test run while someone uses the first, needs its
own name and port: `HOSEPIPE_SIMULATOR_NAME=<name> HOSEPIPE_SIMULATOR_PORT=<port>`. Each name has its own disk
in the build directory.

The guest reaches the network through QEMU's user-mode network, as the device reaches it through Wi-Fi: the
weather is fetched from the internet once a location is set, and the clock is synchronised. This is no
boundary: software in the guest can reach whatever the container can.

The port is published on the loopback address only. The page can reset and reconfigure the guest, so do not
publish it wider.

`scripts/simulator_smoke.py [http://localhost:<port>]` checks a running simulator end to end in about five
minutes: manual watering, a crash of each daemon while a zone waters, a power cut, a scheduled start, and a wall
clock stepped a day ahead. It also checks that the system helper answers through the pretend supplicant (`GET
/api/helper`) without connecting to any network. It expects a freshly started simulator.

## What is real and what is simulated

| Part | In the simulator |
|---|---|
| Kernel, systemd, units and their sandboxing, users, sockets, database | real, the same files as on the device |
| `hosepipe-irrigationd`, its API, the schedule, weather rules, history | real |
| `hosepipe-valved`: protocol, deadlines, zone controller, valve bank, bit-banging | real |
| `hosepipe-display`, the display application: screens, touch handling | real; it draws on the virtual framebuffer below |
| The five GPIO lines and the two 74HC595 shift registers | simulated (`hosepipe.simulator.shift_registers`) |
| Screen | a virtual 480 x 272 framebuffer (`/dev/fb0`) |
| Touch panel and the five bezel keys | a virtual evdev device (`uinput`) that sends the events of the board's edt-ft5x06 controller and, for the keys, `EV_KEY` events with the codes of `BEZEL_KEY_CODES` (the board sends no key codes: its keys are touch points right of the screen, decoded by `BEZEL_KEY_ZONES`, which the simulator does not exercise); the page drives it with the mouse |
| `hosepipe-system`, the root helper for Wi-Fi and the clock: its unit, sandbox, the transactional connect | real |
| `wpa_supplicant` and the Wi-Fi in the air | simulated (`hosepipe.simulator.fake_wifi`), see "The pretend Wi-Fi" |
| Backlight, real-time clock chip | not present |
| SSH | masked: the simulator has no keys to let anyone in |

So the simulator cannot show a fault in `hardware/gpio_lines.py::GpiodLineDriver`, in the device tree or in
the wiring. Those are checked on the board.

## Parts

- `hosepipe.simulator.shift_registers` - a `LineDriver` that models the register pair from the levels of the
  five lines, as the chips would see them.
- `hosepipe.simulator.valved` - the valve daemon started with that driver instead of libgpiod. It writes
  every change of the outputs to the board file (`hosepipe.simulator.board_state`).
- `hosepipe.simulator.web` - the web server inside the guest (root, port 8080). It reads the board file, talks
  to the irrigation daemon through `hosepipe.api_client.ApiClient` like any other client, and runs the few
  system commands behind the fault buttons (`hosepipe.simulator.device_control`).
- `hosepipe.simulator.touch_panel` - the virtual touch panel: builds the raw-coordinate events of a touch
  (the inverse of `hosepipe.display.touch_input.Calibration`) and writes them to a `uinput` device named
  `Hosepipe simulated edt-ft5x06 touch`, which `find_touch_device` finds. The device is created when the web
  server starts, so the display application finds it before the first click. A guest without `/dev/uinput` still
  serves the page: the start logs a warning, and the first `touch` action tries again and answers 500 until the
  `uinput` module is loaded (`simulator/overlay/etc/modules-load.d/simulator.conf`).
- `hosepipe.simulator.fake_wifi` - the pretend wpa_supplicant (unit `hosepipe-fake-wifi`), see below.
- `hosepipe/simulator/page.html` - the page. It draws the whole device: the screen between the two columns of
  touch keys (Help, Zones, Settings on the left; Back, Home on the right). A click or drag on the screen becomes
  `touch` actions, a click on a key a `key` action. Frames arrive through `GET /display/next`; the Zones key glows
  while a zone waters. A device wider than its card is scaled down.

## HTTP interface of the web server

Every reply is JSON in UTF-8 unless stated. The server answers only requests whose `Host` header names
`localhost`, `127.0.0.1` or `[::1]` (any port); a `POST` must carry `Content-Type: application/json`, and its
`Origin` header, when present, must name the same host and port as `Host`. Anything else gets 403. A body
over 65536 bytes gets 413.

### `GET /`

The page (`text/html`).

### `GET /api/state`

```json
{
  "board": {
    "available": true,
    "outputs_enabled": true,
    "latched": 8192,
    "energised_bits": [13],
    "energised_zones": [3],
    "energised_unwired_bits": []
  },
  "daemon": {
    "reachable": true,
    "error": null,
    "status": {},
    "zones": [],
    "programs": [],
    "settings": {}
  },
  "units": {"hosepipe-valved": "active", "hosepipe-irrigationd": "active", "hosepipe-display": "active",
            "hosepipe-system": "active", "hosepipe-fake-wifi": "active"},
  "clock": {"now": "2026-12-10T12:00:00+00:00", "synchronised_by_network": true},
  "network": {"up": true}
}
```

- `board.available` is false while the board file is missing or unreadable (the valve daemon is down); the
  other `board` fields are then `false`, `0` and empty lists.
- `daemon.status`, `zones`, `programs` and `settings` are the results of the API operations of the same
  names, as JSON exactly as the API sends them (`api_codec.zone_to_json`, `program_to_json`; `status` and
  `settings` are already JSON). When the daemon cannot be reached, `reachable` is false, `error` holds one
  line of text and the four fields are `null`.
- `units` holds what `systemctl is-active` prints for each unit.
- `clock.synchronised_by_network` is true while `systemd-timesyncd` is active.

### `GET /api/wifi`

The pretend Wi-Fi, for the page's "Wi-Fi (pretend)" card. The server asks the pretend supplicant `STATUS` through
its control socket (the way the system helper does) and adds the networks in the air:

```json
{"available": true, "error": null, "wpa_state": "COMPLETED", "connected_ssid": "Garden",
 "networks": [{"ssid": "Garden", "signal_dbm": -52, "secured": true, "passphrase": "hosepipe1"}]}
```

`connected_ssid` is null unless `wpa_state` is `COMPLETED`. `passphrase` is null for the open network and for the
secured one nobody can join. When the supplicant does not answer, `available` is false, `error` holds one line and
the `networks` are still listed.

### `GET /api/helper`

What the real system helper answers to the two status requests of the display, through `SystemClient`:
`{"wifi": {"connected", "ssid", "signal_dbm", "address"}, "clock": {"now", "synchronised"}}`. Answers 503
`{"ok": false, "error": "<one line>"}` when the helper does not answer. The smoke test uses it.

### `GET /api/log`

`text/plain`: the last 200 journal lines of the Hosepipe units, oldest first.

### `GET /display.png`

The framebuffer as a PNG, 503 with a JSON error when there is none.

### `GET /display/next?after=<token>`

A long poll for the page: it answers when the framebuffer's content differs from the frame `<token>` names.
The server checks the raw framebuffer every 40 ms (no image is made per check) and waits up to 25 s.

- Changed, or a missing or unknown `after`: `200`, the current frame as an uncompressed BMP (`image/bmp`), and
  its token in the response header `X-Frame-Token` (an opaque string, a hash of the raw framebuffer bytes).
- Unchanged for 25 s: `204` without a body, with the same token in `X-Frame-Token`; the page asks again.
- No framebuffer: `503` with a JSON error.

The page sends the token of the frame it shows as `after`, so a frame reaches it as soon as the device drew it.
A waiting request holds its own thread and no lock. Two pages waiting for the same change share one encoded image.

### `POST /api/action`

Body: `{"action": "<name>", ...arguments}`. Reply `200 {"ok": true}`, or `{"ok": false, "error": "<one line>"}`
with 400 (unknown action, bad argument, a refusal by the daemon's validation), 503 (the daemon cannot be
reached, the store is busy or failed, the valves failed) or 500 (a system command failed). Unknown arguments
are refused.

| Action | Arguments | Effect |
|---|---|---|
| `start_zone` | `zone` 1..12, `minutes` 1..60 | API `start_zone` |
| `stop` | | API `stop` |
| `skip_step` | | API `skip_step` |
| `run_program` | `program_id` | API `run_program` |
| `save_zone` | `zone` (zone JSON) | API `save_zone` |
| `save_program` | `program` (program JSON, `id` 0 = new) | API `save_program` |
| `delete_program` | `program_id` | API `delete_program` |
| `save_settings` | `settings` (object) | API `save_settings` |
| `set_weather` | `outdoor_celsius`, `rain_24h_mm`, `forecast_24h_mm` (numbers) | API `set_weather` as source `station`, measured now |
| `clear_weather` | | API `set_weather` with no reading for source `station` |
| `shift_clock` | `seconds` (integer, -31536000..31536000, not 0) | stops network time sync, then steps the wall clock |
| `set_network_time` | `enabled` (boolean) | starts or stops `systemd-timesyncd` |
| `restart_unit` | `unit` | `systemctl restart` |
| `kill_unit` | `unit` | `systemctl kill --signal=SIGKILL` (a crash) |
| `set_network` | `up` (boolean) | `ip link set eth0 up` or `down` |
| `touch` | `phase` (`down`, `move` or `up`), `x` 0..479, `y` 0..271 (display pixels) | one phase of a finger on the virtual touch panel; `up` still needs `x` and `y` but ignores them |
| `key` | `key` (`help`, `zones`, `settings`, `back` or `home`) | presses and releases one of the five touch keys beside the screen on the virtual panel |
| `power_cut` | | resets the machine at once, without unmounting (`b` to `/proc/sysrq-trigger`) |

`key` answers 400 for any other key name and 500 when the virtual device cannot be created or written. `touch` answers 400 for a `move` or `up` without a finger down (a `down` while a finger is down first lifts the old
one) and 500 when the virtual device cannot be created or written; the next `touch` tries again.

`unit` is `hosepipe-valved`, `hosepipe-irrigationd`, `hosepipe-display`, `hosepipe-system` or
`hosepipe-fake-wifi`; any other name is refused. These five are also the units the state reports.

`set_network_time` with `enabled` false (and `shift_clock`) stops `systemd-timesyncd` and then removes
`/run/systemd/timesync/synchronized`: timesyncd leaves that file behind, and the system helper reads it as "the
network keeps the clock".

## The pretend Wi-Fi

The guest has no Wi-Fi card, so there is no `wpa_supplicant`. The display's network screens talk to the real
`hosepipe-system` helper, which talks to wpa_supplicant's control interface (a Unix datagram socket,
`/run/wpa_supplicant/wlan0`). In the simulator `hosepipe-fake-wifi` answers there instead.

- Real: the helper, its unit and sandbox, its peer checks, the transactional connect (add, configure, select, wait
  for an address, save, remove the old ones, or roll back), the display's screens and keyboard.
- Pretend: the supplicant and the air. A connection takes time: `ASSOCIATING` for 1 s, `4WAY_HANDSHAKE` for 1 s,
  then `COMPLETED`, and the address `10.0.2.15` 1 s later. A wrong passphrase ends after the handshake in
  `DISCONNECTED` and `SCANNING`; the helper reports it after its 20 s wait, as on a device. A network that is not in
  the air is only ever `SCANNING`.
- `SAVE_CONFIG` writes `/var/lib/hosepipe-fake-wifi/state.json` (fsynced and replaced atomically), so a saved
  network survives a restart of the service and a power cut, and is connected again at the start.

The unit orders itself before `hosepipe-system.service`; the simulator's drop-in
(`simulator/overlay/etc/systemd/system/hosepipe-system.service.d/simulator.conf`) makes the helper wait for it
instead of for `wpa_supplicant@wlan0.service`.

The networks in the air (the page's "Wi-Fi (pretend)" card lists them as well):

| Network | Signal | Security | Passphrase to type |
|---|---|---|---|
| Garden | -52 dBm | WPA2 | hosepipe1 |
| House 5G | -61 dBm | WPA2 | correct horse |
| Cafe open | -70 dBm | open | none |
| Susedia | -79 dBm | WPA2 | unknown to anyone: always fails |
| Ďaleká sieť ☂ | -88 dBm | WPA2 | dazdnik88 |

The last one has an SSID with non-ASCII bytes: it exercises the hex form of the SSID and the escaped scan table.

### Setting the clock by hand

The guest has a real `systemd-timesyncd` and a network, so the clock counts as synchronised and the device's
clock page cannot set it. Switch "network time sync" off on the page (the `set_network_time` action): timesyncd
stops, its marker file is removed, and the display offers the steppers. Switching it on again starts timesyncd,
which creates the marker at its next synchronisation.
