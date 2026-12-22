import dataclasses
import os
import unittest
from datetime import datetime, timedelta, timezone

try:
    from PIL import Image
except ImportError:  # the development Python without Pillow: skip cleanly
    Image = None

from hosepipe.contract import Program, Weather, WeatherRules, Zone
from hosepipe.display import theme
from hosepipe.display.ui import (PROGRAM_ZONES_SCROLL_NAME, Action, ActionKind, DeviceData, ProgramTab, Rect, Screen,
                                 UiState)
from hosepipe.i18n import Translator, load_catalogs
from hosepipe.weather_rules import decide

if Image is not None:
    from hosepipe.display.canvas import DEFAULT_FONT_DIRECTORY, Canvas
    from hosepipe.display.screens import draw_screen, program_weather, program_zones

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
KIND = ActionKind
WINDOW = Rect(theme.CONTENT_LEFT, 88, theme.CONTENT_WIDTH, 148)
PROGRAM = Program(1, 'Morning', True, 6 * 60 + 15, frozenset({0, 2}), ((1, 10), (2, 15), (5, 7)))
# Zones 1..4 and 6..8 are in use; zone 5 is not, but PROGRAM still waters it; zone 3 is in use with no minutes.
ZONES = tuple(Zone(zone_id, used=zone_id in (1, 2, 3, 4, 6, 7, 8)) for zone_id in range(1, 13))
DATA = DeviceData(reachable=True, now=NOW, zones=ZONES, programs=(PROGRAM,), weather=Weather(12.5, 1.2, 0.4, NOW))
ALL_TABS = tuple(ProgramTab)
ALWAYS_PRESENT = {Action(KIND.BACK), Action(KIND.RUN_PROGRAM), Action(KIND.ASK_DELETE_PROGRAM),
                  Action(KIND.EDIT_PROGRAM_NAME),
                  *(Action(KIND.SELECT_PROGRAM_TAB, tab) for tab in ALL_TABS),
                  *(Action(KIND.OPEN_TOP_SCREEN, screen) for screen in (Screen.HOME, Screen.ZONES, Screen.PROGRAMS,
                                                                        Screen.WEATHER, Screen.SETTINGS))}


def draw(tab, data=DATA, **ui_fields):
    canvas = Canvas(font_directory=FONT_DIRECTORY)
    ui = UiState(screen=Screen.PROGRAM, program_id=1, program_tab=tab, **ui_fields)
    return canvas, draw_screen(canvas, data, ui, TRANSLATOR)


def actions_of(layout):
    return [target.action for target in layout.targets]


def not_rail(layout):
    return [target for target in layout.targets if target.action.kind is not KIND.OPEN_TOP_SCREEN]


@needs_pillow_and_fonts
class EveryTabTests(unittest.TestCase):
    def test_the_fixed_actions_are_on_every_tab(self):
        for tab in ALL_TABS:
            with self.subTest(tab=tab):
                _, layout = draw(tab)
                self.assertLessEqual(ALWAYS_PRESENT, set(actions_of(layout)))

    def test_nothing_touchable_lies_below_the_content_bottom(self):
        for tab in ALL_TABS:
            with self.subTest(tab=tab):
                _, layout = draw(tab)
                self.assertLessEqual(max(target.rect.bottom for target in not_rail(layout)), theme.CONTENT_BOTTOM)

    def test_the_editors_targets_do_not_overlap(self):
        for tab in ALL_TABS:
            with self.subTest(tab=tab):
                _, layout = draw(tab)
                rects = [target.rect for target in not_rail(layout)]
                for index, first in enumerate(rects):
                    for second in rects[index + 1:]:
                        overlaps = first.x < second.right and second.x < first.right and first.y < second.bottom \
                            and second.y < first.bottom
                        self.assertFalse(overlaps, (first, second))

    def test_the_current_tab_is_highlighted_and_only_it(self):
        for tab in ALL_TABS:
            canvas, layout = draw(tab)
            for other in ALL_TABS:
                cell = next(target.rect for target in layout.targets
                            if target.action == Action(KIND.SELECT_PROGRAM_TAB, other))
                pixel = canvas.image.getpixel((cell.x + 4, cell.y + 4))[:3]
                self.assertEqual(pixel == theme.CARD_RAISED, other is tab, (tab, other))

    def test_a_pressed_button_is_drawn_lighter(self):
        plain, _ = draw(ProgramTab.WHEN)
        pressed, _ = draw(ProgramTab.WHEN, pressed=Action(KIND.CHANGE_PROGRAM_HOUR, 1))
        self.assertNotEqual(plain.image.tobytes(), pressed.image.tobytes())

    def test_a_missing_program_draws_the_bare_frame_with_back(self):
        canvas = Canvas(font_directory=FONT_DIRECTORY)
        layout = draw_screen(canvas, DATA, UiState(screen=Screen.PROGRAM, program_id=99), TRANSLATOR)
        self.assertEqual({target.action.kind for target in not_rail(layout)}, {KIND.BACK})
        self.assertEqual(layout.scroll_areas, ())

    def test_the_dispatcher_draws_this_screen_for_the_program_screen(self):
        _, layout = draw(ProgramTab.WHEN)
        self.assertIn(Action(KIND.RUN_PROGRAM), actions_of(layout))


