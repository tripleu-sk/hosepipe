"""Screen 'home': what runs now or what runs next, the weather outside and the watering of the last week."""
from __future__ import annotations

from hosepipe.contract import Program, Weather
from hosepipe.display import theme, widgets
from hosepipe.display.canvas import Canvas, Weight
from hosepipe.display.screens import frame, running_card
from hosepipe.display.theme import Colour
from hosepipe.display.ui import (Action, ActionKind, DeviceData, Layout, Rect, Screen, Target, UiState,
                                 UpcomingStart, zone_minutes_to_water)
from hosepipe.i18n import MISSING_NUMBER, Translator, format_number

HERO_HEIGHT = 128
INFO_HEIGHT = 88
INFO_CARD_COUNT = 3
INFO_PADDING_X = 10
INFO_PADDING_Y = 8
INFO_VALUE_TOP = 24  # of the one-line value under a card's label
TEMPERATURE_TOP = 22
RAIN_LINE_TOP = 58
RAIN_RIGHT_PADDING = 4
CHART_HEIGHT = 28
CHART_BAR_GAP = 4  # between neighbouring bars
CHART_BAR_RADIUS = 2
CHART_STUB_HEIGHT = 1  # a day without watering still shows where it is
IDLE_PADDING = 14
IDLE_HEADLINE_TOP = 22
IDLE_BUTTON_WIDTH = 190
NEXT_PADDING_X = 12
NEXT_PADDING_Y = 10
NEXT_NAME_TOP = 20
NEXT_LINE_TOP = 50
FULL_DOSE_PERCENT = 100
WHEN_SEPARATOR = ' · '
FAULT_CHIP_INSET = 12  # from the hero card's side edges


def draw(canvas: Canvas, data: DeviceData, ui: UiState, translator: Translator) -> Layout:
    targets = frame.open_frame(canvas, data, ui, translator, translator.text('nav.home'))
    hero = Rect(theme.CONTENT_LEFT, theme.BODY_TOP, theme.CONTENT_WIDTH, HERO_HEIGHT)
    hero_layout = _draw_hero(canvas, hero, data, ui, translator)
    targets.extend(hero_layout.targets)
    fault_chip(canvas, hero, data, translator)
    _draw_info_cards(canvas, hero.bottom + theme.GAP, data, translator)
    frame.close_frame(canvas, ui, translator)
    return Layout(tuple(targets), sprays=hero_layout.sprays)


def _draw_hero(canvas: Canvas, rect: Rect, data: DeviceData, ui: UiState, translator: Translator) -> Layout:
    if data.active is not None:
        return running_card.draw(canvas, rect, data, ui, translator)
    widgets.card(canvas, rect)
    if data.upcoming is None:
        return Layout(tuple(_draw_idle(canvas, rect, ui, translator)))
    _draw_next_start(canvas, rect, data, data.upcoming, translator)
    return Layout()  # not a touch target yet: the program editor it would open does not exist


def fault_chip(canvas: Canvas, hero: Rect, data: DeviceData, translator: Translator) -> Rect | None:
    """Draws the warning for a failed store or silent valves and returns its rect; None when both are well.

    The chip sits on the hero card's top edge, right-aligned: that strip is empty in all three hero variants,
    while inside the card the running watering uses every line. A failed store wins, it stops the watering."""
    if data.store_failed:
        text, fill = translator.text('home.storeFailed'), theme.DANGER
    elif not data.valves_reachable:
        text, fill = translator.text('home.valvesDown'), theme.WARN
    else:
        return None
    max_width = hero.width - 2 * FAULT_CHIP_INSET
    width = widgets.chip_width(canvas, text, max_width)
    top = hero.y - (canvas.line_height(theme.FONT_CHIP) + 2 * theme.CHIP_PADDING_Y) // 2  # centred on the edge
    return widgets.chip(canvas, hero.right - FAULT_CHIP_INSET - width, top, text, fill, max_width)


# ---- hero: nothing planned ---------------------------------------------------------------------------------------

