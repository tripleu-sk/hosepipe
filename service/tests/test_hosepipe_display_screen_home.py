import os
import unittest
from datetime import date, datetime, timedelta, timezone

try:
    from PIL import Image
except ImportError:  # the development Python without Pillow: skip cleanly
    Image = None

from hosepipe.contract import Program, Weather, Zone
from hosepipe.display import theme
from hosepipe.display.ui import (RAIL_SCREENS, Action, ActionKind, ActiveRun, DeviceData, Rect, Screen, UiState,
                                 UpcomingStart)
from hosepipe.i18n import Translator, load_catalogs

if Image is not None:
    from hosepipe.display.canvas import DEFAULT_FONT_DIRECTORY, Canvas
    from hosepipe.display.screens import home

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

CATALOGS = load_catalogs()
NOW = datetime(2026, 12, 10, 13, 5, tzinfo=timezone.utc)  # a Thursday
HERO = Rect(theme.CONTENT_LEFT, theme.BODY_TOP, theme.CONTENT_WIDTH, 128)
INFO_TOP = HERO.bottom + theme.GAP
INFO_WIDTH = 130
ZONES = tuple(Zone(number, used=number <= 3, name='Roses' if number == 1 else None) for number in range(1, 13))
PROGRAM = Program(7, 'Morning', True, 360, frozenset(range(7)), ((1, 10), (2, 15), (3, 5), (9, 20), (10, 0)))
WEATHER = Weather(12.5, 1.2, 0.0, NOW)
WEEK = tuple((date(2026, 12, 4) + timedelta(days=index), minutes) for index, minutes in enumerate(
    (10, 0, 25, 40, 0, 15, 20)))
STOP = Action(ActionKind.STOP)


def upcoming(percent=100, skip_reason=None, weather_used=True, days_ahead=0):
    return UpcomingStart(7, NOW + timedelta(days=days_ahead), percent, skip_reason, weather_used)


def running(remaining=150, total=600, queued=(), position=1, step_count=1, program_id=None, zone=1):
    return ActiveRun(zone, program_id, remaining, total, position, step_count, queued)


def device(**fields):
    values = dict(reachable=True, now=NOW, zones=ZONES, programs=(PROGRAM,), weather=WEATHER, daily_minutes=WEEK)
    values.update(fields)
    return DeviceData(**values)


def render(data, ui=None, language='en'):
    canvas = Canvas(font_directory=FONT_DIRECTORY)
    layout = home.draw(canvas, data, ui or UiState(), Translator(CATALOGS, language))
    return canvas, layout


def hero_targets(layout):
    return [target for target in layout.targets if _inside(target.rect, HERO)]


def _inside(rect, outer):
    return outer.x <= rect.x and outer.y <= rect.y and rect.right <= outer.right and rect.bottom <= outer.bottom


def target_of(layout, kind):
    return next((target for target in hero_targets(layout) if target.action.kind is kind), None)


