import os
import unittest
from datetime import datetime, timezone

try:
    from PIL import Image
except ImportError:  # the development Python without Pillow: skip cleanly
    Image = None

from hosepipe.display import theme
from hosepipe.display.ui import Action, ActionKind, DeviceData, Rect, Screen, UiState
from hosepipe.i18n import Translator, load_catalogs
from hosepipe.system_protocol import WifiStatus

if Image is not None:
    from hosepipe.display.canvas import DEFAULT_FONT_DIRECTORY, Canvas
    from hosepipe.display.screens import settings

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


CONNECTED = WifiStatus(connected=True, ssid='Garden', signal_dbm=-55, address='192.168.1.20')
OFFLINE = WifiStatus(connected=False, ssid=None, signal_dbm=None, address=None)


def data_of(language='en', time_zone='Europe/Bratislava', now=WINTER, wifi=CONNECTED):
    return DeviceData(reachable=True, now=now, language=language, time_zone=time_zone, wifi=wifi, setup_done=True)


class ValueTextTest(unittest.TestCase):
    @unittest.skipIf(Image is None, 'Pillow is missing')
    def test_time_zone_value_is_city_and_offset_at_the_device_time(self):
        self.assertEqual(settings.time_zone_value('Europe/Bratislava', data_of(now=WINTER)), 'Bratislava · UTC+1')
        self.assertEqual(settings.time_zone_value('Europe/Bratislava', data_of(now=SUMMER)), 'Bratislava · UTC+2')

    @unittest.skipIf(Image is None, 'Pillow is missing')
    def test_utc_is_not_said_twice(self):
        self.assertEqual(settings.time_zone_value('UTC', data_of()), 'UTC')

    @unittest.skipIf(Image is None, 'Pillow is missing')
    def test_time_zone_value_without_a_device_time_is_the_city(self):
        self.assertEqual(settings.time_zone_value('Europe/Bratislava', DeviceData()), 'Bratislava')

    @unittest.skipIf(Image is None, 'Pillow is missing')
    def test_network_value_for_each_wifi_state(self):
        self.assertEqual(settings.network_value(data_of(wifi=CONNECTED), TRANSLATOR), 'Garden')
        self.assertEqual(settings.network_value(data_of(wifi=OFFLINE), TRANSLATOR), 'no network')
        self.assertEqual(settings.network_value(data_of(wifi=None), TRANSLATOR), settings.NO_VALUE)

    @unittest.skipIf(Image is None, 'Pillow is missing')
    def test_clock_value_is_the_device_time_or_nothing(self):
        self.assertEqual(settings.clock_value(data_of()), '13:05')
        self.assertEqual(settings.clock_value(DeviceData()), '')

    @unittest.skipIf(Image is None, 'Pillow is missing')
    def test_link_rows_hold_values_and_actions_in_order(self):
        rows = settings.link_rows(data_of(language='sk'), Translator(load_catalogs(), 'sk'))
        self.assertEqual([(row.label, row.value) for row in rows],
                         [('Wi-Fi sieť', 'Garden'), ('Dátum a čas', '13:05'), ('Jazyk', 'Slovenčina'),
                          ('Časové pásmo', 'Bratislava · UTC+1'), ('Home Assistant', '–'),
                          ('Spustiť sprievodcu znova', ''), ('Verzia', '–')])
        self.assertEqual([row.action for row in rows],
                         [Action(ActionKind.OPEN_SCREEN, Screen.NETWORK), Action(ActionKind.OPEN_SCREEN, Screen.CLOCK),
                          Action(ActionKind.OPEN_SCREEN, Screen.LANGUAGE),
                          Action(ActionKind.OPEN_SCREEN, Screen.TIME_ZONE),
                          Action(ActionKind.OPEN_SCREEN, Screen.HOME_ASSISTANT), Action(ActionKind.RESTART_SETUP),
                          Action(ActionKind.NOTHING)])

    @unittest.skipIf(Image is None, 'Pillow is missing')
    def test_version_row_names_the_release_and_the_system(self):
        cases = (('v1.0.0', 'b', 'v1.0.0 · system B'), ('v1.0.0', None, 'v1.0.0'), (None, 'a', '–'))
        for version, slot, expected in cases:
            with self.subTest(version=version, slot=slot):
                data = DeviceData(reachable=True, now=WINTER, software_version=version, system_slot=slot)
                row = settings.link_rows(data, TRANSLATOR)[-1]
                self.assertEqual((row.label, row.value, row.action), ('Version', expected, Action(ActionKind.NOTHING)))