@needs_pillow_and_fonts
class WhenTabTests(unittest.TestCase):
    def test_exactly_the_time_and_day_actions(self):
        _, layout = draw(ProgramTab.WHEN)
        expected = ({Action(KIND.CHANGE_PROGRAM_HOUR, -1), Action(KIND.CHANGE_PROGRAM_HOUR, 1),
                     Action(KIND.CHANGE_PROGRAM_MINUTE, -5), Action(KIND.CHANGE_PROGRAM_MINUTE, 5)}
                    | {Action(KIND.TOGGLE_PROGRAM_DAY, day) for day in range(7)})
        self.assertEqual(set(actions_of(layout)) - ALWAYS_PRESENT, expected)
        self.assertEqual(layout.scroll_areas, ())

    def test_days_of_the_program_are_on(self):
        canvas, layout = draw(ProgramTab.WHEN)
        for day in range(7):
            rect = next(target.rect for target in layout.targets if target.action == Action(KIND.TOGGLE_PROGRAM_DAY, day))
            pixel = canvas.image.getpixel((rect.x + 4, rect.y + rect.height // 2))[:3]
            self.assertEqual(pixel == theme.OK, day in PROGRAM.weekdays, day)


@needs_pillow_and_fonts
class ZonesTabTests(unittest.TestCase):
    def zone_ids_of(self, layout):
        return sorted({target.action.value[0] for target in layout.targets
                       if target.action.kind is KIND.CHANGE_PROGRAM_ZONE_MINUTES})

    def test_rows_are_the_used_zones_and_the_zones_still_in_the_program(self):
        self.assertEqual([zone.id for zone, _ in program_zones.zone_rows(PROGRAM, DATA)], [1, 2, 3, 4, 5, 6, 7, 8])

    def test_a_zone_that_is_neither_used_nor_in_the_program_is_not_listed(self):
        program = dataclasses.replace(PROGRAM, zone_minutes=((1, 10),))
        self.assertEqual([zone.id for zone, _ in program_zones.zone_rows(program, DATA)], [1, 2, 3, 4, 6, 7, 8])

    def test_the_window_shows_the_first_rows_at_offset_zero_with_both_directions(self):
        _, layout = draw(ProgramTab.ZONES)
        self.assertEqual(self.zone_ids_of(layout), [1, 2, 3, 4])
        for zone_id in (1, 2, 3, 4):
            self.assertIn(Action(KIND.CHANGE_PROGRAM_ZONE_MINUTES, (zone_id, -1)), actions_of(layout))
            self.assertIn(Action(KIND.CHANGE_PROGRAM_ZONE_MINUTES, (zone_id, 1)), actions_of(layout))

    def test_scrolled_to_the_end_the_last_rows_show_and_targets_stay_inside_the_window(self):
        _, layout = draw(ProgramTab.ZONES, scroll_offsets={PROGRAM_ZONES_SCROLL_NAME: 10_000})
        self.assertEqual(self.zone_ids_of(layout), [5, 6, 7, 8])
        for target in layout.targets:
            if target.action.kind is KIND.CHANGE_PROGRAM_ZONE_MINUTES:
                self.assertGreaterEqual(target.rect.y, WINDOW.y)
                self.assertLessEqual(target.rect.bottom, WINDOW.bottom)

    def test_the_scroll_area_exists_only_on_this_tab(self):
        _, layout = draw(ProgramTab.ZONES)
        self.assertEqual(layout.scroll_areas[0].name, PROGRAM_ZONES_SCROLL_NAME)
        self.assertEqual(layout.scroll_areas[0].rect, WINDOW)
        self.assertEqual(layout.scroll_areas[0].content_height, 8 * 48)
        for tab in (ProgramTab.WHEN, ProgramTab.WEATHER):
            self.assertEqual(draw(tab)[1].scroll_areas, ())

    def test_nothing_in_use_shows_the_hint_instead_of_a_list(self):
        data = dataclasses.replace(DATA, zones=tuple(Zone(zone_id) for zone_id in range(1, 13)),
                                   programs=(dataclasses.replace(PROGRAM, zone_minutes=()),))
        _, layout = draw(ProgramTab.ZONES, data)
        self.assertEqual(self.zone_ids_of(layout), [])

    def test_the_footer_counts_zones_in_use_with_minutes_and_their_sum(self):
        # PROGRAM also holds 7 minutes of zone 5, which is not in use: the run skips it, so the total must too.
        self.assertEqual(program_zones.total_text(PROGRAM, DATA, TRANSLATOR), 'Total 25 min · 2 zones')
        one = dataclasses.replace(PROGRAM, zone_minutes=((1, 10),))
        self.assertEqual(program_zones.total_text(one, DATA, TRANSLATOR), 'Total 10 min · 1 zone')
        none = dataclasses.replace(PROGRAM, zone_minutes=())
        self.assertEqual(program_zones.total_text(none, DATA, TRANSLATOR), 'Total 0 min · 0 zones')

    def test_a_program_with_only_an_unused_zone_totals_nothing_but_still_lists_the_zone(self):
        only_unused = dataclasses.replace(PROGRAM, zone_minutes=((5, 7),))
        self.assertEqual(program_zones.total_text(only_unused, DATA, TRANSLATOR), 'Total 0 min · 0 zones')
        self.assertIn(5, [zone.id for zone, _ in program_zones.zone_rows(only_unused, DATA)])


@needs_pillow_and_fonts
class WeatherTabTests(unittest.TestCase):
    def test_exactly_the_rule_actions(self):
        _, layout = draw(ProgramTab.WEATHER)
        expected = {Action(kind, step) for kind in (KIND.CHANGE_RULE_RAIN, KIND.CHANGE_RULE_FORECAST,
                                                    KIND.CHANGE_RULE_FROST) for step in (-1, 1)}
        expected.add(Action(KIND.TOGGLE_RULE_SCALE))
        self.assertEqual(set(actions_of(layout)) - ALWAYS_PRESENT, expected)
        self.assertEqual(layout.scroll_areas, ())

    def test_the_last_row_ends_exactly_at_the_content_bottom(self):
        _, layout = draw(ProgramTab.WEATHER)
        toggle = next(target for target in layout.targets if target.action == Action(KIND.TOGGLE_RULE_SCALE))
        self.assertEqual(toggle.rect.bottom, theme.CONTENT_BOTTOM)

    def test_rule_values_have_no_decimal_when_whole(self):
        self.assertEqual(program_weather.rule_text(5.0, TRANSLATOR), '5')
        self.assertEqual(program_weather.rule_text(-2.0, TRANSLATOR), '-2')
        self.assertEqual(program_weather.rule_text(2.5, TRANSLATOR), '2.5')
        self.assertEqual(program_weather.rule_text(2.5, Translator(load_catalogs(), 'sk')), '2,5')

    def now_text(self, weather, rules=WeatherRules(), now=NOW):
        program = dataclasses.replace(PROGRAM, rules=rules)
        return program_weather.now_text(program, dataclasses.replace(DATA, weather=weather, now=now), TRANSLATOR)

    def test_no_usable_weather_says_so(self):
        self.assertEqual(self.now_text(None), 'no weather data, full dose')
        stale = Weather(10, 0, 0, NOW - timedelta(days=3))
        self.assertEqual(self.now_text(stale), 'no weather data, full dose')

    def test_each_skip_reason_names_its_reading(self):
        self.assertEqual(self.now_text(Weather(1.0, 0, 0, NOW)), 'skipped – frost, 1.0 °C outside')
        self.assertEqual(self.now_text(Weather(15, 8.0, 0, NOW)), 'skipped – 8.0 mm of rain')
        self.assertEqual(self.now_text(Weather(15, 0, 6.5, NOW)), 'skipped – forecast 6.5 mm')

    def test_the_dose_is_the_one_the_device_itself_decides(self):
        for weather, rules in ((Weather(15, 2, 1, NOW), WeatherRules()), (Weather(15, 0, 0, NOW), WeatherRules()),
                               (Weather(15, 2, 1, NOW), WeatherRules(scale_dose=False))):
            with self.subTest(weather=weather, rules=rules):
                expected = decide(rules, weather, NOW).percent
                self.assertEqual(self.now_text(weather, rules), f'{expected} % dose')


@needs_pillow_and_fonts
class RenamePencilTests(unittest.TestCase):
    def draw_named(self, name):
        data = dataclasses.replace(DATA, programs=(dataclasses.replace(PROGRAM, name=name),))
        return draw(ProgramTab.WHEN, data)

    def target_of(self, layout, kind):
        return next(target.rect for target in layout.targets if target.action.kind is kind)

    def test_a_short_name_has_a_rename_target_clear_of_back_trash_and_run(self):
        _, layout = self.draw_named('Morning')
        rename = self.target_of(layout, KIND.EDIT_PROGRAM_NAME)
        self.assertGreaterEqual(rename.height, theme.HEADER_BUTTON_HEIGHT)
        self.assertGreaterEqual(rename.width, theme.MIN_TOUCH_SIZE)
        self.assertLessEqual(rename.bottom, theme.BODY_TOP)
        self.assertGreaterEqual(rename.x, self.target_of(layout, KIND.BACK).right)
        self.assertLessEqual(rename.right, self.target_of(layout, KIND.ASK_DELETE_PROGRAM).x)

    def test_a_long_name_keeps_the_target_short_of_the_buttons(self):
        _, layout = self.draw_named('Front garden hedge along the street and the long fence')
        rename = self.target_of(layout, KIND.EDIT_PROGRAM_NAME)
        self.assertLessEqual(rename.right, self.target_of(layout, KIND.ASK_DELETE_PROGRAM).x)


if __name__ == '__main__':
    unittest.main()
