import os
import unittest
from datetime import datetime, timezone
from unittest import mock

try:
    from PIL import Image
except ImportError:  # the development Python without Pillow: skip cleanly
    Image = None

from hosepipe.contract import Program, Zone
from hosepipe.display import theme
from hosepipe.display.ui import ActionKind, DeviceData, Rect, Screen, UiState
from hosepipe.i18n import Translator, load_catalogs

if Image is not None:
    from hosepipe.display import widgets
    from hosepipe.display.canvas import DEFAULT_FONT_DIRECTORY, Canvas
    from hosepipe.display.screens import programs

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
WINDOW = Rect(theme.CONTENT_LEFT, theme.BODY_TOP, theme.CONTENT_WIDTH, 222)
ROW_HEIGHT = 62
ROW_PITCH = 68
EVERY_DAY = frozenset(range(7))


def program_of(program_id, enabled=True, name=None, weekdays=EVERY_DAY, zone_minutes=((1, 10),), start_minute=360):
    return Program(program_id, name, enabled, start_minute, frozenset(weekdays), zone_minutes)


def programs_of(count, enabled=True):
    return tuple(program_of(program_id, enabled) for program_id in range(1, count + 1))


def zones_in_use(*used_ids):
    return tuple(Zone(zone_id, used=zone_id in used_ids) for zone_id in range(1, 13))


def data_of(program_tuple, zone_tuple=None):
    return DeviceData(reachable=True, now=NOW, zones=zones_in_use(1, 2) if zone_tuple is None else zone_tuple,
                      programs=program_tuple)


def draw(program_tuple, offset=0):
    canvas = Canvas(font_directory=FONT_DIRECTORY)
    ui = UiState(screen=Screen.PROGRAMS, scroll_offsets={'programs': offset})
    return canvas, programs.draw(canvas, data_of(program_tuple), ui, TRANSLATOR)


def targets_of(layout, kind):
    return [target for target in layout.targets if target.action.kind is kind]


def rect_of(layout, kind, program_id):
    return next(target.rect for target in targets_of(layout, kind) if target.action.value == program_id)


def inside(window, rect):
    return window.contains(rect.x, rect.y) and window.contains(rect.right - 1, rect.bottom - 1)


@needs_pillow_and_fonts
class ScrollAreaTests(unittest.TestCase):
    def test_window_ends_at_the_content_bottom(self):
        (area,) = draw(programs_of(1))[1].scroll_areas
        self.assertEqual(area.name, 'programs')
        self.assertEqual(area.rect, WINDOW)
        self.assertEqual(area.rect.bottom, theme.CONTENT_BOTTOM)

    def test_content_height_for_none_one_and_three(self):
        for count, expected in ((0, 0), (1, 62), (3, 3 * 62 + 2 * 6)):
            with self.subTest(count):
                self.assertEqual(draw(programs_of(count))[1].scroll_areas[0].content_height, expected)


@needs_pillow_and_fonts
class RowGeometryTests(unittest.TestCase):
    def test_rows_start_at_body_top_with_a_pitch_of_68(self):
        layout = draw(programs_of(3))[1]
        self.assertEqual(rect_of(layout, ActionKind.OPEN_PROGRAM, 1).y, 42)
        self.assertEqual(rect_of(layout, ActionKind.OPEN_PROGRAM, 1).height, ROW_HEIGHT)
        self.assertEqual(rect_of(layout, ActionKind.OPEN_PROGRAM, 2).y - 42, ROW_PITCH)
        self.assertEqual(rect_of(layout, ActionKind.OPEN_PROGRAM, 3).y - 42, 2 * ROW_PITCH)

    def test_switch_is_56_by_44_centred_and_4_pixels_from_the_right_edge(self):
        switch = rect_of(draw(programs_of(1))[1], ActionKind.TOGGLE_PROGRAM_ENABLED, 1)
        self.assertEqual(switch, Rect(WINDOW.right - 4 - 56, 42 + 9, 56, 44))

    def test_open_area_stops_8_pixels_before_the_switch(self):
        layout = draw(programs_of(1))[1]
        opener = rect_of(layout, ActionKind.OPEN_PROGRAM, 1)
        self.assertEqual(opener.x, WINDOW.x)
        self.assertEqual(opener.right, rect_of(layout, ActionKind.TOGGLE_PROGRAM_ENABLED, 1).x - 8)


