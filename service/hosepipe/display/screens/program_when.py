"""Program editor, tab 'when': start hour and minute, and the days of the week."""
from __future__ import annotations

from hosepipe.contract import Program
from hosepipe.display import theme, widgets
from hosepipe.display.canvas import Align, Canvas
from hosepipe.display.ui import PROGRAM_MINUTE_STEP, Action, ActionKind, DeviceData, Layout, Rect, UiState
from hosepipe.i18n import Translator

ROW_HEIGHT = 44
DAY_COUNT = 7
DAY_GAP = 4
MINUTES_PER_HOUR = 60


def _day_row(canvas: Canvas, rect: Rect, program: Program, ui: UiState, translator: Translator) -> list:
    width = (rect.width - (DAY_COUNT - 1) * DAY_GAP) // DAY_COUNT
    names = translator.weekday_names()
    return [widgets.day_button(canvas, Rect(rect.x + day * (width + DAY_GAP), rect.y, width, rect.height), names[day],
                               day in program.weekdays, Action(ActionKind.TOGGLE_PROGRAM_DAY, day), ui.pressed)
            for day in range(DAY_COUNT)]


def draw(canvas: Canvas, body: Rect, program: Program, data: DeviceData, ui: UiState,
         translator: Translator) -> Layout:
    hour, minute = divmod(program.start_minute, MINUTES_PER_HOUR)
    label_height = canvas.line_height(theme.FONT_LABEL)
    # The four parts fill the body exactly: the first at its top, the last at its bottom, equal gaps between.
    gap = (body.height - 3 * ROW_HEIGHT - label_height) // 3
    hour_rect = Rect(body.x, body.y, body.width, ROW_HEIGHT)
    minute_rect = Rect(body.x, hour_rect.bottom + gap, body.width, ROW_HEIGHT)
    label_rect = Rect(body.x, minute_rect.bottom + gap, body.width, label_height)
    days_rect = Rect(body.x, body.bottom - ROW_HEIGHT, body.width, ROW_HEIGHT)
    targets = [*widgets.stepper_row(canvas, hour_rect, translator.text('prog.hour'), f'{hour:02d}',
                                    Action(ActionKind.CHANGE_PROGRAM_HOUR, -1),
                                    Action(ActionKind.CHANGE_PROGRAM_HOUR, 1), ui.pressed),
               *widgets.stepper_row(canvas, minute_rect, translator.text('prog.minute'), f'{minute:02d}',
                                    Action(ActionKind.CHANGE_PROGRAM_MINUTE, -PROGRAM_MINUTE_STEP),
                                    Action(ActionKind.CHANGE_PROGRAM_MINUTE, PROGRAM_MINUTE_STEP), ui.pressed)]
    canvas.text_in(label_rect, translator.text('prog.days'), theme.FONT_LABEL, theme.TEXT_DIM, align=Align.LEFT)
    targets.extend(_day_row(canvas, days_rect, program, ui, translator))
    return Layout(tuple(targets))
