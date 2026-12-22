"""Screen 'clock': the date and time, shown while the network keeps the clock and set by hand otherwise. It is
a page under Settings, and the step of the first-run setup that follows "Continue without Wi-Fi"."""
from __future__ import annotations

from datetime import datetime
from typing import NamedTuple

from hosepipe.display import theme, widgets
from hosepipe.display.canvas import Align, Canvas, Weight
from hosepipe.display.screens import frame
from hosepipe.display.screens.settings import visible_targets, window_of
from hosepipe.display.ui import (CLOCK_SCROLL_NAME, Action, ActionKind, DeviceData, Layout, Rect, ScrollArea,
                                 Target, UiState)
from hosepipe.i18n import Translator

ROW_HEIGHT = 46
CARD_PADDING = 12
CARD_LINE_GAP = 4
CONTINUE_GAP = theme.GAP  # between the list and the button under it
TIME_FORMAT = '%H:%M'
STEP_UP = 1
STEP_DOWN = -1


class ClockField(NamedTuple):
    label_key: str
    value: str
    kind: ActionKind  # the action's value is the step, +1 or -1


def clock_fields(now: datetime) -> tuple[ClockField, ...]:
    """The five things set by hand, in the order of the list; `now` is in the device's time zone."""
    return (
        ClockField('clock.h', f'{now.hour:02d}', ActionKind.CHANGE_CLOCK_HOUR),
        ClockField('clock.m', f'{now.minute:02d}', ActionKind.CHANGE_CLOCK_MINUTE),
        ClockField('clock.d', str(now.day), ActionKind.CHANGE_CLOCK_DAY),
        ClockField('clock.mo', str(now.month), ActionKind.CHANGE_CLOCK_MONTH),
        ClockField('clock.y', str(now.year), ActionKind.CHANGE_CLOCK_YEAR),
    )


def list_window(data: DeviceData) -> Rect:
    """The scrolling list; during the first-run setup it leaves room for the Continue button under it."""
    window = window_of(data)
    if data.setup_done:
        return window
    return Rect(window.x, window.y, window.width, window.height - theme.BUTTON_HEIGHT - CONTINUE_GAP)


def _draw_synchronised(canvas: Canvas, content: Rect, now: datetime, translator: Translator) -> None:
    time_height = canvas.line_height(theme.FONT_MINUTES)
    note_height = canvas.line_height(theme.FONT_LABEL)
    height = 2 * CARD_PADDING + time_height + 2 * (CARD_LINE_GAP + note_height)
    rect = Rect(content.x, theme.BODY_TOP, content.width, height)
    widgets.card(canvas, rect)
    inner = rect.inset(CARD_PADDING, CARD_PADDING)
    canvas.text_in(Rect(inner.x, inner.y, inner.width, time_height), now.strftime(TIME_FORMAT), theme.FONT_MINUTES,
                   theme.TEXT, Weight.BOLD, Align.LEFT)
    top = inner.y + time_height + CARD_LINE_GAP
    for text in (translator.format_date_short(now.date()), translator.text('clock.auto')):
        canvas.text_in(Rect(inner.x, top, inner.width, note_height), text, theme.FONT_LABEL, theme.TEXT_DIM,
                       Weight.REGULAR, Align.LEFT)
        top += note_height + CARD_LINE_GAP


def _draw_steppers(canvas: Canvas, window: Rect, now: datetime, ui: UiState,
                   translator: Translator) -> tuple[list[Target], ScrollArea]:
    fields = clock_fields(now)
    scroll_area = ScrollArea(CLOCK_SCROLL_NAME, window, len(fields) * ROW_HEIGHT)
    offset = scroll_area.clamped(ui.scroll_offsets.get(CLOCK_SCROLL_NAME, 0))
    targets: list[Target] = []
    with canvas.clipped(window):
        for index, field in enumerate(fields):
            row = Rect(window.x, window.y + index * ROW_HEIGHT - offset, window.width, ROW_HEIGHT)
            if row.intersection(window) is None:  # the device is slow: do not paint what cannot be seen
                continue
            decrease = Action(field.kind, STEP_DOWN)
            increase = Action(field.kind, STEP_UP)
            for target in widgets.stepper_row(canvas, row, translator.text(field.label_key), field.value, decrease,
                                              increase, ui.pressed):
                targets.extend(visible_targets(target.rect, window, target.action))
    return targets, scroll_area


def draw(canvas: Canvas, data: DeviceData, ui: UiState, translator: Translator) -> Layout:
    targets = frame.open_frame(canvas, data, ui, translator, translator.text('set.clock'), '',
                               Action(ActionKind.BACK))
    scroll_areas: tuple[ScrollArea, ...] = ()
    if data.now is not None and data.is_clock_synchronised:
        _draw_synchronised(canvas, frame.content_rect(data), data.now, translator)
    elif data.now is not None:
        row_targets, scroll_area = _draw_steppers(canvas, list_window(data), data.now, ui, translator)
        targets.extend(row_targets)
        scroll_areas = (scroll_area,)
    # In the setup the step must always lead on, also when the network keeps the clock.
    if data.now is not None and not data.setup_done:
        content = frame.content_rect(data)
        targets.append(widgets.button(canvas, Rect(content.x, content.bottom - theme.BUTTON_HEIGHT, content.width,
                                                   theme.BUTTON_HEIGHT), translator.text('continue'),
                                      Action(ActionKind.CONTINUE_SETUP), ui.pressed, widgets.ButtonStyle.GO))
    frame.close_frame(canvas, ui, translator, data)
    return Layout(tuple(targets), scroll_areas)
