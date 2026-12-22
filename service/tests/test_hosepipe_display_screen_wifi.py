import os
import unittest
from datetime import datetime, timezone

try:
    from PIL import Image
except ImportError:  # the development Python without Pillow: skip cleanly
    Image = None

from hosepipe.display import icons, theme
from hosepipe.display.ui import WIFI_SCROLL_NAME, Action, ActionKind, DeviceData, Rect, Screen, UiState
from hosepipe.i18n import Translator, load_catalogs
from hosepipe.system_protocol import WifiNetwork, WifiStatus

if Image is not None:
    from hosepipe.display.canvas import DEFAULT_FONT_DIRECTORY, Canvas
    from hosepipe.display.screens import layout, wifi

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
SLOVAK = Translator(load_catalogs(), 'sk')
HOME = WifiNetwork('Home-5G', -50, True, True)
CAFE = WifiNetwork('Cafe Central', -62, True, False)
OPEN = WifiNetwork('FreeAir', -71, False, False)
NETWORKS = (HOME, CAFE, OPEN)
CONNECTED_TO_HOME = WifiStatus(True, 'Home-5G', -50, '192.168.1.23')
NOT_CONNECTED = WifiStatus(False, None, None, None)
SCAN = Action(ActionKind.SCAN_WIFI)
SKIP = Action(ActionKind.SKIP_WIFI)
BACK = Action(ActionKind.BACK)
BODY_TOP = theme.BODY_TOP
ROW_HEIGHT = 46
ROW_GAP = 5


def pick(network):
    return Action(ActionKind.PICK_WIFI, network.ssid)


def many_networks(count):
    return tuple(WifiNetwork(f'net{index}', -60, True, False) for index in range(count))


def draw(networks=NETWORKS, wifi_status=CONNECTED_TO_HOME, is_setup_done=True, has_scanned=True, offset=0,
         translator=TRANSLATOR):
    canvas = Canvas(font_directory=FONT_DIRECTORY)
    data = DeviceData(reachable=True, now=NOW, setup_done=is_setup_done, wifi=wifi_status)
    ui = UiState(screen=Screen.WIFI, wifi_networks=tuple(networks), has_scanned_wifi=has_scanned,
                 scroll_offsets={WIFI_SCROLL_NAME: offset})
    return canvas, wifi.draw(canvas, data, ui, translator)


def rect_of(result, action):
    return next(target.rect for target in result.targets if target.action == action)


def actions(result):
    return [target.action for target in result.targets]


def region_bytes(canvas, rect):
    return canvas.image.crop((rect.x, rect.y, rect.right, rect.bottom)).tobytes()


@needs_pillow_and_fonts
class ContentRectTests(unittest.TestCase):
    def test_beside_the_rail_once_the_setup_is_done(self):
        self.assertEqual(layout.content_rect(DeviceData(setup_done=True)), Rect(68, 8, 402, 256))

    def test_across_the_whole_width_during_the_setup(self):
        self.assertEqual(layout.content_rect(DeviceData(setup_done=False)), Rect(10, 8, 460, 256))

    def test_the_body_starts_under_the_header(self):
        self.assertEqual(layout.body_rect(DeviceData(setup_done=True)), Rect(68, 42, 402, 222))


@needs_pillow_and_fonts
class BarsTests(unittest.TestCase):
    def test_the_number_of_lit_bars_follows_the_signal(self):
        expected = {-30: 4, -55: 4, -56: 3, -67: 3, -68: 2, -78: 2, -79: 1, -95: 1}
        for signal, bars in expected.items():
            with self.subTest(signal=signal):
                self.assertEqual(icons.bars_lit(signal), bars)


