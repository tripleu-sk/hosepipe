"""Screen 'weather': the current readings and the watering of the last seven days.

The device keeps no rain history (only the last 24 hours and the 24 hour forecast), so there is no rain chart."""
from __future__ import annotations

from hosepipe.contract import Weather
from hosepipe.display import theme, widgets
from hosepipe.display.canvas import Align, Canvas, Weight
from hosepipe.display.screens import frame
from hosepipe.display.theme import Colour
from hosepipe.display.ui import DeviceData, Layout, Rect, UiState
from hosepipe.i18n import MISSING_NUMBER, Translator, format_number

TILE_COUNT = 3
TILE_HEIGHT = 50
TILE_PADDING_X = 6
CAPTION_GAP = 6  # between the tiles and the caption, and between the caption and the chart
READING_DIGITS = 1

CHART_FONT = 11
CHART_BAR_SHARE = 0.6  # of a day's slot
CHART_BAR_RADIUS = 3
CHART_STUB_HEIGHT = 2  # a day without watering still shows where it is
CHART_BASELINE: Colour = (0x3A, 0x39, 0x3D)
CHART_BASELINE_HEIGHT = 1
CHART_LABEL_GAP = 4  # between a bar and its value
CHART_DAY_LABEL_ROOM = 18  # under the baseline


def draw(canvas: Canvas, data: DeviceData, ui: UiState, translator: Translator) -> Layout:
    targets = frame.open_frame(canvas, data, ui, translator, translator.text('weather.title'))
    _draw_tiles(canvas, data.weather, translator)
    caption_top = theme.BODY_TOP + TILE_HEIGHT + CAPTION_GAP
    _draw_caption(canvas, caption_top, data.weather, translator)
    chart_top = caption_top + canvas.line_height(theme.FONT_LABEL) + CAPTION_GAP
    labels = _day_labels(data, translator)
    draw_watering_chart(canvas, Rect(theme.CONTENT_LEFT, chart_top, theme.CONTENT_WIDTH,
                                     theme.CONTENT_BOTTOM - chart_top),
                        [minutes for _, minutes in data.daily_minutes], labels)
    frame.close_frame(canvas, ui, translator)
    return Layout(tuple(targets))


def tile_values(weather: Weather | None, language: str) -> tuple[str, str, str]:
    """Outside temperature, rain of the last 24 hours and the 24 hour forecast, each with its unit."""
    if weather is None:
        return (MISSING_NUMBER,) * TILE_COUNT
    return (f'{format_number(weather.outdoor_celsius, READING_DIGITS, language)} °C',
            f'{format_number(weather.rain_24h_mm, READING_DIGITS, language)} mm',
            f'{format_number(weather.forecast_24h_mm, READING_DIGITS, language)} mm')


def _draw_tiles(canvas: Canvas, weather: Weather | None, translator: Translator) -> None:
    values = tile_values(weather, translator.language)
    labels = tuple(translator.text(key) for key in ('weather.outside', 'weather.day', 'weather.fc'))
    width = (theme.CONTENT_WIDTH - (TILE_COUNT - 1) * theme.GAP) // TILE_COUNT
    value_height = canvas.line_height(theme.FONT_TITLE)
    label_height = canvas.line_height(theme.FONT_LABEL)
    top_padding = (TILE_HEIGHT - value_height - label_height) // 2
    for index, (value, label) in enumerate(zip(values, labels)):
        tile = Rect(theme.CONTENT_LEFT + index * (width + theme.GAP), theme.BODY_TOP, width, TILE_HEIGHT)
        widgets.card(canvas, tile)
        inner = tile.inset(TILE_PADDING_X, 0)
        canvas.text_in(Rect(inner.x, tile.y + top_padding, inner.width, value_height), value, theme.FONT_TITLE,
                       theme.TEXT)
        canvas.text_in(Rect(inner.x, tile.y + top_padding + value_height, inner.width, label_height), label,
                       theme.FONT_LABEL, theme.TEXT_DIM)


def _draw_caption(canvas: Canvas, top: int, weather: Weather | None, translator: Translator) -> None:
    key, colour = ('weather.capWater', theme.TEXT_DIM) if weather is not None else ('weather.none', theme.WARN)
    canvas.text_in(Rect(theme.CONTENT_LEFT, top, theme.CONTENT_WIDTH, canvas.line_height(theme.FONT_LABEL)),
                   translator.text(key), theme.FONT_LABEL, colour, align=Align.LEFT)


def _day_labels(data: DeviceData, translator: Translator) -> list[str]:
    weekday_names = translator.weekday_names()
    labels = [weekday_names[day.weekday()] for day, _ in data.daily_minutes]
    if labels:
        labels[-1] = translator.text('day.today')
    return labels


def day_label_weight(index: int, count: int) -> Weight:
    """Today, the last day of the chart, stands out."""
    return Weight.BOLD if index == count - 1 else Weight.REGULAR


def bar_height(value: int, largest: int, tallest_bar: int) -> int:
    return max(CHART_STUB_HEIGHT, round(max(0, value) / max(largest, 1) * tallest_bar))


def draw_watering_chart(canvas: Canvas, rect: Rect, values: list[int], labels: list[str]) -> None:
    """One bar per value in equal slots, the largest value as tall as the room above the baseline allows.
    The last label is today's."""
    if not values:
        return
    baseline_top = rect.bottom - CHART_DAY_LABEL_ROOM
    tallest_bar = baseline_top - rect.y - canvas.line_height(CHART_FONT) - CHART_LABEL_GAP
    canvas.rectangle(Rect(rect.x, baseline_top, rect.width, CHART_BASELINE_HEIGHT), CHART_BASELINE)
    largest = max(values)
    slot = rect.width / len(values)
    bar_width = round(slot * CHART_BAR_SHARE)
    for index, value in enumerate(values):
        slot_left = rect.x + round(index * slot)
        slot_width = rect.x + round((index + 1) * slot) - slot_left
        height = bar_height(value, largest, tallest_bar)
        bar = Rect(slot_left + (slot_width - bar_width) // 2, baseline_top - height, bar_width, height)
        canvas.rounded(bar, CHART_BAR_RADIUS, fill=theme.SUN)
        centre = slot_left + slot_width // 2
        if value > 0:
            canvas.text(centre, bar.y - CHART_LABEL_GAP - canvas.line_height(CHART_FONT),
                        str(value), CHART_FONT, theme.TEXT, align=Align.CENTRE)
        if index < len(labels):
            _draw_day_label(canvas, Rect(slot_left, baseline_top + CHART_BASELINE_HEIGHT, slot_width,
                                         CHART_DAY_LABEL_ROOM - CHART_BASELINE_HEIGHT),
                            labels[index], index, len(values))


def _draw_day_label(canvas: Canvas, rect: Rect, label: str, index: int, count: int) -> None:
    colour = theme.TEXT if index == count - 1 else theme.TEXT_DIM
    canvas.text_in(rect, label, CHART_FONT, colour, day_label_weight(index, count))
