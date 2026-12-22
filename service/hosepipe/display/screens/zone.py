"""Screen 'zone': the picture of one zone and, beside it, what can be done with it right now."""
from __future__ import annotations

from hosepipe.contract import SECONDS_PER_MINUTE, Zone
from hosepipe.display import spray_slot, theme, widgets
from hosepipe.display.canvas import Align, Canvas, Weight
from hosepipe.display.icons import icon_image
from hosepipe.display.screens import frame
from hosepipe.display.text_layout import wrap_words
from hosepipe.display.ui import (ZONE_DURATION_PRESETS, Action, ActionKind, DeviceData, Layout, Rect, Target, UiState)
from hosepipe.i18n import Translator

PICTURE_WIDTH = 170
BODY_HEIGHT = 214  # y 42..256
COLUMN_GAP = 10
COLUMN_X = theme.CONTENT_LEFT + PICTURE_WIDTH + COLUMN_GAP
COLUMN_WIDTH = theme.CONTENT_WIDTH - PICTURE_WIDTH - COLUMN_GAP  # 222

SWITCH_ROW_HEIGHT = 44
START_HEIGHT = 50
STOP_HEIGHT = 52
PRESET_GAP = 5
HINT_LINE_HEIGHT_FACTOR = 1.45
COUNTDOWN_TOP = 8  # from the top of the column
COUNTDOWN_TOTAL_GAP = 2
PROGRESS_TOP_GAP = 12
MINUTES_UNIT_GAP = 4  # between the number and "min"

PENCIL_ICON = 'pencil'
PENCIL_SIZE = 14
PENCIL_GAP = 6  # between the title and the pencil
RENAME_TARGET_HEIGHT = theme.HEADER_BUTTON_HEIGHT  # as tall as the back button beside it

BACK_ACTION = Action(ActionKind.BACK)


def header_title_rect(canvas: Canvas, right_text: str, right_targets_width: int = 0) -> Rect:
    """Where chrome.header puts the title: right of the back button, left of the right text and the screen's own
    buttons. It mirrors that function; a test compares the two so they cannot drift apart."""
    content_right = theme.CONTENT_LEFT + theme.CONTENT_WIDTH
    free_right = content_right - (right_targets_width + theme.HEADER_TITLE_GAP if right_targets_width else 0)
    left = theme.CONTENT_LEFT - theme.BACK_BUTTON_OVERHANG + theme.BACK_BUTTON_WIDTH + theme.HEADER_BACK_GAP
    right = free_right
    if right_text:
        right_width = min(free_right - theme.CONTENT_LEFT, canvas.text_width(right_text, theme.FONT_LABEL))
        right = free_right - right_width - theme.HEADER_TITLE_GAP
    return Rect(left, theme.CONTENT_TOP, max(0, right - left), theme.HEADER_HEIGHT)


