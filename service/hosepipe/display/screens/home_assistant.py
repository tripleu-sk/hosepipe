"""Screen 'home_assistant' (Settings -> Home Assistant): how the link to Home Assistant is doing, and the settings of
it. The page is a column of blocks that scrolls; nothing is sent before "Save and connect"."""
from __future__ import annotations

from typing import Callable, NamedTuple

from hosepipe.display import home_assistant_draft, theme, widgets
from hosepipe.display.canvas import Align, Canvas, Weight
from hosepipe.display.icons import icon_image
from hosepipe.display.screens import frame, settings
from hosepipe.display.screens.home_assistant_status import status_colour, status_text
from hosepipe.display.text_layout import wrap_words
from hosepipe.display.theme import Colour
from hosepipe.display.ui import (HOME_ASSISTANT_SCROLL_NAME, Action, ActionKind, DeviceData, HomeAssistantDraft,
                                 Layout, Rect, ScrollArea, Target, UiState)
from hosepipe.display.widgets import ButtonStyle
from hosepipe.i18n import Translator
from hosepipe.mqtt_link import (RECOMMENDED_BROKER_URL, BrokerUrlError, LinkState, LinkStatus, fingerprint_groups,
                                parse_broker_url)

BLOCK_GAP = settings.ROW_PITCH - settings.ROW_HEIGHT
CARD_PADDING = 10
LINE_GAP = 2
STATUS_MAX_LINES = 2
FINGERPRINT_MAX_LINES = 3
WARNING_MAX_LINES = 3
PASSWORD_MASK = '••••••••'  # a fixed length: the real one is nobody's business

class _Block(NamedTuple):
    height: int
    paint: Callable[[Rect], list[Target]]


def _status_block(canvas: Canvas, status: LinkStatus | None, width: int, translator: Translator) -> _Block:
    lines = wrap_words(canvas, status_text(status, translator), theme.FONT_VALUE, width - 2 * CARD_PADDING,
                       STATUS_MAX_LINES)
    line_height = canvas.line_height(theme.FONT_VALUE)

    def paint(rect: Rect) -> list[Target]:
        widgets.card(canvas, rect)
        for index, line in enumerate(lines):
            canvas.text(rect.x + CARD_PADDING, rect.y + CARD_PADDING + index * line_height, line, theme.FONT_VALUE,
                        status_colour(status))
        return []

    return _Block(2 * CARD_PADDING + len(lines) * line_height, paint)


def _certificate_block(canvas: Canvas, status: LinkStatus, width: int, ui: UiState,
                       translator: Translator) -> _Block:
    """The fingerprint the broker showed, and the one button that trusts it."""
    inner_width = width - 2 * CARD_PADDING
    title = wrap_words(canvas, translator.text('ha.certTitle'), theme.FONT_SMALL, inner_width, 1)
    fingerprint = wrap_words(canvas, fingerprint_groups(status.offered_fingerprint), theme.FONT_SMALL, inner_width,
                             FINGERPRINT_MAX_LINES)
    is_changed = status.state is LinkState.CERTIFICATE_CHANGED
    warning = wrap_words(canvas, translator.text('ha.certChangedWarning'), theme.FONT_LABEL, inner_width,
                         WARNING_MAX_LINES) if is_changed else []
    small_height, label_height = canvas.line_height(theme.FONT_SMALL), canvas.line_height(theme.FONT_LABEL)
    card_height = (2 * CARD_PADDING + (len(title) + len(fingerprint)) * small_height + LINE_GAP
                   + len(warning) * label_height + (LINE_GAP if warning else 0))
    action = Action(ActionKind.TRUST_CERTIFICATE, status.offered_fingerprint)

    def paint(rect: Rect) -> list[Target]:
        widgets.card(canvas, Rect(rect.x, rect.y, rect.width, card_height))
        top = rect.y + CARD_PADDING
        for line in title:
            canvas.text(rect.x + CARD_PADDING, top, line, theme.FONT_SMALL, theme.TEXT_DIM, Weight.BOLD)
            top += small_height
        top += LINE_GAP
        for line in fingerprint:
            canvas.text(rect.x + CARD_PADDING, top, line, theme.FONT_SMALL, theme.TEXT)
            top += small_height
        top += LINE_GAP if warning else 0
        for line in warning:
            canvas.text(rect.x + CARD_PADDING, top, line, theme.FONT_LABEL, theme.WARN)
            top += label_height
        button = Rect(rect.x, rect.y + card_height + BLOCK_GAP, rect.width, theme.BUTTON_HEIGHT)
        return [widgets.button(canvas, button, translator.text('ha.trust'), action, ui.pressed, ButtonStyle.GO)]

    return _Block(card_height + BLOCK_GAP + theme.BUTTON_HEIGHT, paint)


