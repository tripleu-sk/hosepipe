#!/usr/bin/env python3
"""Writes the boot screen's two files into the build directory, in the board's pixel format.

Usage: make_splash.py <build directory> [<font directory>]

- splash.raw: the still Hosepipe logo. U-Boot copies it straight into the frame buffer (boot/uEnv.txt).
- boot-bar.raw: the progress bar's stored blocks (splash_frames.py), for the data partition, so the bar runs
  from the first boot on without Python drawing them on the device.

The board's pixel format: 32 bpp, B, G, R, X per pixel, 480x272, no row padding (the line length is 480 * 4 bytes).
"""
from __future__ import annotations

import sys
from pathlib import Path

# On the repository the package lives in ../service.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'service'))

from hosepipe.display import splash_frames  # noqa: E402
from hosepipe.display.canvas import DEFAULT_FONT_DIRECTORY  # noqa: E402
from hosepipe.display.framebuffer import PixelFormat  # noqa: E402
from hosepipe.display.spray_logo import SPLASH_SIZE, splash_frame  # noqa: E402

BYTES_PER_PIXEL = 4
RAW_MODE = 'BGRX'
SPLASH_FILE = 'splash.raw'
BOOT_BAR_FILE = 'boot-bar.raw'
# What the kernel's simple-framebuffer reports on the board (format "x8r8g8b8", stride 1920 in the device tree).
BOARD_PIXEL_FORMAT = PixelFormat(
    width=SPLASH_SIZE[0], height=SPLASH_SIZE[1], bits_per_pixel=32, line_length_bytes=SPLASH_SIZE[0] * BYTES_PER_PIXEL,
    red_offset=16, red_length=8, green_offset=8, green_length=8, blue_offset=0, blue_length=8)


def splash_bytes(font_directory: str = DEFAULT_FONT_DIRECTORY) -> bytes:
    data = splash_frame(0, font_directory).tobytes('raw', RAW_MODE)
    # A wrong size would shift every row on the screen: fail the build instead.
    assert len(data) == SPLASH_SIZE[0] * SPLASH_SIZE[1] * BYTES_PER_PIXEL, len(data)
    return data


def main(arguments: list[str]) -> int:
    if len(arguments) not in (1, 2):
        print(__doc__, file=sys.stderr)
        return 2
    build_directory = Path(arguments[0])
    if not build_directory.is_dir():
        print(f'make_splash.py: {build_directory} is not a directory (the build directory, not a file name)',
              file=sys.stderr)
        return 2
    font_directory = arguments[1] if len(arguments) == 2 else DEFAULT_FONT_DIRECTORY
    try:
        data = splash_bytes(font_directory)
    except OSError as error:
        print(f'make_splash.py: cannot draw the splash (fonts in {font_directory}?): {error}', file=sys.stderr)
        return 1
    (build_directory / SPLASH_FILE).write_bytes(data)
    (build_directory / BOOT_BAR_FILE).write_bytes(splash_frames.build(BOARD_PIXEL_FORMAT))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
