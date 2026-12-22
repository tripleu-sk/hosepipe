import dataclasses
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

try:
    from PIL import Image, ImageChops
except ImportError:  # the development Python without Pillow: skip cleanly
    Image = None

from hosepipe.contract import Zone
from hosepipe.display import theme
from hosepipe.display.ui import (ZONE_DURATION_PRESETS, Action, ActionKind, ActiveRun, DeviceData, LastRun, Rect,
                                 Screen, UiState)
from hosepipe.i18n import Translator, load_catalogs

if Image is not None:
    from hosepipe.display.canvas import DEFAULT_FONT_DIRECTORY, Canvas, Weight
    from hosepipe.display.screens import frame, zone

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
CATALOGS = load_catalogs()
ZONE_ID = 3
RUNNING = ActiveRun(zone=ZONE_ID, program_id=None, remaining_seconds=83, total_seconds=600, position=1, step_count=1,
                    queued_zones=())
START = Action(ActionKind.START_ZONE)


def device(used=True, active=None, last_run=None, zone_id=ZONE_ID):
    zones = tuple(Zone(id=number, used=used if number == ZONE_ID else True) for number in range(1, 13))
    last_runs = {} if last_run is None else {ZONE_ID: last_run}
    return DeviceData(reachable=True, now=NOW, zones=zones, active=active, last_runs=last_runs)


def ui_state(seconds=600, pressed=None, zone_id=ZONE_ID):
    return UiState(screen=Screen.ZONE, zone_id=zone_id, zone_seconds=seconds, pressed=pressed)


def render(data, ui, language='en', catalogs=CATALOGS):
    canvas = Canvas(font_directory=FONT_DIRECTORY)
    layout = zone.draw(canvas, data, ui, Translator(catalogs, language))
    return canvas, layout


def column_targets(layout):
    # The header's Wi-Fi icon lies right of COLUMN_X too, but belongs to the frame, not to the column.
    return [target for target in layout.targets
            if target.rect.x >= zone.COLUMN_X and target.action.kind is not ActionKind.OPEN_NETWORK]


def action_pairs(layout):
    return sorted((target.action.kind.value, target.action.value) for target in column_targets(layout))


LONG_NAME = 'Front garden hedge along the street and the long fence'
RENAME = Action(ActionKind.EDIT_ZONE_NAME)


def device_named(name):
    zones = tuple(Zone(id=number, name=name if number == ZONE_ID else None, used=True) for number in range(1, 13))
    return DeviceData(reachable=True, now=NOW, zones=zones)


