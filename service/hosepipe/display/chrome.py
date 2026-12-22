"""What is the same on every screen: the navigation rail, the header, the toast and the brand strip."""
from __future__ import annotations

from datetime import datetime
from typing import NamedTuple

from hosepipe.display import icons, theme
from hosepipe.display.canvas import Align, Canvas, Weight
from hosepipe.display.icons import icon_image
from hosepipe.display.theme import Colour
from hosepipe.display.text_layout import wrap_words
from hosepipe.display.ui import RAIL_SCREENS, Action, ActionKind, DeviceData, Rect, Screen, Target, UiState
from hosepipe.display.widgets import ButtonStyle, button, card, icon_button
from hosepipe.i18n import Translator
from hosepipe.system_protocol import WifiStatus

RAIL_ITEM_OF = {Screen.ZONE: Screen.ZONES, Screen.PROGRAM: Screen.PROGRAMS, Screen.LANGUAGE: Screen.SETTINGS,
                Screen.TIME_ZONE: Screen.SETTINGS, Screen.NETWORK: Screen.SETTINGS, Screen.WIFI: Screen.SETTINGS,
                Screen.CLOCK: Screen.SETTINGS, Screen.HOME_ASSISTANT: Screen.SETTINGS,
                Screen.SETUP_DONE: Screen.SETTINGS, Screen.HELP: Screen.HOME}  # screens that are not in the rail, and the item they belong to
RAIL_LABEL_KEYS = {screen: f'nav.{screen.value}' for screen in RAIL_SCREENS}
RAIL_ACTIONS = tuple(Action(ActionKind.OPEN_TOP_SCREEN, screen) for screen in RAIL_SCREENS)
RAIL_RECT = Rect(0, 0, theme.RAIL_WIDTH, theme.SCREEN_HEIGHT)
CONTENT_BOX = Rect(theme.CONTENT_LEFT, theme.CONTENT_TOP, theme.CONTENT_WIDTH, theme.CONTENT_BOTTOM - theme.CONTENT_TOP)
# During the first-run setup there is no rail, so the content may use the width the rail takes.
CONTENT_BOX_WITHOUT_RAIL = Rect(theme.CONTENT_PADDING_X, theme.CONTENT_TOP,
                                theme.SCREEN_WIDTH - 2 * theme.CONTENT_PADDING_X, CONTENT_BOX.height)
# A label too wide for the rail ("Nastavenia") first gets one pixel less of font, then a narrower margin, and only
# then the ellipsis: a rail label cut short is hard to recognise.
FONT_RAIL_SMALL = theme.FONT_RAIL - 1
RAIL_LABEL_PADDING_X_TIGHT = 1
RAIL_LABEL_STYLES = ((theme.FONT_RAIL, theme.RAIL_LABEL_PADDING_X), (FONT_RAIL_SMALL, theme.RAIL_LABEL_PADDING_X),
                     (FONT_RAIL_SMALL, RAIL_LABEL_PADDING_X_TIGHT))  # (font size, side padding), first that fits
STATUS_SEPARATOR = ' · '
TIME_FORMAT = '%H:%M'
SIGNAL_ICON_GAP = 8  # between the Wi-Fi icon and the date and time
SIGNAL_TARGET_MIN_WIDTH = 36  # a finger needs more than the 19 px of the icon
STRIKE_WIDTH = 2


class SignalIcon(NamedTuple):
    lit: int  # bars lit, 0..icons.BAR_COUNT
    colour: Colour  # of the lit bars
    is_struck: bool  # not connected: a diagonal stroke in theme.DANGER over the empty bars


def signal_icon(wifi: WifiStatus | None) -> SignalIcon:
    if wifi is None or not wifi.connected:
        return SignalIcon(0, theme.DANGER, True)
    if wifi.signal_dbm is None:
        return SignalIcon(0, theme.TEXT, False)
    lit = icons.bars_lit(wifi.signal_dbm)
    return SignalIcon(lit, theme.WARN if lit == 1 else theme.TEXT, False)


def rail_item_of(screen: Screen) -> Screen:
    return RAIL_ITEM_OF.get(screen, screen)


def rail_item_shown(ui: UiState) -> Screen:
    """The rail item lit for `ui`: the help screen keeps the item of the screen its tips are about."""
    if ui.screen is Screen.HELP and ui.back_stack:
        return rail_item_of(ui.back_stack[-1])
    return rail_item_of(ui.screen)


def begin_frame(canvas: Canvas) -> None:
    canvas.fill(theme.SURFACE)


def _rail_item_rect(index: int) -> Rect:
    top = index * theme.SCREEN_HEIGHT // theme.RAIL_ITEM_COUNT  # integer edges, so the items tile with no gap
    bottom = (index + 1) * theme.SCREEN_HEIGHT // theme.RAIL_ITEM_COUNT
    return Rect(0, top, theme.RAIL_WIDTH, bottom - top)