@needs_pillow_and_fonts
class OffsetClampingTests(unittest.TestCase):
    def test_negative_offset_is_zero(self):
        self.assertEqual(draw(programs_of(8), -30)[1].targets, draw(programs_of(8), 0)[1].targets)

    def test_too_large_offset_is_the_maximum(self):
        maximum = 8 * 62 + 7 * 6 - 222
        self.assertEqual(draw(programs_of(8), 9999)[1].targets, draw(programs_of(8), maximum)[1].targets)

    def test_short_list_does_not_scroll(self):
        self.assertEqual(draw(programs_of(2), 50)[1].targets, draw(programs_of(2), 0)[1].targets)


@needs_pillow_and_fonts
class TargetTests(unittest.TestCase):
    def test_each_program_has_an_open_and_a_toggle_target_with_its_id(self):
        layout = draw(programs_of(3))[1]
        self.assertEqual([t.action.value for t in targets_of(layout, ActionKind.OPEN_PROGRAM)], [1, 2, 3])
        self.assertEqual([t.action.value for t in targets_of(layout, ActionKind.TOGGLE_PROGRAM_ENABLED)], [1, 2, 3])

    def test_row_targets_do_not_overlap_and_stay_inside_the_window_at_every_offset(self):
        for offset in range(0, 8 * 62 + 7 * 6 - 222 + 1, 13):
            layout = draw(programs_of(8), offset)[1]
            for program_id in range(1, 9):
                openers = [t.rect for t in targets_of(layout, ActionKind.OPEN_PROGRAM)
                           if t.action.value == program_id]
                if not openers:
                    continue
                (opener,) = openers
                self.assertTrue(inside(WINDOW, opener), (offset, opener))
                switches = [t.rect for t in targets_of(layout, ActionKind.TOGGLE_PROGRAM_ENABLED)
                            if t.action.value == program_id]
                for switch in switches:
                    self.assertTrue(inside(WINDOW, switch), (offset, switch))
                    self.assertLessEqual(opener.right, switch.x)

    def test_row_targets_come_after_the_frame_and_the_new_button(self):
        layout = draw(programs_of(2))[1]
        kinds = [target.action.kind for target in layout.targets]
        self.assertEqual(kinds[-4:], [ActionKind.OPEN_PROGRAM, ActionKind.TOGGLE_PROGRAM_ENABLED] * 2)
        self.assertIn(ActionKind.NEW_PROGRAM, kinds[:-4])

    def test_new_button_is_right_aligned_in_the_header_and_at_least_36_high(self):
        (new,) = targets_of(draw(programs_of(1))[1], ActionKind.NEW_PROGRAM)
        self.assertEqual(new.rect.right, theme.CONTENT_LEFT + theme.CONTENT_WIDTH)
        self.assertGreaterEqual(new.rect.height, 36)
        header_centre = theme.CONTENT_TOP + theme.HEADER_HEIGHT / 2
        self.assertEqual(new.rect.y + new.rect.height / 2, header_centre)

    def test_new_button_exists_without_programs(self):
        self.assertEqual(len(targets_of(draw(())[1], ActionKind.NEW_PROGRAM)), 1)


