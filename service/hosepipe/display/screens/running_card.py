"""The card of the watering that is running now: the zone picture, what runs, the countdown and its buttons.

Home shows it as its hero card; the zone detail may reuse it.
"""
from __future__ import annotations

from hosepipe.contract import Program
from hosepipe.display import spray_slot, theme, widgets
from hosepipe.display.canvas import Align, Canvas, Weight
from hosepipe.display.screens import frame
from hosepipe.display.ui import Action, ActionKind, ActiveRun, DeviceData, Layout, Rect, Target, UiState
from hosepipe.i18n import Translator

PICTURE_WIDTH = 112
PADDING_X = 8
# The prototype's content was 11 px taller than its card, so the vertical padding is smaller than the horizontal one;
# the rows then stack by their line heights and the bar sits right under the countdown, so the few spare pixels
# end up between the bar and the buttons.
PADDING_Y = 6
COLUMN_GAP = 10
BADGE_INSET = 6
TEXT_GAP = 8  # between the left and the right text of a row
COUNTDOWN_FONT = theme.FONT_MINUTES
NEXT_BUTTON_WIDTH = 84
EXTEND_BUTTON_WIDTH = 76  # 72 would cut "+5 min" in bold DejaVu
LABEL_SEPARATOR = ' · '
STOP_ICON = 'stop'


def draw(canvas: Canvas, rect: Rect, data: DeviceData, ui: UiState, translator: Translator) -> Layout:
    """Paints the card inside `rect` for `data.active` (which must be set); returns its buttons and where the
    spray goes (the session paints it)."""
    active = data.active
    widgets.card(canvas, rect)
    inner = Rect(rect.x + PADDING_X, rect.y + PADDING_Y + 1, rect.width - 2 * PADDING_X,
                 rect.height - 2 * (PADDING_Y + 1))
    picture = Rect(inner.x, inner.y, PICTURE_WIDTH, inner.height)
    sprays = spray_slot.draw_picture(canvas, picture, _has_photo(data, active),
                                     reserved_top=BADGE_INSET + theme.BADGE_HEIGHT + BADGE_INSET)
    widgets.number_badge(canvas, picture.x + BADGE_INSET, picture.y + BADGE_INSET, str(active.zone))
    column = Rect(picture.right + COLUMN_GAP, inner.y, inner.right - picture.right - COLUMN_GAP, inner.height)
    zone_row_height = canvas.line_height(theme.FONT_BUTTON)
    countdown_top = column.y + zone_row_height
    _draw_zone_row(canvas, column, data, active, translator)
    _draw_countdown_row(canvas, column, countdown_top, data, active, translator)
    progress_top = countdown_top + canvas.line_height(COUNTDOWN_FONT)
    _draw_progress(canvas, column, progress_top, active)
    return Layout(tuple(_draw_buttons(canvas, column, active, ui, translator)), sprays=sprays)


def _has_photo(data: DeviceData, active: ActiveRun) -> bool:
    zone = next((zone for zone in data.zones if zone.id == active.zone), None)
    return zone is not None and zone.photo is not None


def _program_label(data: DeviceData, active: ActiveRun, translator: Translator) -> str:
    if active.program_id is None:
        return translator.text('run.manual')
    program = _program_of(data, active.program_id)
    if program is None or not program.name:
        return translator.text('prog.newName', n=active.program_id)
    return program.name


def _program_of(data: DeviceData, program_id: int) -> Program | None:
    return next((program for program in data.programs if program.id == program_id), None)


def _zone_line(data: DeviceData, active: ActiveRun, translator: Translator) -> str:
    zone = next((zone for zone in data.zones if zone.id == active.zone), None)
    if zone is None:
        return str(active.zone)  # a zone the snapshot does not know: the number is all there is
    return f'{zone.id}{LABEL_SEPARATOR}{frame.zone_name(zone, translator)}'