def _draw_idle(canvas: Canvas, rect: Rect, ui: UiState, translator: Translator) -> list[Target]:
    left = rect.x + IDLE_PADDING
    width = rect.width - 2 * IDLE_PADDING
    top = rect.y + IDLE_PADDING
    canvas.text(left, top, canvas.fitted(translator.text('home.next'), theme.FONT_LABEL, width), theme.FONT_LABEL,
                theme.TEXT_DIM)
    headline = canvas.fitted(translator.text('home.none'), theme.FONT_HEADLINE, width, Weight.BOLD)
    canvas.text(left, top + IDLE_HEADLINE_TOP, headline, theme.FONT_HEADLINE, theme.TEXT, Weight.BOLD)
    button = Rect(left, rect.bottom - IDLE_PADDING - theme.BUTTON_HEIGHT, IDLE_BUTTON_WIDTH, theme.BUTTON_HEIGHT)
    return [widgets.button(canvas, button, translator.text('home.open'),
                           Action(ActionKind.OPEN_TOP_SCREEN, Screen.PROGRAMS), ui.pressed)]


# ---- hero: the next start ----------------------------------------------------------------------------------------

def _draw_next_start(canvas: Canvas, rect: Rect, data: DeviceData, upcoming: UpcomingStart,
                     translator: Translator) -> None:
    left = rect.x + NEXT_PADDING_X
    top = rect.y + NEXT_PADDING_Y
    width = rect.width - 2 * NEXT_PADDING_X
    program = next((program for program in data.programs if program.id == upcoming.program_id), None)
    name = _program_name(program, upcoming.program_id, translator)
    canvas.text(left, top, canvas.fitted(translator.text('home.next'), theme.FONT_LABEL, width), theme.FONT_LABEL,
                theme.TEXT_DIM)
    canvas.text(left, top + NEXT_NAME_TOP, canvas.fitted(name, theme.FONT_HEADLINE, width, Weight.BOLD),
                theme.FONT_HEADLINE, theme.TEXT, Weight.BOLD)
    line = _when_text(data, upcoming, translator) + WHEN_SEPARATOR + _sum_text(data, program, translator)
    canvas.text(left, top + NEXT_LINE_TOP, canvas.fitted(line, theme.FONT_BUTTON, width), theme.FONT_BUTTON,
                theme.TEXT)
    chip_text, chip_fill = _decision_chip(data, upcoming, translator)
    chip_top = rect.bottom - NEXT_PADDING_Y - canvas.line_height(theme.FONT_CHIP) - 2 * theme.CHIP_PADDING_Y
    widgets.chip(canvas, left, chip_top, chip_text, chip_fill, width)


def _program_name(program: Program | None, program_id: int, translator: Translator) -> str:
    if program is None or not program.name:
        return translator.text('prog.newName', n=program_id)
    return program.name


def _when_text(data: DeviceData, upcoming: UpcomingStart, translator: Translator) -> str:
    start_day = upcoming.starts_at.date()
    today = data.now.date() if data.now is not None else start_day
    days_ahead = (start_day - today).days
    if days_ahead == 0:
        day = translator.text('when.today')
    elif days_ahead == 1:
        day = translator.text('when.tomorrow')
    else:
        day = translator.weekday_names()[start_day.weekday()]
    return f'{day} {upcoming.starts_at:%H:%M}'


def _sum_text(data: DeviceData, program: Program | None, translator: Translator) -> str:
    """"{n} zones · {m} min" over the program's zones that are in use and have minutes."""
    watered = () if program is None else zone_minutes_to_water(program, data)
    return translator.plural('sum', len(watered), m=sum(minutes for _, minutes in watered))


def _decision_chip(data: DeviceData, upcoming: UpcomingStart, translator: Translator) -> tuple[str, Colour]:
    if upcoming.skip_reason is not None:
        why = translator.text(f'why.{upcoming.skip_reason}', v=_skip_value(data.weather, upcoming.skip_reason,
                                                                          translator))
        return translator.text('chip.skip', why=why), theme.WARN
    if not upcoming.weather_used:
        return translator.text('chip.nodata'), theme.SUN
    fill = theme.OK if upcoming.percent == FULL_DOSE_PERCENT else theme.WARN
    return translator.text('chip.run', p=upcoming.percent), fill


def _skip_value(weather: Weather | None, skip_reason: str, translator: Translator) -> str:
    """The reading that caused the skip, as the `why.*` texts show it."""
    if weather is None:
        return MISSING_NUMBER
    reading = {'frost': weather.outdoor_celsius, 'rain': weather.rain_24h_mm,
               'forecast': weather.forecast_24h_mm}.get(skip_reason)
    return format_number(reading, 1, translator.language)


