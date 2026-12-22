"""Linux framebuffer output: pure pixel conversion plus a thin device edge.

The pixel format is read from the driver (it is a simple-framebuffer today, and may change with
the device tree), never assumed. Everything except `Framebuffer` and `read_pixel_format` is pure
and testable from bytes on any machine.
"""
from __future__ import annotations

import dataclasses
import os
import struct
from dataclasses import dataclass
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from PIL import Image

FBIOGET_VSCREENINFO = 0x4600
FBIOGET_FSCREENINFO = 0x4602

# Explicit little-endian layouts of the 32-bit ARM kernel structs (no native alignment surprises).
# fb_var_screeninfo: xres, yres, xres_virtual, yres_virtual, xoffset, yoffset, bits_per_pixel,
# grayscale, then red/green/blue/transp bitfields of (offset, length, msb_right).
_VARIABLE_INFO_FORMAT = struct.Struct('<8I12I')
# fb_fix_screeninfo up to line_length: id[16], smem_start (32-bit unsigned long), smem_len, type,
# type_aux, visual, xpanstep, ypanstep, ywrapstep, 2 bytes padding, line_length.
_FIXED_INFO_FORMAT = struct.Struct('<16sIIIIIHHH2xI')

# The ioctl buffers must be at least as large as the kernel structs (160 and 68 bytes on ARM32).
_VARIABLE_INFO_BUFFER_BYTES = 160
_FIXED_INFO_BUFFER_BYTES = 128

_SUPPORTED_DEPTHS = (16, 24, 32)
_BITS_PER_BYTE = 8


@dataclass(frozen=True)
class PixelFormat:
    width: int
    height: int
    bits_per_pixel: int
    line_length_bytes: int
    red_offset: int
    red_length: int
    green_offset: int
    green_length: int
    blue_offset: int
    blue_length: int

    @property
    def row_bytes(self) -> int:
        return self.width * self.bits_per_pixel // _BITS_PER_BYTE


def parse_screen_info(variable_info: bytes, fixed_info: bytes) -> PixelFormat:
    """Decode the two ioctl results into the pixel format."""
    if len(variable_info) < _VARIABLE_INFO_FORMAT.size:
        raise ValueError(f'fb_var_screeninfo too short: {len(variable_info)} bytes')
    if len(fixed_info) < _FIXED_INFO_FORMAT.size:
        raise ValueError(f'fb_fix_screeninfo too short: {len(fixed_info)} bytes')
    variable = _VARIABLE_INFO_FORMAT.unpack_from(variable_info)
    line_length = _FIXED_INFO_FORMAT.unpack_from(fixed_info)[-1]
    width, height, bits_per_pixel = variable[0], variable[1], variable[6]
    red, green, blue = variable[8:11], variable[11:14], variable[14:17]
    return PixelFormat(
        width=width, height=height, bits_per_pixel=bits_per_pixel, line_length_bytes=line_length,
        red_offset=red[0], red_length=red[1],
        green_offset=green[0], green_length=green[1],
        blue_offset=blue[0], blue_length=blue[1],
    )


def encode_frame(image: 'Image.Image', pixel_format: PixelFormat) -> bytes:
    """Convert an RGB image to framebuffer bytes, each row padded to line_length_bytes."""
    if pixel_format.bits_per_pixel not in _SUPPORTED_DEPTHS:
        raise ValueError(f'unsupported depth: {pixel_format.bits_per_pixel} bpp')
    if image.size != (pixel_format.width, pixel_format.height):
        raise ValueError(f'image is {image.size}, framebuffer is {pixel_format.width}x{pixel_format.height}')
    if pixel_format.line_length_bytes < pixel_format.row_bytes:
        raise ValueError('line length is shorter than one row of pixels')
    rgb = image if image.mode == 'RGB' else image.convert('RGB')
    if pixel_format.bits_per_pixel == 16:
        packed = _pack_16_bit(rgb, pixel_format)
    else:
        packed = _pack_byte_aligned(rgb, pixel_format)
    return _pad_rows(packed, pixel_format)


def _pack_16_bit(rgb: 'Image.Image', pixel_format: PixelFormat) -> bytes:
    from PIL import ImageChops  # here, not at the top: the boot animation's fast path must not load Pillow

    # Pillow has no 16 bpp packer for this order, so each channel is shifted into its bits with a
    # lookup table and the (disjoint) bits of the low and high byte are added up per pixel.
    layout = ((pixel_format.red_offset, pixel_format.red_length),
              (pixel_format.green_offset, pixel_format.green_length),
              (pixel_format.blue_offset, pixel_format.blue_length))
    low_byte = high_byte = None
    for band, (offset, length) in zip(rgb.split(), layout):
        shifted = [(value >> (_BITS_PER_BYTE - length)) << offset for value in range(256)]
        low = band.point([value & 0xFF for value in shifted])
        high = band.point([value >> _BITS_PER_BYTE for value in shifted])
        low_byte = low if low_byte is None else ImageChops.add(low_byte, low)
        high_byte = high if high_byte is None else ImageChops.add(high_byte, high)
    packed = bytearray(pixel_format.width * pixel_format.height * 2)
    packed[0::2] = low_byte.tobytes()
    packed[1::2] = high_byte.tobytes()
    return bytes(packed)


