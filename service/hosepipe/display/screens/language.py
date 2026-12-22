"""Page 'language': one row per language of the translator; a tap chooses it."""
from __future__ import annotations

from hosepipe.display import theme
from hosepipe.display.canvas import Align, Canvas, Weight
from hosepipe.display.icons import icon_image
from hosepipe.display.screens import frame
from hosepipe.display.screens.settings import (ROW_CONTENT_GAP, ROW_PADDING_X, draw_row_face,
                                               row_rect, rows_height, visible_targets, window_of)
from hosepipe.display.ui import (LANGUAGES_SCROLL_NAME, Action, ActionKind, DeviceData, Layout, Rect, ScrollArea,
                                 Target, UiState)
from hosepipe.i18n import Translator

CHECK_ICON_SIZE = 18


def _draw_row(canvas: Canvas, row: Rect, name: str, is_current: bool, action: Action, pressed: Action | None) -> None:
    draw_row_face(canvas, row, action, pressed, theme.OK if is_current else theme.BORDER)
    text_right = row.right - ROW_PADDING_X
    if is_current:
        canvas.draw_image(icon_image('check', CHECK_ICON_SIZE, theme.OK), text_right - CHECK_ICON_SIZE,
                          row.y + (row.height - CHECK_ICON_SIZE) // 2)
        text_right -= CHECK_ICON_SIZE + ROW_CONTENT_GAP
    canvas.text_in(Rect(row.x + ROW_PADDING_X, row.y, text_right - row.x - ROW_PADDING_X, row.height), name,
                   theme.FONT_BODY, theme.TEXT, Weight.BOLD if is_current else Weight.REGULAR, Align.LEFT)


def _open_frame(canvas: Canvas, data: DeviceData, ui: UiState, translator: Translator) -> list[Target]:
    if data.setup_done:
        return frame.open_frame(canvas, data, ui, translator, translator.text('set.lang'), '',
                                Action(ActionKind.BACK))
    # The first page of the first-run setup: a welcome, and nowhere to go back to.
    return frame.open_frame(canvas, data, ui, translator, translator.text('wiz.welcome'), translator.text('wiz.lang'))


def draw(canvas: Canvas, data: DeviceData, ui: UiState, translator: Translator) -> Layout:
    targets = _open_frame(canvas, data, ui, translator)
    window = window_of(data)
    languages = translator.languages()
    scroll_area = ScrollArea(LANGUAGES_SCROLL_NAME, window, rows_height(len(languages)))
    offset = scroll_area.clamped(ui.scroll_offsets.get(LANGUAGES_SCROLL_NAME, 0))
    with canvas.clipped(window):
        for index, (code, name) in enumerate(languages):
            row = row_rect(window, index, offset)
            if row.intersection(window) is None:  # the device is slow: do not paint what cannot be seen
                continue
            action = Action(ActionKind.SELECT_LANGUAGE, code)
            _draw_row(canvas, row, name, code == data.language, action, ui.pressed)
            targets.extend(visible_targets(row, window, action))
    frame.close_frame(canvas, ui, translator, data)
    return Layout(tuple(targets), (scroll_area,))
