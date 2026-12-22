"""Builds the boot progress bar's stored blocks as raw frame-buffer bytes, once, so no boot needs Pillow.

On the board, Python takes many seconds to load Pillow while the system boots, and every process the bar
script starts costs time the boot needs. So each fill level of the bar is stored as one contiguous block of
frame-buffer bytes: from the bar's first pixel to its last, the rows of the bar with the boot screen's
background between them. boot_bar.sh writes a level with a single dd. deploy.sh builds the file on the device.

File layout: a JSON header padded with spaces to a whole number of units, then the blocks of every level. The
unit divides the header, a block and the block's place in the frame buffer, so dd can use it as its block size.
"""
from __future__ import annotations

import json
import math
import os

from PIL import Image

from hosepipe.display import spray_logo, theme
from hosepipe.display.framebuffer import PixelFormat, encode_frame, encode_region_rows
from hosepipe.display.splash import frames_version

STEP_PIXELS = 2  # the bar grows this much at a time


def build(pixel_format: PixelFormat) -> bytes:
    bar = spray_logo.SPLASH_PROGRESS
    bytes_per_pixel = pixel_format.bits_per_pixel // 8
    stride = pixel_format.line_length_bytes
    start = bar.y * stride + bar.x * bytes_per_pixel
    block_bytes = (bar.height - 1) * stride + bar.width * bytes_per_pixel
    # Between the bar's rows lies only the screen background (the name ends above the bar): no fonts needed.
    screen = Image.new('RGB', (pixel_format.width, pixel_format.height), theme.SURFACE)
    background = encode_frame(screen, pixel_format)[start:start + block_bytes]
    empty_rows = encode_region_rows(spray_logo.progress_bar(0.0), pixel_format)
    full_rows = encode_region_rows(spray_logo.progress_bar(1.0), pixel_format)
    levels = bar.width // STEP_PIXELS + 1
    blocks = []
    for level in range(levels):
        cut = level * STEP_PIXELS * bytes_per_pixel
        block = bytearray(background)
        for row in range(bar.height):
            block[row * stride:row * stride + len(empty_rows[row])] = full_rows[row][:cut] + empty_rows[row][cut:]
        blocks.append(bytes(block))
    unit = math.gcd(start, block_bytes)
    header = {'version': frames_version(pixel_format), 'bar': [bar.x, bar.y, bar.width, bar.height],
              'step_pixels': STEP_PIXELS, 'levels': levels, 'block_bytes': block_bytes, 'target': start,
              'unit': unit}
    text = json.dumps(header).encode()
    header_bytes = -(-(len(text) + 1) // unit) * unit  # rounded up to whole units
    return text + b' ' * (header_bytes - len(text) - 1) + b'\n' + b''.join(blocks)


def write_bytes(path: str, data: bytes) -> None:
    """Atomic: a power cut during the first boot leaves no half-written frames behind."""
    temporary_path = path + '.tmp'
    with open(temporary_path, 'wb') as temporary:
        temporary.write(data)
    os.replace(temporary_path, path)