# ---- the three info cards ----------------------------------------------------------------------------------------

def _draw_info_cards(canvas: Canvas, top: int, data: DeviceData, translator: Translator) -> None:
    width = (theme.CONTENT_WIDTH - (INFO_CARD_COUNT - 1) * theme.GAP) // INFO_CARD_COUNT
    rects = [Rect(theme.CONTENT_LEFT + index * (width + theme.GAP), top, width, INFO_HEIGHT)
             for index in range(INFO_CARD_COUNT)]
    for rect in rects:  # not touch targets yet: the weather screen they would open does not exist
        widgets.card(canvas, rect)
    _draw_outside(canvas, _content_of(rects[0]), data.weather, translator)
    _draw_forecast(canvas, _content_of(rects[1]), data.weather, translator)
    _draw_water_week(canvas, _content_of(rects[2]), data, translator)


def _content_of(rect: Rect) -> Rect:
    return rect.inset(INFO_PADDING_X, INFO_PADDING_Y)


def _draw_label(canvas: Canvas, content: Rect, text: str) -> None:
    canvas.text(content.x, content.y, canvas.fitted(text, theme.FONT_LABEL, content.width), theme.FONT_LABEL,
                theme.TEXT_DIM)


def _draw_value(canvas: Canvas, content: Rect, text: str) -> None:
    canvas.text(content.x, content.y + INFO_VALUE_TOP,
                canvas.fitted(text, theme.FONT_BUTTON, content.width, Weight.BOLD), theme.FONT_BUTTON, theme.TEXT,
                Weight.BOLD)


def _draw_outside(canvas: Canvas, content: Rect, weather: Weather | None, translator: Translator) -> None:
    _draw_label(canvas, content, translator.text('home.outside'))
    language = translator.language
    temperature = MISSING_NUMBER if weather is None else f'{format_number(weather.outdoor_celsius, 1, language)} °C'
    canvas.text(content.x, content.y + TEMPERATURE_TOP, canvas.fitted(temperature, theme.FONT_TEMPERATURE,
                                                                       content.width),
                theme.FONT_TEMPERATURE, theme.TEXT)
    if weather is None:
        return
    rain = translator.text('home.rain24', v=format_number(weather.rain_24h_mm, 1, language))
    room = content.width + INFO_PADDING_X - RAIN_RIGHT_PADDING  # "dážď 24 h: 1,2 mm" does not fit the usual padding
    canvas.text(content.x, content.y + RAIN_LINE_TOP, canvas.fitted(rain, theme.FONT_LABEL, room),
                theme.FONT_LABEL, theme.TEXT_DIM)


def _draw_forecast(canvas: Canvas, content: Rect, weather: Weather | None, translator: Translator) -> None:
    _draw_label(canvas, content, translator.text('home.forecast'))
    language = translator.language
    value = MISSING_NUMBER if weather is None else f'{format_number(weather.forecast_24h_mm, 1, language)} mm'
    _draw_value(canvas, content, value)


def _draw_water_week(canvas: Canvas, content: Rect, data: DeviceData, translator: Translator) -> None:
    minutes = [daily for _, daily in data.daily_minutes]
    _draw_label(canvas, content, translator.text('home.water7'))
    _draw_value(canvas, content, f'{format_number(sum(minutes), 0, translator.language)} min')
    chart = Rect(content.x, content.bottom - CHART_HEIGHT, content.width, CHART_HEIGHT)
    _draw_bar_chart(canvas, chart, minutes, theme.SUN)


def _draw_bar_chart(canvas: Canvas, rect: Rect, values: list[int], colour: Colour) -> None:
    """Equal bars along the bottom of `rect`, the largest value filling its height; a zero shows a stub."""
    if not values:
        return
    largest = max(max(values), 1)
    slot = rect.width / len(values)
    for index, value in enumerate(values):
        left = round(index * slot)
        right = round((index + 1) * slot)
        height = max(CHART_STUB_HEIGHT, round(max(0, value) / largest * rect.height))
        canvas.rounded(Rect(rect.x + left + CHART_BAR_GAP // 2, rect.bottom - height,
                            right - left - CHART_BAR_GAP, height), CHART_BAR_RADIUS, fill=colour)