class DrawingTestCase(unittest.TestCase):
    def target_of(self, layout, action):
        return next(target for target in layout.targets if target.action == action)

    def pixel_above_label(self, canvas, rect):
        return canvas.image.getpixel((rect.x + rect.width // 2, rect.y + 3))


@needs_pillow_and_fonts
class StateActionTests(DrawingTestCase):
    def test_unused_zone_offers_only_the_switch(self):
        _, layout = render(device(used=False), ui_state())
        self.assertEqual(action_pairs(layout), [(ActionKind.TOGGLE_ZONE_USED.value, None)])

    def test_running_zone_offers_only_stop(self):
        _, layout = render(device(active=RUNNING), ui_state())
        self.assertEqual(action_pairs(layout), [(ActionKind.STOP.value, None)])

    def test_idle_zone_offers_switch_steppers_presets_and_start(self):
        _, layout = render(device(), ui_state())
        expected = sorted(
            [(ActionKind.TOGGLE_ZONE_USED.value, None), (ActionKind.START_ZONE.value, None),
             (ActionKind.CHANGE_ZONE_DURATION.value, -1), (ActionKind.CHANGE_ZONE_DURATION.value, 1)]
            + [(ActionKind.SET_ZONE_DURATION.value, seconds) for seconds in ZONE_DURATION_PRESETS])
        self.assertEqual(action_pairs(layout), expected)

    def test_another_running_zone_leaves_this_one_idle(self):
        other = ActiveRun(zone=5, program_id=None, remaining_seconds=60, total_seconds=60, position=1, step_count=1,
                          queued_zones=())
        _, layout = render(device(active=other), ui_state())
        self.assertIn(START, [target.action for target in layout.targets])

    def test_frame_targets_are_always_there(self):
        for data in (device(used=False), device(active=RUNNING), device()):
            _, layout = render(data, ui_state())
            actions = [target.action for target in layout.targets]
            self.assertIn(Action(ActionKind.BACK), actions)
            self.assertEqual(sum(action.kind is ActionKind.OPEN_TOP_SCREEN for action in actions), 5)

    def test_there_are_no_scroll_areas(self):
        _, layout = render(device(), ui_state())
        self.assertEqual(layout.scroll_areas, ())


@needs_pillow_and_fonts
class TargetGeometryTests(DrawingTestCase):
    def test_targets_lie_in_the_column_are_big_enough_and_do_not_overlap(self):
        for data in (device(used=False), device(active=RUNNING), device()):
            _, layout = render(data, ui_state())
            targets = column_targets(layout)
            for target in targets:
                rect = target.rect
                self.assertGreaterEqual(rect.x, zone.COLUMN_X)
                self.assertLessEqual(rect.right, zone.COLUMN_X + zone.COLUMN_WIDTH)
                self.assertGreaterEqual(rect.y, theme.BODY_TOP)
                self.assertLessEqual(rect.bottom, theme.BODY_TOP + zone.BODY_HEIGHT)
                self.assertGreaterEqual(rect.height, theme.MIN_TOUCH_SIZE)
            for index, first in enumerate(targets):
                for second in targets[index + 1:]:
                    overlap = (first.rect.x < second.rect.right and second.rect.x < first.rect.right
                               and first.rect.y < second.rect.bottom and second.rect.y < first.rect.bottom)
                    self.assertFalse(overlap, (first, second))

    def test_start_sits_at_the_bottom_of_the_column(self):
        _, layout = render(device(), ui_state())
        self.assertEqual(self.target_of(layout, START).rect.bottom, theme.BODY_TOP + zone.BODY_HEIGHT)


@needs_pillow_and_fonts
class PresetTests(DrawingTestCase):
    def preset_colour(self, seconds, selected):
        canvas, layout = render(device(), ui_state(seconds=selected))
        rect = self.target_of(layout, Action(ActionKind.SET_ZONE_DURATION, seconds)).rect
        return self.pixel_above_label(canvas, rect)[:3]

    def test_the_preset_equal_to_the_minutes_is_selected(self):
        for selected in ZONE_DURATION_PRESETS:
            for seconds in ZONE_DURATION_PRESETS:
                expected_ok = seconds == selected
                self.assertEqual(self.preset_colour(seconds, selected) == theme.OK, expected_ok, (seconds, selected))

    def test_no_preset_is_selected_for_other_minutes(self):
        for seconds in ZONE_DURATION_PRESETS:
            self.assertNotEqual(self.preset_colour(seconds, 70), theme.OK)

    def test_pressed_start_is_brighter(self):
        calm_canvas, layout = render(device(), ui_state())
        held_canvas, _ = render(device(), ui_state(pressed=START))
        rect = self.target_of(layout, START).rect
        self.assertGreater(sum(self.pixel_above_label(held_canvas, rect)[:3]),
                           sum(self.pixel_above_label(calm_canvas, rect)[:3]))


@needs_pillow_and_fonts
class DurationTextTests(DrawingTestCase):
    def drawn_texts(self, seconds):
        texts = []
        original = Canvas.text

        def record(canvas, x, y, text, *args, **kwargs):
            texts.append(text)
            return original(canvas, x, y, text, *args, **kwargs)

        with mock.patch.object(Canvas, 'text', autospec=True, side_effect=record):
            render(device(), ui_state(seconds=seconds))
        return texts

    def test_seconds_show_the_number_and_the_unit_s(self):
        texts = self.drawn_texts(30)
        self.assertIn('30', texts)
        self.assertIn('s', texts)
        self.assertIn('Start for 30 s', texts)

    def test_minutes_show_the_number_and_the_unit_min(self):
        texts = self.drawn_texts(600)
        self.assertIn('10', texts)
        self.assertIn('min', texts)
        self.assertIn('Start for 10 min', texts)


@needs_pillow_and_fonts
class HeaderTests(DrawingTestCase):
    def right_text(self, last_run):
        translator = Translator(CATALOGS, 'en')
        with mock.patch.object(frame, 'open_frame', wraps=frame.open_frame) as open_frame:
            zone.draw(Canvas(font_directory=FONT_DIRECTORY), device(last_run=last_run), ui_state(), translator)
        return open_frame.call_args.args[5]

    def test_never(self):
        translator = Translator(CATALOGS, 'en')
        self.assertEqual(self.right_text(None), translator.text('zone.last', v=translator.text('zone.never')))

    def test_today(self):
        translator = Translator(CATALOGS, 'en')
        value = translator.text('last.today', t='10:05', d='12 min')
        self.assertEqual(self.right_text(LastRun(NOW - timedelta(hours=3), 720)), translator.text('zone.last', v=value))

    def test_yesterday(self):
        translator = Translator(CATALOGS, 'en')
        value = translator.text('last.yesterday', t='11:05', d='9 min')
        self.assertEqual(self.right_text(LastRun(NOW - timedelta(days=1, hours=2), 540)),
                         translator.text('zone.last', v=value))

    def test_older_shows_the_short_date(self):
        translator = Translator(CATALOGS, 'sk')
        started = NOW - timedelta(days=5)
        value = translator.text('last.date', day=translator.format_date_short(started.date()), d='7 min')
        with mock.patch.object(frame, 'open_frame', wraps=frame.open_frame) as open_frame:
            zone.draw(Canvas(font_directory=FONT_DIRECTORY), device(last_run=LastRun(started, 420)), ui_state(),
                      translator)
        self.assertEqual(open_frame.call_args.args[5], translator.text('zone.last', v=value))
        self.assertIn('min', value)

    def test_last_run_under_a_minute_is_shown_in_seconds(self):
        self.assertIn('25 s', self.right_text(LastRun(NOW - timedelta(hours=3), 25)))

    def test_last_run_of_ten_minutes_is_shown_in_minutes(self):
        self.assertIn('10 min', self.right_text(LastRun(NOW - timedelta(hours=3), 600)))

    def test_title_has_the_id_and_the_name(self):
        translator = Translator(CATALOGS, 'en')
        with mock.patch.object(frame, 'open_frame', wraps=frame.open_frame) as open_frame:
            zone.draw(Canvas(font_directory=FONT_DIRECTORY), device(), ui_state(), translator)
        self.assertEqual(open_frame.call_args.args[4], f'3 · {translator.text("zone.n", n=3)}')


@needs_pillow_and_fonts
class UnusedZoneTests(DrawingTestCase):
    def hint_catalogs(self, hint):
        return {**CATALOGS, 'en': {**CATALOGS['en'], 'zone.hint': hint}}

    def test_a_very_long_hint_stays_inside_the_column(self):
        long_hint = 'valve wiring words ' * 80
        empty_canvas, _ = render(device(used=False), ui_state(), catalogs=self.hint_catalogs('x'))
        long_canvas, _ = render(device(used=False), ui_state(), catalogs=self.hint_catalogs(long_hint))
        box = ImageChops.difference(empty_canvas.image, long_canvas.image).getbbox()
        self.assertIsNotNone(box)
        self.assertLessEqual(box[2], zone.COLUMN_X + zone.COLUMN_WIDTH)
        self.assertLessEqual(box[3], theme.BODY_TOP + zone.BODY_HEIGHT)

    def test_the_picture_is_dimmed(self):
        used_canvas, _ = render(device(), ui_state())
        unused_canvas, _ = render(device(used=False), ui_state())
        area = (theme.CONTENT_LEFT, theme.BODY_TOP, theme.CONTENT_LEFT + zone.PICTURE_WIDTH,
                theme.BODY_TOP + zone.BODY_HEIGHT)

        def brightness(canvas):
            return sum(sum(pixel[:3]) for pixel in canvas.image.crop(area).convert('RGB').getdata())

        self.assertLess(brightness(unused_canvas), brightness(used_canvas))


@needs_pillow_and_fonts
class MissingZoneTests(DrawingTestCase):
    def test_an_unknown_zone_draws_only_the_frame(self):
        _, layout = render(device(), ui_state(zone_id=99))
        actions = [target.action.kind for target in layout.targets]
        self.assertIn(ActionKind.BACK, actions)
        self.assertEqual(len(column_targets(layout)), 0)


@needs_pillow_and_fonts
class RenamePencilTests(DrawingTestCase):
    def title_rect(self, data):
        canvas, _ = render(data, ui_state())
        last_run_text = zone._last_run_text(data, data.zones[ZONE_ID - 1], Translator(CATALOGS, 'en'))
        return zone.header_title_rect(canvas, last_run_text)

    def has_ink(self, canvas, area):
        blank = Image.new('RGB', (area.width, area.height), theme.SURFACE)
        region = canvas.image.crop((area.x, area.y, area.right, area.bottom)).convert('RGB')
        return ImageChops.difference(region, blank).getbbox() is not None

    def test_the_title_and_the_pencil_are_one_target_in_the_header_band(self):
        data = device_named('Lawn')
        _, layout = render(data, ui_state())
        rect = self.target_of(layout, RENAME).rect
        back = self.target_of(layout, Action(ActionKind.BACK)).rect
        title = self.title_rect(data)
        self.assertGreaterEqual(rect.height, theme.HEADER_BUTTON_HEIGHT)
        self.assertGreaterEqual(rect.width, theme.MIN_TOUCH_SIZE)
        self.assertEqual(rect.x, title.x)
        self.assertLessEqual(rect.right, title.right)
        self.assertGreaterEqual(rect.y, theme.CONTENT_TOP + (theme.HEADER_HEIGHT - theme.HEADER_BUTTON_HEIGHT) // 2)
        self.assertLessEqual(rect.bottom, theme.BODY_TOP)
        self.assertGreaterEqual(rect.x, back.right)

    def test_the_pencil_is_drawn_after_a_short_title(self):
        data = device_named('Lawn')
        canvas, layout = render(data, ui_state())
        title = self.title_rect(data)
        text_width = canvas.text_width('3 · Lawn', theme.FONT_TITLE, Weight.BOLD)
        pencil_area = Rect(title.x + text_width + zone.PENCIL_GAP, title.y, zone.PENCIL_SIZE, title.height)
        self.assertTrue(self.has_ink(canvas, pencil_area))
        self.assertGreater(self.target_of(layout, RENAME).rect.right, pencil_area.right - 1)

    def test_a_cut_title_has_no_pencil_and_stays_the_target(self):
        data = device_named(LONG_NAME)
        _, layout = render(data, ui_state())
        title = self.title_rect(data)
        blank = Canvas(font_directory=FONT_DIRECTORY)
        zone.rename_target(blank, f'3 · {LONG_NAME}', title, RENAME)
        self.assertEqual(blank.image.tobytes(), Canvas(font_directory=FONT_DIRECTORY).image.tobytes())
        rect = self.target_of(layout, RENAME).rect
        self.assertEqual((rect.x, rect.width), (title.x, title.width))

    def test_a_title_too_wide_for_the_pencil_but_not_cut_has_no_pencil(self):
        canvas = Canvas(font_directory=FONT_DIRECTORY)
        width = canvas.text_width('Lawn', theme.FONT_TITLE, Weight.BOLD) + zone.PENCIL_SIZE
        title = Rect(zone.COLUMN_X, theme.CONTENT_TOP, width, theme.HEADER_HEIGHT)
        zone.rename_target(canvas, 'Lawn', title, RENAME)
        self.assertEqual(canvas.image.tobytes(), Canvas(font_directory=FONT_DIRECTORY).image.tobytes())

    def test_a_tiny_title_still_gets_the_minimum_touch_width(self):
        canvas = Canvas(font_directory=FONT_DIRECTORY)
        title = Rect(zone.COLUMN_X, theme.CONTENT_TOP, 200, theme.HEADER_HEIGHT)
        self.assertEqual(zone.rename_target(canvas, 'x', title, RENAME).rect.width, theme.MIN_TOUCH_SIZE)

    def test_no_room_for_a_title_means_no_target(self):
        canvas = Canvas(font_directory=FONT_DIRECTORY)
        self.assertIsNone(zone.rename_target(canvas, 'Lawn', Rect(zone.COLUMN_X, theme.CONTENT_TOP, 0, 28), RENAME))

    def test_the_title_rectangle_matches_where_the_header_draws_the_title(self):
        # Fails when chrome.header and zone.header_title_rect drift apart: the title's ink must be identical.
        for name in ('Lawn', LONG_NAME):
            with self.subTest(name=name):
                data = device_named(name)
                canvas, _ = render(data, ui_state())
                bare = Canvas(font_directory=FONT_DIRECTORY)
                frame.open_frame(bare, data, ui_state(), Translator(CATALOGS, 'en'), f'3 · {name}',
                                 zone._last_run_text(data, data.zones[ZONE_ID - 1], Translator(CATALOGS, 'en')),
                                 zone.BACK_ACTION)
                title = self.title_rect(data)
                shown = bare.fitted(f'3 · {name}', theme.FONT_TITLE, title.width, Weight.BOLD)
                text_area = (title.x, title.y, title.x + bare.text_width(shown, theme.FONT_TITLE, Weight.BOLD),
                             title.bottom)
                self.assertEqual(canvas.image.crop(text_area).tobytes(), bare.image.crop(text_area).tobytes())
                self.assertTrue(self.has_ink(bare, Rect(title.x, title.y, text_area[2] - title.x, title.height)))



@needs_pillow_and_fonts
class SprayTests(DrawingTestCase):
    PICTURE = Rect(theme.CONTENT_LEFT, theme.BODY_TOP, zone.PICTURE_WIDTH, zone.BODY_HEIGHT)

    def test_the_running_zone_without_a_photo_gets_the_slot_inset(self):
        _, layout = render(device(active=RUNNING), ui_state())
        self.assertEqual(layout.sprays, (Rect(self.PICTURE.x + 4, self.PICTURE.y + 4, self.PICTURE.width - 8,
                                              self.PICTURE.height - 8),))

    def test_the_running_zone_with_a_photo_gets_the_corner_square(self):
        data = device(active=RUNNING)
        zones = tuple(Zone(id=item.id, used=True, photo='bed.jpg') if item.id == ZONE_ID else item
                      for item in data.zones)
        canvas, layout = render(dataclasses.replace(data, zones=zones), ui_state())
        spray, = layout.sprays
        self.assertEqual((spray.width, spray.height), (40, 40))
        self.assertGreater(spray.x, self.PICTURE.right - 60)
        self.assertGreater(spray.y, self.PICTURE.bottom - 60)
        self.assertEqual(canvas.image.getpixel((spray.x - 2, spray.y + 20)), theme.CARD_RAISED)

    def test_the_free_slot_has_no_placeholder_dashes(self):
        canvas, layout = render(device(active=RUNNING), ui_state())
        spray, = layout.sprays
        pixels = {canvas.image.getpixel((x, y)) for x in range(spray.x, spray.right)
                  for y in range(spray.y, spray.bottom)}
        self.assertEqual(pixels, {theme.CARD})

    def test_no_spray_when_this_zone_does_not_run(self):
        other = ActiveRun(zone=5, program_id=None, remaining_seconds=60, total_seconds=60, position=1, step_count=1,
                          queued_zones=())
        for data in (device(), device(used=False), device(active=other)):
            self.assertEqual(render(data, ui_state())[1].sprays, ())


if __name__ == '__main__':
    unittest.main()
