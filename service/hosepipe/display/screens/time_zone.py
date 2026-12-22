"""Page 'time zone': a search field and the list of matching zones; a tap chooses one."""
from __future__ import annotations

from hosepipe.display import theme, time_zones, widgets
from hosepipe.display.canvas import Align, Canvas, Weight
from hosepipe.display.icons import icon_image
from hosepipe.display.screens import frame
from hosepipe.display.screens.settings import (NOTE_GAP, ROW_CONTENT_GAP, ROW_PADDING_X,
                                               draw_row_face, row_rect, rows_height, visible_targets)
from hosepipe.display.ui import (MAX_LISTED_TIME_ZONES, TIME_ZONES_SCROLL_NAME, Action, ActionKind, DeviceData,
                                 Layout, Rect, ScrollArea, Target, UiState)
from hosepipe.i18n import Translator

SEARCH_HEIGHT = 40
SEARCH_GAP = 6  # between the search row and the list, and between the field and the clear button
FIELD_OUTLINE_WIDTH = 2
FIELD_PADDING_X = 12
FIELD_ICON_SIZE = 18
FIELD_ICON_GAP = 8
CLEAR_BUTTON_WIDTH = 44
CHECK_ICON_SIZE = 18
EMPTY_PADDING_X = 4
EMPTY_PADDING_TOP = 20
LIST_TOP = theme.BODY_TOP + SEARCH_HEIGHT + SEARCH_GAP


def _window_of(data: DeviceData) -> Rect:
    content = frame.content_rect(data)
    return Rect(content.x, LIST_TOP, content.width, content.bottom - LIST_TOP)


def listed_names(query: str, current: str, matched: tuple[str, ...]) -> tuple[str, ...]:
    """The first MAX_LISTED_TIME_ZONES matches; with no query the zone that is set comes first, so the user sees it."""
    if query.strip() or current not in matched:
        return matched[:MAX_LISTED_TIME_ZONES]
    others = (name for name in matched if name != current)
    return ((current,) + tuple(others))[:MAX_LISTED_TIME_ZONES]