@needs_pillow_and_fonts
class HeroVariantTests(unittest.TestCase):
    def test_a_running_watering_shows_stop_and_extend(self):
        _, layout = render(device(active=running()))
        self.assertEqual({target.action.kind for target in hero_targets(layout)},
                         {ActionKind.STOP, ActionKind.EXTEND})

    def test_a_queue_adds_next(self):
        _, layout = render(device(active=running(queued=(2, 3), step_count=3)))
        self.assertEqual({target.action.kind for target in hero_targets(layout)},
                         {ActionKind.STOP, ActionKind.SKIP_STEP, ActionKind.EXTEND})

    def test_the_running_card_wins_over_an_upcoming_start(self):
        _, layout = render(device(active=running(), upcoming=upcoming()))
        self.assertIsNotNone(target_of(layout, ActionKind.STOP))

    def test_nothing_planned_offers_the_programs(self):
        _, layout = render(device(upcoming=None))
        targets = hero_targets(layout)
        self.assertEqual([target.action for target in targets], [Action(ActionKind.OPEN_TOP_SCREEN, Screen.PROGRAMS)])
        self.assertEqual(targets[0].rect.width, 190)

    def test_an_upcoming_start_has_no_touch_target_yet(self):
        _, layout = render(device(upcoming=upcoming()))
        self.assertEqual(hero_targets(layout), [])

    def test_the_rail_is_there_in_every_state(self):
        for data in (device(active=running()), device(upcoming=None), device(upcoming=upcoming())):
            _, layout = render(data)
            rail = [target.action for target in layout.targets if target.rect.x == 0]
            self.assertEqual(rail, [Action(ActionKind.OPEN_TOP_SCREEN, screen) for screen in RAIL_SCREENS])
            self.assertEqual(layout.scroll_areas, ())

    def test_buttons_lie_inside_the_card_at_its_bottom(self):
        for queued in ((), (2,)):
            _, layout = render(device(active=running(queued=queued, step_count=2)), language='sk')
            for target in hero_targets(layout):
                self.assertTrue(_inside(target.rect, HERO.inset(1, 1)))
                self.assertEqual(target.rect.height, theme.BUTTON_HEIGHT)
                self.assertGreaterEqual(HERO.bottom - target.rect.bottom, 1)

    def test_buttons_do_not_overlap(self):
        _, layout = render(device(active=running(queued=(2,), step_count=2)), language='sk')
        targets = sorted(hero_targets(layout), key=lambda target: target.rect.x)
        for left, right in zip(targets, targets[1:]):
            self.assertLessEqual(left.rect.right + theme.GAP, right.rect.x)


HERO_VARIANTS = {
    'running': dict(active=running(queued=(2,), step_count=2)),
    'nothing planned': dict(upcoming=None),
    'upcoming': dict(upcoming=upcoming()),
}
FAULTS = {
    'store failed': (dict(store_failed=True), theme.DANGER),
    'valves down': (dict(valves_reachable=False), theme.WARN),
    'both: the store wins': (dict(store_failed=True, valves_reachable=False), theme.DANGER),
}
LANGUAGES = ('en', 'sk', 'cs')
BACKGROUND_BRIGHTNESS_LIMIT = 80  # card, surface and its border; any text or button is far brighter


def chip_rect(data, language='en'):
    return home.fault_chip(Canvas(font_directory=FONT_DIRECTORY), HERO, data, Translator(CATALOGS, language))


def chip_probe(rect):
    return rect.x + theme.CHIP_PADDING_X // 2, rect.y + rect.height // 2  # inside the rounded end, left of the text


@needs_pillow_and_fonts
class FaultChipTests(unittest.TestCase):
    def test_no_chip_while_the_daemons_are_well(self):
        for name, fields in HERO_VARIANTS.items():
            with self.subTest(name):
                self.assertIsNone(chip_rect(device(**fields)))

    def test_each_fault_shows_its_chip_in_its_colour_in_every_variant_and_language(self):
        for variant, variant_fields in HERO_VARIANTS.items():
            for fault, (fault_fields, colour) in FAULTS.items():
                for language in LANGUAGES:
                    with self.subTest(variant=variant, fault=fault, language=language):
                        data = device(**variant_fields, **fault_fields)
                        rect = chip_rect(data, language)
                        canvas, _ = render(data, language=language)
                        self.assertEqual(canvas.image.getpixel(chip_probe(rect)), colour)

    def test_the_chip_lies_over_no_content_of_any_variant(self):
        for variant, variant_fields in HERO_VARIANTS.items():
            for language in LANGUAGES:
                with self.subTest(variant=variant, language=language):
                    rect = chip_rect(device(**variant_fields, store_failed=True), language)
                    well, _ = render(device(**variant_fields), language=language)
                    for x in range(rect.x, rect.right):
                        for y in range(rect.y, rect.bottom):
                            self.assertLessEqual(max(well.image.getpixel((x, y))), BACKGROUND_BRIGHTNESS_LIMIT,
                                                 (x, y))

    def test_the_chip_stays_inside_the_hero_width(self):
        for language in LANGUAGES:
            rect = chip_rect(device(store_failed=True, valves_reachable=False), language)
            self.assertGreaterEqual(rect.x, HERO.x)
            self.assertLessEqual(rect.right, HERO.right)


