"""Screen 'wifi': the networks found by the last scan; a tap picks one. Also a step of the first-run setup."""
from __future__ import annotations

from hosepipe.display import chrome, icons, theme, widgets
from hosepipe.display.canvas import Align, Canvas, Weight
from hosepipe.display.icons import icon_image
from hosepipe.display.screens import frame, layout, settings
from hosepipe.display.text_layout import wrap_words
from hosepipe.display.ui import (WIFI_SCROLL_NAME, Action, ActionKind, DeviceData, Layout, Rect, ScrollArea, Target,
                                 UiState)
from hosepipe.display.widgets import ButtonStyle
from hosepipe.i18n import Translator
from hosepipe.system_protocol import WifiNetwork

LOCK_ICON_SIZE = 14
CHECK_ICON_SIZE = 18
RIGHT_ICON_GAP = 6
RESCAN_BUTTON_PADDING_X = 12
SKIP_BUTTON_RESERVE = 50  # the skip button and the gap above it, taken from the list window
EMPTY_PADDING_TOP = 20
EMPTY_MAX_LINES = 3


def _is_current(network: WifiNetwork, data: DeviceData) -> bool:
    return data.wifi is not None and data.wifi.connected and data.wifi.ssid == network.ssid


def _window(data: DeviceData) -> Rect:
    body = layout.body_rect(data)
    if data.setup_done:
        return body
    return Rect(body.x, body.y, body.width, body.height - SKIP_BUTTON_RESERVE)


def _open_frame(canvas: Canvas, data: DeviceData, ui: UiState, translator: Translator,
                right_targets_width: int) -> list[Target]:
    """frame.open_frame cannot reserve room for a header button; the setup has no rail."""
    chrome.begin_frame(canvas)
    targets = []
    if data.setup_done:
        targets.extend(chrome.rail(canvas, chrome.rail_item_of(ui.screen), ui.pressed, translator))
    targets.extend(chrome.header(canvas, translator.text('wifi.title'), '', ui.pressed, Action(ActionKind.BACK),
                                 right_targets_width, layout.content_rect(data)))
    return targets


def _rescan_width(canvas: Canvas, translator: Translator) -> int:
    return (canvas.text_width(translator.text('wifi.rescan'), theme.FONT_SMALL, Weight.BOLD)
            + 2 * RESCAN_BUTTON_PADDING_X)


def _rescan_button(canvas: Canvas, data: DeviceData, ui: UiState, translator: Translator, width: int) -> Target:
    area = chrome.header_right_area(width, layout.content_rect(data))
    return widgets.small_button(canvas, area, translator.text('wifi.rescan'), Action(ActionKind.SCAN_WIFI),
                                ui.pressed)


def _draw_signal(canvas: Canvas, row: Rect, signal_dbm: int) -> None:
    bottom = row.y + (row.height + icons.BAR_MAX_HEIGHT) // 2
    icons.draw_signal_bars(canvas, row.x + settings.ROW_PADDING_X, bottom, icons.bars_lit(signal_dbm), theme.TEXT,
                           theme.SWITCH_TRACK_OFF)


def _draw_marks(canvas: Canvas, row: Rect, network: WifiNetwork, is_current: bool) -> int:
    """The icons at the right end; returns the x where they begin."""
    right = row.right - settings.ROW_PADDING_X
    if is_current:
        right -= CHECK_ICON_SIZE
        canvas.draw_image(icon_image('check', CHECK_ICON_SIZE, theme.OK), right,
                          row.y + (row.height - CHECK_ICON_SIZE) // 2)
        right -= RIGHT_ICON_GAP
    if network.secured:
        right -= LOCK_ICON_SIZE
        canvas.draw_image(icon_image('lock', LOCK_ICON_SIZE, theme.TEXT_DIM), right,
                          row.y + (row.height - LOCK_ICON_SIZE) // 2)
    return right


def _draw_row(canvas: Canvas, row: Rect, network: WifiNetwork, data: DeviceData, ui: UiState) -> Action:
    action = Action(ActionKind.PICK_WIFI, network.ssid)
    is_current = _is_current(network, data)
    settings.draw_row_face(canvas, row, action, ui.pressed, theme.OK if is_current else theme.BORDER)
    _draw_signal(canvas, row, network.signal_dbm)
    marks_left = _draw_marks(canvas, row, network, is_current)
    text_left = row.x + settings.ROW_PADDING_X + icons.SIGNAL_ICON_WIDTH + settings.ROW_CONTENT_GAP
    canvas.text_in(Rect(text_left, row.y, marks_left - settings.ROW_CONTENT_GAP - text_left, row.height),
                   network.ssid, theme.FONT_BODY, theme.TEXT, Weight.BOLD, Align.LEFT)
    return action


def _draw_empty_text(canvas: Canvas, window: Rect, translator: Translator) -> None:
    lines = wrap_words(canvas, translator.text('wifi.none'), theme.FONT_BODY, window.width, EMPTY_MAX_LINES)
    line_height = canvas.line_height(theme.FONT_BODY)
    for index, line in enumerate(lines):
        canvas.text(window.x, window.y + EMPTY_PADDING_TOP + index * line_height, line, theme.FONT_BODY,
                    theme.TEXT_DIM)


def draw(canvas: Canvas, data: DeviceData, ui: UiState, translator: Translator) -> Layout:
    rescan_width = _rescan_width(canvas, translator)
    targets = _open_frame(canvas, data, ui, translator, rescan_width)
    targets.append(_rescan_button(canvas, data, ui, translator, rescan_width))
    window = _window(data)
    content_height = settings.rows_height(len(ui.wifi_networks))
    scroll_area = ScrollArea(WIFI_SCROLL_NAME, window, content_height)
    offset = scroll_area.clamped(ui.scroll_offsets.get(WIFI_SCROLL_NAME, 0))
    if not ui.wifi_networks and ui.has_scanned_wifi:
        _draw_empty_text(canvas, window, translator)
    with canvas.clipped(window):
        for index, network in enumerate(ui.wifi_networks):
            row = settings.row_rect(window, index, offset)
            if row.intersection(window) is None:  # the device is slow: do not paint what cannot be seen
                continue
            action = _draw_row(canvas, row, network, data, ui)
            targets.extend(settings.visible_targets(row, window, action))
    if not data.setup_done:
        targets.append(widgets.button(canvas, Rect(window.x, window.bottom + SKIP_BUTTON_RESERVE - theme.BUTTON_HEIGHT,
                                                   window.width, theme.BUTTON_HEIGHT),
                                      translator.text('wifi.skip'), Action(ActionKind.SKIP_WIFI), ui.pressed,
                                      ButtonStyle.NORMAL))
    frame.close_frame(canvas, ui, translator)
    return Layout(tuple(targets), (scroll_area,))