def _draw_zone_row(canvas: Canvas, column: Rect, data: DeviceData, active: ActiveRun,
                   translator: Translator) -> None:
    of_text = translator.text('run.of', t=frame.clock_text(active.total_seconds))
    of_width = canvas.text_width(of_text, theme.FONT_LABEL)
    canvas.text(column.right, column.y + _baseline_shift(theme.FONT_BUTTON, theme.FONT_LABEL), of_text,
                theme.FONT_LABEL, theme.TEXT_DIM, align=Align.RIGHT)
    zone_line = canvas.fitted(_zone_line(data, active, translator), theme.FONT_BUTTON,
                              column.width - of_width - TEXT_GAP, Weight.BOLD)
    canvas.text(column.x, column.y, zone_line, theme.FONT_BUTTON, theme.TEXT, Weight.BOLD)


def _draw_countdown_row(canvas: Canvas, column: Rect, top: int, data: DeviceData, active: ActiveRun,
                        translator: Translator) -> None:
    remaining = frame.clock_text(active.remaining_seconds)
    remaining_width = canvas.text(column.x, top, remaining, COUNTDOWN_FONT, theme.TEXT)
    label = _program_label(data, active, translator)
    if active.step_count > 1:
        label += LABEL_SEPARATOR + translator.text('run.pos', i=active.position, n=active.step_count)
    room = column.width - remaining_width - TEXT_GAP
    canvas.text(column.right, top + _baseline_shift(COUNTDOWN_FONT, theme.FONT_LABEL),
                canvas.fitted(label, theme.FONT_LABEL, room), theme.FONT_LABEL, theme.TEXT_DIM, align=Align.RIGHT)


def _baseline_shift(large_font: int, small_font: int) -> int:
    """How far below the large line's top the small line starts so both share a baseline.

    DejaVu's baseline lies about one font size below the top of the line box.
    """
    return large_font - small_font


def _draw_progress(canvas: Canvas, column: Rect, top: int, active: ActiveRun) -> None:
    fraction = 0.0 if active.total_seconds <= 0 else 1 - active.remaining_seconds / active.total_seconds
    widgets.progress_bar(canvas, Rect(column.x, top, column.width, theme.PROGRESS_HEIGHT), fraction)


def _draw_buttons(canvas: Canvas, column: Rect, active: ActiveRun, ui: UiState,
                  translator: Translator) -> list[Target]:
    top = column.bottom - theme.BUTTON_HEIGHT
    right = column.right
    stop_label = translator.text('run.stop')
    targets = []
    extend = Rect(right - EXTEND_BUTTON_WIDTH, top, EXTEND_BUTTON_WIDTH, theme.BUTTON_HEIGHT)
    targets.append(widgets.button(canvas, extend, translator.text('run.extend'), Action(ActionKind.EXTEND),
                                  ui.pressed))
    right = extend.x - theme.GAP
    if active.queued_zones:
        skip = Rect(right - NEXT_BUTTON_WIDTH, top, NEXT_BUTTON_WIDTH, theme.BUTTON_HEIGHT)
        targets.append(widgets.button(canvas, skip, translator.text('run.next'), Action(ActionKind.SKIP_STEP),
                                      ui.pressed))
        right = skip.x - theme.GAP
    stop = Rect(column.x, top, right - column.x, theme.BUTTON_HEIGHT)
    targets.append(widgets.button(canvas, stop, stop_label, Action(ActionKind.STOP), ui.pressed,
                                  widgets.ButtonStyle.STOP, icon=_stop_icon_that_fits(canvas, stop, stop_label)))
    return targets


def _stop_icon_that_fits(canvas: Canvas, stop: Rect, label: str) -> str | None:
    """With a queue three buttons share the row; a long translation then gets the room instead of the icon."""
    needed = (canvas.text_width(label, theme.FONT_BUTTON, Weight.BOLD) + 2 * theme.BUTTON_PADDING_X
              + theme.BUTTON_ICON_SIZE + theme.BUTTON_ICON_GAP)
    return STOP_ICON if needed <= stop.width else None
