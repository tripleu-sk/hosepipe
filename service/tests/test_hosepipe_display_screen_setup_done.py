import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

try:
    from PIL import Image
except ImportError:  # the development Python without Pillow: skip cleanly
    Image = None

from hosepipe.display import theme
from hosepipe.display.ui import Action, ActionKind, DeviceData, Rect, Screen, Toast, UiState
from hosepipe.i18n import Translator, load_catalogs
from hosepipe.system_protocol import WifiStatus

if Image is not None:
    from hosepipe.display.canvas import DEFAULT_FONT_DIRECTORY, Canvas
    from hosepipe.display.screens import setup_done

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
CONNECTED = WifiStatus(connected=True, ssid='Garden', signal_dbm=-55, address='192.168.1.20')
OFFLINE = WifiStatus(connected=False, ssid=None, signal_dbm=None, address=None)
ENGLISH = Translator(load_catalogs(), 'en')
SLOVAK = Translator(load_catalogs(), 'sk')


def data_of(wifi=CONNECTED, language='en', time_zone='Europe/Bratislava', now=NOW):
    return DeviceData(reachable=True, now=now, language=language, time_zone=time_zone, wifi=wifi, setup_done=False)


class SummaryTextTest(unittest.TestCase):
    @unittest.skipIf(Image is None, 'Pillow is missing')
    def test_choices_are_the_language_in_its_own_name_the_city_and_the_time(self):
        self.assertEqual(setup_done.choices_text(data_of(language='sk'), SLOVAK), 'Slovenčina · Bratislava · 13:05')

    @unittest.skipIf(Image is None, 'Pillow is missing')
    def test_choices_without_a_device_time_leave_the_time_out(self):
        self.assertEqual(setup_done.choices_text(data_of(now=None), ENGLISH), 'English · Bratislava')

    @unittest.skipIf(Image is None, 'Pillow is missing')
    def test_network_line_names_the_network_when_connected(self):
        self.assertEqual(setup_done.network_text(data_of(), ENGLISH), 'Wi-Fi: Garden · time from the internet')

    @unittest.skipIf(Image is None, 'Pillow is missing')
    def test_network_line_says_there_is_none_when_not_connected_or_unknown(self):
        expected = ENGLISH.text('wiz.doneNoNet')
        self.assertEqual(setup_done.network_text(data_of(wifi=OFFLINE), ENGLISH), expected)
        self.assertEqual(setup_done.network_text(data_of(wifi=None), ENGLISH), expected)


@needs_pillow_and_fonts
class DrawTest(unittest.TestCase):
    def draw(self, data=None, translator=ENGLISH):
        canvas = Canvas(font_directory=FONT_DIRECTORY)
        return setup_done.draw(canvas, data or data_of(), UiState(screen=Screen.SETUP_DONE), translator)

    def test_start_is_a_full_width_button_at_the_bottom_of_the_content_box(self):
        (start,) = [target for target in self.draw().targets if target.action.kind is ActionKind.FINISH_SETUP]
        self.assertEqual(start.rect, Rect(10, theme.CONTENT_BOTTOM - 50, 460, 50))

    def test_back_is_there_and_there_is_no_rail(self):
        layout = self.draw()
        self.assertIn(Action(ActionKind.BACK), [target.action for target in layout.targets])
        self.assertNotIn(ActionKind.OPEN_TOP_SCREEN, [target.action.kind for target in layout.targets])

    def test_the_card_stays_above_the_button_in_every_state_and_language(self):
        for wifi in (CONNECTED, OFFLINE, None):
            for translator in (ENGLISH, SLOVAK):
                with self.subTest(wifi=wifi, language=translator.language):
                    canvas = Canvas(font_directory=FONT_DIRECTORY)
                    with mock.patch.object(Canvas, 'rounded', autospec=True, side_effect=Canvas.rounded) as rounded:
                        setup_done.draw(canvas, data_of(wifi=wifi), UiState(screen=Screen.SETUP_DONE), translator)
                    card = rounded.call_args_list[-2].args[1]  # the button is drawn after the card
                    self.assertLess(card.bottom, theme.CONTENT_BOTTOM - 50)


if __name__ == '__main__':
    unittest.main()
