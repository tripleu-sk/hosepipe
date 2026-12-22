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

if Image is not None:
    from hosepipe.display.canvas import DEFAULT_FONT_DIRECTORY, Canvas
    from hosepipe.display.screens import settings, time_zone as time_zone_screen
    from hosepipe.display import time_zones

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
LIST_TOP = theme.BODY_TOP + 40 + 6
WINDOW = Rect(theme.CONTENT_LEFT, LIST_TOP, theme.CONTENT_WIDTH, theme.CONTENT_BOTTOM - LIST_TOP)
CURRENT = 'Europe/Bratislava'
MAX_LISTED = 40


@needs_pillow_and_fonts
class DrawTest(unittest.TestCase):
    def draw(self, query='', offset=0, now=WINTER, current=CURRENT):
        canvas = Canvas(font_directory=FONT_DIRECTORY)
        data = DeviceData(reachable=True, now=now, time_zone=current, setup_done=True)
        ui = UiState(screen=Screen.TIME_ZONE, zone_query=query, scroll_offsets={'time_zones': offset})
        return canvas, time_zone_screen.draw(canvas, data, ui, TRANSLATOR)

    def zone_targets(self, layout):
        return [target for target in layout.targets if target.action.kind is ActionKind.SELECT_TIME_ZONE]

    def zone_names(self, layout):
        return [target.action.value for target in self.zone_targets(layout)]

    def actions(self, layout):
        return [target.action for target in layout.targets]

    def changed_pixels(self, first, second, rect):
        return sum(1 for x in range(rect.x, rect.right) for y in range(rect.y, rect.bottom)
                   if first.image.getpixel((x, y)) != second.image.getpixel((x, y)))

    def test_header_has_back_and_shows_the_match_count(self):
        canvas, layout = self.draw(query='bra')
        self.assertIn(Action(ActionKind.BACK), self.actions(layout))
        other, _ = self.draw(query='bra x')
        count_area = Rect(theme.CONTENT_LEFT + theme.CONTENT_WIDTH - 80, theme.CONTENT_TOP, 80, theme.HEADER_HEIGHT)
        self.assertGreater(self.changed_pixels(canvas, other, count_area), 0)  # "8 found" against "0 found"

    def test_search_field_opens_the_keyboard(self):
        _, layout = self.draw()
        field = next(target for target in layout.targets if target.action.kind is ActionKind.EDIT_ZONE_QUERY)
        self.assertEqual(field.rect, Rect(theme.CONTENT_LEFT, theme.BODY_TOP, theme.CONTENT_WIDTH, 40))

    def test_clear_button_exists_only_with_a_query_and_shortens_the_field(self):
        _, without = self.draw()
        self.assertNotIn(Action(ActionKind.CLEAR_ZONE_QUERY), self.actions(without))
        _, with_query = self.draw(query='bra')
        clear = next(target for target in with_query.targets if target.action.kind is ActionKind.CLEAR_ZONE_QUERY)
        field = next(target for target in with_query.targets if target.action.kind is ActionKind.EDIT_ZONE_QUERY)
        self.assertEqual((clear.rect.width, clear.rect.height), (44, 40))
        self.assertEqual(clear.rect.x - field.rect.right, 6)
        self.assertEqual(clear.rect.right, theme.CONTENT_LEFT + theme.CONTENT_WIDTH)

    def test_field_outline_is_ok_only_with_a_query(self):
        def outline(canvas):
            return canvas.image.getpixel((theme.CONTENT_LEFT + 100, theme.BODY_TOP))[:3]

        self.assertNotEqual(outline(self.draw()[0]), theme.OK)
        self.assertEqual(outline(self.draw(query='bra')[0]), theme.OK)

    def test_empty_query_lists_the_current_zone_first_without_repeating_it(self):
        _, layout = self.draw()
        names = self.zone_names(layout)
        self.assertEqual(names[0], CURRENT)
        self.assertEqual(names.count(CURRENT), 1)
        self.assertEqual(names[1:3], [name for name in time_zones.known_zone_names() if name != CURRENT][:2])

    def test_a_current_zone_outside_the_first_forty_is_still_listed_once(self):
        listed = time_zone_screen.listed_names('', 'Pacific/Auckland', time_zones.known_zone_names())
        self.assertEqual(len(listed), MAX_LISTED)
        self.assertEqual(listed[0], 'Pacific/Auckland')
        self.assertEqual(len(set(listed)), MAX_LISTED)

    def test_a_query_lists_the_first_matches_in_order(self):
        _, layout = self.draw(query='a')
        names = self.zone_names(layout)
        matched = time_zones.search('a')
        self.assertGreater(len(matched), MAX_LISTED)
        self.assertEqual(names, list(matched[:len(names)]))
        self.assertLessEqual(len(names), MAX_LISTED)

    def test_every_selectable_name_is_one_the_device_accepts(self):
        _, layout = self.draw()
        for name in self.zone_names(layout):
            self.assertIn(name, time_zones.known_zone_names())

    def test_more_line_closes_the_scrolled_content_only_when_more_matched_than_listed(self):
        _, many = self.draw(query='a')
        _, few = self.draw(query='bra')
        self.assertGreater(many.scroll_areas[0].content_height, time_zone_screen.rows_height(MAX_LISTED))
        self.assertEqual(few.scroll_areas[0].content_height,
                         time_zone_screen.rows_height(len(time_zones.search('bra'))))

    def test_more_line_is_drawn_at_the_end_of_the_list(self):
        canvas, _ = self.draw(query='a', offset=100_000)
        line = Rect(WINDOW.x + 10, WINDOW.bottom - 12, 200, 12)
        background = canvas.image.getpixel((WINDOW.x + 2, WINDOW.bottom - 6))
        self.assertTrue(any(canvas.image.getpixel((x, y)) != background
                            for x in range(line.x, line.right) for y in range(line.y, line.bottom)))

    def test_nothing_found_has_no_rows(self):
        _, layout = self.draw(query='qqqxx')
        self.assertEqual(self.zone_targets(layout), [])
        self.assertEqual(layout.scroll_areas[0].content_height, 0)

    def test_offsets_follow_the_device_time(self):
        winter, _ = self.draw(now=WINTER)
        summer, _ = self.draw(now=SUMMER)
        first_row = Rect(WINDOW.x, WINDOW.y, WINDOW.width, 46)
        self.assertGreater(self.changed_pixels(winter, summer, first_row), 0)  # UTC+1 against UTC+2

    def test_row_texts_are_drawn_where_a_zone_exists(self):
        canvas, layout = self.draw(query='bra')
        blank, _ = self.draw(query='qqqxx')
        first = self.zone_targets(layout)[0].rect
        self.assertGreater(self.changed_pixels(canvas, blank, first), 0)

    def test_current_zone_has_the_ok_outline(self):
        canvas, layout = self.draw()
        by_name = {target.action.value: target.rect for target in self.zone_targets(layout)}
        centre = lambda rect: (rect.x + rect.width // 2, rect.y)
        self.assertEqual(canvas.image.getpixel(centre(by_name[CURRENT]))[:3], theme.OK)
        other = next(rect for name, rect in by_name.items() if name != CURRENT)
        self.assertNotEqual(canvas.image.getpixel(centre(other))[:3], theme.OK)

    def test_targets_are_the_visible_parts_when_scrolled(self):
        _, layout = self.draw(query='a', offset=20)
        targets = self.zone_targets(layout)
        self.assertEqual(targets[0].rect, Rect(WINDOW.x, WINDOW.y, WINDOW.width, 46 - 20))
        for target in targets:
            self.assertEqual(target.rect.intersection(WINDOW), target.rect)

    def test_rows_outside_the_window_get_no_target(self):
        offset = 20 * settings.ROW_PITCH
        _, layout = self.draw(query='a', offset=offset)
        names = self.zone_names(layout)
        matched = time_zones.search('a')
        self.assertNotIn(matched[0], names)
        self.assertIn(matched[20], names)
        for target in self.zone_targets(layout):
            self.assertTrue(0 < target.rect.height <= 46)

    def test_a_stale_offset_is_clamped(self):
        _, layout = self.draw(query='bra', offset=100_000)
        (area,) = layout.scroll_areas
        self.assertEqual(area.clamped(100_000), max(0, area.content_height - area.rect.height))
        self.assertTrue(self.zone_targets(layout))

    def test_unreachable_device_still_draws_rows(self):
        canvas = Canvas(font_directory=FONT_DIRECTORY)
        layout = time_zone_screen.draw(canvas, DeviceData(setup_done=True), UiState(screen=Screen.TIME_ZONE), TRANSLATOR)
        self.assertTrue(self.zone_targets(layout))


if __name__ == '__main__':
    unittest.main()