def rename_target(canvas: Canvas, title: str, title_rect: Rect, action: Action) -> Target | None:
    """Draws the pencil after the title when the whole title and the pencil fit, and returns the touch target of
    title and pencil together (the title alone when there is no room for the pencil). None: no title is shown."""
    if title_rect.width == 0:
        return None
    shown = canvas.fitted(title, theme.FONT_TITLE, title_rect.width, Weight.BOLD)
    pencil_left = title_rect.x + canvas.text_width(shown, theme.FONT_TITLE, Weight.BOLD) + PENCIL_GAP
    width = title_rect.width
    if shown == title and pencil_left + PENCIL_SIZE <= title_rect.right:
        canvas.draw_image(icon_image(PENCIL_ICON, PENCIL_SIZE, theme.TEXT_DIM), pencil_left,
                          title_rect.y + (title_rect.height - PENCIL_SIZE) // 2)
        width = min(title_rect.width, max(theme.MIN_TOUCH_SIZE, pencil_left + PENCIL_SIZE - title_rect.x))
    top = title_rect.y + (title_rect.height - RENAME_TARGET_HEIGHT) // 2
    return Target(Rect(title_rect.x, top, width, RENAME_TARGET_HEIGHT), action)


def draw(canvas: Canvas, data: DeviceData, ui: UiState, translator: Translator) -> Layout:
    zone = next((candidate for candidate in data.zones if candidate.id == ui.zone_id), None)
    if zone is None:  # the controller leaves the screen when the zone is gone; draw only the frame meanwhile
        targets = frame.open_frame(canvas, data, ui, translator, translator.text('zone.n', n=ui.zone_id),
                                   back=BACK_ACTION)
        frame.close_frame(canvas, ui, translator)
        return Layout(tuple(targets))

    title = f'{zone.id} · {frame.zone_name(zone, translator)}'
    last_run_text = _last_run_text(data, zone, translator)
    targets = frame.open_frame(canvas, data, ui, translator, title, last_run_text, BACK_ACTION)
    rename = rename_target(canvas, title, header_title_rect(canvas, last_run_text),
                           Action(ActionKind.EDIT_ZONE_NAME))
    if rename is not None:
        targets.append(rename)
    picture = Rect(theme.CONTENT_LEFT, theme.BODY_TOP, PICTURE_WIDTH, BODY_HEIGHT)
    column = Rect(COLUMN_X, theme.BODY_TOP, COLUMN_WIDTH, BODY_HEIGHT)
    sprays = ()
    if not zone.used:
        widgets.picture(canvas, picture, None, theme.RADIUS_PHOTO, is_dimmed=True)
        targets.extend(_draw_unused(canvas, column, zone, ui, translator))
    elif data.active is not None and data.active.zone == zone.id:
        sprays = spray_slot.draw_picture(canvas, picture, zone.photo is not None)
        targets.extend(_draw_running(canvas, column, data, ui, translator))
    else:
        widgets.picture(canvas, picture, None, theme.RADIUS_PHOTO)
        targets.extend(_draw_idle(canvas, column, zone, ui, translator))
    frame.close_frame(canvas, ui, translator)
    return Layout(tuple(targets), sprays=sprays)


def _duration_parts(seconds: int, translator: Translator) -> tuple[str, str]:
    """The number and its unit: seconds below a minute, otherwise whole minutes (0 min is never shown)."""
    if seconds < SECONDS_PER_MINUTE:
        return str(seconds), translator.text('unit.s')
    return str(round(seconds / SECONDS_PER_MINUTE)), translator.text('unit.min')


def _duration_text(seconds: int, translator: Translator) -> str:
    return ' '.join(_duration_parts(seconds, translator))


def _last_run_text(data: DeviceData, zone: Zone, translator: Translator) -> str:
    last_run = data.last_runs.get(zone.id)
    if last_run is None:
        return translator.text('zone.last', v=translator.text('zone.never'))
    duration = _duration_text(last_run.seconds, translator)
    started_day = last_run.started_at.date()
    today = data.now.date() if data.now is not None else None
    if today is not None and started_day == today:
        value = translator.text('last.today', t=last_run.started_at.strftime('%H:%M'), d=duration)
    elif today is not None and (today - started_day).days == 1:
        value = translator.text('last.yesterday', t=last_run.started_at.strftime('%H:%M'), d=duration)
    else:
        value = translator.text('last.date', day=translator.format_date_short(started_day), d=duration)
    return translator.text('zone.last', v=value)


def _draw_unused(canvas: Canvas, column: Rect, zone: Zone, ui: UiState, translator: Translator) -> list[Target]:
    targets = [_draw_switch_row(canvas, column, zone, ui, translator)]
    hint_top = column.y + SWITCH_ROW_HEIGHT + theme.GAP
    line_height = round(theme.FONT_SMALL * HINT_LINE_HEIGHT_FACTOR)
    line_count = (column.bottom - hint_top) // line_height
    hint = translator.text('zone.hint', n=zone.id)
    for index, line in enumerate(wrap_words(canvas, hint, theme.FONT_SMALL, column.width, line_count)):
        canvas.text(column.x, hint_top + index * line_height, line, theme.FONT_SMALL, theme.TEXT_DIM)
    return targets


def _draw_switch_row(canvas: Canvas, column: Rect, zone: Zone, ui: UiState, translator: Translator) -> Target:
    row = Rect(column.x, column.y, column.width, SWITCH_ROW_HEIGHT)
    widgets.card(canvas, row)
    switch_rect = Rect(row.right - theme.SWITCH_WIDTH, row.y, theme.SWITCH_WIDTH, SWITCH_ROW_HEIGHT)
    label_rect = Rect(row.x + theme.CONTENT_PADDING_X, row.y, switch_rect.x - row.x - theme.CONTENT_PADDING_X,
                      SWITCH_ROW_HEIGHT)
    canvas.text_in(label_rect, translator.text('zone.used'), theme.FONT_BODY, theme.TEXT, align=Align.LEFT)
    return widgets.switch(canvas, switch_rect, zone.used, Action(ActionKind.TOGGLE_ZONE_USED), ui.pressed)


def _draw_running(canvas: Canvas, column: Rect, data: DeviceData, ui: UiState, translator: Translator) -> list[Target]:
    active = data.active
    centre_x = column.x + column.width // 2
    countdown_top = column.y + COUNTDOWN_TOP
    canvas.text(centre_x, countdown_top, frame.clock_text(active.remaining_seconds), theme.FONT_COUNTDOWN_LARGE,
                theme.TEXT, align=Align.CENTRE)
    total_top = countdown_top + canvas.line_height(theme.FONT_COUNTDOWN_LARGE) + COUNTDOWN_TOTAL_GAP
    canvas.text(centre_x, total_top, translator.text('run.of', t=frame.clock_text(active.total_seconds)),
                theme.FONT_LABEL, theme.TEXT_DIM, align=Align.CENTRE)
    bar_top = total_top + canvas.line_height(theme.FONT_LABEL) + PROGRESS_TOP_GAP
    elapsed = active.total_seconds - active.remaining_seconds
    fraction = elapsed / active.total_seconds if active.total_seconds > 0 else 0.0
    widgets.progress_bar(canvas, Rect(column.x, bar_top, column.width, theme.PROGRESS_HEIGHT), fraction)
    stop_rect = Rect(column.x, column.bottom - STOP_HEIGHT, column.width, STOP_HEIGHT)
    return [widgets.button(canvas, stop_rect, translator.text('run.stop'), Action(ActionKind.STOP), ui.pressed,
                           widgets.ButtonStyle.STOP, 'stop')]


def _draw_idle(canvas: Canvas, column: Rect, zone: Zone, ui: UiState, translator: Translator) -> list[Target]:
    targets = [_draw_switch_row(canvas, column, zone, ui, translator)]
    minutes_top = column.y + SWITCH_ROW_HEIGHT + theme.GAP
    targets.extend(_draw_minutes_row(canvas, Rect(column.x, minutes_top, column.width, theme.BUTTON_HEIGHT), ui,
                                     translator))
    presets_top = minutes_top + theme.BUTTON_HEIGHT + theme.GAP
    targets.extend(_draw_presets(canvas, Rect(column.x, presets_top, column.width, theme.BUTTON_HEIGHT), ui,
                                   translator))
    start_rect = Rect(column.x, column.bottom - START_HEIGHT, column.width, START_HEIGHT)
    start_text = translator.text('zone.start', d=_duration_text(ui.zone_seconds, translator))
    targets.append(widgets.button(canvas, start_rect, start_text,
                                  Action(ActionKind.START_ZONE), ui.pressed, widgets.ButtonStyle.GO, 'play'))
    return targets


def _draw_minutes_row(canvas: Canvas, row: Rect, ui: UiState, translator: Translator) -> list[Target]:
    step = theme.MIN_TOUCH_SIZE
    minus = Rect(row.x, row.y, step, row.height)
    plus = Rect(row.right - step, row.y, step, row.height)
    targets = [
        widgets.icon_button(canvas, minus, 'minus', Action(ActionKind.CHANGE_ZONE_DURATION, -1), ui.pressed),
        widgets.icon_button(canvas, plus, 'plus', Action(ActionKind.CHANGE_ZONE_DURATION, 1), ui.pressed),
    ]
    number, unit = _duration_parts(ui.zone_seconds, translator)
    number_width = canvas.text_width(number, theme.FONT_MINUTES)
    pair_width = number_width + MINUTES_UNIT_GAP + canvas.text_width(unit, theme.FONT_BODY)
    left = minus.right + (plus.x - minus.right - pair_width) // 2
    number_top = row.y + (row.height - canvas.line_height(theme.FONT_MINUTES)) // 2
    # In this typeface the baseline lies about one font size below the top of the line box, so the smaller text
    # shares the baseline of the number when its top is lower by the difference of the sizes.
    unit_top = number_top + theme.FONT_MINUTES - theme.FONT_BODY
    canvas.text(left, number_top, number, theme.FONT_MINUTES, theme.TEXT)
    canvas.text(left + number_width + MINUTES_UNIT_GAP, unit_top, unit, theme.FONT_BODY, theme.TEXT_DIM)
    return targets


def _preset_label(seconds: int, translator: Translator) -> str:
    # Minutes stay a bare number as before: "10 min" does not fit a quarter of the column.
    number, unit = _duration_parts(seconds, translator)
    return f'{number} {unit}' if seconds < SECONDS_PER_MINUTE else number


def _draw_presets(canvas: Canvas, row: Rect, ui: UiState, translator: Translator) -> list[Target]:
    count = len(ZONE_DURATION_PRESETS)
    pitch_total = row.width + PRESET_GAP  # each button owns an equal share of width plus one gap
    targets = []
    for index, seconds in enumerate(ZONE_DURATION_PRESETS):
        left = row.x + index * pitch_total // count
        right = row.x + (index + 1) * pitch_total // count - PRESET_GAP
        style = widgets.ButtonStyle.SELECTED if seconds == ui.zone_seconds else widgets.ButtonStyle.NORMAL
        label = _preset_label(seconds, translator)
        targets.append(widgets.button(canvas, Rect(left, row.y, right - left, row.height), label,
                                      Action(ActionKind.SET_ZONE_DURATION, seconds), ui.pressed, style))
    return targets
