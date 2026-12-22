import os
import unittest
from datetime import datetime, timezone
from unittest import mock

try:
    from PIL import Image, ImageChops
except ImportError:  # the development Python without Pillow: skip cleanly
    Image = None

from hosepipe.contract import Zone
from hosepipe.display import theme
from hosepipe.display.ui import ActionKind, ActiveRun, DeviceData, Rect, Screen, UiState
from hosepipe.i18n import Translator, load_catalogs

if Image is not None:
    from hosepipe.display import widgets
    from hosepipe.display.canvas import DEFAULT_FONT_DIRECTORY, Canvas, Weight
    from hosepipe.display.screens import zones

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
WINDOW_HEIGHT = 230
ROW_PITCH = zones.TILE_HEIGHT + theme.GAP if Image is not None else 0
FULL_CONTENT_HEIGHT = 3 * zones.TILE_HEIGHT + 2 * theme.GAP if Image is not None else 0  # twelve zones, three rows
MAXIMUM_OFFSET = FULL_CONTENT_HEIGHT - WINDOW_HEIGHT
SCREEN_BOTTOM = theme.SCREEN_HEIGHT


def zones_of(used_ids=(), count=12):
    return tuple(Zone(zone_id, used=zone_id in used_ids) for zone_id in range(1, count + 1))


def data_of(zone_tuple, active=None):
    return DeviceData(reachable=True, now=NOW, zones=zone_tuple, active=active)


def state_at(offset):
    return UiState(screen=Screen.ZONES, scroll_offsets={'zones': offset})


def draw(zone_tuple=None, offset=0, active=None):
    canvas = Canvas(font_directory=FONT_DIRECTORY)
    layout = zones.draw(canvas, data_of(zones_of() if zone_tuple is None else zone_tuple, active), state_at(offset),
                        TRANSLATOR)
    return canvas, layout


def tile_targets(layout):
    return [target for target in layout.targets if target.action.kind is ActionKind.OPEN_ZONE]


def tile_rect_of(layout, zone_id):
    return next(target.rect for target in tile_targets(layout) if target.action.value == zone_id)


@needs_pillow_and_fonts
class ScrollAreaTests(unittest.TestCase):
    def test_window_runs_from_body_top_to_the_screen_edge(self):
        _, layout = draw()
        (area,) = layout.scroll_areas
        self.assertEqual(area.name, 'zones')
        self.assertEqual(area.rect, Rect(theme.CONTENT_LEFT, theme.BODY_TOP, theme.CONTENT_WIDTH, 230))

    def test_content_height_of_twelve_zones(self):
        _, layout = draw()
        self.assertEqual(layout.scroll_areas[0].content_height, FULL_CONTENT_HEIGHT)

    def test_content_height_rounds_rows_up(self):
        _, layout = draw(zones_of(count=5))
        self.assertEqual(layout.scroll_areas[0].content_height, 2 * zones.TILE_HEIGHT + theme.GAP)

    def test_no_zones_means_no_tiles_and_no_content(self):
        _, layout = draw(())
        self.assertEqual(layout.scroll_areas[0].content_height, 0)
        self.assertEqual(tile_targets(layout), [])


@needs_pillow_and_fonts
class TileGeometryTests(unittest.TestCase):
    def test_first_tile_and_pitch(self):
        _, layout = draw()
        self.assertEqual(tile_rect_of(layout, 1), Rect(68, 42, 96, 100))
        self.assertEqual(tile_rect_of(layout, 2).x - 68, 102)
        self.assertEqual(tile_rect_of(layout, 4).x, 68 + 3 * 102)
        self.assertEqual(tile_rect_of(layout, 5).y - 42, ROW_PITCH)

    def test_offset_moves_tiles_up(self):
        _, layout = draw(offset=60)
        self.assertEqual(tile_rect_of(layout, 5).y, 42 + ROW_PITCH - 60)


@needs_pillow_and_fonts
class OffsetClampingTests(unittest.TestCase):
    def test_negative_offset_is_zero(self):
        self.assertEqual(draw(offset=-40)[1].targets, draw(offset=0)[1].targets)

    def test_too_large_offset_is_the_maximum(self):
        self.assertEqual(draw(offset=5000)[1].targets, draw(offset=MAXIMUM_OFFSET)[1].targets)

    def test_short_list_does_not_scroll(self):
        self.assertEqual(draw(zones_of(count=8), offset=70)[1].targets, draw(zones_of(count=8), offset=0)[1].targets)


