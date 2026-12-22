# Build-tools image: mmdebstrap + qemu for armhf (user mode for the build, system mode for the simulator),
# dtc, cpp, mtools and filesystem tools to assemble the SD image.
FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
      mmdebstrap qemu-user-static qemu-system-arm binfmt-support debian-archive-keyring \
      device-tree-compiler cpp dosfstools mtools e2fsprogs fdisk xz-utils ca-certificates \
    && rm -rf /var/lib/apt/lists/*
