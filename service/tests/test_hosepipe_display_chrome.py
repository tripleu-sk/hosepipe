import os
import unittest
from datetime import datetime, timezone
from unittest import mock

try:
    from PIL import Image, ImageChops
except ImportError:  # the development Python without Pillow: skip cleanly
    Image = None

from hosepipe.display import icons, theme
from hosepipe.display.ui import RAIL_SCREENS, Action, ActionKind, DeviceData, Rect, Screen, Toast, UiState
from hosepipe.i18n import Translator, load_catalogs
from hosepipe.system_protocol import WifiStatus

if Image is not None:
    from hosepipe.display.canvas import DEFAULT_FONT_DIRECTORY, Canvas
    from hosepipe.display.screens import frame
    from hosepipe.display.chrome import (CONTENT_BOX_WITHOUT_RAIL, FONT_RAIL_SMALL, RAIL_LABEL_PADDING_X_TIGHT,
                                         begin_frame, brand_strip, confirm_dialog, delete_dialog, header,
                                         header_right_area, rail, rail_item_of, status_text, toast, toast_target,
                                         unreachable_notice)
    from hosepipe.display.chrome import SignalIcon, signal_icon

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

BACK = Action(ActionKind.BACK)
NOW = datetime(2026, 12, 10, 13, 5, tzinfo=timezone.utc)  # a Thursday
CATALOGS = load_catalogs()
RAIL_COUNT = len(RAIL_SCREENS)
LONG_TITLE = 'A title so long that it could never fit next to anything at all ' * 3


def new_canvas():
    canvas = Canvas(font_directory=FONT_DIRECTORY)
    begin_frame(canvas)
    return canvas


def ink(canvas, blank=None):
    """Bounding box of what differs from a fresh frame (or from `blank`), or None."""
    return ImageChops.difference(canvas.image, (blank or new_canvas()).image).getbbox()


@needs_pillow_and_fonts  # chrome imports the canvas, which needs Pillow even though status_text does not
class StatusTextTests(unittest.TestCase):
    def test_english(self):
        self.assertEqual(status_text(DeviceData(reachable=True, now=NOW), Translator(CATALOGS, 'en')),
                         'Thu 10/12 · 13:05')

    def test_slovak(self):
        self.assertEqual(status_text(DeviceData(reachable=True, now=NOW), Translator(CATALOGS, 'sk')),
                         'Št 10. 12. · 13:05')

    def test_empty_without_a_time(self):
        self.assertEqual(status_text(DeviceData(), Translator(CATALOGS, 'en')), '')


@unittest.skipIf(Image is None, 'Pillow is not installed')
class RailItemTests(unittest.TestCase):
    def test_zone_belongs_to_the_zones_item(self):
        self.assertIs(rail_item_of(Screen.ZONE), Screen.ZONES)

    def test_program_editor_belongs_to_the_programs_item(self):
        self.assertIs(rail_item_of(Screen.PROGRAM), Screen.PROGRAMS)

    def test_rail_screens_are_their_own_item(self):
        for screen in RAIL_SCREENS:
            self.assertIs(rail_item_of(screen), screen)


