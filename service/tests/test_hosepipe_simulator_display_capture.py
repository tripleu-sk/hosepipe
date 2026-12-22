import unittest

# The device's framebuffer module needs Pillow, which the device's own Python test run does not have.
try:
    from hosepipe.display.framebuffer import PixelFormat
    from hosepipe.simulator import display_capture
except ModuleNotFoundError as error:
    if error.name != 'PIL':
        raise
    PixelFormat = display_capture = None

# Red, green, blue, white
PIXELS = [(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 255)]


def format_of(bits_per_pixel, line_length_bytes, red, green, blue):
    return PixelFormat(width=2, height=2, bits_per_pixel=bits_per_pixel, line_length_bytes=line_length_bytes,
                       red_offset=red[0], red_length=red[1], green_offset=green[0], green_length=green[1],
                       blue_offset=blue[0], blue_length=blue[1])


@unittest.skipUnless(display_capture, 'Pillow is not installed')
class FrameToImageTest(unittest.TestCase):
    def pixels_of(self, image):
        return [image.getpixel((x, y)) for y in range(image.height) for x in range(image.width)]

    def test_32_bit_blue_green_red_order_with_row_padding(self):
        # Little-endian XRGB8888: bytes are B, G, R, X. Each row has 3 padding bytes.
        pixel_format = format_of(32, 11, (16, 8), (8, 8), (0, 8))
        row_one = bytes([0, 0, 255, 0, 0, 255, 0, 0]) + b'\xaa' * 3
        row_two = bytes([255, 0, 0, 0, 255, 255, 255, 0]) + b'\xaa' * 3
        image = display_capture.frame_to_image(row_one + row_two, pixel_format)
        self.assertEqual(image.size, (2, 2))
        self.assertEqual(self.pixels_of(image), PIXELS)

    def test_32_bit_red_first_order(self):
        pixel_format = format_of(32, 8, (0, 8), (8, 8), (16, 8))
        frame = bytes([255, 0, 0, 0, 0, 255, 0, 0, 0, 0, 255, 0, 255, 255, 255, 0])
        self.assertEqual(self.pixels_of(display_capture.frame_to_image(frame, pixel_format)), PIXELS)

    def test_16_bit_rgb565_with_row_padding(self):
        pixel_format = format_of(16, 6, (11, 5), (5, 6), (0, 5))
        values = [0xF800, 0x07E0, 0x001F, 0xFFFF]
        row_one = b''.join(value.to_bytes(2, 'little') for value in values[:2]) + b'\xaa\xaa'
        row_two = b''.join(value.to_bytes(2, 'little') for value in values[2:]) + b'\xaa\xaa'
        image = display_capture.frame_to_image(row_one + row_two, pixel_format)
        self.assertEqual(self.pixels_of(image), PIXELS)

    def test_too_short_frame_is_refused(self):
        with self.assertRaises(ValueError):
            display_capture.frame_to_image(b'\0' * 15, format_of(32, 8, (16, 8), (8, 8), (0, 8)))

    def test_unsupported_depth_is_refused(self):
        with self.assertRaises(ValueError):
            display_capture.frame_to_image(b'\0' * 8, format_of(8, 2, (0, 3), (3, 3), (6, 2)))


@unittest.skipUnless(display_capture, 'Pillow is not installed')
class CapturePngTest(unittest.TestCase):
    def test_missing_device_is_unavailable(self):
        with self.assertRaises(display_capture.DisplayUnavailableError):
            display_capture.capture_png('/nonexistent/fb0')


@unittest.skipUnless(display_capture, 'Pillow is not installed')
class EncodeBmpTest(unittest.TestCase):
    def test_a_frame_becomes_a_bmp_with_the_same_pixels(self):
        import io
        from PIL import Image

        pixel_format = format_of(32, 8, (0, 8), (8, 8), (16, 8))
        pixels = bytes([255, 0, 0, 0, 0, 255, 0, 0, 0, 0, 255, 0, 255, 255, 255, 0])
        encoded = display_capture.encode_bmp(display_capture.RawFrame(pixels, pixel_format))
        self.assertEqual(encoded[:2], b'BM')
        image = Image.open(io.BytesIO(encoded)).convert('RGB')
        self.assertEqual([image.getpixel((x, y)) for y in range(2) for x in range(2)], PIXELS)


if __name__ == '__main__':
    unittest.main()
