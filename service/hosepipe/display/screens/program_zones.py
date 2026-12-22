"""Program editor, tab 'zones': the minutes of every zone the program can water, in a scrolling list."""
from __future__ import annotations

from hosepipe.contract import Program, Zone
from hosepipe.display import theme, widgets
from hosepipe.display.canvas import Align, Canvas
from hosepipe.display.screens import frame
from hosepipe.display.text_layout import wrap_words
from hosepipe.display.ui import (PROGRAM_ZONES_SCROLL_NAME, Action, ActionKind, DeviceData, Layout, Rect, ScrollArea,
                                 Target, UiState, zone_minutes_to_water)
from hosepipe.i18n import Translator

ROW_HEIGHT = 48
WINDOW_HEIGHT = 148
FOOTER_TOP_GAP = 6  # between the list window and the totals line
PICTURE_WIDTH = 52
PICTURE_HEIGHT = 38
PICTURE_RADIUS = 6
PICTURE_GAP = 8
FOOTER_PART_GAP = 12
EMPTY_MAX_LINES = 4
LABEL_SEPARATOR = ' · '
# What stepper_row puts right of the label: minus, value and plus with their gaps.
STEPPER_CONTROLS_WIDTH = 2 * theme.MIN_TOUCH_SIZE + theme.STEPPER_VALUE_WIDTH + 2 * theme.ROW_CONTROL_GAP


def zone_rows(program: Program, data: DeviceData) -> list[tuple[Zone, int]]:
    """(zone, minutes) for zones in use and for zones the program waters although they are no longer in use, so
    the user can still take those out. Ascending id."""
    minutes_of = dict(program.zone_minutes)
    return [(zone, minutes_of.get(zone.id, 0)) for zone in data.zones if zone.used or minutes_of.get(zone.id, 0) > 0]


def total_text(program: Program, data: DeviceData, translator: Translator) -> str:
    # Only zones in use, like the list and the Home screen: a listed unused zone is there to be taken out, and
    # the run skips it.
    watered = zone_minutes_to_water(program, data)
    return translator.plural('prog.total', len(watered), m=sum(minutes for _, minutes in watered), n=len(watered))


def _clipped_targets(targets: tuple[Target, ...], window: Rect) -> list[Target]:
    visible = [(target.rect.intersection(window), target.action) for target in targets]
    return [Target(rect, action) for rect, action in visible if rect is not None]


def _draw_row(canvas: Canvas, row: Rect, zone: Zone, minutes: int, ui: UiState, translator: Translator) -> tuple[Target, ...]:
    picture = Rect(row.x, row.y + (row.height - PICTURE_HEIGHT) // 2, PICTURE_WIDTH, PICTURE_HEIGHT)
    widgets.picture(canvas, picture, None, PICTURE_RADIUS, is_dimmed=not zone.used)
    controls = Rect(picture.right + PICTURE_GAP, row.y, row.right - picture.right - PICTURE_GAP, row.height)
    label_rect = Rect(controls.x, row.y, controls.width - STEPPER_CONTROLS_WIDTH - theme.ROW_CONTROL_GAP,
                      row.height - 1)
    # The label is drawn here, not by stepper_row, because a zone that is no longer in use shows it dimmed.
    canvas.text_in(label_rect, f'{zone.id}{LABEL_SEPARATOR}{frame.zone_name(zone, translator)}', theme.FONT_BODY,
                   theme.TEXT if zone.used else theme.TEXT_DIM, align=Align.LEFT)
    value = f'{minutes} {translator.text("unit.min")}' if minutes > 0 else translator.text('prog.no')
    return widgets.stepper_row(canvas, controls, '', value, Action(ActionKind.CHANGE_PROGRAM_ZONE_MINUTES, (zone.id, -1)),
                               Action(ActionKind.CHANGE_PROGRAM_ZONE_MINUTES, (zone.id, 1)), ui.pressed,
                               is_value_dimmed=minutes == 0)


def _draw_footer(canvas: Canvas, window: Rect, program: Program, data: DeviceData, translator: Translator) -> None:
    rect = Rect(window.x, window.bottom + FOOTER_TOP_GAP, window.width, canvas.line_height(theme.FONT_LABEL))
    total = total_text(program, data, translator)
    hint = translator.text('prog.onlyUsed')
    canvas.text_in(rect, total, theme.FONT_LABEL, theme.TEXT_DIM, align=Align.LEFT)
    both_width = (canvas.text_width(total, theme.FONT_LABEL) + FOOTER_PART_GAP
                  + canvas.text_width(hint, theme.FONT_LABEL))
    if both_width <= rect.width:  # when both do not fit, the hint is the one to lose
        canvas.text_in(rect, hint, theme.FONT_LABEL, theme.TEXT_DIM, align=Align.RIGHT)


def _draw_empty(canvas: Canvas, window: Rect, translator: Translator) -> None:
    line_height = canvas.line_height(theme.FONT_BODY)
    lines = wrap_words(canvas, translator.text('prog.noZones'), theme.FONT_BODY, window.width, EMPTY_MAX_LINES)
    for index, line in enumerate(lines):
        canvas.text_in(Rect(window.x, window.y + index * line_height, window.width, line_height), line,
                       theme.FONT_BODY, theme.TEXT_DIM, align=Align.LEFT)


def draw(canvas: Canvas, body: Rect, program: Program, data: DeviceData, ui: UiState,
         translator: Translator) -> Layout:
    window = Rect(body.x, body.y, body.width, WINDOW_HEIGHT)
    rows = zone_rows(program, data)
    content_height = len(rows) * ROW_HEIGHT
    scroll_area = ScrollArea(PROGRAM_ZONES_SCROLL_NAME, window, content_height)
    if not rows:
        _draw_empty(canvas, window, translator)
        return Layout((), (scroll_area,))
    offset = scroll_area.clamped(ui.scroll_offsets.get(PROGRAM_ZONES_SCROLL_NAME, 0))
    targets: list[Target] = []
    with canvas.clipped(window):
        for index, (zone, minutes) in enumerate(rows):
            row = Rect(window.x, window.y + index * ROW_HEIGHT - offset, window.width, ROW_HEIGHT)
            if row.intersection(window) is None:  # the device is slow: do not paint what cannot be seen
                continue
            targets.extend(_clipped_targets(_draw_row(canvas, row, zone, minutes, ui, translator), window))
    _draw_footer(canvas, window, program, data, translator)
    return Layout(tuple(targets), (scroll_area,))
