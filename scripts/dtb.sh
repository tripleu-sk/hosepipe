#!/bin/sh
# Runs inside rm-tools container: preprocesses and compiles the board device tree.
# The board runs the simple-framebuffer variant (U-Boot programs the LCD controller, see boot/uEnv.txt); the output
# keeps the name uEnv.txt loads.
set -eu
K=/cache/kernel-dts
cpp -nostdinc -undef -D__DTS__ -x assembler-with-cpp \
    -I "$K/include" -I "$K/arch/arm/boot/dts/ti/omap" \
    /dts/am335x-rainmachine-simplefb.dts -o /build/am335x-rainmachine.dts.pre
dtc -@ -i "$K/arch/arm/boot/dts/ti/omap" -I dts -O dtb -W no-unit_address_vs_reg -o /build/am335x-rainmachine.dtb /build/am335x-rainmachine.dts.pre
ls -l /build/am335x-rainmachine.dtb