def _draw_rail_item(canvas: Canvas, rect: Rect, screen: Screen, is_current: bool, is_pressed: bool,
                    label: str) -> None:
    inner = Rect(rect.x, rect.y, theme.RAIL_WIDTH - 1, rect.height)  # without the border column
    colour: Colour = theme.OK if is_current else theme.TEXT_DIM
    if is_current:
        canvas.rectangle(inner, theme.CARD)
        canvas.rectangle(Rect(inner.x, inner.y, theme.RAIL_CURRENT_BAR_WIDTH, inner.height), theme.OK)
    if is_pressed:
        canvas.lighten(inner, 0, theme.PRESSED_BRIGHTNESS)
    label_height = canvas.line_height(theme.FONT_RAIL)
    top = rect.y + (rect.height - theme.RAIL_ICON_SIZE - theme.RAIL_ICON_GAP - label_height) // 2
    canvas.draw_image(icon_image(screen.value, theme.RAIL_ICON_SIZE, colour),
                      inner.x + (inner.width - theme.RAIL_ICON_SIZE) // 2, top)
    size, padding = _rail_label_style(canvas, label, inner.width)
    label_rect = Rect(inner.x + padding, top + theme.RAIL_ICON_SIZE + theme.RAIL_ICON_GAP, inner.width - 2 * padding,
                      label_height)
    canvas.text_in(label_rect, label, size, colour)


def _rail_label_style(canvas: Canvas, label: str, width: int) -> tuple[int, int]:
    """The font size and side padding of a rail label; when none fits, text_in cuts it with an ellipsis."""
    for size, padding in RAIL_LABEL_STYLES:
        if canvas.text_width(label, size) <= width - 2 * padding:
            return size, padding
    return RAIL_LABEL_STYLES[-1]


def _draw_rail(canvas: Canvas, current_item: Screen, pressed: Action | None, labels: tuple[str, ...]) -> None:
    canvas.rectangle(RAIL_RECT, theme.SHADE)
    canvas.rectangle(Rect(theme.RAIL_WIDTH - 1, 0, 1, theme.SCREEN_HEIGHT), theme.BORDER)
    for index, (screen, action, label) in enumerate(zip(RAIL_SCREENS, RAIL_ACTIONS, labels)):
        _draw_rail_item(canvas, _rail_item_rect(index), screen, screen is current_item, pressed == action, label)


def rail(canvas: Canvas, current: Screen, pressed: Action | None, translator: Translator) -> tuple[Target, ...]:
    current_item = rail_item_of(current)
    pressed_item = pressed if pressed in RAIL_ACTIONS else None  # a press elsewhere leaves the rail as it is
    labels = tuple(translator.text(RAIL_LABEL_KEYS[screen]) for screen in RAIL_SCREENS)
    # The rail is the same in nearly every frame; drawn, it was a sixth of a frame, pasted it is next to nothing.
    canvas.draw_remembered(('rail', current_item, pressed_item, labels), RAIL_RECT,
                           lambda: _draw_rail(canvas, current_item, pressed_item, labels))
    return tuple(Target(_rail_item_rect(index), action) for index, action in enumerate(RAIL_ACTIONS))


def _header_box(content: Rect = CONTENT_BOX) -> Rect:
    return Rect(content.x, content.y, content.width, theme.HEADER_HEIGHT)


def header_right_area(width: int, content: Rect = CONTENT_BOX) -> Rect:
    """Where a screen puts its own header buttons; the buttons are taller than the header and overhang it."""
    box = _header_box(content)
    return Rect(box.right - width, box.y + (box.height - theme.HEADER_BUTTON_HEIGHT) // 2, width,
                theme.HEADER_BUTTON_HEIGHT)


def _signal_icon(canvas: Canvas, box: Rect, right: int, signal: SignalIcon) -> Target:
    left = right - icons.SIGNAL_ICON_WIDTH
    bottom = box.y + (box.height + icons.BAR_MAX_HEIGHT) // 2
    icons.draw_signal_bars(canvas, left, bottom, signal.lit, signal.colour, theme.SWITCH_TRACK_OFF)
    if signal.is_struck:
        canvas.line((left, bottom), (right, bottom - icons.BAR_MAX_HEIGHT), theme.DANGER, STRIKE_WIDTH)
    target_width = max(SIGNAL_TARGET_MIN_WIDTH, icons.SIGNAL_ICON_WIDTH)
    centre = left + icons.SIGNAL_ICON_WIDTH // 2
    return Target(Rect(centre - target_width // 2, box.y, target_width, box.height), Action(ActionKind.OPEN_NETWORK))


def header(canvas: Canvas, title: str, right_text: str, pressed: Action | None,
           back: Action | None = None, right_targets_width: int = 0,
           content: Rect = CONTENT_BOX, signal: SignalIcon | None = None) -> tuple[Target, ...]:
    """`right_targets_width` pixels at the right end stay free for the screen's own buttons (see header_right_area);
    the right text and the title keep to the left of them. `content` is the box the header spans the top of.
    `signal` adds the Wi-Fi icon left of the right text, and a target that opens the network page."""
    box = _header_box(content)
    free_right = box.right - (right_targets_width + theme.HEADER_TITLE_GAP if right_targets_width else 0)
    targets: list[Target] = []
    title_left = box.x
    if back is not None:
        back_rect = Rect(box.x - theme.BACK_BUTTON_OVERHANG, box.y + (box.height - theme.BACK_BUTTON_HEIGHT) // 2,
                         theme.BACK_BUTTON_WIDTH, theme.BACK_BUTTON_HEIGHT)
        targets.append(icon_button(canvas, back_rect, 'back', back, pressed, ButtonStyle.NORMAL))
        title_left = back_rect.right + theme.HEADER_BACK_GAP
    title_right = free_right
    if right_text:  # the right text keeps its room; the title gets what is left
        right_width = min(free_right - box.x, canvas.text_width(right_text, theme.FONT_LABEL))
        canvas.text_in(Rect(free_right - right_width, box.y, right_width, box.height), right_text, theme.FONT_LABEL,
                       theme.TEXT_DIM, align=Align.RIGHT)
        title_right = free_right - right_width - theme.HEADER_TITLE_GAP
        icon_right = free_right - right_width - SIGNAL_ICON_GAP
    else:
        icon_right = free_right
    if signal is not None:
        targets.append(_signal_icon(canvas, box, icon_right, signal))
        title_right = min(title_right, icon_right - icons.SIGNAL_ICON_WIDTH - theme.HEADER_TITLE_GAP)
    if title_right > title_left:
        canvas.text_in(Rect(title_left, box.y, title_right - title_left, box.height), title, theme.FONT_TITLE,
                       theme.TEXT, Weight.BOLD, Align.LEFT)
    return tuple(targets)


def status_text(data: DeviceData, translator: Translator) -> str:
    now: datetime | None = data.now
    if now is None:
        return ''
    return translator.format_date_short(now.date()) + STATUS_SEPARATOR + now.strftime(TIME_FORMAT)


class _ToastPill(NamedTuple):
    rect: Rect
    text: str
    link: str  # '' = a toast without a link


def _toast_pill(canvas: Canvas, ui: UiState, translator: Translator, content: Rect) -> _ToastPill | None:
    """The one place that decides the pill's text and rectangle; drawing and the touch target both use it."""
    if ui.toast is None:
        return None
    link = translator.text('undo') if ui.toast.action is not None else ''
    link_space = theme.TOAST_LINK_GAP + canvas.text_width(link, theme.FONT_SMALL, Weight.BOLD) if link else 0
    text = canvas.fitted(translator.text(ui.toast.key, **dict(ui.toast.values)), theme.FONT_SMALL,
                         content.width - 2 * theme.TOAST_PADDING_X - link_space, Weight.BOLD)
    width = canvas.text_width(text, theme.FONT_SMALL, Weight.BOLD) + link_space + 2 * theme.TOAST_PADDING_X
    height = max(theme.TOAST_MIN_HEIGHT, canvas.line_height(theme.FONT_SMALL) + 2 * theme.TOAST_PADDING_Y)
    # At the bottom: the header buttons sit at the top, and a pill with the Undo link there swallowed their taps.
    rect = Rect(content.x + (content.width - width) // 2,
                content.bottom - theme.TOAST_BOTTOM_MARGIN - height, width, height)
    return _ToastPill(rect, text, link)


def toast(canvas: Canvas, ui: UiState, translator: Translator, content: Rect = CONTENT_BOX) -> None:
    pill = _toast_pill(canvas, ui, translator, content)
    if pill is None:
        return
    canvas.rounded(pill.rect, pill.rect.height // 2, fill=theme.WHITE)
    text_width = canvas.text_width(pill.text, theme.FONT_SMALL, Weight.BOLD)
    canvas.text_in(Rect(pill.rect.x + theme.TOAST_PADDING_X, pill.rect.y, text_width, pill.rect.height), pill.text,
                   theme.FONT_SMALL, theme.SURFACE, Weight.BOLD)
    if not pill.link:
        return
    link_left = pill.rect.x + theme.TOAST_PADDING_X + text_width + theme.TOAST_LINK_GAP
    link_width = canvas.text_width(pill.link, theme.FONT_SMALL, Weight.BOLD)
    canvas.text_in(Rect(link_left, pill.rect.y, link_width, pill.rect.height), pill.link, theme.FONT_SMALL,
                   theme.SURFACE, Weight.BOLD)
    underline_top = pill.rect.y + (pill.rect.height + canvas.line_height(theme.FONT_SMALL)) // 2
    canvas.rectangle(Rect(link_left, underline_top, link_width, 1), theme.SURFACE)


def toast_target(canvas: Canvas, ui: UiState, translator: Translator, content: Rect = CONTENT_BOX) -> Target | None:
    """The whole pill, not just the word, is the link: easier to hit with a finger."""
    pill = _toast_pill(canvas, ui, translator, content)
    if pill is None or ui.toast.action is None:
        return None
    return Target(pill.rect, ui.toast.action)


def delete_dialog(canvas: Canvas, program_name: str, pressed: Action | None,
                  translator: Translator) -> tuple[Target, ...]:
    return confirm_dialog(canvas, translator.text('prog.del'), translator.text('prog.delText', name=program_name),
                          translator.text('delete'), 'trash', Action(ActionKind.CANCEL_DELETE_PROGRAM),
                          Action(ActionKind.CONFIRM_DELETE_PROGRAM), pressed, translator)


def confirm_dialog(canvas: Canvas, title: str, text: str, confirm_label: str, confirm_icon: str | None,
                   cancel_action: Action, confirm_action: Action, pressed: Action | None,
                   translator: Translator) -> tuple[Target, ...]:
    """A modal sheet over the whole screen: a title, a text of up to DIALOG_TEXT_LINES lines, Cancel and a
    danger-styled confirm button. Tapping outside the sheet cancels."""
    screen = Rect(0, 0, theme.SCREEN_WIDTH, theme.SCREEN_HEIGHT)
    canvas.rectangle(screen, theme.MODAL_BACKDROP)
    inner_width = theme.DIALOG_WIDTH - 2 * theme.DIALOG_PADDING
    title_height = canvas.line_height(theme.FONT_VALUE)
    text_height = canvas.line_height(theme.FONT_SMALL)
    lines = wrap_words(canvas, text, theme.FONT_SMALL, inner_width, theme.DIALOG_TEXT_LINES)
    height = (2 * theme.DIALOG_PADDING + title_height + theme.DIALOG_TITLE_GAP + len(lines) * text_height
              + theme.DIALOG_TEXT_GAP + theme.BUTTON_HEIGHT + 2 * theme.DIALOG_BORDER_WIDTH)
    sheet = Rect((screen.width - theme.DIALOG_WIDTH) // 2, (screen.height - height) // 2, theme.DIALOG_WIDTH, height)
    canvas.rounded(sheet, theme.RADIUS_CARD, fill=theme.CARD, outline=theme.BORDER)
    left = sheet.x + theme.DIALOG_PADDING
    top = sheet.y + theme.DIALOG_BORDER_WIDTH + theme.DIALOG_PADDING
    canvas.text(left, top, title, theme.FONT_VALUE, theme.TEXT, Weight.BOLD)
    top += title_height + theme.DIALOG_TITLE_GAP
    for line in lines:
        canvas.text(left, top, line, theme.FONT_SMALL, theme.TEXT_DIM)
        top += text_height
    top += theme.DIALOG_TEXT_GAP
    button_width = (inner_width - theme.ROW_CONTROL_GAP) // 2
    cancel = button(canvas, Rect(left, top, button_width, theme.BUTTON_HEIGHT), translator.text('cancel'),
                    cancel_action, pressed)
    confirm = button(canvas, Rect(left + button_width + theme.ROW_CONTROL_GAP, top, button_width,
                                  theme.BUTTON_HEIGHT), confirm_label, confirm_action, pressed,
                     ButtonStyle.STOP, icon=confirm_icon)
    return (Target(screen, cancel_action), Target(sheet, Action(ActionKind.NOTHING)), cancel, confirm)


def brand_strip(canvas: Canvas) -> None:
    canvas.horizontal_gradient(Rect(0, 0, canvas.image.width, theme.BRAND_STRIP_HEIGHT), theme.BRAND_GRADIENT)


def unreachable_notice(canvas: Canvas, translator: Translator) -> None:
    content_height = theme.CONTENT_BOTTOM - theme.CONTENT_TOP
    rect = Rect(theme.CONTENT_LEFT, theme.CONTENT_TOP + (content_height - theme.UNREACHABLE_CARD_HEIGHT) // 2,
                theme.CONTENT_WIDTH, theme.UNREACHABLE_CARD_HEIGHT)
    card(canvas, rect)
    canvas.text_in(rect.inset(theme.UNREACHABLE_PADDING_X, 0), translator.text('toast.unreachable'),
                   theme.FONT_VALUE, theme.TEXT, Weight.BOLD)
