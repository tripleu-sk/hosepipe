<img src="docs/images/hosepipe.svg" alt="" width="120">

# Hosepipe

Hosepipe is an open-source Linux system and irrigation software for the
[RainMachine Touch HD-12](https://www.rainmachine.com/products/rainmachine-touch-hd.html), a 12-zone irrigation
controller with a touch display and Wi-Fi (a TI AM335x board).

The hardware was designed and made by Green Electronics LLC, who list it as discontinued. RainMachine is their
trademark. Hosepipe is an independent project, not affiliated with or supported by them.

> **Safety warning.** This software opens water valves. A bug, a wrong setting or a hardware fault can flood
> a garden, a cellar or a house, or waste water. It has not been tested with real valves under load yet.
> Use it at your own risk, never leave it unattended without a mechanical safeguard (a main shut-off valve,
> a flow limiter), and read the licence: there is no warranty.

## Current state

Version 1.0 runs on the controller. It has:

- programs, schedules, history and weather rules; manual watering of 12 zones, one at a time,
- the valve daemon, which alone drives the outputs and closes every valve at its deadline,
- the touch display with the first-run setup, in English, Slovak and Czech,
- an optional link to Home Assistant over MQTT,
- updates over the network into a second system partition, with automatic fallback ([docs/ota.md](docs/ota.md)).

Tested on the board: every one of the 12 outputs was measured with a multimeter, without a valve connected; updates,
and the fallback from a deliberately broken system. **Not tested yet: real valves under load.** Open checks are in
[NOTES.md](NOTES.md).

Does not exist yet: a web or phone page, display dimming, and a ready-made image to download.

The project page with pictures is https://hosepipe.tripleu.sk.

## Architecture

Three daemons and the display run as systemd services. Terms: a *zone* is one valve output (1 to 12). A *program* is a
schedule that waters chosen zones for chosen minutes. A *socket* here is a Unix domain socket, a file that
programs use to talk to each other.

```mermaid
flowchart LR
    HA[Home Assistant] -- MQTT --> BR[hosepipe-mqtt<br/>user hosepipe-mqtt]
    BR -- api socket --> IR[hosepipe-irrigationd<br/>user hosepipe]
    DI[hosepipe-display<br/>user hosepipe-display] -- api socket --> IR
    IR -- valve socket --> VA[hosepipe-valved<br/>root]
    VA -- GPIO --> VALVES[(12 valves)]
    IR -- HTTPS --> WX[weather service]
    IR --- DB[(database)]
```

Why three daemons: the valve daemon is small, runs as root and has no network. The irrigation daemon decides
what waters when, runs unprivileged and holds the database. The bridge parses network input and has its own user.
The display is a client of the irrigation daemon like the bridge; it is enabled in every image and never touches
a valve.
The table of sockets, users and groups and the safety rules are in [docs/architecture.md](docs/architecture.md).

## Run the tests

From the repository root, with Python 3 (no packages are needed except Pillow, which only the framebuffer
tests and `scripts/bench_display.py` use):

    cd service && python3 -m unittest discover -s tests -t .

## Run the simulator

The whole appliance boots in QEMU from the device's own root file system, and a web page shows the valve
outputs and drives it (start zones, edit programs, set the weather, step the clock, crash a daemon, cut the
power). See [docs/simulator.md](docs/simulator.md).

```sh
HOSEPIPE_BUILD_DIRECTORY=<build directory> scripts/simulator.sh   # then open http://localhost:8080
```

## Build an image

[docs/build.md](docs/build.md) leads from a fresh clone to a microSD card. Every image is
built for one device: it knows your Wi-Fi and accepts only your SSH key, so keep it to yourself.

## Deploy to a running device

With the device on your network and your SSH key authorised:

    HOSEPIPE_HOST=root@<device address> HOSEPIPE_SSH_KEYS_DIRECTORY=<keys directory> scripts/deploy.sh

The keys directory holds `id_ed25519_rainmachine` (your private key) and `known_hosts_rainmachine` (the
pinned host key of the device). The script copies the code to `/opt/hosepipe/service`, installs the units,
retires the old services, restarts the units and prints their status. The MQTT bridge stays off until you
have its settings: enter them on the display (Settings, Home Assistant) or install `/etc/hosepipe/mqtt.toml`
(see `overlay/etc/hosepipe/mqtt.toml.example`).

## Update a running device

`scripts/ota.sh` stages a new system: it writes it into the inactive one of the two root partitions, uploads its
boot files for the device to copy, and stops with `STAGED`. The running system keeps watering and is not rebooted. You install the
staged update on the display or in Home Assistant (Software); the device then reboots into a one-time trial and
falls back to the old system if the new one fails:

    HOSEPIPE_HOST=root@<device address> HOSEPIPE_SSH_KEYS_DIRECTORY=<keys directory> \
      HOSEPIPE_OTA_DIRECTORY=<update directory> scripts/ota.sh

The update directory is the output of the image build (`root.img.gz`, the boot files, `release`, `SHA256SUMS`).
How it works, what happens when it fails and how to roll back by hand: `docs/ota.md`. A card built before
A/B must be flashed once.

## Translations

Each language is one JSON file. How to add or fix one: [service/hosepipe/locales/README.md](service/hosepipe/locales/README.md).
Check your file with `python3 scripts/check_locales.py`.

## Hardware notes

The device tree source for the board is in [dts/](dts/). It is licensed GPL-2.0-only because it derives from
Linux kernel sources. The rest of the project is under the MIT licence (see [LICENSE](LICENSE)).
