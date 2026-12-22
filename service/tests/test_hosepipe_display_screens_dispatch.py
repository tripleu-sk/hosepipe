import os
import unittest
from datetime import datetime, timezone

try:
    from PIL import Image
except ImportError:  # the development Python without Pillow: skip cleanly
    Image = None

from hosepipe.contract import Program
from hosepipe.display.ui import (Action, ActionKind, Busy, DeviceData, Keyboard, KeyboardPurpose, Screen, Toast,
                                 UiState)
from hosepipe.i18n import Translator, load_catalogs
from hosepipe.system_protocol import WifiStatus

if Image is not None:
    from hosepipe.display import chrome
    from hosepipe.display.canvas import DEFAULT_FONT_DIRECTORY, Canvas
    from hosepipe.display.screens import draw_screen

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
UNDO = Action(ActionKind.UNDO_DELETE_PROGRAM)


def program(program_id, name):
    return Program(program_id, name, True, 360, frozenset({0}), ((1, 10),))


DATA = DeviceData(reachable=True, now=NOW, programs=(program(1, 'Morning'), program(2, None)))


def draw(ui, data=DATA):
    canvas = Canvas(font_directory=FONT_DIRECTORY)
    return canvas, draw_screen(canvas, data, ui, TRANSLATOR)


@needs_pillow_and_fonts
class OverlayTests(unittest.TestCase):
    def test_a_dialog_replaces_every_target_and_scroll_area(self):
        for screen in (Screen.HOME, Screen.ZONES, Screen.PROGRAM):
            with self.subTest(screen=screen):
                _, plain = draw(UiState(screen=screen))
                _, with_dialog = draw(UiState(screen=screen, confirm_delete_program_id=1))
                _, dialog_only = draw(UiState(screen=Screen.PROGRAM, confirm_delete_program_id=1))
                self.assertGreater(len(plain.targets), 4)
                self.assertEqual(with_dialog.targets, dialog_only.targets)
                self.assertEqual(len(with_dialog.targets), 4)
                self.assertEqual(with_dialog.scroll_areas, ())

    def test_the_dialog_names_the_program_or_its_default_name(self):
        named, _ = draw(UiState(screen=Screen.PROGRAM, confirm_delete_program_id=1))
        unnamed, _ = draw(UiState(screen=Screen.PROGRAM, confirm_delete_program_id=2))
        reference = Canvas(font_directory=FONT_DIRECTORY)
        chrome.delete_dialog(reference, 'Program 2', None, TRANSLATOR)
        text_area = (80, 90, 400, 150)  # the sheet's title and text, whatever lies under the backdrop
        self.assertNotEqual(named.image.crop(text_area).tobytes(), unnamed.image.crop(text_area).tobytes())
        self.assertEqual(unnamed.image.crop(text_area).tobytes(), reference.image.crop(text_area).tobytes())

    def test_the_forget_dialog_replaces_every_target_over_the_network_page(self):
        data = DeviceData(reachable=True, now=NOW, setup_done=True, wifi=WifiStatus(True, 'Home-5G', -52, '10.0.0.5'))
        _, plain = draw(UiState(screen=Screen.NETWORK), data)
        canvas, layout = draw(UiState(screen=Screen.NETWORK, confirm_forget_wifi=True), data)
        self.assertGreater(len(plain.targets), 4)
        self.assertEqual([target.action.kind for target in layout.targets],
                         [ActionKind.CANCEL_FORGET_WIFI, ActionKind.NOTHING, ActionKind.CANCEL_FORGET_WIFI,
                          ActionKind.CONFIRM_FORGET_WIFI])
        self.assertEqual(layout.scroll_areas, ())

    def test_the_forget_dialog_names_the_network(self):
        def sheet_text(ssid):
            data = DeviceData(reachable=True, now=NOW, setup_done=True, wifi=WifiStatus(True, ssid, -52, None))
            return draw(UiState(screen=Screen.NETWORK, confirm_forget_wifi=True), data)[0].image.crop((80, 90, 400, 180))

        self.assertNotEqual(sheet_text('Home-5G').tobytes(), sheet_text('Cafe').tobytes())

    def test_a_missing_program_draws_no_dialog_and_keeps_the_targets(self):
        canvas, layout = draw(UiState(screen=Screen.ZONES, confirm_delete_program_id=99))
        plain_canvas, plain = draw(UiState(screen=Screen.ZONES))
        self.assertEqual(layout, plain)
        self.assertEqual(canvas.image.tobytes(), plain_canvas.image.tobytes())

    def test_the_toast_target_is_appended_to_the_screens_targets(self):
        ui = UiState(screen=Screen.ZONES, toast=Toast('prog.deleted', action=UNDO))
        canvas, layout = draw(ui)
        _, plain = draw(UiState(screen=Screen.ZONES))
        self.assertEqual(layout.targets[:-1], plain.targets)
        self.assertEqual(layout.targets[-1], chrome.toast_target(canvas, ui, TRANSLATOR))
        self.assertEqual(layout.targets[-1].action, UNDO)

    def test_a_toast_without_an_action_adds_no_target(self):
        _, layout = draw(UiState(screen=Screen.ZONES, toast=Toast('toast.stopped')))
        _, plain = draw(UiState(screen=Screen.ZONES))
        self.assertEqual(layout.targets, plain.targets)

    def test_no_toast_target_under_a_dialog(self):
        ui = UiState(screen=Screen.PROGRAM, confirm_delete_program_id=1, toast=Toast('prog.deleted', action=UNDO))
        _, layout = draw(ui)
        self.assertNotIn(UNDO, [target.action for target in layout.targets])

    def test_the_program_screen_belongs_to_the_programs_rail_item(self):
        self.assertIs(chrome.rail_item_of(Screen.PROGRAM), Screen.PROGRAMS)
        self.assertIs(chrome.rail_item_of(Screen.PROGRAMS), Screen.PROGRAMS)

    def test_the_program_screen_draws_the_editor_of_its_program(self):
        _, layout = draw(UiState(screen=Screen.PROGRAM, program_id=1))
        self.assertIn(Action(ActionKind.RUN_PROGRAM), [target.action for target in layout.targets])
        self.assertIn(Action(ActionKind.ASK_DELETE_PROGRAM), [target.action for target in layout.targets])