@needs_pillow_and_fonts
class DrawTest(unittest.TestCase):
    def draw(self, offset=0, data=None):
        canvas = Canvas(font_directory=FONT_DIRECTORY)
        ui = UiState(screen=Screen.SETTINGS, scroll_offsets={'settings': offset})
        return settings.draw(canvas, data or data_of(), ui, TRANSLATOR)

    def row_targets(self, layout):
        return [target for target in layout.targets if target.rect.x >= theme.CONTENT_LEFT
                and target.action.kind in (ActionKind.OPEN_SCREEN, ActionKind.RESTART_SETUP, ActionKind.NOTHING)]

    def test_the_first_five_rows_open_their_pages_in_the_order_of_the_spec_inside_the_window(self):
        targets = self.row_targets(self.draw())
        self.assertEqual([target.action for target in targets],
                         [Action(ActionKind.OPEN_SCREEN, Screen.NETWORK), Action(ActionKind.OPEN_SCREEN, Screen.CLOCK),
                          Action(ActionKind.OPEN_SCREEN, Screen.LANGUAGE),
                          Action(ActionKind.OPEN_SCREEN, Screen.TIME_ZONE),
                          Action(ActionKind.OPEN_SCREEN, Screen.HOME_ASSISTANT)])
        for target in targets:
            self.assertEqual(target.rect.intersection(WINDOW), target.rect)

    def test_at_the_top_the_last_row_is_only_cut_by_the_window(self):
        targets = self.row_targets(self.draw())
        self.assertEqual(targets[0].action, Action(ActionKind.OPEN_SCREEN, Screen.NETWORK))
        self.assertEqual(targets[-1].action, Action(ActionKind.OPEN_SCREEN, Screen.HOME_ASSISTANT))
        self.assertEqual(targets[-1].rect.bottom, WINDOW.bottom)
        self.assertLess(targets[-1].rect.height, settings.ROW_HEIGHT)

    def test_scroll_area_is_the_window_and_covers_the_seven_rows(self):
        (area,) = self.draw().scroll_areas
        self.assertEqual((area.name, area.rect, area.content_height), ('settings', WINDOW, settings.rows_height(7)))

    def test_a_stale_offset_is_clamped_to_the_end(self):
        last = self.row_targets(self.draw(offset=10_000))[-1]
        self.assertEqual((last.rect.bottom, last.rect.height), (WINDOW.bottom, settings.ROW_HEIGHT))

    def test_the_wizard_row_restarts_the_setup(self):
        targets = self.row_targets(self.draw(offset=1000))
        self.assertEqual(targets[-2].action, Action(ActionKind.RESTART_SETUP))
        self.assertEqual(targets[-1].action, Action(ActionKind.NOTHING))
        self.assertEqual(targets[-1].rect.height, settings.ROW_HEIGHT)

    def test_a_row_cut_by_the_window_reacts_only_where_it_is_visible(self):
        row = settings.row_rect(WINDOW, 0, 20)
        (target,) = settings.visible_targets(row, WINDOW, Action(ActionKind.BACK))
        self.assertEqual(target.rect, Rect(WINDOW.x, WINDOW.y, WINDOW.width, settings.ROW_HEIGHT - 20))

    def test_a_row_wholly_above_the_window_has_no_target(self):
        row = settings.row_rect(WINDOW, 0, 100)
        self.assertEqual(settings.visible_targets(row, WINDOW, Action(ActionKind.BACK)), [])

    def test_unreachable_device_still_draws(self):
        layout = self.draw(data=DeviceData(setup_done=True))
        self.assertEqual(len(self.row_targets(layout)), 5)


if __name__ == '__main__':
    unittest.main()
