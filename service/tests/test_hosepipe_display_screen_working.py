import os
import unittest
from datetime import datetime, timezone

try:
    from PIL import Image
except ImportError:  # the development Python without Pillow: skip cleanly
    Image = None

from hosepipe.display import theme
from hosepipe.display.ui import Busy, DeviceData, Rect, Screen, UiState
from hosepipe.i18n import Translator, load_catalogs

if Image is not None:
    from hosepipe.display.canvas import DEFAULT_FONT_DIRECTORY, Canvas
    from hosepipe.display.screens import working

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

NOW = datetime(2026, 12, 10, 13, 5, tzinfo=timezone.utc)
TRANSLATOR = Translator(load_catalogs(), 'en')
DATA = DeviceData(reachable=True, now=NOW, setup_done=True)
BODY = Rect(theme.CONTENT_LEFT, theme.BODY_TOP, theme.CONTENT_WIDTH, theme.CONTENT_BOTTOM - theme.BODY_TOP)


def draw(busy, ssid='', data=DATA):
    canvas = Canvas(font_directory=FONT_DIRECTORY)
    ui = UiState(screen=Screen.WIFI, busy=busy, wifi_ssid=ssid)
    return canvas, working.draw(canvas, data, ui, TRANSLATOR)


def body_bytes(canvas):
    return canvas.image.crop((BODY.x, BODY.y, BODY.right, BODY.bottom)).tobytes()


def ok_pixels(canvas):
    region = canvas.image.crop((BODY.x, BODY.y, BODY.right, BODY.bottom))
    return [index for index, pixel in enumerate(region.getdata()) if pixel[:3] == theme.OK]


@needs_pillow_and_fonts
class WorkingPageTests(unittest.TestCase):
    def test_nothing_reacts_while_working(self):
        for busy in Busy:
            with self.subTest(busy=busy):
                layout = draw(busy, 'Home-5G')[1]
                self.assertEqual(layout.targets, ())
                self.assertEqual(layout.scroll_areas, ())

    def test_scanning_and_connecting_say_different_things(self):
        self.assertNotEqual(body_bytes(draw(Busy.SCANNING)[0]), body_bytes(draw(Busy.CONNECTING, 'Home-5G')[0]))

    def test_connecting_names_the_network(self):
        self.assertNotEqual(body_bytes(draw(Busy.CONNECTING, 'Home-5G')[0]),
                            body_bytes(draw(Busy.CONNECTING, 'Cafe')[0]))

    def test_the_text_is_translated(self):
        slovak = Translator(load_catalogs(), 'sk')
        canvas = Canvas(font_directory=FONT_DIRECTORY)
        working.draw(canvas, DATA, UiState(busy=Busy.SCANNING), slovak)
        self.assertNotEqual(body_bytes(canvas), body_bytes(draw(Busy.SCANNING)[0]))

    def test_the_ring_has_a_quarter_arc_in_the_ok_colour_centred_in_the_body(self):
        canvas, _ = draw(Busy.SCANNING)
        width = BODY.width
        columns = [index % width for index in ok_pixels(canvas)]
        rows = [index // width for index in ok_pixels(canvas)]
        self.assertTrue(columns)
        self.assertLessEqual(max(columns) - min(columns), working.RING_SIZE)
        self.assertLessEqual(max(rows) - min(rows), working.RING_SIZE)
        centre = (min(columns) + max(columns)) / 2
        self.assertGreater(centre, width / 2)  # the arc lies in the right half: the top-right quarter
        self.assertLess(centre, width / 2 + working.RING_SIZE)

    def test_the_frame_is_painted_whole(self):
        canvas = Canvas(font_directory=FONT_DIRECTORY)
        canvas.fill((255, 0, 0))
        working.draw(canvas, DATA, UiState(busy=Busy.SCANNING), TRANSLATOR)
        self.assertNotIn((255, 0, 0), set(canvas.image.getdata()))


if __name__ == '__main__':
    unittest.main()