def _pack_byte_aligned(rgb: 'Image.Image', pixel_format: PixelFormat) -> bytes:
    bytes_per_pixel = pixel_format.bits_per_pixel // _BITS_PER_BYTE
    packed = bytearray(pixel_format.width * pixel_format.height * bytes_per_pixel)
    channels = zip(rgb.split(), ((pixel_format.red_offset, pixel_format.red_length),
                                 (pixel_format.green_offset, pixel_format.green_length),
                                 (pixel_format.blue_offset, pixel_format.blue_length)))
    for band, (offset, length) in channels:
        if length != _BITS_PER_BYTE or offset % _BITS_PER_BYTE or offset >= pixel_format.bits_per_pixel:
            raise ValueError(f'unsupported channel layout: offset {offset}, length {length}')
        # Little-endian: bit offset 16 of a 32 bpp pixel is byte 2 of the pixel.
        packed[offset // _BITS_PER_BYTE::bytes_per_pixel] = band.tobytes()
    return bytes(packed)


def encode_region_rows(region: 'Image.Image', pixel_format: PixelFormat) -> list[bytes]:
    """One packed byte string per row of `region` (no padding), for writing part of the screen."""
    if pixel_format.bits_per_pixel not in _SUPPORTED_DEPTHS:
        raise ValueError(f'unsupported depth: {pixel_format.bits_per_pixel} bpp')
    rgb = region if region.mode == 'RGB' else region.convert('RGB')
    width, height = rgb.size
    region_format = dataclasses.replace(pixel_format, width=width, height=height,
                                        line_length_bytes=width * pixel_format.bits_per_pixel // _BITS_PER_BYTE)
    packed = _pack_16_bit(rgb, region_format) if pixel_format.bits_per_pixel == 16 else _pack_byte_aligned(
        rgb, region_format)
    row_bytes = region_format.row_bytes
    return [packed[start:start + row_bytes] for start in range(0, len(packed), row_bytes)]


def region_fits(pixel_format: PixelFormat, left: int, top: int, width: int, height: int) -> bool:
    return left >= 0 and top >= 0 and left + width <= pixel_format.width and top + height <= pixel_format.height


def _pad_rows(packed: bytes, pixel_format: PixelFormat) -> bytes:
    padding = pixel_format.line_length_bytes - pixel_format.row_bytes
    if padding == 0:
        return packed
    row_bytes = pixel_format.row_bytes
    filler = bytes(padding)
    return b''.join(packed[start:start + row_bytes] + filler
                    for start in range(0, len(packed), row_bytes))


def read_pixel_format(file_descriptor: int) -> PixelFormat:
    import fcntl  # Linux-only edge; imported here so the module loads on macOS

    variable_info = bytearray(_VARIABLE_INFO_BUFFER_BYTES)
    fixed_info = bytearray(_FIXED_INFO_BUFFER_BYTES)
    fcntl.ioctl(file_descriptor, FBIOGET_VSCREENINFO, variable_info)
    fcntl.ioctl(file_descriptor, FBIOGET_FSCREENINFO, fixed_info)
    return parse_screen_info(bytes(variable_info), bytes(fixed_info))


class Framebuffer:
    """An opened framebuffer device that shows whole frames."""

    def __init__(self, path: str = '/dev/fb0'):
        self._file_descriptor = os.open(path, os.O_RDWR)
        try:
            self.pixel_format = read_pixel_format(self._file_descriptor)
        except Exception:
            os.close(self._file_descriptor)
            raise

    def show(self, image: 'Image.Image') -> None:
        frame = encode_frame(image, self.pixel_format)
        written = os.pwrite(self._file_descriptor, frame, 0)
        if written != len(frame):
            raise OSError(f'short framebuffer write: {written} of {len(frame)} bytes')

    def show_rows(self, rows: list[bytes], left: int, top: int) -> None:
        """Writes rows already packed for this frame buffer at (left, top): the boot animation's fast path."""
        bytes_per_pixel = self.pixel_format.bits_per_pixel // _BITS_PER_BYTE
        width = len(rows[0]) // bytes_per_pixel if rows else 0
        if not region_fits(self.pixel_format, left, top, width, len(rows)):
            raise ValueError(f'rows of {width}x{len(rows)} at ({left}, {top}) leave the screen')
        for row, data in enumerate(rows):
            offset = (top + row) * self.pixel_format.line_length_bytes + left * bytes_per_pixel
            written = os.pwrite(self._file_descriptor, data, offset)
            if written != len(data):
                raise OSError(f'short framebuffer write: {written} of {len(data)} bytes')

    def show_region(self, region: 'Image.Image', left: int, top: int) -> None:
        """Writes `region` at (left, top) and nothing else: a small animation without rewriting the whole screen."""
        if not region_fits(self.pixel_format, left, top, *region.size):
            raise ValueError(f'region {region.size} at ({left}, {top}) leaves the screen')
        bytes_per_pixel = self.pixel_format.bits_per_pixel // _BITS_PER_BYTE
        for row, data in enumerate(encode_region_rows(region, self.pixel_format)):
            offset = (top + row) * self.pixel_format.line_length_bytes + left * bytes_per_pixel
            written = os.pwrite(self._file_descriptor, data, offset)
            if written != len(data):
                raise OSError(f'short framebuffer write: {written} of {len(data)} bytes')

    def close(self) -> None:
        os.close(self._file_descriptor)
