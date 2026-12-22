import os
import unittest
from datetime import datetime, timezone
from unittest import mock

try:
    from PIL import Image
except ImportError:  # the development Python without Pillow: skip cleanly
    Image = None

from hosepipe.display import theme
from hosepipe.display.ui import Action, ActionKind, DeviceData, Rect, Screen, UiState
from hosepipe.i18n import Translator, load_catalogs

if Image is not None:
    from hosepipe.display.canvas import DEFAULT_FONT_DIRECTORY, Canvas
    from hosepipe.display.screens import language as language_screen, settings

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

WINTER = datetime(2026, 1, 15, 13, 5, tzinfo=timezone.utc)
SUMMER = datetime(2026, 7, 15, 13, 5, tzinfo=timezone.utc)
TRANSLATOR = Translator(load_catalogs(), 'en')
WINDOW = Rect(theme.CONTENT_LEFT, theme.BODY_TOP, theme.CONTENT_WIDTH, theme.CONTENT_BOTTOM - theme.BODY_TOP)
LANGUAGES = TRANSLATOR.languages()


@needs_pillow_and_fonts
class DrawTest(unittest.TestCase):
    def draw(self, language='en', offset=0, is_setup=False):
        canvas = Canvas(font_directory=FONT_DIRECTORY)
        data = DeviceData(reachable=True, now=WINTER, language=language, setup_done=not is_setup)
        ui = UiState(screen=Screen.LANGUAGE, scroll_offsets={'languages': offset})
        return canvas, language_screen.draw(canvas, data, ui, TRANSLATOR)

    def row_targets(self, layout):
        return [target for target in layout.targets if target.action.kind is ActionKind.SELECT_LANGUAGE]

    def outline_colour(self, canvas, rect):
        return canvas.image.getpixel((rect.x + rect.width // 2, rect.y))[:3]

    def test_one_target_per_language_in_the_translators_order(self):
        _, layout = self.draw()
        self.assertEqual([target.action.value for target in self.row_targets(layout)],
                         [code for code, _ in LANGUAGES])

    def test_header_has_a_back_button(self):
        _, layout = self.draw()
        self.assertIn(Action(ActionKind.BACK), [target.action for target in layout.targets])

    def test_only_the_current_language_has_the_ok_outline(self):
        for current, _ in LANGUAGES:
            canvas, layout = self.draw(language=current)
            for target in self.row_targets(layout):
                is_ok = self.outline_colour(canvas, target.rect) == theme.OK
                self.assertEqual(is_ok, target.action.value == current, (current, target.action.value))

    def test_targets_lie_inside_the_window(self):
        _, layout = self.draw()
        for target in self.row_targets(layout):
            self.assertEqual(target.rect.intersection(WINDOW), target.rect)

    def test_scroll_area_covers_every_row(self):
        _, layout = self.draw()
        (area,) = layout.scroll_areas
        self.assertEqual((area.name, area.rect), ('languages', WINDOW))
        self.assertEqual(area.content_height, len(LANGUAGES) * settings.ROW_HEIGHT
                         + (len(LANGUAGES) - 1) * (settings.ROW_PITCH - settings.ROW_HEIGHT))

    def test_a_stale_offset_is_clamped(self):
        _, layout = self.draw(offset=10_000)
        self.assertEqual(self.row_targets(layout)[0].rect.y, theme.BODY_TOP)  # the list fits: nothing scrolls

    def test_in_the_setup_the_welcome_has_no_back_button_and_rows_span_the_wider_box(self):
        _, layout = self.draw(is_setup=True)
        self.assertNotIn(ActionKind.BACK, [target.action.kind for target in layout.targets])
        for target in self.row_targets(layout):
            self.assertEqual((target.rect.x, target.rect.width), (10, 460))

    def test_in_the_setup_the_title_is_the_welcome_and_the_right_text_asks_for_a_language(self):
        with mock.patch.object(Canvas, 'text_in', autospec=True, side_effect=Canvas.text_in) as text_in:
            self.draw(is_setup=True)
        shown = [call.args[2] for call in text_in.call_args_list]
        self.assertIn('Welcome', shown)
        self.assertIn('Choose your language', shown)


if __name__ == '__main__':
    unittest.main()