@needs_pillow_and_fonts
class GapTests(unittest.TestCase):
    def assert_gaps_are_surface(self, data):
        canvas, _ = render(data)
        image = canvas.image
        for x in range(theme.CONTENT_LEFT + 20, theme.CONTENT_LEFT + theme.CONTENT_WIDTH - 20):
            for y in range(HERO.bottom + 1, INFO_TOP - 1):
                self.assertEqual(image.getpixel((x, y)), theme.SURFACE, (x, y))
        for card in (0, 1):
            left = theme.CONTENT_LEFT + (card + 1) * INFO_WIDTH + card * theme.GAP + 1
            for x in range(left, left + theme.GAP - 1):
                for y in range(INFO_TOP + 20, INFO_TOP + 70):
                    self.assertEqual(image.getpixel((x, y)), theme.SURFACE, (x, y))

    def test_no_ink_between_the_cards(self):
        for data in (device(active=running(queued=(2,), step_count=2)), device(upcoming=None),
                     device(upcoming=upcoming(), programs=())):
            with self.subTest(active=data.active is not None):
                self.assert_gaps_are_surface(data)

    def test_long_names_stay_inside_their_cards(self):
        long_name = 'Veľmi dlhý názov s diakritikou ľščťžýáíé ' * 4
        zones = tuple(Zone(number, used=True, name=long_name) for number in range(1, 13))
        program = Program(7, long_name, True, 360, frozenset(), ((1, 10),))
        for data in (device(active=running(program_id=7, step_count=3, queued=(2,)), zones=zones, programs=(program,)),
                     device(upcoming=upcoming(), zones=zones, programs=(program,))):
            self.assert_gaps_are_surface(data)
            canvas, _ = render(data)
            for y in range(theme.BODY_TOP, theme.CONTENT_BOTTOM):
                self.assertEqual(canvas.image.getpixel((theme.CONTENT_LEFT + theme.CONTENT_WIDTH, y)), theme.SURFACE)


