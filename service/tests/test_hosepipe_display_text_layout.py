import os
import unittest

try:
    from PIL import Image
except ImportError:  # the development Python without Pillow: skip cleanly
    Image = None

from hosepipe.display import theme

if Image is not None:
    from hosepipe.display.canvas import DEFAULT_FONT_DIRECTORY, Canvas
    from hosepipe.display.text_layout import wrap_words

FONT_DIRECTORY_CANDIDATES = (os.environ.get('HOSEPIPE_TEST_FONT_DIRECTORY', ''), DEFAULT_FONT_DIRECTORY
                             if Image is not None else '')


def find_font_directory():
    for directory in FONT_DIRECTORY_CANDIDATES:
        if directory and all(os.path.isfile(os.path.join(directory, name))
                             for name in ('DejaVuSans.ttf', 'DejaVuSans-Bold.ttf')):
            return directory
    return None


FONT_DIRECTORY = find_font_directory() if Image is not None else None
needs_pillow_and_fonts = unittest.skipIf(FONT_DIRECTORY is None, 'Pillow or the DejaVu Sans fonts are missing')
WIDTH = 120


@needs_pillow_and_fonts
class WrapWordsTests(unittest.TestCase):
    def setUp(self):
        self.canvas = Canvas(font_directory=FONT_DIRECTORY)

    def wrap(self, text, max_lines=3):
        return wrap_words(self.canvas, text, theme.FONT_SMALL, WIDTH, max_lines)

    def test_a_short_text_is_one_line(self):
        self.assertEqual(self.wrap('Two words'), ['Two words'])

    def test_empty_text_and_no_lines_give_nothing(self):
        self.assertEqual(self.wrap(''), [])
        self.assertEqual(self.wrap('Two words', max_lines=0), [])

    def test_every_line_fits_and_no_word_is_lost_when_there_is_room(self):
        text = 'alpha beta gamma delta epsilon zeta eta theta'
        lines = self.wrap(text, max_lines=8)
        self.assertGreater(len(lines), 1)
        self.assertEqual(' '.join(lines), text)
        for line in lines:
            self.assertLessEqual(self.canvas.text_width(line, theme.FONT_SMALL), WIDTH)

    def test_too_many_lines_end_with_an_ellipsis_on_the_last_one(self):
        lines = self.wrap('alpha beta gamma delta epsilon zeta eta theta iota kappa', max_lines=2)
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[-1].endswith('\u2026'))
        self.assertLessEqual(self.canvas.text_width(lines[-1], theme.FONT_SMALL), WIDTH)

    def test_a_single_word_wider_than_a_line_is_cut(self):
        (line,) = self.wrap('x' * 100)
        self.assertTrue(line.endswith('\u2026'))
        self.assertLessEqual(self.canvas.text_width(line, theme.FONT_SMALL), WIDTH)

    def test_a_word_wider_than_a_line_is_cut_between_its_neighbours(self):
        lines = self.wrap('a ' + 'w' * 60 + ' b', max_lines=20)
        self.assertEqual(lines[0], 'a')
        self.assertTrue(lines[1].endswith('\u2026'))
        self.assertLessEqual(self.canvas.text_width(lines[1], theme.FONT_SMALL), WIDTH)
        self.assertEqual(lines[2], 'b')


if __name__ == '__main__':
    unittest.main()
