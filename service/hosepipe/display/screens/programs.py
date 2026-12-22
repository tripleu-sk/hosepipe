"""Screen 'programs': a scrolling list of programs; a tap opens one, its switch turns it on or off."""
from __future__ import annotations

from hosepipe.contract import Program
from hosepipe.display import theme, widgets
from hosepipe.display.canvas import Align, Canvas, Weight
from hosepipe.display.screens import frame
from hosepipe.display.ui import (PROGRAMS_SCROLL_NAME, Action, ActionKind, DeviceData, Layout, Rect, ScrollArea,
                                 Target, UiState, zone_minutes_to_water)
from hosepipe.i18n import Translator

ROW_HEIGHT = 62
ROW_PITCH = ROW_HEIGHT + theme.GAP
WINDOW_HEIGHT = theme.CONTENT_BOTTOM - theme.BODY_TOP
SWITCH_HEIGHT = 44
SWITCH_INSET_RIGHT = 4
SWITCH_GAP = 8  # between the tappable text area and the switch
TEXT_PADDING_X = 10
TEXT_LINE_GAP = 2
EMPTY_PADDING_X = 4
EMPTY_PADDING_TOP = 20
NEW_BUTTON_HEIGHT = 36
NEW_BUTTON_PADDING_X = 12
NEW_BUTTON_ICON = 'plus'
WEEKDAY_COUNT = 7
MINUTES_PER_HOUR = 60
SEPARATOR = ' · '


def _window() -> Rect:
    return Rect(theme.CONTENT_LEFT, theme.BODY_TOP, theme.CONTENT_WIDTH, WINDOW_HEIGHT)


def _content_height(program_count: int) -> int:
    return program_count * ROW_HEIGHT + max(0, program_count - 1) * theme.GAP


def _row_rect(index: int, window: Rect, offset: int) -> Rect:
    return Rect(window.x, window.y + index * ROW_PITCH - offset, window.width, ROW_HEIGHT)


def _switch_rect(row: Rect) -> Rect:
    return Rect(row.right - SWITCH_INSET_RIGHT - theme.SWITCH_WIDTH, row.y + (row.height - SWITCH_HEIGHT) // 2,
                theme.SWITCH_WIDTH, SWITCH_HEIGHT)


def program_name(program: Program, translator: Translator) -> str:
    return program.name or translator.text('prog.newName', n=program.id)


def days_text(weekdays: frozenset[int], translator: Translator) -> str:
    if len(weekdays) == WEEKDAY_COUNT:
        return translator.text('prog.everyday')
    if not weekdays:
        return translator.text('prog.noday')
    names = translator.weekday_names()
    return ' '.join(names[day] for day in sorted(weekdays))


def zones_sum_text(program: Program, data: DeviceData, translator: Translator) -> str:
    watered = zone_minutes_to_water(program, data)
    return translator.plural('sum', len(watered), m=sum(minutes for _, minutes in watered))


def details_text(program: Program, data: DeviceData, translator: Translator) -> str:
    hour, minute = divmod(program.start_minute, MINUTES_PER_HOUR)
    return SEPARATOR.join((f'{hour:02d}:{minute:02d}', days_text(program.weekdays, translator),
                           zones_sum_text(program, data, translator)))


def _draw_texts(canvas: Canvas, row: Rect, text_width: int, program: Program, data: DeviceData,
                translator: Translator) -> None:
    # A switched-off program keeps its layout but loses the bold name, so it reads as set aside.
    name_colour, name_weight = (theme.TEXT, Weight.BOLD) if program.enabled else (theme.TEXT_DIM, Weight.REGULAR)
    name_height = canvas.line_height(theme.FONT_BUTTON)
    details_height = canvas.line_height(theme.FONT_LABEL)
    top = row.y + (row.height - name_height - TEXT_LINE_GAP - details_height) // 2
    left = row.x + TEXT_PADDING_X
    width = text_width - TEXT_PADDING_X
    canvas.text_in(Rect(left, top, width, name_height), program_name(program, translator), theme.FONT_BUTTON,
                   name_colour, name_weight, Align.LEFT)
    canvas.text_in(Rect(left, top + name_height + TEXT_LINE_GAP, width, details_height),
                   details_text(program, data, translator), theme.FONT_LABEL, theme.TEXT_DIM, Weight.REGULAR,
                   Align.LEFT)


def _draw_row(canvas: Canvas, row: Rect, window: Rect, program: Program, data: DeviceData, ui: UiState,
              translator: Translator) -> list[Target]:
    switch_rect = _switch_rect(row)
    text_width = switch_rect.x - SWITCH_GAP - row.x
    widgets.card(canvas, row)
    _draw_texts(canvas, row, text_width, program, data, translator)
    toggle = Action(ActionKind.TOGGLE_PROGRAM_ENABLED, program.id)
    widgets.switch(canvas, switch_rect, program.enabled, toggle, ui.pressed)
    candidates = ((Rect(row.x, row.y, text_width, row.height), Action(ActionKind.OPEN_PROGRAM, program.id)),
                  (switch_rect, toggle))
    visible = [(rect.intersection(window), action) for rect, action in candidates]
    return [Target(rect, action) for rect, action in visible if rect is not None]


def _new_button(canvas: Canvas, ui: UiState, translator: Translator) -> Target:
    label = translator.text('prog.new')
    width = (theme.BUTTON_ICON_SIZE + theme.BUTTON_ICON_GAP + canvas.text_width(label, theme.FONT_BUTTON, Weight.BOLD)
             + 2 * NEW_BUTTON_PADDING_X)
    rect = Rect(theme.CONTENT_LEFT + theme.CONTENT_WIDTH - width,
                theme.CONTENT_TOP + (theme.HEADER_HEIGHT - NEW_BUTTON_HEIGHT) // 2, width, NEW_BUTTON_HEIGHT)
    return widgets.button(canvas, rect, label, Action(ActionKind.NEW_PROGRAM), ui.pressed, icon=NEW_BUTTON_ICON)


def _draw_empty_text(canvas: Canvas, window: Rect, translator: Translator) -> None:
    canvas.text_in(Rect(window.x + EMPTY_PADDING_X, window.y + EMPTY_PADDING_TOP, window.width - EMPTY_PADDING_X,
                        canvas.line_height(theme.FONT_BODY)), translator.text('prog.empty'), theme.FONT_BODY,
                   theme.TEXT_DIM, Weight.REGULAR, Align.LEFT)


def draw(canvas: Canvas, data: DeviceData, ui: UiState, translator: Translator) -> Layout:
    targets = frame.open_frame(canvas, data, ui, translator, translator.text('nav.programs'), '')
    targets.append(_new_button(canvas, ui, translator))
    window = _window()
    content_height = _content_height(len(data.programs))
    scroll_area = ScrollArea(PROGRAMS_SCROLL_NAME, window, content_height)
    offset = scroll_area.clamped(ui.scroll_offsets.get(PROGRAMS_SCROLL_NAME, 0))
    if not data.programs:
        _draw_empty_text(canvas, window, translator)
    with canvas.clipped(window):
        for index, program in enumerate(data.programs):
            row = _row_rect(index, window, offset)
            if row.intersection(window) is None:  # the device is slow: do not paint what cannot be seen
                continue
            targets.extend(_draw_row(canvas, row, window, program, data, ui, translator))
    frame.close_frame(canvas, ui, translator)
    return Layout(tuple(targets), (scroll_area,))
