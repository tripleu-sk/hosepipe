import os
import struct
import tempfile
import unittest
from unittest import mock

from PIL import Image

from hosepipe.display import framebuffer
from hosepipe.display.framebuffer import Framebuffer, PixelFormat, encode_frame, parse_screen_info


def variable_info(width, height, bits, red, green, blue, transparent=(0, 0)):
    fields = [width, height, width, height, 0, 0, bits, 0]
    for offset, length in (red, green, blue, transparent):
        fields += [offset, length, 0]
    return struct.pack('<20I', *fields) + bytes(80)


def fixed_info(line_length):
    return struct.pack('<16sIIIIIHHH2xI', b'simple', 0x8000000, 0x40000, 0, 0, 2, 0, 0, 0, line_length) + bytes(30)


def make_format(bits, red, green, blue, width=2, height=1, line_length=None):
    return PixelFormat(width, height, bits, line_length or width * bits // 8,
                       red[0], red[1], green[0], green[1], blue[0], blue[1])


def tiny_image():
    image = Image.new('RGB', (2, 1))
    image.putdata([(255, 0, 0), (255, 255, 255)])
    return image


class ParseScreenInfoTest(unittest.TestCase):
    def test_32_bpp(self):
        parsed = parse_screen_info(
            variable_info(480, 272, 32, (16, 8), (8, 8), (0, 8), (24, 8)), fixed_info(1920))
        self.assertEqual(parsed, PixelFormat(480, 272, 32, 1920, 16, 8, 8, 8, 0, 8))

    def test_16_bpp(self):
        parsed = parse_screen_info(variable_info(480, 272, 16, (11, 5), (5, 6), (0, 5)), fixed_info(960))
        self.assertEqual(parsed, PixelFormat(480, 272, 16, 960, 11, 5, 5, 6, 0, 5))

    def test_truncated_input_raises(self):
        with self.assertRaises(ValueError):
            parse_screen_info(b'\0' * 10, fixed_info(960))
        with self.assertRaises(ValueError):
            parse_screen_info(variable_info(2, 1, 16, (11, 5), (5, 6), (0, 5)), b'\0' * 10)


class EncodeFrameTest(unittest.TestCase):
    def test_rgb565(self):
        pixel_format = make_format(16, (11, 5), (5, 6), (0, 5))
        self.assertEqual(encode_frame(tiny_image(), pixel_format), bytes([0x00, 0xF8, 0xFF, 0xFF]))

    def test_rgb565_green_and_blue(self):
        image = Image.new('RGB', (2, 1))
        image.putdata([(0, 255, 0), (0, 0, 255)])
        pixel_format = make_format(16, (11, 5), (5, 6), (0, 5))
        self.assertEqual(encode_frame(image, pixel_format), bytes([0xE0, 0x07, 0x1F, 0x00]))

    def test_xrgb8888(self):
        pixel_format = make_format(32, (16, 8), (8, 8), (0, 8))
        self.assertEqual(encode_frame(tiny_image(), pixel_format),
                         bytes([0, 0, 255, 0, 255, 255, 255, 0]))

    def test_swapped_bgr_layout(self):
        pixel_format = make_format(32, (0, 8), (8, 8), (16, 8))
        self.assertEqual(encode_frame(tiny_image(), pixel_format),
                         bytes([255, 0, 0, 0, 255, 255, 255, 0]))

    def test_24_bpp(self):
        pixel_format = make_format(24, (16, 8), (8, 8), (0, 8))
        self.assertEqual(encode_frame(tiny_image(), pixel_format), bytes([0, 0, 255, 255, 255, 255]))

    def test_555_layout(self):
        pixel_format = make_format(16, (10, 5), (5, 5), (0, 5))
        self.assertEqual(encode_frame(tiny_image(), pixel_format), bytes([0x00, 0x7C, 0xFF, 0x7F]))

    def test_rows_are_padded_to_line_length(self):
        image = Image.new('RGB', (2, 2), (255, 255, 255))
        pixel_format = make_format(16, (11, 5), (5, 6), (0, 5), height=2, line_length=6)
        self.assertEqual(encode_frame(image, pixel_format), b'\xff\xff\xff\xff\0\0' * 2)

    def test_padding_at_32_bpp(self):
        image = Image.new('RGB', (1, 2), (255, 0, 0))
        pixel_format = make_format(32, (16, 8), (8, 8), (0, 8), width=1, height=2, line_length=8)
        self.assertEqual(encode_frame(image, pixel_format), bytes([0, 0, 255, 0, 0, 0, 0, 0] * 2))

    def test_wrong_image_size_raises(self):
        with self.assertRaises(ValueError):
            encode_frame(Image.new('RGB', (3, 1)), make_format(16, (11, 5), (5, 6), (0, 5)))

    def test_unsupported_depth_raises(self):
        with self.assertRaises(ValueError):
            encode_frame(tiny_image(), make_format(8, (0, 3), (3, 3), (6, 2)))

    def test_short_line_length_raises(self):
        with self.assertRaises(ValueError):
            encode_frame(tiny_image(), make_format(16, (11, 5), (5, 6), (0, 5), line_length=2))

    def test_unsupported_32_bpp_channel_layout_raises(self):
        with self.assertRaises(ValueError):
            encode_frame(tiny_image(), make_format(32, (20, 10), (10, 10), (0, 10)))


