import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

try:
    from PIL import Image, ImageChops
except ImportError:  # the development Python without Pillow: skip cleanly
    Image = None

from hosepipe.display.theme import SURFACE
from hosepipe.display.ui import Rect

if Image is not None:
    from hosepipe.display.canvas import (CACHE_CAPACITY, DEFAULT_FONT_DIRECTORY, MASK_CACHE_CAPACITY,
                                         MEASURE_CACHE_CAPACITY, TEXT_CACHE_CAPACITY, Align, Canvas, FontsMissingError, Weight)

RED = (255, 0, 0)
BLUE = (0, 0, 255)
WHITE = (255, 255, 255)
BLACK = (0, 0, 0)

# Where a development machine may keep DejaVu; the production path is Canvas's own default.
FONT_DIRECTORY_CANDIDATES = (
    os.environ.get('HOSEPIPE_TEST_FONT_DIRECTORY', ''),
    DEFAULT_FONT_DIRECTORY if Image is not None else '',
    '/Library/Fonts',
    '/System/Library/Fonts/Supplemental',
    os.path.expanduser('~/Library/Fonts'),
)


def find_font_directory():
    for directory in FONT_DIRECTORY_CANDIDATES:
        if directory and all(os.path.isfile(os.path.join(directory, name))
                             for name in ('DejaVuSans.ttf', 'DejaVuSans-Bold.ttf')):
            return directory
    return None


FONT_DIRECTORY = find_font_directory() if Image is not None else None
needs_pillow = unittest.skipIf(Image is None, 'Pillow is not installed')
needs_fonts = unittest.skipIf(FONT_DIRECTORY is None, 'DejaVu Sans fonts not found on this machine')


def within(actual, expected, tolerance=1):
    return all(abs(a - b) <= tolerance for a, b in zip(actual, expected))


def ink_box(canvas, rect, background=BLACK):
    """Bounding box of the pixels in rect that differ from background, or None."""
    region = canvas.image.crop((rect.x, rect.y, rect.right, rect.bottom))
    difference = Image.new('RGB', region.size, background)
    from PIL import ImageChops
    return ImageChops.difference(region, difference).getbbox()


