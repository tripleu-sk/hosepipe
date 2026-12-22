import os
import unittest

try:
    from PIL import Image
except ImportError:  # the device's Python 3.13 test run on macOS may lack Pillow
    Image = None

FONT_DIRECTORY = os.environ.get('HOSEPIPE_TEST_FONT_DIRECTORY', '')


@unittest.skipIf(Image is None, 'Pillow is missing')
class SprayLogoTest(unittest.TestCase):
    def setUp(self):
        from hosepipe.display import spray_logo
        self.spray_logo = spray_logo

    def test_overlay_is_transparent_rgba_of_the_asked_size_with_something_drawn(self):
        overlay = self.spray_logo.spray_overlay(92, 90, 0)
        self.assertEqual((overlay.mode, overlay.size), ('RGBA', (92, 90)))
        self.assertEqual(overlay.getpixel((0, 0))[3], 0)
        self.assertIsNotNone(overlay.getchannel('A').getbbox())

    def test_phases_differ_and_wrap(self):
        first = self.spray_logo.spray_overlay(60, 60, 0)
        self.assertNotEqual(first.tobytes(), self.spray_logo.spray_overlay(60, 60, 5).tobytes())
        self.assertEqual(first.tobytes(), self.spray_logo.spray_overlay(60, 60, self.spray_logo.PHASES).tobytes())

    def test_phase_index_counts_phases_per_period_and_wraps(self):
        period = self.spray_logo.PERIOD_SECONDS
        self.assertEqual(self.spray_logo.phase_index(0.0), 0)
        self.assertEqual(self.spray_logo.phase_index(period / 2), self.spray_logo.PHASES // 2)
        self.assertEqual(self.spray_logo.phase_index(period * 3), 0)

    def test_a_non_positive_size_is_refused(self):
        with self.assertRaises(ValueError):
            self.spray_logo.spray_overlay(0, 10, 0)

    @unittest.skipUnless(FONT_DIRECTORY, 'HOSEPIPE_TEST_FONT_DIRECTORY is not set')
    def test_splash_is_a_screen_sized_frame_and_only_the_spray_moves(self):
        still = self.spray_logo.splash_frame(0, FONT_DIRECTORY)
        moved = self.spray_logo.splash_frame(5, FONT_DIRECTORY)
        self.assertEqual(still.size, (480, 272))
        from PIL import ImageChops
        changed = ImageChops.difference(still, moved).getbbox()
        spray = self.spray_logo.SPLASH_SPRAY
        self.assertIsNotNone(changed)
        self.assertTrue(spray.x <= changed[0] and spray.y <= changed[1] and changed[2] <= spray.right
                        and changed[3] <= spray.bottom, changed)


if __name__ == '__main__':
    unittest.main()
