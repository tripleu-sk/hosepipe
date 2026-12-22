import os
import unittest
from datetime import datetime, timezone

try:
    from PIL import Image
except ImportError:  # the development Python without Pillow: skip cleanly
    Image = None

from hosepipe.display import theme
from hosepipe.display.ui import Action, ActionKind, DeviceData, Screen, UiState
from hosepipe.i18n import Translator, load_catalogs
from hosepipe.system_protocol import WifiStatus

if Image is not None:
    from hosepipe.display.canvas import DEFAULT_FONT_DIRECTORY, Canvas
    from hosepipe.display.screens import network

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
BACK = Action(ActionKind.BACK)
CHANGE = Action(ActionKind.OPEN_SCREEN, Screen.WIFI)
DISCONNECT = Action(ActionKind.ASK_FORGET_WIFI)
CONNECTED = WifiStatus(True, 'Home-5G', -52, '192.168.1.23')
NOT_CONNECTED = WifiStatus(False, None, None, None)


def draw(wifi, data_fields=None):
    canvas = Canvas(font_directory=FONT_DIRECTORY)
    data = DeviceData(reachable=True, now=NOW, setup_done=True, wifi=wifi, **(data_fields or {}))
    return canvas, network.draw(canvas, data, UiState(screen=Screen.NETWORK), TRANSLATOR)


def actions(layout):
    return [target.action for target in layout.targets]


@needs_pillow_and_fonts
class AddressTextTests(unittest.TestCase):
    def test_the_address_and_signal_are_filled_in(self):
        self.assertEqual(network.address_text(CONNECTED, TRANSLATOR), 'Address 192.168.1.23 · signal -52 dBm')

    def test_a_missing_address_and_signal_show_dashes(self):
        status = WifiStatus(True, 'Home-5G', None, None)
        self.assertEqual(network.address_text(status, TRANSLATOR), 'Address – · signal – dBm')


@needs_pillow_and_fonts
class NetworkTargetsTests(unittest.TestCase):
    def test_a_connected_device_offers_back_change_and_disconnect(self):
        _, layout = draw(CONNECTED)
        found = actions(layout)
        for action in (BACK, CHANGE, DISCONNECT):
            self.assertEqual(found.count(action), 1)

    def test_without_a_connection_there_is_nothing_to_disconnect(self):
        for wifi in (NOT_CONNECTED, None):
            with self.subTest(wifi=wifi):
                found = actions(draw(wifi)[1])
                self.assertIn(CHANGE, found)
                self.assertNotIn(DISCONNECT, found)

    def test_the_two_buttons_share_the_width_and_sit_side_by_side(self):
        _, layout = draw(CONNECTED)
        change = next(target.rect for target in layout.targets if target.action == CHANGE)
        disconnect = next(target.rect for target in layout.targets if target.action == DISCONNECT)
        self.assertLessEqual(abs(change.width - disconnect.width), 1)
        self.assertEqual(disconnect.x - change.right, network.BUTTON_GAP)
        self.assertEqual((change.y, change.height), (disconnect.y, theme.BUTTON_HEIGHT))

    def test_a_lone_change_button_takes_the_whole_width(self):
        _, layout = draw(NOT_CONNECTED)
        change = next(target.rect for target in layout.targets if target.action == CHANGE)
        self.assertEqual((change.x, change.width), (theme.CONTENT_LEFT, theme.CONTENT_WIDTH))

    def test_there_are_no_scroll_areas(self):
        self.assertEqual(draw(CONNECTED)[1].scroll_areas, ())


@needs_pillow_and_fonts
class NetworkAppearanceTests(unittest.TestCase):
    def card_pixels(self, canvas, matches):
        region = canvas.image.crop((theme.CONTENT_LEFT, theme.BODY_TOP, theme.CONTENT_LEFT + theme.CONTENT_WIDTH,
                                    theme.BODY_TOP + 60))
        return sum(1 for pixel in region.getdata() if matches(pixel))

    def test_an_unknown_state_and_a_missing_network_are_warnings_and_a_connection_is_not(self):
        def is_warm(pixel):
            return pixel[0] > pixel[2] + 60

        self.assertGreater(self.card_pixels(draw(None)[0], is_warm), 0)
        self.assertGreater(self.card_pixels(draw(NOT_CONNECTED)[0], is_warm), 0)
        self.assertEqual(self.card_pixels(draw(CONNECTED)[0], is_warm), 0)

    def test_the_three_states_look_different(self):
        frames = {wifi: draw(wifi)[0].image.tobytes() for wifi in (None, NOT_CONNECTED, CONNECTED)}
        self.assertEqual(len(set(frames.values())), 3)

    def test_the_card_grows_when_the_text_wraps_to_a_second_line(self):
        narrow = Translator({'en': {**load_catalogs()['en'], 'net.none': 'No Wi-Fi'}}, 'en')
        canvas = Canvas(font_directory=FONT_DIRECTORY)
        short = network._card_inner_height(canvas, DeviceData(wifi=NOT_CONNECTED), narrow, 300)
        long = network._card_inner_height(canvas, DeviceData(wifi=NOT_CONNECTED), TRANSLATOR, 300)
        self.assertGreater(long, short)


if __name__ == '__main__':
    unittest.main()
