#!/usr/bin/env bash
# Downloads the Linux device tree sources scripts/dtb.sh compiles against (about 20 small files) into
# cache/kernel-dts. They stay out of the repository: they are GPL-2.0 kernel sources, not ours.
set -euo pipefail
VERSION=v6.12  # the kernel series of Debian 13, whose kernel the image boots
BASE=https://git.kernel.org/pub/scm/linux/kernel/git/stable/linux.git/plain
cd "$(dirname "$0")/.."
OMAP=arch/arm/boot/dts/ti/omap
FILES=("$OMAP"/{am33xx,am33xx-l4,am33xx-clocks,am335x-bone-common}.dtsi arch/arm/boot/dts/tps65217.dtsi
  include/dt-bindings/{bus/ti-sysc,clock/am3,gpio/gpio,pinctrl/am33xx,pinctrl/omap,interrupt-controller/irq}.h
  include/dt-bindings/input/{input,linux-event-codes}.h)
for file in "${FILES[@]}"; do
  target=cache/kernel-dts/$file
  [[ -s $target ]] && continue
  mkdir -p "$(dirname "$target")"
  # A temporary name first: a broken download must not look like a finished file at the next run.
  # Two commands, not `curl && mv`: set -e ignores a failure on the left of &&.
  curl -sSf -o "$target.part" "$BASE/$file?h=$VERSION"
  mv "$target.part" "$target"
done
echo "kernel device tree sources are in cache/kernel-dts"
