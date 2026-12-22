from __future__ import annotations

import unittest

from hosepipe.display import theme
from hosepipe.display.zone_placeholder import placeholder_image

try:
    import PIL  # noqa: F401
except ImportError:
    PIL = None

WIDTH, HEIGHT = 200, 140  # the scene's 100 x 70 box at twice the size: the square's top edge is at y = 30


@unittest.skipUnless(PIL, 'Pillow is not installed')
class PlaceholderImageTests(unittest.TestCase):
    def test_image_is_rgb_of_the_requested_size(self) -> None:
        image = placeholder_image(WIDTH, HEIGHT)
        self.assertEqual((image.mode, image.size), ('RGB', (WIDTH, HEIGHT)))

    def test_corner_has_the_card_colour(self) -> None:
        self.assertEqual(placeholder_image(WIDTH, HEIGHT).getpixel((0, 0)), theme.CARD)

    def test_top_edge_of_the_outline_is_dashed(self) -> None:
        image = placeholder_image(WIDTH, HEIGHT)
        top_edge = [image.getpixel((x, 31)) for x in range(70, 130)]  # straight part, between the rounded corners
        self.assertIn(theme.PLACEHOLDER, top_edge)
        self.assertIn(theme.CARD, top_edge)

    def test_plus_sign_is_drawn_at_the_centre(self) -> None:
        self.assertEqual(placeholder_image(WIDTH, HEIGHT).getpixel((WIDTH // 2, HEIGHT // 2)), theme.PLACEHOLDER)

    def test_different_aspect_ratio_covers_the_whole_image(self) -> None:
        image = placeholder_image(300, 70)
        self.assertEqual(image.size, (300, 70))
        self.assertEqual(image.getpixel((0, 0)), theme.CARD)
        self.assertEqual(image.getpixel((150, 35)), theme.PLACEHOLDER)

    def test_a_tall_picture_keeps_the_square_square_and_centred(self) -> None:
        from PIL import Image, ImageChops

        image = placeholder_image(170, 214)
        left, top, right, bottom = ImageChops.difference(image, Image.new('RGB', image.size, theme.CARD)).getbbox()
        self.assertAlmostEqual(right - left, bottom - top, delta=2)
        self.assertAlmostEqual(left + right, 170, delta=2)
        self.assertAlmostEqual(top + bottom, 214, delta=2)

    def test_same_size_returns_the_cached_image(self) -> None:
        self.assertIs(placeholder_image(WIDTH, HEIGHT), placeholder_image(WIDTH, HEIGHT))

    def test_non_positive_size_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            placeholder_image(0, 10)


if __name__ == '__main__':
    unittest.main()
