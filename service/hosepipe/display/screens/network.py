"""Screen 'network' (Settings -> Wi-Fi network): the state of the connection and the buttons to change it."""
from __future__ import annotations

from hosepipe.display import theme, widgets
from hosepipe.display.canvas import Align, Canvas, Weight
from hosepipe.display.icons import icon_image
from hosepipe.display.screens import frame, layout
from hosepipe.display.text_layout import wrap_words
from hosepipe.display.ui import Action, ActionKind, DeviceData, Layout, Rect, Screen, UiState
from hosepipe.display.widgets import ButtonStyle
from hosepipe.i18n import Translator
from hosepipe.system_protocol import WifiStatus

CARD_PADDING = 12
SECTION_GAP = 8  # between the card, the buttons and the note
BUTTON_GAP = 8
STATUS_ICON_SIZE = 18
STATUS_ICON_GAP = 8
LINE_GAP = 2
NOTE_MAX_LINES = 2
NO_VALUE = '–'


def address_text(status: WifiStatus, translator: Translator) -> str:
    ip = status.address or NO_VALUE
    dbm = NO_VALUE if status.signal_dbm is None else status.signal_dbm
    return translator.text('net.addr', ip=ip, dbm=dbm)


def _is_connected(data: DeviceData) -> bool:
    return data.wifi is not None and data.wifi.connected


def _draw_unknown(canvas: Canvas, inner: Rect, translator: Translator) -> None:
    canvas.text_in(Rect(inner.x, inner.y, inner.width, canvas.line_height(theme.FONT_VALUE)),
                   translator.text('net.unknown'), theme.FONT_VALUE, theme.WARN, Weight.REGULAR, Align.LEFT)


def _draw_connected(canvas: Canvas, inner: Rect, status: WifiStatus, translator: Translator) -> None:
    value_height = canvas.line_height(theme.FONT_VALUE)
    canvas.draw_image(icon_image('wifi', STATUS_ICON_SIZE, theme.TEXT), inner.x,
                      inner.y + (value_height - STATUS_ICON_SIZE) // 2)
    text_left = inner.x + STATUS_ICON_SIZE + STATUS_ICON_GAP
    canvas.text_in(Rect(text_left, inner.y, inner.right - text_left, value_height),
                   translator.text('net.connected', ssid=status.ssid or NO_VALUE), theme.FONT_VALUE, theme.TEXT,
                   Weight.BOLD, Align.LEFT)
    canvas.text_in(Rect(inner.x, inner.y + value_height + LINE_GAP, inner.width, canvas.line_height(theme.FONT_LABEL)),
                   address_text(status, translator), theme.FONT_LABEL, theme.TEXT_DIM, Weight.REGULAR, Align.LEFT)


def _none_lines(canvas: Canvas, inner_width: int, translator: Translator) -> list[str]:
    text_width = inner_width - STATUS_ICON_SIZE - STATUS_ICON_GAP
    return wrap_words(canvas, translator.text('net.none'), theme.FONT_VALUE, text_width, 2)


def _draw_none(canvas: Canvas, inner: Rect, lines: list[str]) -> None:
    line_height = canvas.line_height(theme.FONT_VALUE)
    canvas.draw_image(icon_image('wifiOff', STATUS_ICON_SIZE, theme.WARN), inner.x,
                      inner.y + (inner.height - STATUS_ICON_SIZE) // 2)
    top = inner.y + (inner.height - len(lines) * line_height) // 2
    for index, line in enumerate(lines):
        canvas.text(inner.x + STATUS_ICON_SIZE + STATUS_ICON_GAP, top + index * line_height, line, theme.FONT_VALUE,
                    theme.WARN)


def _card_inner_height(canvas: Canvas, data: DeviceData, translator: Translator, inner_width: int) -> int:
    if data.wifi is None:
        return canvas.line_height(theme.FONT_VALUE)
    if data.wifi.connected:
        return canvas.line_height(theme.FONT_VALUE) + LINE_GAP + canvas.line_height(theme.FONT_LABEL)
    return max(STATUS_ICON_SIZE,
               len(_none_lines(canvas, inner_width, translator)) * canvas.line_height(theme.FONT_VALUE))


def _draw_card(canvas: Canvas, data: DeviceData, body: Rect, translator: Translator) -> Rect:
    inner_width = body.width - 2 * CARD_PADDING
    card = Rect(body.x, body.y, body.width,
                _card_inner_height(canvas, data, translator, inner_width) + 2 * CARD_PADDING)
    widgets.card(canvas, card)
    inner = card.inset(CARD_PADDING, CARD_PADDING)
    if data.wifi is None:
        _draw_unknown(canvas, inner, translator)
    elif data.wifi.connected:
        _draw_connected(canvas, inner, data.wifi, translator)
    else:
        _draw_none(canvas, inner, _none_lines(canvas, inner_width, translator))
    return card


def _draw_buttons(canvas: Canvas, data: DeviceData, top: int, body: Rect, ui: UiState, translator: Translator):
    change = Action(ActionKind.OPEN_SCREEN, Screen.WIFI)
    if not _is_connected(data):
        return [widgets.button(canvas, Rect(body.x, top, body.width, theme.BUTTON_HEIGHT),
                               translator.text('net.change'), change, ui.pressed, ButtonStyle.GO)]
    width = (body.width - BUTTON_GAP) // 2
    return [widgets.button(canvas, Rect(body.x, top, width, theme.BUTTON_HEIGHT), translator.text('net.change'),
                           change, ui.pressed, ButtonStyle.GO),
            widgets.button(canvas, Rect(body.right - width, top, width, theme.BUTTON_HEIGHT),
                           translator.text('net.disconnect'), Action(ActionKind.ASK_FORGET_WIFI), ui.pressed)]


def _draw_note(canvas: Canvas, top: int, body: Rect, translator: Translator) -> None:
    line_height = canvas.line_height(theme.FONT_LABEL)
    for index, line in enumerate(wrap_words(canvas, translator.text('net.safe'), theme.FONT_LABEL, body.width,
                                            NOTE_MAX_LINES)):
        canvas.text(body.x, top + index * line_height, line, theme.FONT_LABEL, theme.TEXT_DIM)


def draw(canvas: Canvas, data: DeviceData, ui: UiState, translator: Translator) -> Layout:
    targets = frame.open_frame(canvas, data, ui, translator, translator.text('set.network'),
                               back=Action(ActionKind.BACK))
    body = layout.body_rect(data)
    card = _draw_card(canvas, data, body, translator)
    buttons_top = card.bottom + SECTION_GAP
    targets.extend(_draw_buttons(canvas, data, buttons_top, body, ui, translator))
    _draw_note(canvas, buttons_top + theme.BUTTON_HEIGHT + SECTION_GAP, body, translator)
    frame.close_frame(canvas, ui, translator)
    return Layout(tuple(targets))