def _draw_search_row(canvas: Canvas, content: Rect, query: str, ui: UiState, translator: Translator) -> list[Target]:
    has_query = bool(query)
    field_width = content.width - (SEARCH_GAP + CLEAR_BUTTON_WIDTH if has_query else 0)
    field = Rect(content.x, theme.BODY_TOP, field_width, SEARCH_HEIGHT)
    edit = Action(ActionKind.EDIT_ZONE_QUERY)
    canvas.rounded(field, theme.RADIUS_BUTTON, fill=theme.CARD, outline=theme.OK if has_query else theme.BORDER,
                   outline_width=FIELD_OUTLINE_WIDTH)
    if ui.pressed == edit:
        canvas.lighten(field, theme.RADIUS_BUTTON, theme.PRESSED_BRIGHTNESS)
    icon_x = field.x + FIELD_PADDING_X
    canvas.draw_image(icon_image('search', FIELD_ICON_SIZE, theme.TEXT_DIM), icon_x,
                      field.y + (field.height - FIELD_ICON_SIZE) // 2)
    text_x = icon_x + FIELD_ICON_SIZE + FIELD_ICON_GAP
    text, colour = (query, theme.TEXT) if has_query else (translator.text('tz.search'), theme.TEXT_DIM)
    canvas.text_in(Rect(text_x, field.y, field.right - FIELD_PADDING_X - text_x, field.height), text,
                   theme.FONT_BODY, colour, Weight.REGULAR, Align.LEFT)
    targets = [Target(field, edit)]
    if has_query:
        clear = Rect(field.right + SEARCH_GAP, field.y, CLEAR_BUTTON_WIDTH, SEARCH_HEIGHT)
        targets.append(widgets.icon_button(canvas, clear, 'close', Action(ActionKind.CLEAR_ZONE_QUERY), ui.pressed,
                                           icon_size=FIELD_ICON_SIZE))
    return targets


def _draw_zone_texts(canvas: Canvas, row: Rect, name: str, left: int, right: int) -> None:
    city, region = time_zones.city_and_region(name)
    city_text = canvas.fitted(city, theme.FONT_BODY, right - left, Weight.BOLD)
    canvas.text_in(Rect(left, row.y, right - left, row.height), city_text, theme.FONT_BODY, theme.TEXT, Weight.BOLD,
                   Align.LEFT)
    space = canvas.text_width(' ', theme.FONT_BODY)
    region_left = left + canvas.text_width(city_text, theme.FONT_BODY, Weight.BOLD) + space
    if region and region_left < right and city_text == city:  # a cut city leaves no room for the region
        canvas.text_in(Rect(region_left, row.y, right - region_left, row.height), region, theme.FONT_LABEL,
                       theme.TEXT_DIM, Weight.REGULAR, Align.LEFT)


def _draw_row(canvas: Canvas, row: Rect, name: str, data: DeviceData, pressed: Action | None) -> None:
    is_current = name == data.time_zone
    action = Action(ActionKind.SELECT_TIME_ZONE, name)
    draw_row_face(canvas, row, action, pressed, theme.OK if is_current else theme.BORDER)
    right = row.right - ROW_PADDING_X
    if is_current:
        canvas.draw_image(icon_image('check', CHECK_ICON_SIZE, theme.OK), right - CHECK_ICON_SIZE,
                          row.y + (row.height - CHECK_ICON_SIZE) // 2)
        right -= CHECK_ICON_SIZE + ROW_CONTENT_GAP
    if data.now is not None:
        offset = time_zones.offset_text(name, data.now)
        offset_width = canvas.text_width(offset, theme.FONT_LABEL)
        canvas.text(right, row.y + (row.height - canvas.line_height(theme.FONT_LABEL)) // 2, offset,
                    theme.FONT_LABEL, theme.TEXT_DIM, Weight.REGULAR, Align.RIGHT)
        right -= offset_width + ROW_CONTENT_GAP
    _draw_zone_texts(canvas, row, name, row.x + ROW_PADDING_X, right)


def _draw_line(canvas: Canvas, rect: Rect, text: str, size: int) -> None:
    canvas.text_in(rect, text, size, theme.TEXT_DIM, Weight.REGULAR, Align.LEFT)


def _content_height(canvas: Canvas, listed_count: int, has_remainder: bool) -> int:
    if not has_remainder:
        return rows_height(listed_count)
    return rows_height(listed_count) + NOTE_GAP + canvas.line_height(theme.FONT_LABEL)


def draw(canvas: Canvas, data: DeviceData, ui: UiState, translator: Translator) -> Layout:
    matched = time_zones.search(ui.zone_query)
    names = listed_names(ui.zone_query, data.time_zone, matched)
    remainder = len(matched) - len(names)
    targets = frame.open_frame(canvas, data, ui, translator, translator.text('set.tz'),
                               translator.text('tz.count', n=len(matched)), Action(ActionKind.BACK))
    targets.extend(_draw_search_row(canvas, frame.content_rect(data), ui.zone_query, ui, translator))
    window = _window_of(data)
    scroll_area = ScrollArea(TIME_ZONES_SCROLL_NAME, window, _content_height(canvas, len(names), remainder > 0))
    offset = scroll_area.clamped(ui.scroll_offsets.get(TIME_ZONES_SCROLL_NAME, 0))
    with canvas.clipped(window):
        if not matched:
            _draw_line(canvas, Rect(window.x + EMPTY_PADDING_X, window.y + EMPTY_PADDING_TOP,
                                    window.width - EMPTY_PADDING_X, canvas.line_height(theme.FONT_BODY)),
                       translator.text('tz.none'), theme.FONT_BODY)
        for index, name in enumerate(names):
            row = row_rect(window, index, offset)
            if row.intersection(window) is None:  # the device is slow: do not paint what cannot be seen
                continue
            _draw_row(canvas, row, name, data, ui.pressed)
            targets.extend(visible_targets(row, window, Action(ActionKind.SELECT_TIME_ZONE, name)))
        if remainder > 0:
            more_rect = Rect(window.x + ROW_PADDING_X, window.y + rows_height(len(names)) + NOTE_GAP - offset,
                             window.width - ROW_PADDING_X, canvas.line_height(theme.FONT_LABEL))
            if more_rect.intersection(window) is not None:
                _draw_line(canvas, more_rect, translator.text('tz.more', n=remainder), theme.FONT_LABEL)
    frame.close_frame(canvas, ui, translator, data)
    return Layout(tuple(targets), (scroll_area,))