def _row_block(canvas: Canvas, label: str, value: str, value_colour: Colour, action: Action,
               ui: UiState) -> _Block:
    def paint(row: Rect) -> list[Target]:
        settings.draw_row_face(canvas, row, action, ui.pressed)
        icon_x = row.right - settings.ROW_PADDING_X - settings.FORWARD_ICON_SIZE
        canvas.draw_image(icon_image('forward', settings.FORWARD_ICON_SIZE, theme.TEXT_DIM), icon_x,
                          row.y + (row.height - settings.FORWARD_ICON_SIZE) // 2)
        left = row.x + settings.ROW_PADDING_X
        available = icon_x - settings.ROW_CONTENT_GAP - left
        label_width = min(available, canvas.text_width(label, theme.FONT_BODY))
        canvas.text_in(Rect(left, row.y, label_width, row.height), label, theme.FONT_BODY, theme.TEXT,
                       Weight.REGULAR, Align.LEFT)
        value_width = available - label_width - settings.ROW_CONTENT_GAP
        if value_width > 0:
            canvas.text_in(Rect(icon_x - settings.ROW_CONTENT_GAP - value_width, row.y, value_width, row.height),
                           value, theme.FONT_LABEL, value_colour, Weight.REGULAR, Align.RIGHT)
        return [Target(row, action)]

    return _Block(settings.ROW_HEIGHT, paint)


def _switch_block(canvas: Canvas, label: str, is_on: bool, action: Action, ui: UiState) -> _Block:
    def paint(row: Rect) -> list[Target]:
        settings.draw_row_face(canvas, row, action, None)
        inner = row.inset(settings.ROW_PADDING_X, 0)
        # The whole row reacts, not only the switch; the switch is the later target, so it is the one lightened.
        return [Target(row, action), widgets.toggle_row(canvas, inner, label, '', is_on, action, ui.pressed)]

    return _Block(settings.ROW_HEIGHT, paint)


def _button_block(canvas: Canvas, label: str, action: Action, ui: UiState) -> _Block:
    def paint(rect: Rect) -> list[Target]:
        return [widgets.button(canvas, rect, label, action, ui.pressed, ButtonStyle.GO)]

    return _Block(theme.BUTTON_HEIGHT, paint)


def _is_tls(broker_url: str) -> bool:
    try:
        return parse_broker_url(broker_url).tls
    except BrokerUrlError:
        return False


def _password_value(draft: HomeAssistantDraft, ui: UiState, translator: Translator) -> str:
    if home_assistant_draft.has_password(draft, ui.home_assistant_stored):
        return PASSWORD_MASK
    return translator.text('ha.noPassword')


def _setting_blocks(canvas: Canvas, draft: HomeAssistantDraft, ui: UiState, translator: Translator) -> list[_Block]:
    url, placeholder = (draft.broker_url, False) if draft.broker_url else (RECOMMENDED_BROKER_URL, True)
    blocks = [
        _switch_block(canvas, translator.text('ha.on'), draft.enabled, Action(ActionKind.TOGGLE_HOME_ASSISTANT), ui),
        _row_block(canvas, translator.text('ha.url'), url, theme.PLACEHOLDER if placeholder else theme.TEXT_DIM,
                   Action(ActionKind.EDIT_HOME_ASSISTANT_URL), ui),
        _row_block(canvas, translator.text('ha.user'), draft.username or translator.text('ha.noUser'),
                   theme.TEXT_DIM if draft.username else theme.PLACEHOLDER,
                   Action(ActionKind.EDIT_HOME_ASSISTANT_USERNAME), ui),
        _row_block(canvas, translator.text('ha.password'), _password_value(draft, ui, translator), theme.TEXT_DIM,
                   Action(ActionKind.EDIT_HOME_ASSISTANT_PASSWORD), ui),
    ]
    if _is_tls(draft.broker_url):
        blocks.append(_switch_block(canvas, translator.text('ha.pin'), draft.pin_certificate,
                                    Action(ActionKind.TOGGLE_PIN_CERTIFICATE), ui))
    blocks.append(_button_block(canvas, translator.text('ha.save'), Action(ActionKind.SAVE_HOME_ASSISTANT), ui))
    return blocks


def _note_block(canvas: Canvas, text: str, width: int) -> _Block:
    lines = wrap_words(canvas, text, theme.FONT_BODY, width, STATUS_MAX_LINES)
    line_height = canvas.line_height(theme.FONT_BODY)

    def paint(rect: Rect) -> list[Target]:
        for index, line in enumerate(lines):
            canvas.text(rect.x, rect.y + index * line_height, line, theme.FONT_BODY, theme.TEXT_DIM)
        return []

    return _Block(len(lines) * line_height, paint)


def _blocks(canvas: Canvas, data: DeviceData, ui: UiState, width: int, translator: Translator) -> list[_Block]:
    blocks = [_status_block(canvas, data.home_assistant, width, translator)]
    status = data.home_assistant
    if home_assistant_draft.offer_to_confirm(status, ui.home_assistant_stored) is not None:
        blocks.append(_certificate_block(canvas, status, width, ui, translator))
    if ui.home_assistant is None:  # not read from the helper (yet, or it did not answer)
        blocks.append(_note_block(canvas, translator.text('ha.down'), width))
    else:
        blocks.extend(_setting_blocks(canvas, ui.home_assistant, ui, translator))
    return blocks


def draw(canvas: Canvas, data: DeviceData, ui: UiState, translator: Translator) -> Layout:
    targets = frame.open_frame(canvas, data, ui, translator, translator.text('set.ha'), '', Action(ActionKind.BACK))
    window = settings.window_of(data)
    blocks = _blocks(canvas, data, ui, window.width, translator)
    content_height = sum(block.height for block in blocks) + BLOCK_GAP * (len(blocks) - 1)
    scroll_area = ScrollArea(HOME_ASSISTANT_SCROLL_NAME, window, content_height)
    top = window.y - scroll_area.clamped(ui.scroll_offsets.get(HOME_ASSISTANT_SCROLL_NAME, 0))
    with canvas.clipped(window):
        for block in blocks:
            rect = Rect(window.x, top, window.width, block.height)
            top += block.height + BLOCK_GAP
            if rect.intersection(window) is None:  # the device is slow: do not paint what cannot be seen
                continue
            for target in block.paint(rect):
                targets.extend(settings.visible_targets(target.rect, window, target.action))
    frame.close_frame(canvas, ui, translator, data)
    return Layout(tuple(targets), (scroll_area,))