@needs_pillow_and_fonts
class KeyboardDispatchTests(unittest.TestCase):
    KEYBOARD = Keyboard(KeyboardPurpose.ZONE_NAME)
    KEY_KINDS = {ActionKind.KEY_CHARACTER, ActionKind.KEY_SHIFT, ActionKind.KEY_DELETE, ActionKind.KEY_LAYER,
                 ActionKind.KEY_OK, ActionKind.KEY_CANCEL}

    def test_an_open_keyboard_replaces_the_screens_targets_and_scroll_areas(self):
        for screen in (Screen.HOME, Screen.ZONES, Screen.PROGRAMS):
            with self.subTest(screen=screen):
                _, layout = draw(UiState(screen=screen, keyboard=self.KEYBOARD))
                self.assertTrue(layout.targets)
                self.assertTrue({target.action.kind for target in layout.targets} <= self.KEY_KINDS)
                self.assertEqual(layout.scroll_areas, ())

    def test_without_a_keyboard_the_screen_keeps_its_own_targets(self):
        _, layout = draw(UiState(screen=Screen.ZONES))
        self.assertFalse({target.action.kind for target in layout.targets} & self.KEY_KINDS)
        self.assertTrue(layout.scroll_areas)

    def test_a_toast_with_an_action_adds_no_target_over_the_keyboard(self):
        _, layout = draw(UiState(keyboard=self.KEYBOARD, toast=Toast('prog.deleted', action=UNDO)))
        self.assertNotIn(UNDO, [target.action for target in layout.targets])

    def test_a_delete_dialog_does_not_show_over_the_keyboard(self):
        _, layout = draw(UiState(screen=Screen.PROGRAM, confirm_delete_program_id=1, keyboard=self.KEYBOARD))
        self.assertTrue({target.action.kind for target in layout.targets} <= self.KEY_KINDS)

    def test_an_unreachable_device_shows_its_page_and_no_keyboard_targets(self):
        _, layout = draw(UiState(keyboard=self.KEYBOARD), DeviceData())
        self.assertFalse({target.action.kind for target in layout.targets} & self.KEY_KINDS)


@needs_pillow_and_fonts
class NetworkDispatchTests(unittest.TestCase):
    WIFI_DATA = DeviceData(reachable=True, now=NOW, setup_done=True)

    def kinds(self, layout):
        return {target.action.kind for target in layout.targets}

    def test_the_network_screen_is_wired(self):
        _, layout = draw(UiState(screen=Screen.NETWORK), self.WIFI_DATA)
        self.assertIn(Action(ActionKind.OPEN_SCREEN, Screen.WIFI), [target.action for target in layout.targets])

    def test_the_wifi_screen_is_wired(self):
        _, layout = draw(UiState(screen=Screen.WIFI), self.WIFI_DATA)
        self.assertIn(Action(ActionKind.SCAN_WIFI), [target.action for target in layout.targets])

    def test_both_belong_to_the_settings_rail_item(self):
        self.assertIs(chrome.rail_item_of(Screen.NETWORK), Screen.SETTINGS)
        self.assertIs(chrome.rail_item_of(Screen.WIFI), Screen.SETTINGS)

    def test_a_busy_screen_is_replaced_by_the_working_page_without_any_target(self):
        for busy in Busy:
            with self.subTest(busy=busy):
                _, layout = draw(UiState(screen=Screen.WIFI, busy=busy, wifi_ssid='Home-5G'), self.WIFI_DATA)
                self.assertEqual(layout.targets, ())
                self.assertEqual(layout.scroll_areas, ())

    def test_busy_replaces_whatever_screen_is_current_and_ignores_a_toast_link(self):
        ui = UiState(screen=Screen.HOME, busy=Busy.SCANNING, toast=Toast('prog.deleted', action=UNDO))
        _, layout = draw(ui, self.WIFI_DATA)
        self.assertEqual(layout.targets, ())

    def test_the_keyboard_wins_over_busy(self):
        keyboard = Keyboard(KeyboardPurpose.WIFI_PASSPHRASE)
        _, layout = draw(UiState(screen=Screen.WIFI, busy=Busy.CONNECTING, keyboard=keyboard), self.WIFI_DATA)
        self.assertIn(ActionKind.KEY_OK, self.kinds(layout))

    def test_an_unreachable_device_wins_over_busy(self):
        _, layout = draw(UiState(screen=Screen.WIFI, busy=Busy.SCANNING), DeviceData())
        self.assertIn(ActionKind.OPEN_TOP_SCREEN, self.kinds(layout))

    def test_without_busy_the_screen_is_drawn(self):
        _, layout = draw(UiState(screen=Screen.WIFI), self.WIFI_DATA)
        self.assertTrue(layout.targets)

    def test_the_pages_of_other_units_draw_at_least_a_frame(self):
        for screen in (Screen.CLOCK, Screen.SETUP_DONE):
            with self.subTest(screen=screen):
                _, layout = draw(UiState(screen=screen), self.WIFI_DATA)
                self.assertIn(ActionKind.OPEN_TOP_SCREEN, self.kinds(layout))


if __name__ == '__main__':
    unittest.main()
