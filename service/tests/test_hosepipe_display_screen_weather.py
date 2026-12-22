import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

try:
    from PIL import Image, ImageChops
except ImportError:  # the development Python without Pillow: skip cleanly
    Image = None

from hosepipe.contract import Weather
from hosepipe.display import theme
from hosepipe.display.ui import DeviceData, Rect, Screen, UiState
from hosepipe.i18n import Translator, load_catalogs

if Image is not None:
    from hosepipe.display.canvas import DEFAULT_FONT_DIRECTORY, Canvas, Weight
    from hosepipe.display.screens import weather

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

NOW = datetime(2026, 12, 10, 13, 5, tzinfo=timezone.utc)  # a Thursday
CATALOGS = load_catalogs()
READINGS = Weather(12.5, 1.25, 0.4, NOW)
WEEK_MINUTES = [10, 0, 25, 40, 0, 15, 32]
CHART = Rect(theme.CONTENT_LEFT, 120, theme.CONTENT_WIDTH, theme.CONTENT_BOTTOM - 120)
LABELS = ['Fri', 'Sat', 'Sun', 'Mon', 'Tue', 'Wed', 'today']
BACKGROUND = theme.SURFACE


def week(minutes):
    return tuple((NOW.date() - timedelta(days=len(minutes) - 1 - index), value) for index, value in enumerate(minutes))


def render(language='en', weather_readings=READINGS, minutes=WEEK_MINUTES):
    canvas = Canvas(font_directory=FONT_DIRECTORY)
    data = DeviceData(reachable=True, now=NOW, weather=weather_readings, daily_minutes=week(minutes))
    layout = weather.draw(canvas, data, UiState(screen=Screen.WEATHER), Translator(CATALOGS, language))
    return canvas, layout


def chart_canvas(values=WEEK_MINUTES, labels=LABELS):
    canvas = Canvas(font_directory=FONT_DIRECTORY)
    canvas.fill(BACKGROUND)
    weather.draw_watering_chart(canvas, CHART, values, labels)
    return canvas


def bar_columns(canvas, colour=theme.SUN):
    """The bar rectangles found by scanning the chart for the bar colour: (left, top, right, bottom) per bar."""
    pixels = canvas.image.convert('RGB')
    columns = [x for x in range(CHART.x, CHART.right)
               if any(pixels.getpixel((x, y)) == colour for y in range(CHART.y, CHART.bottom))]
    runs, start = [], None
    for x in columns + [None]:
        if start is None:
            start = previous = x
        elif x is None or x != previous + 1:
            runs.append((start, previous + 1))
            start = x
        previous = x
    boxes = []
    for left, right in runs:
        rows = [y for y in range(CHART.y, CHART.bottom)
                if any(pixels.getpixel((x, y)) == colour for x in range(left, right))]
        boxes.append((left, min(rows), right, max(rows) + 1))
    return boxes


@needs_pillow_and_fonts
class TileValueTests(unittest.TestCase):
    def test_values_have_one_decimal_and_a_unit(self):
        self.assertEqual(weather.tile_values(Weather(12.54, 1.0, 0.0, NOW), 'en'), ('12.5 °C', '1.0 mm', '0.0 mm'))

    def test_the_decimal_separator_follows_the_language(self):
        self.assertEqual(weather.tile_values(Weather(-3.2, 4.5, 0.4, NOW), 'sk'), ('-3,2 °C', '4,5 mm', '0,4 mm'))

    def test_without_weather_every_tile_shows_a_dash(self):
        self.assertEqual(weather.tile_values(None, 'en'), ('–', '–', '–'))


@needs_pillow_and_fonts
class BarHeightTests(unittest.TestCase):
    def test_the_largest_value_fills_the_room_and_a_zero_is_a_stub(self):
        self.assertEqual(weather.bar_height(40, 40, 100), 100)
        self.assertEqual(weather.bar_height(20, 40, 100), 50)
        self.assertEqual(weather.bar_height(0, 40, 100), weather.CHART_STUB_HEIGHT)

    def test_a_week_of_zeros_does_not_divide_by_zero(self):
        self.assertEqual(weather.bar_height(0, 0, 100), weather.CHART_STUB_HEIGHT)


@needs_pillow_and_fonts
class DayLabelWeightTests(unittest.TestCase):
    def test_only_today_is_bold(self):
        weights = [weather.day_label_weight(index, 7) for index in range(7)]
        self.assertEqual(weights, [Weight.REGULAR] * 6 + [Weight.BOLD])