@needs_pillow_and_fonts
class TargetTests(unittest.TestCase):
    def test_top_offset_shows_two_rows_and_the_top_of_the_third(self):
        _, layout = draw()
        self.assertEqual([target.action.value for target in tile_targets(layout)], list(range(1, 13)))
        self.assertLess(tile_rect_of(layout, 8).bottom, SCREEN_BOTTOM)  # row 2 ends above the screen edge

    def test_the_third_row_peeks_in_at_offset_zero_so_the_list_visibly_continues(self):
        _, layout = draw()
        peeking = tile_rect_of(layout, 9)
        self.assertTrue(0 < peeking.height < zones.TILE_HEIGHT, peeking)
        self.assertEqual(peeking.bottom, SCREEN_BOTTOM)

    def test_middle_offset_cuts_the_first_and_last_row(self):
        _, layout = draw(offset=60)
        self.assertEqual(len(tile_targets(layout)), 12)
        self.assertEqual(tile_rect_of(layout, 1), Rect(68, 42, 96, zones.TILE_HEIGHT - 60))  # cut by the header
        self.assertEqual(tile_rect_of(layout, 9), Rect(68, 42 + 2 * ROW_PITCH - 60, 96,
                                                       SCREEN_BOTTOM - (42 + 2 * ROW_PITCH - 60)))  # cut by the edge

    def test_maximum_offset_leaves_a_strip_of_the_first_row_and_ends_at_the_screen_edge(self):
        _, layout = draw(offset=MAXIMUM_OFFSET)
        self.assertEqual(tile_rect_of(layout, 1).height, zones.TILE_HEIGHT - MAXIMUM_OFFSET)
        self.assertEqual(tile_rect_of(layout, 12).bottom, SCREEN_BOTTOM)

    def test_every_target_lies_inside_the_window(self):
        window = Rect(theme.CONTENT_LEFT, theme.BODY_TOP, theme.CONTENT_WIDTH, 230)
        for offset in range(0, MAXIMUM_OFFSET + 1, 17):
            for target in tile_targets(draw(offset=offset)[1]):
                rect = target.rect
                self.assertTrue(window.contains(rect.x, rect.y) and window.contains(rect.right - 1, rect.bottom - 1),
                                (offset, rect))

    def test_tile_targets_come_last_so_they_win_over_the_frame(self):
        _, layout = draw()
        self.assertEqual(layout.targets[-12:], tuple(tile_targets(layout)))


@needs_pillow_and_fonts
class DrawingTests(unittest.TestCase):
    def test_nothing_of_a_scrolled_tile_shows_in_the_header_gap(self):
        canvas, _ = draw(offset=60)
        gap_rows = range(theme.CONTENT_TOP + theme.HEADER_HEIGHT, theme.BODY_TOP)
        for column in range(theme.CONTENT_LEFT, theme.CONTENT_LEFT + theme.CONTENT_WIDTH):
            for row in gap_rows:
                self.assertEqual(canvas.image.getpixel((column, row)), theme.SURFACE)

    def test_unused_tile_is_dimmer_than_a_used_one(self):
        used, _ = draw(zones_of(used_ids=(1,)))
        unused, _ = draw(zones_of())
        # the placeholder's dashes, away from the badge and the caption
        placeholder_pixels = [(68 + x, 42 + y) for x in range(20, 76) for y in range(20, 70)]
        used_total = sum(sum(used.image.getpixel(point)) for point in placeholder_pixels)
        unused_total = sum(sum(unused.image.getpixel(point)) for point in placeholder_pixels)
        self.assertLess(unused_total, used_total)

    def test_running_zone_has_the_outline_and_the_countdown(self):
        active = ActiveRun(zone=2, program_id=None, remaining_seconds=125, total_seconds=600, position=1,
                           step_count=1, queued_zones=())
        running, _ = draw(zones_of(used_ids=(2,)), active=active)
        idle, _ = draw(zones_of(used_ids=(2,)))
        tile = Rect(68 + 102, 42, 96, zones.TILE_HEIGHT)
        self.assertEqual(running.image.getpixel((tile.x + tile.width // 2, tile.y + 1)), theme.OK)
        self.assertNotEqual(idle.image.getpixel((tile.x + tile.width // 2, tile.y + 1)), theme.OK)
        caption = (tile.x + 6, tile.bottom - 20, tile.x + 6 + 40, tile.bottom - 6)  # where '02:05' starts
        self.assertNotEqual(running.image.crop(caption).tobytes(), idle.image.crop(caption).tobytes())

    def test_other_tiles_are_untouched_by_a_running_zone(self):
        active = ActiveRun(zone=2, program_id=None, remaining_seconds=125, total_seconds=600, position=1,
                           step_count=1, queued_zones=())
        running, _ = draw(active=active)
        idle, _ = draw()
        first_column = (68, 42, 68 + 96, SCREEN_BOTTOM)
        difference = ImageChops.difference(running.image.crop(first_column), idle.image.crop(first_column))
        self.assertIsNone(difference.getbbox())

    def test_a_name_is_bold_and_not_in_use_is_a_dim_regular_state_shown_in_full(self):
        for language, unused_text in (('en', 'not in use'), ('sk', 'nepoužíva sa'), ('cs', 'nepoužívá se')):
            with self.subTest(language):
                canvas = Canvas(font_directory=FONT_DIRECTORY)
                with mock.patch.object(Canvas, 'text', autospec=True, side_effect=Canvas.text) as text:
                    zones.draw(canvas, data_of(zones_of(used_ids=(1,))), state_at(MAXIMUM_OFFSET),
                               Translator(load_catalogs(), language))
                drawn = {(call.args[3], call.args[5], call.args[6]) for call in text.call_args_list}
                self.assertIn((unused_text, theme.TEXT_DIM, Weight.REGULAR), drawn)
                zone_name = Translator(load_catalogs(), language).text('zone.n', n=1)
                self.assertIn((zone_name, theme.TEXT, Weight.BOLD), drawn)

    def test_tiles_outside_the_window_are_not_drawn(self):
        twenty_zones = zones_of(count=20)  # five rows: the first two are scrolled out of sight at the maximum
        maximum_offset = 5 * zones.TILE_HEIGHT + 4 * theme.GAP - WINDOW_HEIGHT
        with mock.patch.object(widgets, 'picture', wraps=widgets.picture) as picture:
            draw(twenty_zones, offset=maximum_offset)
        self.assertEqual(picture.call_count, 12)


if __name__ == '__main__':
    unittest.main()