@needs_pillow_and_fonts
class ListTargetsTests(unittest.TestCase):
    def test_one_pick_target_per_network_in_the_given_order(self):
        _, result = draw()
        picks = [target for target in result.targets if target.action.kind is ActionKind.PICK_WIFI]
        self.assertEqual([target.action.value for target in picks], [network.ssid for network in NETWORKS])
        self.assertEqual([target.rect.y for target in picks], sorted(target.rect.y for target in picks))

    def test_the_rows_use_the_shared_row_geometry(self):
        _, result = draw()
        first, second = rect_of(result, pick(HOME)), rect_of(result, pick(CAFE))
        self.assertEqual((first.y, first.height), (BODY_TOP, ROW_HEIGHT))
        self.assertEqual(second.y - first.bottom, ROW_GAP)

    def test_back_and_rescan_are_in_the_header(self):
        _, result = draw()
        self.assertIn(BACK, actions(result))
        self.assertEqual(rect_of(result, SCAN).height, theme.HEADER_BUTTON_HEIGHT)
        self.assertLessEqual(rect_of(result, SCAN).bottom, BODY_TOP)

    def test_the_scroll_area_covers_the_rows(self):
        _, result = draw()
        area = result.scroll_areas[0]
        self.assertEqual(area.name, WIFI_SCROLL_NAME)
        self.assertEqual(area.content_height, 3 * ROW_HEIGHT + 2 * ROW_GAP)

    def test_rows_cut_by_the_window_react_only_where_they_are_visible(self):
        networks = many_networks(8)
        _, result = draw(networks, offset=30)
        window = result.scroll_areas[0].rect
        picks = [target for target in result.targets if target.action.kind is ActionKind.PICK_WIFI]
        self.assertTrue(picks)
        for target in picks:
            self.assertEqual(target.rect.intersection(window), target.rect)
        self.assertEqual(picks[0].rect.y, window.y)  # the first row is cut at the top edge

    def test_a_row_scrolled_out_of_the_window_has_no_target(self):
        networks = many_networks(8)
        _, result = draw(networks, offset=2 * (ROW_HEIGHT + ROW_GAP))
        self.assertNotIn(pick(networks[0]), actions(result))
        self.assertNotIn(pick(networks[1]), actions(result))

    def test_a_stale_offset_is_clamped(self):
        networks = many_networks(8)
        _, far = draw(networks, offset=10_000)
        maximum = far.scroll_areas[0].content_height - far.scroll_areas[0].rect.height
        _, last = draw(networks, offset=maximum)
        self.assertEqual(actions(far), actions(last))

    def test_nothing_is_painted_below_the_window(self):
        below = Rect(theme.CONTENT_LEFT, theme.CONTENT_BOTTOM, theme.CONTENT_WIDTH, 6)
        scrolled, _ = draw(many_networks(8), offset=40)
        plain, _ = draw(())
        self.assertEqual(region_bytes(scrolled, below), region_bytes(plain, below))


@needs_pillow_and_fonts
class RowAppearanceTests(unittest.TestCase):
    def pixel(self, canvas, result, network, dx, dy):
        rect = rect_of(result, pick(network))
        return canvas.image.getpixel((rect.x + dx, rect.y + dy))

    def test_only_the_connected_network_has_an_ok_outline(self):
        canvas, result = draw()
        for network in NETWORKS:
            with self.subTest(network=network.ssid):
                self.assertEqual(self.pixel(canvas, result, network, 20, 0)[:3] == theme.OK, network is HOME)

    def test_no_row_is_current_when_the_device_is_not_connected_or_unknown(self):
        for status in (NOT_CONNECTED, None):
            with self.subTest(status=status):
                canvas, result = draw(wifi_status=status)
                self.assertNotEqual(self.pixel(canvas, result, HOME, 20, 0)[:3], theme.OK)

    def test_a_lock_marks_a_secured_network_only(self):
        def lock_area_bytes(network):
            canvas, result = draw((network,), wifi_status=None)
            rect = rect_of(result, pick(network))
            return region_bytes(canvas, Rect(rect.right - 10 - wifi.LOCK_ICON_SIZE, rect.y + 8,
                                             wifi.LOCK_ICON_SIZE, rect.height - 16))

        locked = lock_area_bytes(WifiNetwork('A', -60, True, False))
        unlocked = lock_area_bytes(WifiNetwork('A', -60, False, False))
        self.assertNotEqual(locked, unlocked)
        self.assertEqual(set(unlocked), {theme.CARD[0], theme.CARD[1], theme.CARD[2]})  # bytes of one flat colour

    def test_a_stronger_signal_lights_more_bars(self):
        def bars_bytes(signal):
            network = WifiNetwork('A', signal, False, False)
            canvas, result = draw((network,), wifi_status=None)
            rect = rect_of(result, pick(network))
            return region_bytes(canvas, Rect(rect.x + 10, rect.y + 10, icons.SIGNAL_ICON_WIDTH, 26))

        self.assertEqual(len({bars_bytes(signal) for signal in (-50, -60, -70, -90)}), 4)

    def test_a_long_name_is_cut_before_the_lock(self):
        network = WifiNetwork('Kaviareň „U Žižku“ ' * 6, -60, True, False)
        canvas, result = draw((network,), wifi_status=None)
        row = rect_of(result, pick(network))
        lock_left = row.right - 10 - wifi.LOCK_ICON_SIZE
        gap = canvas.image.crop((lock_left - 6, row.y + 8, lock_left - 1, row.bottom - 8))
        self.assertEqual({pixel[:3] for pixel in gap.getdata()}, {theme.CARD})