class FramebufferTest(unittest.TestCase):
    def test_show_writes_frame_at_offset_zero(self):
        pixel_format = make_format(16, (11, 5), (5, 6), (0, 5))
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'fb0')
            with open(path, 'wb') as device:
                device.write(b'\xaa' * 8)
            with mock.patch.object(framebuffer, 'read_pixel_format', return_value=pixel_format):
                device = Framebuffer(path)
                device.show(tiny_image())
                device.close()
            with open(path, 'rb') as written:
                self.assertEqual(written.read(), bytes([0x00, 0xF8, 0xFF, 0xFF]) + b'\xaa' * 4)

    def test_failed_format_read_closes_descriptor_and_raises(self):
        with tempfile.NamedTemporaryFile() as device:
            with mock.patch.object(framebuffer, 'read_pixel_format', side_effect=OSError('no ioctl')):
                with mock.patch.object(framebuffer.os, 'close') as close:
                    with self.assertRaises(OSError):
                        Framebuffer(device.name)
                    close.assert_called_once()
        # the real descriptor was never closed by the mock; do not leak it in the test process
        os.close(close.call_args.args[0])


class RegionRowsTest(unittest.TestCase):
    def test_region_rows_are_the_matching_slices_of_the_whole_frame(self):
        from PIL import Image
        from hosepipe.display.framebuffer import PixelFormat, encode_frame, encode_region_rows
        pixel_format = PixelFormat(8, 6, 32, 40, 16, 8, 8, 8, 0, 8)  # 8 bytes of padding per row
        image = Image.new('RGB', (8, 6))
        image.putdata([(x * 30, y * 40, x + y) for y in range(6) for x in range(8)])
        frame = encode_frame(image, pixel_format)
        rows = encode_region_rows(image.crop((2, 1, 6, 4)), pixel_format)
        self.assertEqual(rows, [frame[row * 40 + 8:row * 40 + 24] for row in (1, 2, 3)])

    def test_region_fits_only_inside_the_screen(self):
        from hosepipe.display.framebuffer import PixelFormat, region_fits
        pixel_format = PixelFormat(8, 6, 32, 32, 16, 8, 8, 8, 0, 8)
        self.assertTrue(region_fits(pixel_format, 4, 2, 4, 4))
        self.assertFalse(region_fits(pixel_format, 5, 2, 4, 4))
        self.assertFalse(region_fits(pixel_format, -1, 0, 2, 2))


if __name__ == '__main__':
    unittest.main()
