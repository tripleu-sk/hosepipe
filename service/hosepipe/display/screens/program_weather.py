"""Program editor, tab 'weather': when the program skips a start, and whether the dose follows the weather."""
from __future__ import annotations

from hosepipe.contract import Program, SkipReason, Weather
from hosepipe.display import widgets
from hosepipe.display.canvas import Canvas
from hosepipe.display.ui import Action, ActionKind, DeviceData, Layout, Rect, UiState
from hosepipe.i18n import MISSING_NUMBER, Translator, format_number
from hosepipe.weather_rules import decide

ROW_HEIGHT = 44


def rule_text(value: float, translator: Translator) -> str:
    """A rule limit as the user typed it: "5", not "5,0"."""
    if float(value).is_integer():
        return str(int(value))
    return format_number(value, 1, translator.language)


def _skip_value(weather: Weather | None, reason: SkipReason, translator: Translator) -> str:
    """The reading that caused the skip, as the `why.*` texts show it."""
    if weather is None:
        return MISSING_NUMBER
    reading = {SkipReason.FROST: weather.outdoor_celsius, SkipReason.RAIN: weather.rain_24h_mm,
               SkipReason.FORECAST: weather.forecast_24h_mm}[reason]
    return format_number(reading, 1, translator.language)


def now_text(program: Program, data: DeviceData, translator: Translator) -> str:
    """What the weather rules decide for a start right now, worded for the sub label of the dose switch."""
    # Without a clock nothing can be judged; the daemon treats unusable weather the same way.
    decision = decide(program.rules, data.weather, data.now) if data.now is not None else None
    if decision is None or not decision.weather_used:
        return translator.text('prog.nowNoData')
    if decision.skip_reason is not None:
        why = translator.text(f'why.{decision.skip_reason.value}',
                              v=_skip_value(data.weather, decision.skip_reason, translator))
        return translator.text('prog.nowSkip', why=why)
    return translator.text('prog.nowPct', p=decision.percent)


def draw(canvas: Canvas, body: Rect, program: Program, data: DeviceData, ui: UiState,
         translator: Translator) -> Layout:
    rules = program.rules
    rows = (('prog.rRain', rules.skip_rain_mm, 'mm', ActionKind.CHANGE_RULE_RAIN),
            ('prog.rForecast', rules.skip_forecast_mm, 'mm', ActionKind.CHANGE_RULE_FORECAST),
            ('prog.rFrost', rules.skip_below_celsius, '°C', ActionKind.CHANGE_RULE_FROST))
    targets = []
    for index, (key, value, unit, kind) in enumerate(rows):
        rect = Rect(body.x, body.y + index * ROW_HEIGHT, body.width, ROW_HEIGHT)
        targets.extend(widgets.stepper_row(canvas, rect, translator.text(key), f'{rule_text(value, translator)} {unit}',
                                           Action(kind, -1), Action(kind, 1), ui.pressed))
    scale_rect = Rect(body.x, body.y + len(rows) * ROW_HEIGHT, body.width, ROW_HEIGHT)
    targets.append(widgets.toggle_row(canvas, scale_rect, translator.text('prog.scale'),
                                      translator.text('prog.now', v=now_text(program, data, translator)),
                                      rules.scale_dose, Action(ActionKind.TOGGLE_RULE_SCALE), ui.pressed))
    return Layout(tuple(targets))