@needs_pillow_and_fonts
class EmptyListTests(unittest.TestCase):
    TEXT_AREA = Rect(theme.CONTENT_LEFT, BODY_TOP, theme.CONTENT_WIDTH, 60)

    def test_an_empty_scan_says_so_in_the_translators_language(self):
        english, _ = draw((), has_scanned=True)
        slovak, _ = draw((), has_scanned=True, translator=SLOVAK)
        before_scan, _ = draw((), has_scanned=False)
        self.assertNotEqual(region_bytes(english, self.TEXT_AREA), region_bytes(before_scan, self.TEXT_AREA))
        self.assertNotEqual(region_bytes(english, self.TEXT_AREA), region_bytes(slovak, self.TEXT_AREA))

    def test_before_the_first_scan_the_list_area_is_empty(self):
        canvas, result = draw((), has_scanned=False)
        pixels = canvas.image.crop((self.TEXT_AREA.x, self.TEXT_AREA.y, self.TEXT_AREA.right,
                                    self.TEXT_AREA.bottom)).getdata()
        self.assertEqual({pixel[:3] for pixel in pixels}, {theme.SURFACE})
        self.assertEqual(result.scroll_areas[0].content_height, 0)


@needs_pillow_and_fonts
class SetupTests(unittest.TestCase):
    def test_the_skip_button_exists_only_during_the_setup(self):
        self.assertIn(SKIP, actions(draw(is_setup_done=False)[1]))
        self.assertNotIn(SKIP, actions(draw(is_setup_done=True)[1]))

    def test_the_skip_button_is_full_width_under_a_shorter_window(self):
        _, setup = draw(is_setup_done=False)
        _, done = draw(is_setup_done=True)
        skip = rect_of(setup, SKIP)
        window = setup.scroll_areas[0].rect
        self.assertEqual((skip.x, skip.width, skip.height), (10, 460, theme.BUTTON_HEIGHT))
        self.assertEqual(skip.bottom, theme.CONTENT_BOTTOM)
        self.assertEqual(window.height, done.scroll_areas[0].rect.height - 50)
        self.assertGreaterEqual(skip.y, window.bottom)

    def test_the_list_spans_the_width_without_the_rail_and_back_is_still_there(self):
        _, result = draw(is_setup_done=False)
        self.assertEqual(rect_of(result, pick(HOME)).x, 10)
        self.assertIn(BACK, actions(result))

    def test_the_rail_is_there_only_after_the_setup(self):
        rail_kinds = lambda result: [action.kind for action in actions(result)]
        self.assertNotIn(ActionKind.OPEN_TOP_SCREEN, rail_kinds(draw(is_setup_done=False)[1]))
        self.assertIn(ActionKind.OPEN_TOP_SCREEN, rail_kinds(draw(is_setup_done=True)[1]))


if __name__ == '__main__':
    unittest.main()