@needs_pillow_and_fonts
class ScreenTests(unittest.TestCase):
    def texts_drawn(self, **render_arguments):
        drawn = []
        original = Canvas.text_in

        def record(canvas, rect, text, *arguments, **keywords):
            drawn.append((text, arguments[1] if len(arguments) > 1 else None))
            return original(canvas, rect, text, *arguments, **keywords)

        with mock.patch.object(Canvas, 'text_in', record):
            render(**render_arguments)
        return drawn

    def test_the_tiles_show_the_readings_and_their_labels(self):
        texts = [text for text, _ in self.texts_drawn()]
        for expected in ('12.5 °C', '1.2 mm', '0.4 mm', 'outside', 'rain 24 h', 'forecast',
                         'Watering in minutes per day'):
            self.assertIn(expected, texts)

    def test_without_weather_the_caption_warns_in_orange(self):
        drawn = self.texts_drawn(weather_readings=None)
        self.assertIn(('No weather data yet – programs run with the full dose', theme.WARN), drawn)
        self.assertNotIn('Watering in minutes per day', [text for text, _ in drawn])

    def test_with_weather_the_caption_is_dim(self):
        self.assertIn(('Watering in minutes per day', theme.TEXT_DIM), self.texts_drawn())

    def test_the_labels_are_the_weekdays_ending_with_today(self):
        texts = [text for text, _ in self.texts_drawn()]
        for expected in ('Fri', 'Sat', 'Sun', 'Mon', 'Tue', 'Wed', 'today'):
            self.assertIn(expected, texts)

    def test_only_the_frame_is_touchable(self):
        _, layout = render()
        self.assertEqual({target.action.kind.value for target in layout.targets}, {'open_top_screen', 'open_network'})
        self.assertEqual(layout.scroll_areas, ())

    def test_nothing_is_drawn_into_the_brand_strip_row_below_the_content(self):
        canvas, _ = render()
        below = canvas.image.crop((theme.CONTENT_LEFT, theme.CONTENT_BOTTOM, theme.SCREEN_WIDTH,
                                   theme.SCREEN_HEIGHT)).convert('RGB')
        self.assertIsNone(ImageChops.difference(below, Image.new('RGB', below.size, BACKGROUND)).getbbox())

    def test_a_week_without_watering_still_draws(self):
        canvas, _ = render(language='sk', minutes=[0] * 7)
        self.assertEqual(len(bar_columns(canvas)), 7)


@needs_pillow_and_fonts
class ChartTests(unittest.TestCase):
    def test_there_is_one_bar_per_value_at_sixty_percent_of_its_slot(self):
        boxes = bar_columns(chart_canvas())
        self.assertEqual(len(boxes), 7)
        slot = CHART.width / 7
        for left, _, right, _ in (box for box, value in zip(boxes, WEEK_MINUTES) if value):  # a stub is rounded away
            self.assertAlmostEqual(right - left, slot * weather.CHART_BAR_SHARE, delta=1)

    def test_the_tallest_bar_leaves_room_for_its_value_and_the_rest_is_proportional(self):
        boxes = bar_columns(chart_canvas())
        heights = [bottom - top for _, top, _, bottom in boxes]
        tallest = max(heights)
        self.assertEqual(heights[3], tallest)
        self.assertAlmostEqual(heights[2], tallest * 25 / 40, delta=1.5)
        self.assertGreaterEqual(min(top for _, top, _, _ in boxes), CHART.y)

    def test_a_zero_day_is_a_stub_on_the_baseline(self):
        boxes = bar_columns(chart_canvas())
        for index in (1, 4):
            _, top, _, bottom = boxes[index]
            self.assertEqual(bottom - top, weather.CHART_STUB_HEIGHT)
            self.assertEqual(bottom, boxes[3][3])

    def test_the_baseline_is_drawn_under_the_bars(self):
        canvas = chart_canvas().image.convert('RGB')
        baseline_row = bar_columns(chart_canvas())[3][3]
        self.assertEqual(canvas.getpixel((CHART.x, baseline_row)), weather.CHART_BASELINE)

    def test_nothing_is_drawn_outside_the_rectangle(self):
        image = chart_canvas().image.convert('RGB')
        for area in ((0, 0, theme.SCREEN_WIDTH, CHART.y), (0, CHART.bottom, theme.SCREEN_WIDTH, theme.SCREEN_HEIGHT),
                     (0, 0, CHART.x, theme.SCREEN_HEIGHT), (CHART.right, 0, theme.SCREEN_WIDTH, theme.SCREEN_HEIGHT)):
            outside = image.crop(area)
            self.assertIsNone(ImageChops.difference(outside, Image.new('RGB', outside.size, BACKGROUND)).getbbox())

    def test_a_value_is_shown_above_a_bar_but_not_above_a_zero_day(self):
        canvas = chart_canvas()
        self.assertFalse(self.ink_above_bar(canvas, 1))
        self.assertTrue(self.ink_above_bar(canvas, 3))

    def ink_above_bar(self, canvas, index):
        slot = CHART.width / 7
        left = CHART.x + round(index * slot)
        box = bar_columns(canvas)[index]
        area = canvas.image.crop((left, CHART.y, left + round(slot), box[1])).convert('RGB')
        return ImageChops.difference(area, Image.new('RGB', area.size, BACKGROUND)).getbbox() is not None

    def test_today_is_drawn_bold_and_the_other_days_regular(self):
        weights = {}
        original = Canvas.text_in

        def record(canvas, rect, text, size, colour, weight=Weight.REGULAR, **keywords):
            weights[text] = (colour, weight)
            return original(canvas, rect, text, size, colour, weight, **keywords)

        with mock.patch.object(Canvas, 'text_in', record):
            chart_canvas()
        self.assertEqual(weights['today'], (theme.TEXT, Weight.BOLD))
        self.assertEqual(weights['Mon'], (theme.TEXT_DIM, Weight.REGULAR))

    def test_fewer_than_seven_values_draw_what_there_is(self):
        self.assertEqual(len(bar_columns(chart_canvas([5, 10, 0], ['a', 'b', 'c']))), 3)

    def test_no_values_draw_nothing(self):
        image = chart_canvas([], []).image.convert('RGB')
        self.assertIsNone(ImageChops.difference(image, Image.new('RGB', image.size, BACKGROUND)).getbbox())

    def test_missing_labels_do_not_stop_the_bars(self):
        self.assertEqual(len(bar_columns(chart_canvas(labels=[]))), 7)


if __name__ == '__main__':
    unittest.main()