@needs_pillow_and_fonts
class RailTests(unittest.TestCase):
    def setUp(self):
        self.translator = Translator(CATALOGS, 'en')

    def draw(self, current, pressed=None):
        canvas = new_canvas()
        return canvas, rail(canvas, current, pressed, self.translator)

    def test_five_targets_tile_the_full_height(self):
        _, targets = self.draw(Screen.HOME)
        self.assertEqual(len(targets), 5)
        self.assertEqual(targets[0].rect.y, 0)
        for above, below in zip(targets, targets[1:]):
            self.assertEqual(above.rect.bottom, below.rect.y)
        self.assertEqual(targets[-1].rect.bottom, theme.SCREEN_HEIGHT)
        self.assertEqual({target.rect.width for target in targets}, {theme.RAIL_WIDTH})
        self.assertEqual({target.rect.x for target in targets}, {0})

    def test_actions_follow_the_rail_order(self):
        _, targets = self.draw(Screen.HOME)
        self.assertEqual([target.action for target in targets],
                         [Action(ActionKind.OPEN_TOP_SCREEN, screen) for screen in RAIL_SCREENS])

    def bar_colours(self, canvas, targets):
        return [canvas.image.getpixel((1, target.rect.y + target.rect.height // 2)) for target in targets]

    def test_only_the_current_item_has_the_ok_bar(self):
        canvas, targets = self.draw(Screen.PROGRAMS)
        self.assertEqual([colour == theme.OK for colour in self.bar_colours(canvas, targets)],
                         [screen is Screen.PROGRAMS for screen in RAIL_SCREENS])

    def test_a_zone_screen_marks_the_zones_item(self):
        canvas, targets = self.draw(Screen.ZONE)
        self.assertEqual(self.bar_colours(canvas, targets)[1], theme.OK)

    def test_background_and_border(self):
        canvas, _ = self.draw(Screen.HOME)
        self.assertEqual(canvas.image.getpixel((30, 54 + 3)), theme.SHADE)  # top of the second, not current, item
        self.assertNotEqual(canvas.image.getpixel((theme.RAIL_WIDTH - 1, 100)), theme.SURFACE)
        self.assertEqual(canvas.image.getpixel((theme.RAIL_WIDTH, 100)), theme.SURFACE)

    def test_pressed_item_is_brighter(self):
        plain, _ = self.draw(Screen.HOME)
        held, _ = self.draw(Screen.HOME, Action(ActionKind.OPEN_TOP_SCREEN, Screen.ZONES))
        probe = (30, 54 + 4)
        self.assertGreater(sum(held.image.getpixel(probe)), sum(plain.image.getpixel(probe)))

    def test_one_canvas_follows_language_current_item_and_press_changes(self):
        canvas = new_canvas()
        rail_box = (0, 0, theme.RAIL_WIDTH, theme.SCREEN_HEIGHT)
        zones_action = Action(ActionKind.OPEN_TOP_SCREEN, Screen.ZONES)
        for language, current, pressed in (('en', Screen.HOME, None), ('sk', Screen.HOME, None),
                                           ('sk', Screen.ZONES, None), ('sk', Screen.ZONES, zones_action),
                                           ('en', Screen.HOME, None)):
            with self.subTest(language=language, current=current, pressed=pressed):
                translator = Translator(CATALOGS, language)
                rail(canvas, current, pressed, translator)
                fresh = new_canvas()
                rail(fresh, current, pressed, translator)
                self.assertEqual(canvas.image.crop(rail_box).tobytes(), fresh.image.crop(rail_box).tobytes())

    def rail_labels(self, language):
        """(text, size) of every label the rail draws."""
        with mock.patch.object(Canvas, 'text', autospec=True, side_effect=Canvas.text) as text:
            rail(new_canvas(), Screen.HOME, None, Translator(CATALOGS, language))
        return [(call.args[3], call.args[4]) for call in text.call_args_list]

    def test_every_label_is_shown_in_full_in_every_language(self):
        for language in ('en', 'sk', 'cs'):
            with self.subTest(language):
                translator = Translator(CATALOGS, language)
                expected = [translator.text(f'nav.{screen.value}') for screen in RAIL_SCREENS]
                self.assertEqual([label for label, _ in self.rail_labels(language)], expected)

    def test_a_label_that_does_not_fit_is_drawn_one_pixel_smaller(self):
        sizes = dict(self.rail_labels('sk'))
        self.assertEqual(sizes['Nastavenia'], FONT_RAIL_SMALL)
        self.assertEqual(sizes['Domov'], theme.FONT_RAIL)

    def test_a_label_too_wide_even_when_smaller_gets_a_narrower_margin_before_the_ellipsis(self):
        label = 'Indstillinger.'  # wider than the normal room at the small size, not wider than the tight room
        inner_width = theme.RAIL_WIDTH - 1
        canvas = new_canvas()
        self.assertGreater(canvas.text_width(label, FONT_RAIL_SMALL), inner_width - 2 * theme.RAIL_LABEL_PADDING_X)
        self.assertLessEqual(canvas.text_width(label, FONT_RAIL_SMALL), inner_width - 2 * RAIL_LABEL_PADDING_X_TIGHT)
        catalogs = {language: {**catalog, 'nav.settings': label} for language, catalog in CATALOGS.items()}
        with mock.patch.object(Canvas, 'text', autospec=True, side_effect=Canvas.text) as text:
            rail(canvas, Screen.HOME, None, Translator(catalogs, 'en'))
        self.assertIn((label, FONT_RAIL_SMALL), [(call.args[3], call.args[4]) for call in text.call_args_list])

    def test_ink_stays_in_the_rail_in_slovak_too(self):
        canvas = new_canvas()
        rail(canvas, Screen.HOME, None, Translator(CATALOGS, 'sk'))
        self.assertLessEqual(ink(canvas)[2], theme.RAIL_WIDTH)


@needs_pillow_and_fonts
class HeaderTests(unittest.TestCase):
    RIGHT_TEXT = 'Thu 10/12 · 13:05'

    def test_no_back_no_target(self):
        self.assertEqual(header(new_canvas(), 'Zones', self.RIGHT_TEXT, None), ())

    def test_back_target_geometry(self):
        (target,) = header(new_canvas(), 'Zone 3', self.RIGHT_TEXT, None, back=BACK)
        self.assertEqual(target.action, BACK)
        self.assertEqual((target.rect.x, target.rect.width, target.rect.height), (theme.CONTENT_LEFT - 8, 44, 36))
        self.assertEqual(target.rect.y + 18, theme.CONTENT_TOP + theme.HEADER_HEIGHT // 2)

    def test_title_keeps_a_gap_from_the_back_button(self):
        back_only = new_canvas()
        (target,) = header(back_only, '', '', None, back=BACK)
        both = new_canvas()
        header(both, 'Zone 3', '', None, back=BACK)
        title = ImageChops.difference(both.image, back_only.image).getbbox()
        self.assertGreaterEqual(title[0], target.rect.right + theme.HEADER_BACK_GAP)

    def test_title_never_reaches_the_right_text(self):
        for back in (None, BACK):
            with self.subTest(back=back):
                right_only = new_canvas()
                header(right_only, '', self.RIGHT_TEXT, None, back=back)
                both = new_canvas()
                header(both, LONG_TITLE, self.RIGHT_TEXT, None, back=back)
                back_only = new_canvas()
                header(back_only, '', '', None, back=back)
                right_text_left = ImageChops.difference(right_only.image, back_only.image).getbbox()[0]
                title = ImageChops.difference(both.image, right_only.image).getbbox()
                self.assertIsNotNone(title)
                self.assertLessEqual(title[2], right_text_left)

    def test_right_text_is_right_aligned_in_the_content_box(self):
        canvas = new_canvas()
        header(canvas, '', self.RIGHT_TEXT, None)
        self.assertLessEqual(ink(canvas)[2], theme.CONTENT_LEFT + theme.CONTENT_WIDTH)
        self.assertGreaterEqual(ink(canvas)[2], theme.CONTENT_LEFT + theme.CONTENT_WIDTH - 3)

    def test_header_can_span_the_box_without_the_rail(self):
        canvas = new_canvas()
        (target,) = header(canvas, '', self.RIGHT_TEXT, None, back=BACK, content=CONTENT_BOX_WITHOUT_RAIL)
        self.assertEqual(target.rect.x, CONTENT_BOX_WITHOUT_RAIL.x - theme.BACK_BUTTON_OVERHANG)
        self.assertLessEqual(ink(canvas)[2], CONTENT_BOX_WITHOUT_RAIL.right)
        self.assertGreaterEqual(ink(canvas)[2], CONTENT_BOX_WITHOUT_RAIL.right - 3)

    def test_header_without_right_text_gives_the_title_the_whole_width(self):
        canvas = new_canvas()
        header(canvas, LONG_TITLE, '', None)
        self.assertGreater(ink(canvas)[2], theme.CONTENT_LEFT + theme.CONTENT_WIDTH - 20)
        self.assertLessEqual(ink(canvas)[2], theme.CONTENT_LEFT + theme.CONTENT_WIDTH)

    def test_reserved_right_area_is_right_aligned_36_high_and_centred_on_the_header(self):
        area = header_right_area(120)
        self.assertEqual((area.right, area.width, area.height), (theme.CONTENT_LEFT + theme.CONTENT_WIDTH, 120, 36))
        self.assertEqual(area.y + 18, theme.CONTENT_TOP + theme.HEADER_HEIGHT // 2)

    def test_title_stays_left_of_the_reserved_area(self):
        area = header_right_area(120)
        for right_text in ('', self.RIGHT_TEXT):
            with self.subTest(right_text=right_text):
                canvas = new_canvas()
                header(canvas, LONG_TITLE, right_text, None, right_targets_width=area.width)
                self.assertLessEqual(ink(canvas)[2], area.x)

    def test_nothing_reserved_keeps_the_whole_width(self):
        canvas = new_canvas()
        header(canvas, LONG_TITLE, '', None, right_targets_width=0)
        self.assertGreater(ink(canvas)[2], theme.CONTENT_LEFT + theme.CONTENT_WIDTH - 20)


def connected(signal_dbm):
    return WifiStatus(True, 'home', signal_dbm, '192.168.1.5')


@needs_pillow_and_fonts
class SignalIconTests(unittest.TestCase):
    def test_unknown_wifi_is_struck(self):
        self.assertEqual(signal_icon(None), SignalIcon(0, theme.DANGER, True))

    def test_disconnected_is_struck(self):
        self.assertEqual(signal_icon(WifiStatus(False, None, None, None)), SignalIcon(0, theme.DANGER, True))

    def test_connected_without_a_signal_has_no_bars_lit(self):
        self.assertEqual(signal_icon(connected(None)), SignalIcon(0, theme.TEXT, False))

    def test_bars_follow_the_signal_and_a_single_bar_warns(self):
        for dbm, lit, colour in ((-50, 4, theme.TEXT), (-70, 2, theme.TEXT), (-85, 1, theme.WARN)):
            with self.subTest(dbm=dbm):
                self.assertEqual(signal_icon(connected(dbm)), SignalIcon(lit, colour, False))

    def draw(self, wifi):
        canvas = new_canvas()
        targets = header(canvas, 'Zones', self.RIGHT, None, signal=signal_icon(wifi))
        return canvas, targets

    RIGHT = 'Thu 10/12 · 13:05'

    def test_header_returns_the_network_target_around_the_icon(self):
        _, targets = self.draw(connected(-50))
        (target,) = targets
        self.assertEqual(target.action, Action(ActionKind.OPEN_NETWORK))
        self.assertEqual((target.rect.y, target.rect.height), (theme.CONTENT_TOP, theme.HEADER_HEIGHT))
        self.assertGreaterEqual(target.rect.width, 36)
        right_width = new_canvas().text_width(self.RIGHT, theme.FONT_LABEL)
        icon_right = theme.CONTENT_LEFT + theme.CONTENT_WIDTH - right_width - 8
        self.assertTrue(target.rect.x <= icon_right - icons.SIGNAL_ICON_WIDTH < icon_right <= target.rect.right)

    def test_header_without_a_signal_has_no_network_target(self):
        self.assertEqual(header(new_canvas(), 'Zones', self.RIGHT, None), ())

    def test_a_weak_signal_is_drawn_in_the_warning_colour(self):
        canvas, (target,) = self.draw(connected(-85))
        found = {canvas.image.getpixel((x, y))[:3] for x in range(target.rect.x, target.rect.right)
                 for y in range(target.rect.y, target.rect.bottom)}
        self.assertIn(theme.WARN[:3], found)

    def test_a_struck_icon_has_a_danger_pixel(self):
        canvas, (target,) = self.draw(None)
        found = {canvas.image.getpixel((x, y))[:3] for x in range(target.rect.x, target.rect.right)
                 for y in range(target.rect.y, target.rect.bottom)}
        self.assertIn(theme.DANGER[:3], found)

    def test_title_stays_left_of_the_icon(self):
        icon_only, with_title = new_canvas(), new_canvas()
        (target,) = header(icon_only, '', '', None, signal=signal_icon(connected(-50)))
        header(with_title, LONG_TITLE, '', None, signal=signal_icon(connected(-50)))
        icon_left = target.rect.x + (target.rect.width - icons.SIGNAL_ICON_WIDTH) // 2
        title = ImageChops.difference(with_title.image, icon_only.image).getbbox()
        self.assertLessEqual(title[2], icon_left)


@needs_pillow_and_fonts
class OpenFrameSignalTests(unittest.TestCase):
    def targets(self, setup_done, right_text=None):
        data = DeviceData(now=NOW, wifi=connected(-50), setup_done=setup_done)
        return frame.open_frame(new_canvas(), data, UiState(), Translator(CATALOGS, 'en'), 'Zones', right_text)

    def has_network_target(self, targets):
        return any(target.action == Action(ActionKind.OPEN_NETWORK) for target in targets)

    def test_shown_with_date_and_time(self):
        self.assertTrue(self.has_network_target(self.targets(True)))

    def test_not_shown_during_the_first_run_setup(self):
        self.assertFalse(self.has_network_target(self.targets(False)))

    def test_not_shown_with_an_explicit_right_text(self):
        self.assertFalse(self.has_network_target(self.targets(True, 'custom')))


@needs_pillow_and_fonts
class ToastTests(unittest.TestCase):
    def setUp(self):
        self.translator = Translator(CATALOGS, 'en')

    def test_nothing_is_drawn_without_a_toast(self):
        canvas = new_canvas()
        toast(canvas, UiState(), self.translator)
        self.assertIsNone(ink(canvas))

    def test_pill_is_centred_in_the_content_box_above_the_bottom_margin(self):
        canvas = new_canvas()
        toast(canvas, UiState(toast=Toast('toast.stopped')), self.translator)
        left, top, right, bottom = ink(canvas)
        centre = theme.CONTENT_LEFT + theme.CONTENT_WIDTH / 2
        self.assertAlmostEqual((left + right) / 2, centre, delta=1.5)
        self.assertEqual(bottom, theme.CONTENT_BOTTOM - theme.TOAST_BOTTOM_MARGIN)
        self.assertGreaterEqual(bottom - top, theme.TOAST_MIN_HEIGHT)

    def test_pill_is_centred_in_the_wider_box_without_the_rail(self):
        canvas = new_canvas()
        toast(canvas, UiState(toast=Toast('toast.stopped')), self.translator, CONTENT_BOX_WITHOUT_RAIL)
        left, _, right, bottom = ink(canvas)
        self.assertAlmostEqual((left + right) / 2, CONTENT_BOX_WITHOUT_RAIL.x + CONTENT_BOX_WITHOUT_RAIL.width / 2,
                               delta=1.5)
        self.assertEqual(bottom, theme.CONTENT_BOTTOM - theme.TOAST_BOTTOM_MARGIN)

    def test_pill_is_white_with_dark_text(self):
        canvas = new_canvas()
        toast(canvas, UiState(toast=Toast('toast.stopped')), self.translator)
        left, top, right, bottom = ink(canvas)
        self.assertEqual(canvas.image.getpixel((left + 4, (top + bottom) // 2)), theme.WHITE)
        pill = canvas.image.crop((left, top, right, bottom))
        self.assertIn(theme.SURFACE, [pixel for _, pixel in pill.getcolors()])

    def test_placeholders_are_filled_from_the_values(self):
        with_value, other_value = new_canvas(), new_canvas()
        toast(with_value, UiState(toast=Toast('toast.zoneOn', (('n', 3),))), self.translator)
        toast(other_value, UiState(toast=Toast('toast.zoneOn', (('n', 11),))), self.translator)
        self.assertNotEqual(with_value.image.tobytes(), other_value.image.tobytes())

    def test_a_very_long_text_stays_inside_the_content_box(self):
        canvas = new_canvas()
        toast(canvas, UiState(toast=Toast('no.such.key.' + 'x' * 200)), self.translator)
        left, _, right, _ = ink(canvas)
        self.assertGreaterEqual(left, theme.CONTENT_LEFT)
        self.assertLessEqual(right, theme.CONTENT_LEFT + theme.CONTENT_WIDTH)

    UNDO = Action(ActionKind.UNDO_DELETE_PROGRAM)

    def test_target_covers_exactly_the_drawn_pill_and_carries_the_action(self):
        state = UiState(toast=Toast('prog.deleted', action=self.UNDO))
        canvas = new_canvas()
        toast(canvas, state, self.translator)
        target = toast_target(new_canvas(), state, self.translator)
        left, top, right, bottom = ink(canvas)
        self.assertEqual(target.action, self.UNDO)
        self.assertEqual((target.rect.x, target.rect.y, target.rect.right, target.rect.bottom),
                         (left, top, right, bottom))

    def test_no_target_without_a_toast_or_without_an_action(self):
        canvas = new_canvas()
        self.assertIsNone(toast_target(canvas, UiState(), self.translator))
        self.assertIsNone(toast_target(canvas, UiState(toast=Toast('toast.stopped')), self.translator))

    def test_link_makes_the_pill_wider_and_is_underlined_inside_it(self):
        plain, linked = new_canvas(), new_canvas()
        toast(plain, UiState(toast=Toast('prog.deleted')), self.translator)
        toast(linked, UiState(toast=Toast('prog.deleted', action=self.UNDO)), self.translator)
        left, top, right, bottom = ink(linked)
        self.assertGreater(right - left, ink(plain)[2] - ink(plain)[0])
        underline = [linked.image.getpixel((x, y)) == theme.SURFACE
                     for y in range(top, bottom) for x in range(right - 40, right - 20)]
        self.assertTrue(any(underline))

    def test_long_text_with_link_stays_inside_the_content_box(self):
        canvas = new_canvas()
        toast(canvas, UiState(toast=Toast('no.such.key.' + 'x' * 200, action=self.UNDO)), self.translator)
        left, _, right, _ = ink(canvas)
        self.assertGreaterEqual(left, theme.CONTENT_LEFT)
        self.assertLessEqual(right, theme.CONTENT_LEFT + theme.CONTENT_WIDTH)


@needs_pillow_and_fonts
class DeleteDialogTests(unittest.TestCase):
    def setUp(self):
        self.translator = Translator(CATALOGS, 'en')

    def draw(self, name='Morning', pressed=None):
        canvas = new_canvas()
        return canvas, delete_dialog(canvas, name, pressed, self.translator)

    def test_four_targets_in_order(self):
        _, targets = self.draw()
        self.assertEqual([target.action.kind for target in targets],
                         [ActionKind.CANCEL_DELETE_PROGRAM, ActionKind.NOTHING, ActionKind.CANCEL_DELETE_PROGRAM,
                          ActionKind.CONFIRM_DELETE_PROGRAM])
        self.assertEqual(targets[0].rect, Rect(0, 0, theme.SCREEN_WIDTH, theme.SCREEN_HEIGHT))

    def test_sheet_is_330_wide_and_centred(self):
        _, (_, sheet, _, _) = self.draw()
        self.assertEqual(sheet.rect.width, 330)
        self.assertEqual(sheet.rect.x * 2 + sheet.rect.width, theme.SCREEN_WIDTH)
        self.assertAlmostEqual(sheet.rect.y * 2 + sheet.rect.height, theme.SCREEN_HEIGHT, delta=1)

    def test_buttons_are_equal_apart_and_inside_the_sheet(self):
        _, (_, sheet, cancel, confirm) = self.draw()
        self.assertEqual(cancel.rect.width, confirm.rect.width)
        self.assertEqual(confirm.rect.x - cancel.rect.right, 8)
        for button_target in (cancel, confirm):
            self.assertTrue(sheet.rect.contains(button_target.rect.x, button_target.rect.y))
            self.assertTrue(sheet.rect.contains(button_target.rect.right - 1, button_target.rect.bottom - 1))

    def test_backdrop_darkens_the_whole_screen_and_the_sheet_is_a_card(self):
        canvas, (_, sheet, _, _) = self.draw()
        darkened = canvas.image.getpixel((5, 5))
        self.assertLess(sum(darkened), sum(theme.SURFACE))
        rail_pixel = canvas.image.getpixel((theme.RAIL_WIDTH // 2, theme.SCREEN_HEIGHT // 2))
        self.assertNotEqual(rail_pixel, theme.SHADE)  # the rail lies under the backdrop too
        self.assertEqual(canvas.image.getpixel((sheet.rect.x + 8, sheet.rect.y + 40)), theme.CARD)

    def test_a_long_name_wraps_to_two_lines_inside_the_sheet_and_makes_it_taller(self):
        _, (_, short_sheet, _, _) = self.draw('A')
        canvas, (_, sheet, _, _) = self.draw('Very long program name ' * 8)
        self.assertGreater(sheet.rect.height, short_sheet.rect.height)
        outside = canvas.image.copy()
        outside.paste(theme.SURFACE, (sheet.rect.x, sheet.rect.y, sheet.rect.right, sheet.rect.bottom))
        reference = new_canvas()
        reference.rectangle(Rect(0, 0, theme.SCREEN_WIDTH, theme.SCREEN_HEIGHT), theme.MODAL_BACKDROP)
        reference.image.paste(theme.SURFACE, (sheet.rect.x, sheet.rect.y, sheet.rect.right, sheet.rect.bottom))
        self.assertIsNone(ImageChops.difference(outside, reference.image).getbbox())

    def test_delete_button_is_the_danger_style(self):
        canvas, (_, _, _, confirm) = self.draw()
        self.assertEqual(canvas.image.getpixel((confirm.rect.x + 3, confirm.rect.y + 22)), theme.DANGER)

    def test_pressed_confirm_is_lighter(self):
        plain, (_, _, _, confirm) = self.draw()
        held, _ = self.draw(pressed=Action(ActionKind.CONFIRM_DELETE_PROGRAM))
        probe = (confirm.rect.x + 3, confirm.rect.y + 22)
        self.assertGreater(sum(held.image.getpixel(probe)), sum(plain.image.getpixel(probe)))


@needs_pillow_and_fonts
class ConfirmDialogTests(unittest.TestCase):
    CANCEL = Action(ActionKind.CANCEL_FORGET_WIFI)
    CONFIRM = Action(ActionKind.CONFIRM_FORGET_WIFI)

    def draw(self, text):
        canvas = new_canvas()
        return canvas, confirm_dialog(canvas, 'Title', text, 'Go', None, self.CANCEL, self.CONFIRM, None,
                                      Translator(CATALOGS, 'en'))

    def test_the_targets_carry_the_given_actions(self):
        _, targets = self.draw('Short.')
        self.assertEqual([target.action for target in targets],
                         [self.CANCEL, Action(ActionKind.NOTHING), self.CANCEL, self.CONFIRM])

    def test_a_text_of_three_lines_fits_inside_the_sheet(self):
        _, (_, two_lines, _, _) = self.draw('word ' * 12)
        canvas, (_, sheet, cancel, confirm) = self.draw('word ' * 40)
        self.assertGreater(sheet.rect.height, two_lines.rect.height)
        self.assertLessEqual(sheet.rect.bottom, theme.SCREEN_HEIGHT)
        self.assertTrue(sheet.rect.contains(confirm.rect.right - 1, confirm.rect.bottom - 1))
        self.assertTrue(sheet.rect.contains(cancel.rect.x, cancel.rect.y))


@needs_pillow_and_fonts
class BrandStripTests(unittest.TestCase):
    def test_gradient_runs_from_sun_to_ok_along_the_top_edge(self):
        canvas = new_canvas()
        brand_strip(canvas)
        last = theme.SCREEN_WIDTH - 1
        for column, colour in ((0, theme.SUN), (last, theme.OK)):
            actual = canvas.image.getpixel((column, 0))
            self.assertTrue(all(abs(a - b) <= 6 for a, b in zip(actual, colour)), (column, actual))

    def test_two_rows_high_and_full_width(self):
        canvas = new_canvas()
        brand_strip(canvas)
        self.assertEqual(ink(canvas), (0, 0, theme.SCREEN_WIDTH, theme.BRAND_STRIP_HEIGHT))


@needs_pillow_and_fonts
class FrameTests(unittest.TestCase):
    def test_begin_frame_fills_the_surface(self):
        canvas = Canvas(font_directory=FONT_DIRECTORY)
        begin_frame(canvas)
        self.assertEqual(canvas.image.getcolors(), [(theme.SCREEN_WIDTH * theme.SCREEN_HEIGHT, theme.SURFACE)])

    def test_unreachable_notice_is_a_card_in_the_middle_of_the_content_box(self):
        canvas = new_canvas()
        unreachable_notice(canvas, Translator(CATALOGS, 'en'))
        left, top, right, bottom = ink(canvas)
        self.assertEqual((left, right), (theme.CONTENT_LEFT, theme.CONTENT_LEFT + theme.CONTENT_WIDTH))
        self.assertAlmostEqual((top + bottom) / 2, (theme.CONTENT_TOP + theme.CONTENT_BOTTOM) / 2, delta=1)

    def test_unreachable_notice_says_it_in_the_language_of_the_device(self):
        english, slovak = new_canvas(), new_canvas()
        unreachable_notice(english, Translator(CATALOGS, 'en'))
        unreachable_notice(slovak, Translator(CATALOGS, 'sk'))
        self.assertNotEqual(english.image.tobytes(), slovak.image.tobytes())


@needs_pillow_and_fonts
class OpenFrameTests(unittest.TestCase):
    translator = Translator(CATALOGS, 'en')

    def open(self, setup_done):
        canvas = Canvas(font_directory=FONT_DIRECTORY)
        data = DeviceData(reachable=True, now=NOW, setup_done=setup_done)
        targets = frame.open_frame(canvas, data, UiState(screen=Screen.SETTINGS), self.translator, 'Title', None, BACK)
        return canvas, data, targets

    def test_during_the_setup_there_is_no_rail_and_the_content_starts_at_x_10(self):
        canvas, data, targets = self.open(setup_done=False)
        self.assertEqual([target.action for target in targets], [BACK])
        self.assertEqual(frame.content_rect(data), Rect(10, theme.CONTENT_TOP, 460,
                                                        theme.CONTENT_BOTTOM - theme.CONTENT_TOP))
        self.assertEqual(canvas.image.getpixel((5, 150))[:3], theme.SURFACE)  # no rail colour on the left

    def test_with_the_setup_done_the_frame_is_the_one_with_the_rail(self):
        canvas, data, targets = self.open(setup_done=True)
        self.assertEqual([target.action.kind for target in targets[:RAIL_COUNT]],
                         [ActionKind.OPEN_TOP_SCREEN] * RAIL_COUNT)
        self.assertEqual(frame.content_rect(data), Rect(theme.CONTENT_LEFT, theme.CONTENT_TOP, theme.CONTENT_WIDTH,
                                                        theme.CONTENT_BOTTOM - theme.CONTENT_TOP))
        reference = new_canvas()
        rail(reference, Screen.SETTINGS, None, self.translator)
        header(reference, 'Title', status_text(data, self.translator), None, back=BACK, signal=signal_icon(data.wifi))
        self.assertEqual(canvas.image.tobytes(), reference.image.tobytes())

    def test_close_frame_centres_the_toast_in_the_content_box_of_the_data(self):
        ui = UiState(toast=Toast('toast.stopped'))
        for setup_done in (False, True):
            canvas = new_canvas()
            data = DeviceData(setup_done=setup_done)
            frame.close_frame(canvas, ui, self.translator, data)
            reference = new_canvas()
            toast(reference, ui, self.translator, frame.content_rect(data))
            brand_strip(reference)
            self.assertEqual(canvas.image.tobytes(), reference.image.tobytes())

    def test_close_frame_without_data_keeps_the_geometry_next_to_the_rail(self):
        ui = UiState(toast=Toast('toast.stopped'))
        canvas, reference = new_canvas(), new_canvas()
        frame.close_frame(canvas, ui, self.translator)
        toast(reference, ui, self.translator)
        brand_strip(reference)
        self.assertEqual(canvas.image.tobytes(), reference.image.tobytes())


if __name__ == '__main__':
    unittest.main()