@needs_pillow
class ShapeTests(unittest.TestCase):
    def setUp(self):
        self.canvas = Canvas(100, 60, font_directory=FONT_DIRECTORY)

    def pixel(self, x, y):
        return self.canvas.image.getpixel((x, y))

    def test_image_is_rgb_of_the_requested_size(self):
        self.assertEqual(self.canvas.image.mode, 'RGB')
        self.assertEqual(self.canvas.image.size, (100, 60))

    def test_default_size_is_the_panel(self):
        self.assertEqual(Canvas().image.size, (480, 272))

    def test_opaque_rectangle_replaces_pixels(self):
        self.canvas.fill(BLUE)
        self.canvas.rectangle(Rect(10, 10, 20, 20), RED)
        self.assertEqual(self.pixel(10, 10), RED)
        self.assertEqual(self.pixel(29, 29), RED)
        self.assertEqual(self.pixel(30, 30), BLUE)
        self.assertEqual(self.pixel(9, 10), BLUE)

    def test_translucent_rectangle_blends_over_background(self):
        self.canvas.fill(BLACK)
        self.canvas.rectangle(Rect(0, 0, 10, 10), (255, 255, 255, 128))
        self.assertTrue(within(self.pixel(5, 5), (128, 128, 128)), self.pixel(5, 5))

    def test_translucent_fill_blends(self):
        self.canvas.fill(WHITE)
        self.canvas.fill((0, 0, 0, 51))
        self.assertTrue(within(self.pixel(50, 30), (204, 204, 204)), self.pixel(50, 30))

    def test_rounded_fill_and_corner(self):
        self.canvas.fill(BLUE)
        self.canvas.rounded(Rect(10, 10, 60, 40), 12, fill=RED)
        self.assertEqual(self.pixel(40, 30), RED)
        self.assertEqual(self.pixel(10, 10), BLUE)  # extreme corner pixel keeps the background
        self.assertEqual(self.pixel(10, 30), RED)  # left edge midpoint
        self.assertEqual(self.pixel(40, 10), RED)  # top edge midpoint

    def test_a_rounded_mask_is_not_reused_for_another_radius(self):
        for radius, corner_is_background in ((4, False), (12, True), (4, False)):
            self.canvas.fill(BLUE)
            self.canvas.rounded(Rect(10, 10, 60, 40), radius, fill=RED)
            self.assertEqual(self.pixel(11, 11) == BLUE, corner_is_background, radius)

    def test_the_mask_cache_stays_bounded(self):
        for width in range(20, 20 + 4 * MASK_CACHE_CAPACITY):
            self.canvas.rounded(Rect(0, 0, width, 10), 3, fill=(255, 0, 0, 128))
        self.assertLessEqual(len(self.canvas._masks), MASK_CACHE_CAPACITY)

    def test_rounded_corner_is_antialiased(self):
        self.canvas.fill(BLACK)
        self.canvas.rounded(Rect(10, 10, 60, 40), 12, fill=WHITE)
        values = {self.pixel(x, y)[0] for x in range(10, 22) for y in range(10, 22)}
        self.assertTrue(any(0 < value < 255 for value in values), sorted(values))

    def test_rounded_outline_sits_on_the_edge_and_keeps_the_inside(self):
        self.canvas.fill(BLACK)
        self.canvas.rounded(Rect(10, 10, 60, 40), 12, fill=BLUE, outline=RED, outline_width=2)
        self.assertEqual(self.pixel(40, 10), RED)
        self.assertEqual(self.pixel(40, 11), RED)
        self.assertEqual(self.pixel(10, 30), RED)
        self.assertEqual(self.pixel(40, 12), BLUE)
        self.assertEqual(self.pixel(40, 30), BLUE)

    def test_outline_only_leaves_the_inside_untouched(self):
        self.canvas.fill(BLACK)
        self.canvas.rounded(Rect(10, 10, 60, 40), 12, outline=RED)
        self.assertEqual(self.pixel(40, 30), BLACK)
        self.assertEqual(self.pixel(40, 10), RED)

    def test_translucent_rounded_fill_blends(self):
        self.canvas.fill(BLACK)
        self.canvas.rounded(Rect(10, 10, 60, 40), 8, fill=(255, 255, 255, 128))
        self.assertTrue(within(self.pixel(40, 30), (128, 128, 128)))

    def test_circle_is_filled_inside_and_clear_outside(self):
        self.canvas.circle(50, 30, 10, RED)
        self.assertEqual(self.pixel(50, 30), RED)
        self.assertEqual(self.pixel(50, 22), RED)
        self.assertEqual(self.pixel(50, 15), BLACK)
        self.assertEqual(self.pixel(41, 21), BLACK)  # inside the bounding box, outside the circle

    def test_circle_edge_is_antialiased(self):
        self.canvas.circle(50.5, 30.5, 9.3, WHITE)
        edge = [self.pixel(x, y)[0] for x in range(38, 63) for y in range(18, 43)]
        self.assertTrue(any(0 < value < 255 for value in edge), edge)

    def test_line_has_width_and_round_caps(self):
        self.canvas.line((20, 30), (60, 30), RED, width=6)
        self.assertEqual(self.pixel(40, 30), RED)
        self.assertEqual(self.pixel(40, 28), RED)
        self.assertEqual(self.pixel(40, 25), BLACK)
        self.assertEqual(self.pixel(18, 30), RED)  # the cap reaches past the end point
        self.assertEqual(self.pixel(16, 30), BLACK)

    def test_gradient_end_colours(self):
        self.canvas.horizontal_gradient(Rect(0, 0, 100, 4), ((0.0, RED), (0.5, WHITE), (1.0, BLUE)))
        self.assertTrue(within(self.pixel(0, 0), RED, 6), self.pixel(0, 0))
        self.assertTrue(within(self.pixel(99, 3), BLUE, 6), self.pixel(99, 3))
        self.assertTrue(within(self.pixel(50, 2), WHITE, 6), self.pixel(50, 2))
        self.assertEqual(self.pixel(0, 4), BLACK)

    def test_vertical_fade_runs_between_the_alphas(self):
        self.canvas.fill(WHITE)
        self.canvas.vertical_fade(Rect(0, 0, 10, 40), BLACK, 0, 255)
        self.assertGreater(self.pixel(5, 0)[0], 240)
        self.assertLess(self.pixel(5, 39)[0], 15)
        self.assertEqual(self.pixel(5, 40), WHITE)

    def test_draw_image_composites_with_alpha(self):
        icon = Image.new('RGBA', (2, 1))
        icon.putpixel((0, 0), (255, 0, 0, 255))
        icon.putpixel((1, 0), (255, 0, 0, 0))
        self.canvas.fill(BLUE)
        self.canvas.draw_image(icon, 5, 5)
        self.assertEqual(self.pixel(5, 5), RED)
        self.assertEqual(self.pixel(6, 5), BLUE)

    def test_cover_scales_and_centre_crops(self):
        source = Image.new('RGB', (40, 20))  # four 20x10 quadrants
        for x in range(40):
            for y in range(20):
                source.putpixel((x, y), {(0, 0): (255, 0, 0), (1, 0): (0, 255, 0),
                                         (0, 1): (0, 0, 255), (1, 1): (255, 255, 0)}[(x // 20, y // 10)])
        self.canvas.cover(source, Rect(0, 0, 20, 20))  # square window: the middle 20x20 of the 40x20 source
        self.assertTrue(within(self.pixel(2, 2), (255, 0, 0), 3))
        self.assertTrue(within(self.pixel(17, 2), (0, 255, 0), 3))
        self.assertTrue(within(self.pixel(2, 17), (0, 0, 255), 3))
        self.assertTrue(within(self.pixel(17, 17), (255, 255, 0), 3))

    def test_cover_crops_the_longer_side_not_squeezes(self):
        source = Image.new('RGB', (40, 20), RED)
        source.paste(BLUE, (0, 0, 10, 20))  # the left quarter is outside a 20x20 centre crop
        self.canvas.cover(source, Rect(0, 0, 20, 20))
        self.assertTrue(all(self.pixel(x, 10) == RED for x in range(2, 18)))

    def test_cover_rounded_corner_keeps_background(self):
        self.canvas.fill(BLUE)
        self.canvas.cover(Image.new('RGB', (30, 30), RED), Rect(10, 10, 40, 30), radius=10)
        self.assertEqual(self.pixel(10, 10), BLUE)
        self.assertEqual(self.pixel(30, 25), RED)

    def test_cover_opacity_blends(self):
        self.canvas.fill(BLACK)
        self.canvas.cover(Image.new('RGB', (10, 10), WHITE), Rect(0, 0, 20, 20), opacity=128)
        self.assertTrue(within(self.pixel(10, 10), (128, 128, 128)))

    def test_lighten_brightens_inside_only(self):
        self.canvas.fill((100, 100, 100))
        self.canvas.lighten(Rect(10, 10, 40, 30), 8, 1.5)
        self.assertTrue(within(self.pixel(30, 25), (150, 150, 150)), self.pixel(30, 25))
        self.assertEqual(self.pixel(5, 5), (100, 100, 100))
        self.assertEqual(self.pixel(10, 10), (100, 100, 100))  # rounded corner stays as it was

    def test_drawing_far_off_canvas_does_not_raise(self):
        self.canvas.rectangle(Rect(-50, -50, 30, 30), RED)
        self.canvas.rounded(Rect(90, 50, 40, 40), 8, fill=RED, outline=WHITE)
        self.canvas.circle(-5, -5, 20, RED)
        self.canvas.line((-30, -30), (200, 90), RED, width=4)
        self.canvas.cover(Image.new('RGB', (10, 10), RED), Rect(-20, 40, 60, 60), radius=6)
        self.canvas.lighten(Rect(-20, -20, 40, 40), 6, 1.3)
        self.canvas.horizontal_gradient(Rect(-10, -10, 50, 5), ((0.0, RED), (1.0, BLUE)))
        self.canvas.draw_image(Image.new('RGBA', (10, 10), RED + (255,)), 95, 55)
        self.canvas.rectangle(Rect(500, 500, 10, 10), RED)
        self.assertEqual(self.pixel(0, 0), RED)  # the visible part of the first rectangle landed
        self.assertEqual(self.pixel(29, 29), BLACK)

    def test_clipped_discards_drawing_outside(self):
        self.canvas.fill(BLUE)
        with self.canvas.clipped(Rect(20, 20, 30, 20)):
            self.canvas.fill(RED)
            self.canvas.circle(35, 30, 40, WHITE)
        self.assertEqual(self.pixel(20, 20), WHITE)
        self.assertEqual(self.pixel(49, 39), WHITE)
        for x, y in ((19, 20), (50, 30), (30, 19), (30, 40), (0, 0), (99, 59)):
            self.assertEqual(self.pixel(x, y), BLUE, (x, y))

    def test_drawing_after_the_clip_is_unrestricted(self):
        with self.canvas.clipped(Rect(0, 0, 10, 10)):
            pass
        self.canvas.rectangle(Rect(50, 50, 5, 5), RED)
        self.assertEqual(self.pixel(52, 52), RED)

    def test_nested_clips_intersect(self):
        with self.canvas.clipped(Rect(10, 10, 40, 40)):
            with self.canvas.clipped(Rect(30, 30, 40, 40)):
                self.canvas.fill(RED)
            self.assertEqual(self.pixel(35, 35), RED)
            self.assertEqual(self.pixel(20, 20), BLACK)  # outside the inner clip
        self.assertEqual(self.pixel(35, 35), RED)
        self.assertEqual(self.pixel(55, 55), BLACK)  # outside the outer clip
        self.assertEqual(self.pixel(20, 20), BLACK)

    def test_clip_that_leaves_the_canvas_is_legal(self):
        with self.canvas.clipped(Rect(-30, -30, 50, 50)):
            self.canvas.fill(RED)
        self.assertEqual(self.pixel(10, 10), RED)
        self.assertEqual(self.pixel(30, 30), BLACK)

    def test_empty_clip_discards_everything(self):
        with self.canvas.clipped(Rect(10, 10, 0, 0)):
            self.canvas.fill(RED)
        self.assertEqual(self.pixel(10, 10), BLACK)
        self.assertEqual(self.pixel(50, 50), BLACK)

    def test_nested_clips_that_do_not_overlap_discard_everything(self):
        with self.canvas.clipped(Rect(0, 0, 20, 20)):
            with self.canvas.clipped(Rect(40, 40, 20, 20)):
                self.canvas.fill(RED)
        self.assertEqual(self.pixel(10, 10), BLACK)
        self.assertEqual(self.pixel(50, 50), BLACK)


@needs_pillow
@needs_fonts
class TextTests(unittest.TestCase):
    SIZE = 20

    def setUp(self):
        self.canvas = Canvas(300, 100, font_directory=FONT_DIRECTORY)

    def line_box(self, x, y, width):
        return Rect(x, y, width, self.canvas.line_height(self.SIZE))

    def test_line_height_is_one_point_three_times_the_size(self):
        self.assertEqual(self.canvas.line_height(10), 13)
        self.assertEqual(self.canvas.line_height(15), 20)

    def test_text_returns_its_width(self):
        width = self.canvas.text(10, 10, 'Hello', self.SIZE, WHITE)
        self.assertGreater(width, 0)
        self.assertEqual(width, self.canvas.text_width('Hello', self.SIZE))

    def test_bold_is_wider_than_regular(self):
        self.assertGreater(self.canvas.text_width('Hello', self.SIZE, Weight.BOLD),
                           self.canvas.text_width('Hello', self.SIZE))

    def test_ink_stays_within_the_line_box(self):
        for text in ('Hello', 'Ágjpqy', 'ŽŠČĎ ľščťžýáíé', 'ôřň°·–'):
            self.canvas.fill(BLACK)
            width = self.canvas.text(20, 30, text, self.SIZE, WHITE)
            box = ink_box(self.canvas, Rect(0, 0, 300, 100))
            self.assertIsNotNone(box, text)
            left, top, right, bottom = box
            line = self.line_box(20, 30, width)
            self.assertGreaterEqual(top, line.y, text)
            self.assertLessEqual(bottom, line.bottom, text)
            self.assertGreaterEqual(left, line.x - 2, text)
            self.assertLessEqual(right, line.right + 2, text)

    def test_baseline_does_not_depend_on_the_glyphs(self):
        # 'x' sits on the baseline; so does the 'x' after a tall accented letter.
        self.canvas.text(10, 30, 'x', self.SIZE, WHITE)
        first = ink_box(self.canvas, Rect(0, 0, 300, 100))
        self.canvas.fill(BLACK)
        self.canvas.text(10, 30, 'Áx', self.SIZE, WHITE)
        x_start = 10 + self.canvas.text_width('Á', self.SIZE)
        second = ink_box(self.canvas, Rect(x_start, 0, 300 - x_start, 100))
        self.assertEqual(first[3], second[3])

    def test_diacritics_and_symbols_leave_ink(self):
        for character in 'žôř°·…–ľŤ':
            self.canvas.fill(BLACK)
            self.canvas.text(10, 10, character, self.SIZE, WHITE)
            self.assertIsNotNone(ink_box(self.canvas, Rect(0, 0, 300, 100)), character)

    def test_diacritic_is_not_a_missing_glyph_box(self):
        self.canvas.text(10, 10, 'ž', self.SIZE, WHITE)
        plain = Canvas(300, 100, font_directory=FONT_DIRECTORY)
        plain.text(10, 10, 'z', self.SIZE, WHITE)
        self.assertNotEqual(ink_box(self.canvas, Rect(0, 0, 300, 100)), ink_box(plain, Rect(0, 0, 300, 100)))

    def test_alignment_anchors(self):
        width = self.canvas.text_width('Hello', self.SIZE)
        expected = {Align.LEFT: (100, 100 + width), Align.CENTRE: (100 - width // 2, 100 - width // 2 + width),
                    Align.RIGHT: (100 - width, 100)}
        for align, (left, right) in expected.items():
            self.canvas.fill(BLACK)
            self.canvas.text(100, 30, 'Hello', self.SIZE, WHITE, align=align)
            box = ink_box(self.canvas, Rect(0, 0, 300, 100))
            self.assertGreaterEqual(box[0], left - 2, align)
            self.assertLessEqual(box[0], left + self.SIZE // 2, align)
            self.assertLessEqual(box[2], right + 2, align)
            self.assertGreaterEqual(box[2], right - self.SIZE // 2, align)

    def test_translucent_text_is_dimmer_than_opaque(self):
        self.canvas.text(10, 10, 'H', self.SIZE, WHITE)
        bright = tuple(high for _, high in self.canvas.image.getextrema())
        self.canvas.fill(BLACK)
        self.canvas.text(10, 10, 'H', self.SIZE, (255, 255, 255, 100))
        dim = tuple(high for _, high in self.canvas.image.getextrema())
        self.assertTrue(within(dim, (100, 100, 100), 2), dim)
        self.assertGreater(bright[0], dim[0])

    def test_fitted_returns_text_that_fits_unchanged(self):
        self.assertEqual(self.canvas.fitted('Hello', self.SIZE, 200), 'Hello')

    def test_fitted_cuts_with_an_ellipsis_that_fits(self):
        text = 'Záhrada pri dome s dlhým názvom'
        full = self.canvas.text_width(text, self.SIZE)
        for limit in (full - 1, full // 2, 60, 30):
            result = self.canvas.fitted(text, self.SIZE, limit)
            self.assertTrue(result.endswith('…'), result)
            self.assertLessEqual(self.canvas.text_width(result, self.SIZE), limit)
            self.assertTrue(text.startswith(result[:-1]), result)

    def test_fitted_is_the_longest_prefix(self):
        text = 'abcdefghijklmnop'
        limit = 80
        result = self.canvas.fitted(text, self.SIZE, limit)
        longer = text[:len(result)] + '…'
        self.assertGreater(self.canvas.text_width(longer, self.SIZE), limit)

    def test_fitted_drops_the_space_before_the_ellipsis(self):
        limit = self.canvas.text_width('Ab c…', self.SIZE)
        result = self.canvas.fitted('Ab cd efgh', self.SIZE, limit)
        self.assertNotIn(' …', result)

    def test_fitted_does_not_strand_a_combining_accent(self):
        text = 'zǎvod dlhy'
        limit = self.canvas.text_width('za…', self.SIZE)
        result = self.canvas.fitted(text, self.SIZE, limit)
        self.assertEqual(result, 'za\u030c…')

    def test_fitted_is_empty_when_nothing_fits(self):
        self.assertEqual(self.canvas.fitted('Hello', self.SIZE, 2), '')

    def test_text_in_centres_vertically_and_horizontally(self):
        rect = Rect(50, 20, 100, 40)
        self.canvas.text_in(rect, 'HHH', self.SIZE, WHITE)
        left, top, right, bottom = ink_box(self.canvas, Rect(0, 0, 300, 100))
        self.assertLessEqual(abs((left + right) // 2 - (rect.x + rect.width // 2)), 3)
        self.assertLessEqual(abs((top + bottom) // 2 - (rect.y + rect.height // 2)), 4)

    def test_text_in_cuts_long_text_to_the_rect(self):
        rect = Rect(50, 20, 60, 40)
        self.canvas.text_in(rect, 'A very long caption indeed', self.SIZE, WHITE)
        left, _, right, _ = ink_box(self.canvas, Rect(0, 0, 300, 100))
        self.assertGreaterEqual(left, rect.x - 2)
        self.assertLessEqual(right, rect.right + 2)

    def test_text_clipped_to_a_rect_stays_inside(self):
        clip = Rect(20, 0, 40, 100)
        with self.canvas.clipped(clip):
            self.canvas.text(10, 30, 'Hello world', self.SIZE, WHITE)
        left, _, right, _ = ink_box(self.canvas, Rect(0, 0, 300, 100))
        self.assertGreaterEqual(left, clip.x)
        self.assertLessEqual(right, clip.right)

    def test_text_off_canvas_does_not_raise(self):
        self.canvas.text(-100, -10, 'Hello', self.SIZE, WHITE)
        self.canvas.text(290, 95, 'Hello', self.SIZE, WHITE, align=Align.RIGHT)
        self.canvas.text(1000, 1000, 'Hello', self.SIZE, WHITE)

    def test_cover_and_fonts_are_independent_of_each_other(self):
        self.canvas.text(10, 10, 'Hi', self.SIZE, WHITE)
        self.canvas.cover(Image.new('RGB', (4, 4), RED), Rect(150, 10, 20, 20))
        self.assertEqual(self.canvas.image.getpixel((160, 20)), RED)


@needs_pillow
@needs_fonts
class ControlCharacterTests(unittest.TestCase):
    SIZE = 20

    def setUp(self):
        self.canvas = Canvas(300, 100, font_directory=FONT_DIRECTORY)

    def test_control_characters_measure_like_a_space(self):
        for text in ('a\nb', 'a\tb', 'a\x07b', 'a\x7fb'):
            with self.subTest(text=text):
                self.assertEqual(self.canvas.text_width(text, self.SIZE), self.canvas.text_width('a b', self.SIZE))

    def test_text_with_a_newline_draws_without_raising_and_returns_the_width_of_a_space(self):
        width = self.canvas.text(10, 10, 'valve\nbusy', self.SIZE, WHITE)
        self.assertEqual(width, self.canvas.text_width('valve busy', self.SIZE))

    def test_fitted_and_text_in_accept_control_characters(self):
        self.assertEqual(self.canvas.fitted('a\nb', self.SIZE, 200), 'a b')
        self.canvas.text_in(Rect(0, 0, 200, 30), 'a\nb\tc', self.SIZE, WHITE)
        self.assertIsNotNone(ink_box(self.canvas, Rect(0, 0, 200, 30)))


@needs_pillow
class GradientCacheTests(unittest.TestCase):
    STOPS = ((0.0, RED), (1.0, BLUE))

    def setUp(self):
        self.canvas = Canvas(100, 60, font_directory=FONT_DIRECTORY)

    def test_the_second_draw_does_not_rebuild_the_strip_and_looks_the_same(self):
        rect = Rect(0, 0, 100, 4)
        with mock.patch.object(Canvas, '_render_gradient', autospec=True,
                               side_effect=Canvas._render_gradient) as render:
            self.canvas.horizontal_gradient(rect, self.STOPS)
            first = self.canvas.image.copy()
            self.canvas.fill(BLACK)
            self.canvas.horizontal_gradient(rect, self.STOPS)
        self.assertEqual(render.call_count, 1)
        self.assertIsNone(ImageChops.difference(first, self.canvas.image).getbbox())

    def test_another_size_or_other_stops_are_rendered_separately(self):
        with mock.patch.object(Canvas, '_render_gradient', autospec=True,
                               side_effect=Canvas._render_gradient) as render:
            self.canvas.horizontal_gradient(Rect(0, 0, 100, 4), self.STOPS)
            self.canvas.horizontal_gradient(Rect(0, 0, 50, 4), self.STOPS)
            self.canvas.horizontal_gradient(Rect(0, 0, 100, 4), ((0.0, BLUE), (1.0, RED)))
        self.assertEqual(render.call_count, 3)


@needs_pillow
class CoverCacheTests(unittest.TestCase):
    def setUp(self):
        self.canvas = Canvas(100, 60, font_directory=FONT_DIRECTORY)
        self.source = Image.new('RGB', (40, 20), RED)

    def cover_counting_scales(self, draw):
        with mock.patch.object(Canvas, '_scale_and_crop', side_effect=Canvas._scale_and_crop) as scale:
            draw()
        return scale.call_count

    def test_with_a_key_the_second_call_does_not_rescale(self):
        def draw_twice():
            for _ in range(2):
                self.canvas.cover(self.source, Rect(0, 0, 20, 20), 4, cache_key='photo')

        self.assertEqual(self.cover_counting_scales(draw_twice), 1)
        self.assertEqual(self.canvas.image.getpixel((10, 10)), RED)

    def test_without_a_key_every_call_rescales(self):
        def draw_twice():
            for _ in range(2):
                self.canvas.cover(self.source, Rect(0, 0, 20, 20))

        self.assertEqual(self.cover_counting_scales(draw_twice), 2)

    def test_other_sizes_radii_and_keys_are_cached_separately(self):
        def draw_variants():
            self.canvas.cover(self.source, Rect(0, 0, 20, 20), 4, cache_key='photo')
            self.canvas.cover(self.source, Rect(0, 0, 30, 20), 4, cache_key='photo')
            self.canvas.cover(self.source, Rect(0, 0, 20, 20), 6, cache_key='photo')
            self.canvas.cover(self.source, Rect(0, 0, 20, 20), 4, cache_key='other')
            self.canvas.cover(self.source, Rect(5, 5, 20, 20), 4, cache_key='photo')  # position is not part of it

        self.assertEqual(self.cover_counting_scales(draw_variants), 4)

    def test_the_cache_is_bounded_and_drops_the_least_recently_used(self):
        for index in range(CACHE_CAPACITY + 1):
            self.canvas.cover(self.source, Rect(0, 0, 20, 20), cache_key=f'photo {index}')

        def draw_oldest_and_newest():
            self.canvas.cover(self.source, Rect(0, 0, 20, 20), cache_key=f'photo {CACHE_CAPACITY}')
            self.canvas.cover(self.source, Rect(0, 0, 20, 20), cache_key='photo 0')

        self.assertEqual(self.cover_counting_scales(draw_oldest_and_newest), 1)  # only the dropped 'photo 0'
        self.assertLessEqual(len(self.canvas._photos), CACHE_CAPACITY)

    def test_opacity_still_applies_per_call_on_a_cached_photo(self):
        self.source = Image.new('RGB', (10, 10), WHITE)
        self.canvas.cover(self.source, Rect(0, 0, 20, 20), cache_key='photo')
        self.assertEqual(self.canvas.image.getpixel((10, 10)), WHITE)
        self.canvas.fill(BLACK)
        self.canvas.cover(self.source, Rect(0, 0, 20, 20), opacity=128, cache_key='photo')
        self.assertTrue(within(self.canvas.image.getpixel((10, 10)), (128, 128, 128)))


@needs_pillow
@needs_fonts
class TextCacheTests(unittest.TestCase):
    SIZE = 15

    def setUp(self):
        self.canvas = Canvas(200, 40, font_directory=FONT_DIRECTORY)

    def drawn(self, canvas, text, colour=WHITE, weight=None):
        canvas.fill(BLACK)
        canvas.text(5, 5, text, self.SIZE, colour, weight or Weight.REGULAR)
        return canvas.image.tobytes()

    def fresh(self, text, colour=WHITE, weight=None):
        return self.drawn(Canvas(200, 40, font_directory=FONT_DIRECTORY), text, colour, weight)

    def test_a_reused_canvas_draws_each_text_as_a_fresh_one_does(self):
        for text in ('12:05', '12:06', '12:05', 'Zóna'):
            with self.subTest(text):
                self.assertEqual(self.drawn(self.canvas, text), self.fresh(text))

    def test_weight_and_colour_are_not_mixed_up_by_the_cache(self):
        self.drawn(self.canvas, 'Zone', WHITE, Weight.REGULAR)
        self.assertEqual(self.drawn(self.canvas, 'Zone', WHITE, Weight.BOLD), self.fresh('Zone', WHITE, Weight.BOLD))
        self.assertEqual(self.drawn(self.canvas, 'Zone', RED, Weight.BOLD), self.fresh('Zone', RED, Weight.BOLD))

    def test_fitted_depends_on_the_width(self):
        long_text = 'A rather long label'
        wide = self.canvas.fitted(long_text, self.SIZE, 500)
        narrow = self.canvas.fitted(long_text, self.SIZE, 60)
        self.assertEqual(wide, long_text)
        self.assertTrue(narrow.endswith('…'))
        self.assertEqual(self.canvas.fitted(long_text, self.SIZE, 500), long_text)

    def test_the_caches_are_bounded(self):
        for minute in range(TEXT_CACHE_CAPACITY + MEASURE_CACHE_CAPACITY):
            text = f'{minute // 60}:{minute % 60:02d}'
            self.canvas.text(0, 0, text, self.SIZE, WHITE)
            self.canvas.fitted(text, self.SIZE, 30)
        self.assertLessEqual(len(self.canvas._text_masks), TEXT_CACHE_CAPACITY)
        self.assertLessEqual(len(self.canvas._text_widths), MEASURE_CACHE_CAPACITY)
        self.assertLessEqual(len(self.canvas._fitted_texts), MEASURE_CACHE_CAPACITY)

    def test_text_without_ink_draws_nothing(self):
        self.assertEqual(self.drawn(self.canvas, '   '), self.drawn(self.canvas, ''))


@needs_pillow
class RegionTests(unittest.TestCase):
    RECT = Rect(10, 10, 30, 20)

    def setUp(self):
        self.canvas = Canvas(60, 40)
        self.draw_calls = []

    def paint(self, colour):
        self.draw_calls.append(colour)
        self.canvas.rectangle(self.RECT, colour)

    def test_a_copied_region_pastes_back_exactly(self):
        self.canvas.circle(20, 20, 9, RED)
        before = self.canvas.image.tobytes()
        pixels = self.canvas.copy_region(self.RECT)
        self.canvas.lighten(self.RECT, 4, 1.5)
        self.canvas.paste_region(self.RECT, pixels)
        self.assertEqual(self.canvas.image.tobytes(), before)

    def test_a_region_off_the_canvas_pastes_back_exactly(self):
        rect = Rect(50, 30, 30, 30)
        self.canvas.circle(55, 35, 9, BLUE)
        before = self.canvas.image.tobytes()
        pixels = self.canvas.copy_region(rect)
        self.canvas.rectangle(rect, WHITE)
        self.canvas.paste_region(rect, pixels)
        self.assertEqual(self.canvas.image.tobytes(), before)

    def test_a_remembered_region_is_drawn_once_per_key(self):
        self.canvas.draw_remembered(('box', 'red'), self.RECT, lambda: self.paint(RED))
        self.canvas.fill(BLACK)
        self.canvas.draw_remembered(('box', 'red'), self.RECT, lambda: self.paint(RED))
        self.assertEqual(self.draw_calls, [RED])
        self.assertEqual(self.canvas.image.getpixel((20, 20)), RED)

    def test_another_key_draws_again_and_the_first_comes_back_unchanged(self):
        for colour in (RED, BLUE, RED):
            self.canvas.draw_remembered(('box', colour), self.RECT, lambda: self.paint(colour))
            self.assertEqual(self.canvas.image.getpixel((20, 20)), colour)
        self.assertEqual(self.draw_calls, [RED, BLUE])

    def test_the_same_key_for_another_rect_draws_again(self):
        other = Rect(5, 5, 30, 20)
        self.canvas.draw_remembered(('box',), self.RECT, lambda: self.paint(RED))
        self.canvas.draw_remembered(('box',), other, lambda: self.canvas.rectangle(other, RED))
        self.assertEqual(self.canvas.image.getpixel((6, 6)), RED)

    def test_remembered_regions_are_bounded(self):
        for index in range(CACHE_CAPACITY + 1):
            self.canvas.draw_remembered(('box', index), self.RECT, lambda: self.paint(RED))
        self.assertLessEqual(len(self.canvas._regions), CACHE_CAPACITY)


@needs_pillow
class FontErrorTests(unittest.TestCase):
    def test_wrong_directory_raises_with_the_path(self):
        canvas = Canvas(font_directory='/nonexistent/fonts')
        with self.assertRaises(FontsMissingError) as raised:
            canvas.text(0, 0, 'x', 12, WHITE)
        self.assertIn('/nonexistent/fonts', str(raised.exception))

    def test_require_fonts_names_the_missing_file_before_any_text_is_drawn(self):
        with self.assertRaises(FontsMissingError) as raised:
            Canvas(font_directory='/nonexistent/fonts').require_fonts()
        self.assertIn('/nonexistent/fonts', str(raised.exception))

    def test_shapes_work_without_fonts(self):
        canvas = Canvas(font_directory='/nonexistent/fonts')
        canvas.rounded(Rect(0, 0, 10, 10), 3, fill=RED)
        self.assertEqual(canvas.image.getpixel((5, 5)), RED)


@needs_pillow
@needs_fonts
class RequireFontsTests(unittest.TestCase):
    def test_both_fonts_present_passes(self):
        Canvas(font_directory=FONT_DIRECTORY).require_fonts()

    def test_a_missing_bold_file_is_named(self):
        with tempfile.TemporaryDirectory() as directory:
            shutil.copy(os.path.join(FONT_DIRECTORY, 'DejaVuSans.ttf'), directory)
            with self.assertRaises(FontsMissingError) as raised:
                Canvas(font_directory=directory).require_fonts()
        self.assertIn('DejaVuSans-Bold.ttf', str(raised.exception))


@needs_pillow
@needs_fonts
class PerformanceTests(unittest.TestCase):
    def test_forty_buttons_with_text_draw_quickly(self):
        # Guards against a full-frame supersample per shape; the device is roughly 30 times slower than a laptop.
        canvas = Canvas(font_directory=FONT_DIRECTORY)
        canvas.fill(SURFACE)
        started = time.perf_counter()
        for index in range(40):
            rect = Rect(10 + (index % 5) * 90, 10 + (index // 5) * 32, 84, 28)
            canvas.rounded(rect, 10, fill=(0x2E, 0x2D, 0x30), outline=(255, 255, 255, 36))
            canvas.text_in(rect, f'Zóna {index}', 15, WHITE, Weight.BOLD)
        elapsed = time.perf_counter() - started
        print(f'\n40 buttons: {elapsed:.3f} s')
        self.assertLess(elapsed, 0.5)


if __name__ == '__main__':
    unittest.main()
