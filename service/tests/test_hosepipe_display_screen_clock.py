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
    from hosepipe.display.screens import clock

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

BRATISLAVA_WINTER = datetime(2026, 1, 15, 8, 5, tzinfo=timezone(timedelta(hours=1)))  # 07:05 in UTC
TRANSLATOR = Translator(load_catalogs(), 'en')
CHANGE_KINDS = (ActionKind.CHANGE_CLOCK_HOUR, ActionKind.CHANGE_CLOCK_MINUTE, ActionKind.CHANGE_CLOCK_DAY,
                ActionKind.CHANGE_CLOCK_MONTH, ActionKind.CHANGE_CLOCK_YEAR)
CONTENT_BOX_WITHOUT_RAIL = Rect(10, theme.CONTENT_TOP, 460, theme.CONTENT_BOTTOM - theme.CONTENT_TOP)


def data_of(now=BRATISLAVA_WINTER, is_setup=False, is_clock_synchronised=False):
    return DeviceData(reachable=True, now=now, setup_done=not is_setup, is_clock_synchronised=is_clock_synchronised)


class ClockFieldsTest(unittest.TestCase):
    @unittest.skipIf(Image is None, 'Pillow is missing')
    def test_values_come_from_the_device_time_in_its_own_zone(self):
        fields = clock.clock_fields(BRATISLAVA_WINTER)
        self.assertEqual([field.value for field in fields], ['08', '05', '15', '1', '2026'])
        self.assertEqual([field.kind for field in fields], list(CHANGE_KINDS))
        self.assertEqual([field.label_key for field in fields],
                         ['clock.h', 'clock.m', 'clock.d', 'clock.mo', 'clock.y'])


@needs_pillow_and_fonts
class DrawTest(unittest.TestCase):
    def draw(self, data=None, offset=0, toast=None):
        canvas = Canvas(font_directory=FONT_DIRECTORY)
        ui = UiState(screen=Screen.CLOCK, scroll_offsets={'clock': offset}, toast=toast)
        return clock.draw(canvas, data or data_of(), ui, TRANSLATOR)

    def change_targets(self, layout):
        return [target for target in layout.targets if target.action.kind in CHANGE_KINDS]

    def test_header_has_a_back_button(self):
        self.assertIn(Action(ActionKind.BACK), [target.action for target in self.draw().targets])

    def test_five_stepper_pairs_step_by_one_in_both_directions(self):
        layout = self.draw(offset=1000)  # scrolled to the end; the first row is out of the window
        actions = {(target.action.kind, target.action.value) for target in self.change_targets(layout)}
        layout_top = self.draw()
        actions |= {(target.action.kind, target.action.value) for target in self.change_targets(layout_top)}
        self.assertEqual(actions, {(kind, step) for kind in CHANGE_KINDS for step in (-1, 1)})

    def test_targets_are_clipped_to_the_list_window(self):
        for data in (data_of(), data_of(is_setup=True)):
            window = clock.list_window(data)
            for offset in (0, 30, 1000):
                for target in self.change_targets(self.draw(data, offset=offset)):
                    self.assertEqual(target.rect.intersection(window), target.rect)

    def test_the_list_scrolls_and_is_reported(self):
        (area,) = self.draw().scroll_areas
        self.assertEqual((area.name, area.rect, area.content_height),
                         ('clock', clock.list_window(data_of()), 5 * clock.ROW_HEIGHT))

    def test_under_settings_there_is_no_continue_button_and_the_list_reaches_the_bottom(self):
        layout = self.draw(data_of(is_setup=False))
        self.assertNotIn(ActionKind.CONTINUE_SETUP, [target.action.kind for target in layout.targets])
        self.assertEqual(clock.list_window(data_of(is_setup=False)).bottom, theme.CONTENT_BOTTOM)

    def test_in_the_setup_a_full_width_continue_button_sits_under_the_list(self):
        data = data_of(is_setup=True)
        (button,) = [target for target in self.draw(data).targets if target.action.kind is ActionKind.CONTINUE_SETUP]
        self.assertEqual(button.rect, Rect(10, theme.CONTENT_BOTTOM - theme.BUTTON_HEIGHT, 460, theme.BUTTON_HEIGHT))
        self.assertEqual(clock.list_window(data).bottom, theme.CONTENT_BOTTOM - 50)
        self.assertEqual(clock.list_window(data).width, 460)

    def test_synchronised_clock_has_no_steppers_and_no_scroll_area(self):
        layout = self.draw(data_of(is_clock_synchronised=True))
        self.assertEqual(self.change_targets(layout), [])
        self.assertEqual(layout.scroll_areas, ())

    def test_synchronised_clock_in_the_setup_still_has_the_continue_button(self):
        # Found on the board: "Continue without Wi-Fi" on a device whose clock the network keeps was a dead end.
        layout = self.draw(data_of(is_setup=True, is_clock_synchronised=True))
        self.assertIn(ActionKind.CONTINUE_SETUP, [target.action.kind for target in layout.targets])

    def test_without_a_device_time_only_the_frame_is_drawn(self):
        layout = self.draw(data_of(now=None, is_setup=True))
        self.assertEqual([target.action for target in layout.targets], [Action(ActionKind.BACK)])
        self.assertEqual(layout.scroll_areas, ())

    def test_nothing_is_touchable_below_the_content_box(self):
        for data in (data_of(), data_of(is_setup=True)):
            for target in self.draw(data, offset=1000).targets:
                if target.action.kind is ActionKind.OPEN_TOP_SCREEN:  # the rail runs the full height
                    continue
                self.assertLessEqual(target.rect.bottom, theme.CONTENT_BOTTOM)

    def test_the_toast_is_centred_in_the_box_without_the_rail_during_the_setup(self):
        canvas = Canvas(font_directory=FONT_DIRECTORY)
        with mock.patch('hosepipe.display.chrome.toast') as toast:
            clock.draw(canvas, data_of(is_setup=True), UiState(screen=Screen.CLOCK, toast=Toast('toast.stopped')),
                       TRANSLATOR)
        self.assertEqual(toast.call_args.args[3], CONTENT_BOX_WITHOUT_RAIL)


if __name__ == '__main__':
    unittest.main()