@needs_pillow_and_fonts
class RunningCardTests(unittest.TestCase):
    def count_ok_pixels(self, data):
        canvas, layout = render(data)
        stop = target_of(layout, ActionKind.STOP).rect
        extend = target_of(layout, ActionKind.EXTEND).rect
        probe = next(y for y in range(stop.y - 14, stop.y)
                     if canvas.image.getpixel((stop.x + 20, y)) in (theme.OK, theme.SHADE))
        row = probe + theme.PROGRESS_HEIGHT // 2
        count = sum(canvas.image.getpixel((x, row)) == theme.OK for x in range(stop.x, extend.right))
        return count, extend.right - stop.x

    def test_the_fill_follows_the_elapsed_share(self):
        count, width = self.count_ok_pixels(device(active=running(remaining=150, total=600)))
        self.assertAlmostEqual(count, width * 0.75, delta=2)

    def test_a_zero_total_draws_an_empty_bar(self):
        count, _ = self.count_ok_pixels(device(active=running(remaining=0, total=0)))
        self.assertEqual(count, 0)

    def test_an_unknown_zone_and_program_do_not_raise(self):
        render(device(active=running(zone=99, program_id=42, step_count=4, queued=(5,)), zones=(), programs=()))

    def test_no_time_and_no_zones_do_not_raise(self):
        for data in (DeviceData(reachable=True), DeviceData(reachable=True, upcoming=upcoming())):
            render(data)

    def ink_bands(self, data, language='en'):
        """Runs of consecutive pixel rows of the right column that hold anything but the card colour."""
        canvas, layout = render(data, language=language)
        stop = target_of(layout, ActionKind.STOP).rect
        rows = [any(canvas.image.getpixel((x, y)) != theme.CARD for x in range(stop.x, stop.x + stop.width))
                for y in range(HERO.y + 2, HERO.bottom - 2)]
        bands = []
        for offset, has_ink in enumerate(rows):
            if has_ink and (not bands or bands[-1][1] != offset - 1):
                bands.append([offset, offset])
            elif has_ink:
                bands[-1][1] = offset
        return bands

    def test_the_rows_of_the_column_do_not_overlap(self):
        long_name = 'Veľmi dlhý názov s diakritikou ľščťžýáíé ' * 4
        zones = tuple(Zone(number, used=True, name=long_name) for number in range(1, 13))
        program = Program(7, long_name, True, 360, frozenset(), ((1, 10),))
        cases = (device(active=running()), device(active=running(program_id=7, position=2, step_count=5, queued=(3,)),
                                                  zones=zones, programs=(program,)))
        for data in cases:
            for language in ('en', 'sk'):
                with self.subTest(language=language, queued=data.active.queued_zones):
                    self.assert_bands_are_the_four_rows(self.ink_bands(data, language))

    def assert_bands_are_the_four_rows(self, bands):
        """Zone line, countdown, progress bar and buttons: four separate bands, each inside its own line box."""
        canvas = Canvas(font_directory=FONT_DIRECTORY)
        zone_height = canvas.line_height(theme.FONT_BUTTON)
        countdown_height = canvas.line_height(theme.FONT_MINUTES)
        first_row = 5  # the column starts 7 px below the card top, and the bands are counted from 2 px below it
        self.assertEqual(len(bands), 4, bands)
        countdown_row = first_row + zone_height
        progress_row = countdown_row + countdown_height
        limits = [(first_row, countdown_row), (countdown_row, progress_row),
                  (progress_row, progress_row + theme.PROGRESS_HEIGHT)]
        for (top, bottom), (limit_top, limit_bottom) in zip(bands, limits):
            self.assertGreaterEqual(top, limit_top, bands)
            self.assertLess(bottom, limit_bottom, bands)
        self.assertEqual(bands[2][1] - bands[2][0] + 1, theme.PROGRESS_HEIGHT)
        self.assertEqual(bands[3][1] - bands[3][0] + 1, theme.BUTTON_HEIGHT)

    def test_a_held_stop_is_brighter(self):
        plain, layout = render(device(active=running()))
        stop = target_of(layout, ActionKind.STOP).rect
        held, _ = render(device(active=running()), UiState(pressed=STOP))
        point = (stop.x + 6, stop.y + stop.height // 2)
        self.assertGreater(sum(held.image.getpixel(point)), sum(plain.image.getpixel(point)))


@needs_pillow_and_fonts
class NextStartChipTests(unittest.TestCase):
    def chip_colour(self, **fields):
        canvas, _ = render(device(**fields))
        return canvas.image.getpixel((HERO.x + 12 + theme.CHIP_PADDING_X // 2, HERO.bottom - 10 - 11))

    def test_full_dose_is_ok(self):
        self.assertEqual(self.chip_colour(upcoming=upcoming(100)), theme.OK)

    def test_a_changed_dose_is_warn(self):
        self.assertEqual(self.chip_colour(upcoming=upcoming(70)), theme.WARN)

    def test_a_skip_is_warn_even_without_weather(self):
        self.assertEqual(self.chip_colour(upcoming=upcoming(0, 'rain')), theme.WARN)
        self.assertEqual(self.chip_colour(upcoming=upcoming(0, 'frost'), weather=None), theme.WARN)

    def test_no_weather_data_is_sun(self):
        self.assertEqual(self.chip_colour(upcoming=upcoming(100, weather_used=False), weather=None), theme.SUN)


@needs_pillow_and_fonts
class NextStartTextTests(unittest.TestCase):
    def setUp(self):
        self.translator = Translator(CATALOGS, 'en')

    def when(self, days_ahead):
        return home._when_text(device(), upcoming(days_ahead=days_ahead), self.translator)

    def test_today_tomorrow_and_a_weekday(self):
        self.assertEqual(self.when(0), 'today 13:05')
        self.assertEqual(self.when(1), 'tomorrow 13:05')
        self.assertEqual(self.when(3), 'Sun 13:05')

    def test_the_sum_counts_zones_in_use_with_minutes(self):
        # zones 1..3 are in use; zone 9 is not and zone 10 has no minutes
        self.assertEqual(home._sum_text(device(), PROGRAM, self.translator), '3 zones · 30 min')

    def test_a_program_the_device_does_not_know_sums_to_nothing(self):
        self.assertEqual(home._sum_text(device(), None, self.translator), '0 zones · 0 min')


@needs_pillow_and_fonts
class WeekChartTests(unittest.TestCase):
    CONTENT_X = theme.CONTENT_LEFT + 2 * (INFO_WIDTH + theme.GAP) + 10
    CONTENT_BOTTOM = INFO_TOP + 88 - 8
    CONTENT_WIDTH = INFO_WIDTH - 20

    def bar_centres(self):
        slot = self.CONTENT_WIDTH / 7
        return [round(self.CONTENT_X + (index + 0.5) * slot) for index in range(7)]

    def bar_height(self, canvas, x):
        height = 0
        while canvas.image.getpixel((x, self.CONTENT_BOTTOM - 1 - height)) == theme.SUN:
            height += 1
        return height

    def test_seven_bars_proportional_to_the_largest(self):
        canvas, _ = render(device())
        heights = [self.bar_height(canvas, x) for x in self.bar_centres()]
        self.assertEqual(heights, [7, 1, 18, 28, 1, 10, 14])

    def test_a_week_without_watering_is_seven_stubs(self):
        canvas, _ = render(device(daily_minutes=tuple((day, 0) for day, _ in WEEK)))
        self.assertEqual([self.bar_height(canvas, x) for x in self.bar_centres()], [1] * 7)

    def test_no_history_draws_no_bars(self):
        canvas, _ = render(device(daily_minutes=()))
        self.assertNotEqual(canvas.image.getpixel((self.bar_centres()[0], self.CONTENT_BOTTOM - 1)), theme.SUN)



@needs_pillow_and_fonts
class SprayTests(unittest.TestCase):
    PICTURE = Rect(HERO.x + 8, HERO.y + 7, 112, HERO.height - 14)  # the running card's picture slot

    def test_a_zone_without_a_photo_gets_the_slot_inset(self):
        _, layout = render(device(active=running()))
        # Below the zone number badge, which stays clear of the spray.
        self.assertEqual(layout.sprays, (Rect(self.PICTURE.x + 4, self.PICTURE.y + 32, self.PICTURE.width - 8,
                                              self.PICTURE.height - 36),))

    def test_a_zone_with_a_photo_gets_a_small_spray_in_the_bottom_right_corner(self):
        zones = (Zone(1, used=True, photo='roses.jpg'),) + ZONES[1:]
        canvas, layout = render(device(active=running(), zones=zones))
        spray, = layout.sprays
        self.assertEqual((spray.width, spray.height), (40, 40))
        self.assertTrue(_inside(spray, self.PICTURE))
        self.assertGreater(spray.x, self.PICTURE.right - 60)
        self.assertGreater(spray.y, self.PICTURE.bottom - 60)
        backing = canvas.image.getpixel((spray.x - 2, spray.y + spray.height // 2))
        self.assertEqual(backing, theme.CARD_RAISED)

    def test_the_free_slot_has_no_placeholder_dashes(self):
        canvas, layout = render(device(active=running()))
        spray, = layout.sprays
        pixels = {canvas.image.getpixel((x, y)) for x in range(spray.x, spray.right)
                  for y in range(spray.y, spray.bottom)}
        self.assertEqual(pixels, {theme.CARD})

    def test_nothing_waters_nothing_sprays(self):
        self.assertEqual(render(device())[1].sprays, ())
        self.assertEqual(render(device(upcoming=upcoming()))[1].sprays, ())


if __name__ == '__main__':
    unittest.main()