@needs_pillow_and_fonts
class DrawingTests(unittest.TestCase):
    def test_nothing_of_a_scrolled_row_shows_in_the_header_gap(self):
        canvas, _ = draw(programs_of(8), 60)
        left, right = WINDOW.x, WINDOW.right - 100  # the New button overhangs the gap on the right
        for column in range(left, right):
            for row in range(theme.CONTENT_TOP + theme.HEADER_HEIGHT, theme.BODY_TOP):
                self.assertEqual(canvas.image.getpixel((column, row)), theme.SURFACE)

    def test_nothing_of_a_scrolled_row_shows_below_the_content_bottom(self):
        canvas, _ = draw(programs_of(8), 0)
        for column in range(WINDOW.x, WINDOW.right):
            for row in range(theme.CONTENT_BOTTOM, theme.SCREEN_HEIGHT - 4):
                self.assertEqual(canvas.image.getpixel((column, row)), theme.SURFACE)

    def test_empty_list_draws_the_hint_and_no_row_targets(self):
        canvas, layout = draw(())
        self.assertEqual(targets_of(layout, ActionKind.OPEN_PROGRAM), [])
        self.assertEqual(targets_of(layout, ActionKind.TOGGLE_PROGRAM_ENABLED), [])
        hint = (WINDOW.x, WINDOW.y + 20, WINDOW.x + 200, WINDOW.y + 40)
        self.assertNotEqual(canvas.image.crop(hint).getcolors(), [(200 * 20, theme.SURFACE)])

    def test_switched_off_program_looks_different_from_an_on_one(self):
        on, _ = draw((program_of(1, enabled=True),))
        off, _ = draw((program_of(1, enabled=False),))
        row = (WINDOW.x, WINDOW.y, WINDOW.right, WINDOW.y + ROW_HEIGHT)
        self.assertNotEqual(on.image.crop(row).tobytes(), off.image.crop(row).tobytes())
        name_area = (WINDOW.x + 10, WINDOW.y + 8, WINDOW.x + 120, WINDOW.y + 28)
        self.assertNotEqual(on.image.crop(name_area).tobytes(), off.image.crop(name_area).tobytes())

    def test_rows_outside_the_window_are_not_drawn(self):
        maximum = 8 * 62 + 7 * 6 - 222
        with mock.patch.object(widgets, 'card', wraps=widgets.card) as card:
            draw(programs_of(8), maximum)
        self.assertEqual(card.call_count, 4)  # rows 1-4 are scrolled out; 5 (cut at the top) to 8 remain

    def test_a_stored_name_or_the_default_name_is_shown(self):
        self.assertEqual(programs.program_name(program_of(3, name='Lawn'), TRANSLATOR), 'Lawn')
        self.assertEqual(programs.program_name(program_of(3), TRANSLATOR), 'Program 3')


@needs_pillow_and_fonts
class TextTests(unittest.TestCase):
    def test_days_text_for_every_day_no_day_and_some_days(self):
        self.assertEqual(programs.days_text(EVERY_DAY, TRANSLATOR), 'every day')
        self.assertEqual(programs.days_text(frozenset(), TRANSLATOR), 'no day')
        self.assertEqual(programs.days_text(frozenset({4, 0, 2}), TRANSLATOR), 'Mon Wed Fri')

    def test_sum_counts_only_zones_in_use_with_minutes(self):
        program = program_of(1, zone_minutes=((1, 10), (2, 5), (3, 20), (4, 0)))
        text = programs.zones_sum_text(program, data_of((), zones_in_use(1, 2, 4)), TRANSLATOR)
        self.assertEqual(text, '2 zones · 15 min')

    def test_sum_of_nothing_is_zero(self):
        text = programs.zones_sum_text(program_of(1, zone_minutes=()), data_of(()), TRANSLATOR)
        self.assertEqual(text, '0 zones · 0 min')

    def test_details_line_has_start_time_days_and_sum(self):
        program = program_of(1, weekdays={0}, start_minute=7 * 60 + 5, zone_minutes=((1, 10),))
        self.assertEqual(programs.details_text(program, data_of(()), TRANSLATOR), '07:05 · Mon · 1 zone · 10 min')


if __name__ == '__main__':
    unittest.main()
