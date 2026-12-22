# Build an image and write it to a card

From a fresh clone to a microSD card for the RainMachine Touch HD-12. All commands run from the repository root.
Every image is built for one device: it joins its owner's Wi-Fi by itself and accepts only the owner's SSH key. There
is no default password.

> **Before you start:** the software opens water valves and has not been tested with real valves under load. Read
> the safety warning in the [README](../README.md). Disconnect the 24 V supply before you open the controller.

You need Docker, Python 3 with Pillow, the DejaVu Sans fonts (package `fonts-dejavu-core`), Git, about 6 GB of free
disk space and a microSD card of at least 4 GB. Use a Git clone, not a ZIP download: the version comes from Git.

This guide was followed from start to finish on macOS with Docker Desktop. On a Linux host, which was not tried yet,
two things differ:

- The build runs ARM programs. Install `qemu-user-static` and `binfmt-support` first; Docker Desktop brings its own.
- The files the containers write into `build/` belong to root. Run `sudo chown -R "$(id -u):$(id -g)" build` after
  the steps 2, 3 and 6.

## 1. The tools image

    docker build -t rm-tools:bookworm -f scripts/tools-image.Dockerfile scripts
    mkdir -p build cache/debs

## 2. The Debian system

Downloads about 110 MB of packages on the first run; later runs reuse `cache/debs`.

    docker run --rm --privileged -v "$PWD/cache:/cache" -v "$PWD/build:/build" -v "$PWD/scripts:/scripts:ro" \
      rm-tools:bookworm /scripts/rootfs.sh

Run it again after a change to the package list in `scripts/rootfs.sh`, and repeat the steps 3 and 6 every time: a new
system may bring a new kernel, and an old kernel cannot load its modules (the device would start without Wi-Fi).

## 3. Kernel, initramfs and device tree

The kernel comes out of the Debian system, so kernel and modules always match.

    tar -xOf build/rootfs.tar --wildcards './boot/vmlinuz-*' > build/zImage
    docker run --rm --privileged -v "$PWD/build:/build" -v "$PWD/overlay:/overlay:ro" -v "$PWD/scripts:/scripts:ro" \
      rm-tools:bookworm /scripts/initramfs.sh
    python3 scripts/make_uinitrd.py build/initrd.img build/uInitrd
    scripts/fetch-kernel-dts.sh
    docker run --rm -v "$PWD/cache:/cache:ro" -v "$PWD/build:/build" -v "$PWD/dts:/dts:ro" -v "$PWD/scripts:/scripts:ro" \
      rm-tools:bookworm /scripts/dtb.sh

On macOS leave out `--wildcards`: its `tar` needs no option for patterns.

## 4. The pictures of the boot loader

    python3 scripts/make_splash.py build <directory with the DejaVu fonts>

## 5. Your secrets

A directory outside the repository, readable only by you:

- `authorized_keys`: the SSH public keys that may log in as root. Password login is off.
- `wpa_supplicant-wlan0.conf`: your Wi-Fi. You can choose another network later on the display.

      ctrl_interface=/run/wpa_supplicant
      update_config=1
      country=<two-letter country code>

      network={
          ssid="<network name>"
          psk="<password>"
      }

- `mqtt.toml` (optional): the link to Home Assistant, from `overlay/etc/hosepipe/mqtt.toml.example`. You can also
  enter it later on the display.

## 6. The image

    HOSEPIPE_BUILD_DIRECTORY="$PWD/build" HOSEPIPE_SECRETS_DIRECTORY=<secrets directory> scripts/build-image.sh

The result is `build/rainmachine-sd.img` (2.2 GB) for a card, and `build/ota/` for updates over the network
([ota.md](ota.md)). Both hold your public SSH key, which is not a secret. The image also stores your Wi-Fi password (and
the broker password, if you added `mqtt.toml`), so keep it like a backup of your own computer.

## 7. Write the card and start

Write `build/rainmachine-sd.img` to the card with a tool of your choice; everything on the card is erased. Put the
card into the controller's microSD slot and switch it on. The display is ready after about a minute and asks for
language, time zone and Wi-Fi.

The vendor's system on the internal flash is not changed. Without the card the controller starts it again.
