"""The framebuffer as a PNG: the inverse of `hosepipe.display.framebuffer.encode_frame`, as far as the page needs."""
from __future__ import annotations

import io
import os
import struct
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from hosepipe.display.framebuffer import PixelFormat
    from PIL import Image

_BITS_PER_BYTE = 8
_BYTE_MAXIMUM = 255


class DisplayUnavailableError(RuntimeError):
    """There is no framebuffer to read, or it could not be read whole."""


@dataclass(frozen=True)
class RawFrame:
    """The framebuffer's bytes as the kernel holds them, with the layout needed to decode them."""

    pixels: bytes
    pixel_format: PixelFormat


def read_raw_frame(path: str = '/dev/fb0') -> RawFrame:
    # Imported here: the framebuffer module needs Pillow, and the web server must start (and be testable) without it.
    from hosepipe.display.framebuffer import read_pixel_format

    try:
        file_descriptor = os.open(path, os.O_RDONLY)
    except OSError as error:
        raise DisplayUnavailableError(f'cannot open {path}: {error.strerror or error}') from error
    try:
        pixel_format = read_pixel_format(file_descriptor)
        wanted = pixel_format.line_length_bytes * pixel_format.height
        frame = os.pread(file_descriptor, wanted, 0)
    except OSError as error:
        raise DisplayUnavailableError(f'cannot read {path}: {error.strerror or error}') from error
    finally:
        os.close(file_descriptor)
    if len(frame) != wanted:
        raise DisplayUnavailableError(f'short framebuffer read: {len(frame)} of {wanted} bytes')
    return RawFrame(frame, pixel_format)


def encode_frame(frame: RawFrame, image_format: str) -> bytes:
    output = io.BytesIO()
    frame_to_image(frame.pixels, frame.pixel_format).save(output, format=image_format)
    return output.getvalue()


def capture_png(path: str = '/dev/fb0') -> bytes:
    return encode_frame(read_raw_frame(path), 'PNG')


def encode_bmp(frame: RawFrame) -> bytes:
    """BMP is uncompressed: Pillow writes it far faster than a PNG, and the page gets it over loopback."""
    return encode_frame(frame, 'BMP')


def frame_to_image(frame: bytes, pixel_format: PixelFormat) -> 'Image.Image':
    """Decodes framebuffer bytes (rows padded to line_length_bytes) into an RGB image."""
    from PIL import Image

    if pixel_format.line_length_bytes < pixel_format.row_bytes:
        raise ValueError('line length is shorter than one row of pixels')
    if len(frame) < pixel_format.line_length_bytes * pixel_format.height:
        raise ValueError(f'frame holds {len(frame)} bytes, too few for {pixel_format.height} rows')
    pixels = b''.join(frame[row * pixel_format.line_length_bytes:][:pixel_format.row_bytes]
                      for row in range(pixel_format.height))
    if pixel_format.bits_per_pixel == 16:
        bands = _bands_of_16_bit(pixels, pixel_format)
    elif pixel_format.bits_per_pixel in (24, 32):
        bands = _bands_of_byte_aligned(pixels, pixel_format)
    else:
        raise ValueError(f'unsupported depth: {pixel_format.bits_per_pixel} bpp')
    size = (pixel_format.width, pixel_format.height)
    return Image.merge('RGB', [Image.frombytes('L', size, band) for band in bands])


def _channels(pixel_format: PixelFormat) -> tuple[tuple[int, int], ...]:
    return ((pixel_format.red_offset, pixel_format.red_length),
            (pixel_format.green_offset, pixel_format.green_length),
            (pixel_format.blue_offset, pixel_format.blue_length))


def _bands_of_byte_aligned(pixels: bytes, pixel_format: PixelFormat) -> list[bytes]:
    bytes_per_pixel = pixel_format.bits_per_pixel // _BITS_PER_BYTE
    bands = []
    for offset, length in _channels(pixel_format):
        if length != _BITS_PER_BYTE or offset % _BITS_PER_BYTE or offset >= pixel_format.bits_per_pixel:
            raise ValueError(f'unsupported channel layout: offset {offset}, length {length}')
        # Little-endian: bit offset 16 of a 32 bpp pixel is byte 2 of the pixel.
        bands.append(pixels[offset // _BITS_PER_BYTE::bytes_per_pixel])
    return bands


def _bands_of_16_bit(pixels: bytes, pixel_format: PixelFormat) -> list[bytes]:
    values = struct.unpack(f'<{len(pixels) // 2}H', pixels)
    bands = []
    for offset, length in _channels(pixel_format):
        if not 0 < length <= _BITS_PER_BYTE:
            raise ValueError(f'unsupported channel length: {length}')
        largest = (1 << length) - 1
        # Scaled to the full byte range so that a full channel is 255, not 248.
        bands.append(bytes((value >> offset & largest) * _BYTE_MAXIMUM // largest for value in values))
    return bands
