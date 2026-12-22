from __future__ import annotations

import unittest

from hosepipe.display import theme
from hosepipe.display.icons import ICON_PATHS, icon_image

try:
    import PIL  # noqa: F401
except ImportError:
    PIL = None

ICON_SIZES = (14, 16, 18, 20)
MINIMUM_INK_SHARE = 0.03
MAXIMUM_INK_SHARE = 0.70


def pixels(image) -> list[tuple[int, ...]]:
    return [image.getpixel((x, y)) for y in range(image.height) for x in range(image.width)]


def ink_share(image) -> float:
    return sum(1 for pixel in pixels(image) if pixel[3] > 0) / (image.width * image.height)


@unittest.skipUnless(PIL, 'Pillow is not installed')
class IconImageTests(unittest.TestCase):
    def test_image_is_rgba_of_the_requested_size(self) -> None:
        image = icon_image('home', 20, theme.TEXT)
        self.assertEqual((image.mode, image.size), ('RGBA', (20, 20)))

    def test_background_is_transparent_and_ink_exists(self) -> None:
        image = icon_image('plus', 24, theme.TEXT)
        self.assertEqual(image.getpixel((0, 0))[3], 0)
        self.assertGreater(ink_share(image), 0)

    def test_fully_opaque_pixels_have_the_requested_colour(self) -> None:
        image = icon_image('stop', 24, theme.OK)
        opaque = [pixel for pixel in pixels(image) if pixel[3] == 255]
        self.assertTrue(opaque)
        self.assertEqual({pixel[:3] for pixel in opaque}, {theme.OK})

    def test_colour_with_alpha_scales_the_ink_opacity(self) -> None:
        image = icon_image('stop', 24, (255, 255, 255, 128))
        self.assertEqual(max(pixel[3] for pixel in pixels(image)), 128)

    def test_same_arguments_return_the_cached_image(self) -> None:
        self.assertIs(icon_image('check', 18, theme.OK), icon_image('check', 18, theme.OK))
        self.assertIsNot(icon_image('check', 18, theme.OK), icon_image('check', 18, theme.WARN))

    def test_unknown_name_raises_key_error_with_the_name(self) -> None:
        with self.assertRaises(KeyError) as raised:
            icon_image('nonexistent', 20, theme.TEXT)
        self.assertEqual(raised.exception.args, ('nonexistent',))

    def test_every_icon_has_a_sensible_amount_of_ink_at_every_used_size(self) -> None:
        for name in ICON_PATHS:
            for size in ICON_SIZES:
                with self.subTest(icon=name, size=size):
                    share = ink_share(icon_image(name, size, theme.TEXT))
                    self.assertGreaterEqual(share, MINIMUM_INK_SHARE)
                    self.assertLessEqual(share, MAXIMUM_INK_SHARE)

    def test_home_icon_is_inked_on_its_roof_and_empty_inside_it(self) -> None:
        image = icon_image('home', 24, theme.TEXT)  # at size 24 one pixel is one grid unit
        for corner_x, corner_y in ((3, 11), (12, 3), (21, 11)):
            self.assertGreater(image.getpixel((corner_x, corner_y))[3], 128, (corner_x, corner_y))
        for hollow_x, hollow_y in ((12, 8), (12, 15)):  # under the apex, and inside the house walls
            self.assertEqual(image.getpixel((hollow_x, hollow_y))[3], 0, (hollow_x, hollow_y))


if __name__ == '__main__':
    unittest.main()
