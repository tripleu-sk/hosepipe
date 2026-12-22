"""The on-screen keyboard: it replaces the whole screen while `UiState.keyboard` is set.

The input row, a hint line and four rows of keys tile the screen exactly. Every key is a Target with precisely its
drawn rectangle, because the session's press feedback lightens the target's rect and nothing else.
"""
from __future__ import annotations

import unicodedata
from dataclasses import dataclass

from hosepipe.display import theme, widgets
from hosepipe.display.canvas import ELLIPSIS, Align, Canvas, Weight
from hosepipe.display.icons import icon_image
from hosepipe.display.theme import Colour
from hosepipe.display.ui import (KEYBOARD_TEXT_LIMITS, MAX_KEYBOARD_TEXT_LENGTH, SECRET_PURPOSES, Action, ActionKind,
                                 DeviceData, Keyboard, KeyboardLayer, KeyboardPurpose, Layout, Rect, Target, UiState)
from hosepipe.i18n import Translator

# The characters of each layer: three rows. The fourth row (layers, space, OK) is the same on every layer.
LAYER_ROWS: dict[KeyboardLayer, tuple[str, str, str]] = {
    KeyboardLayer.LETTERS: ('qwertzuiop', 'asdfghjkl', 'yxcvbnm'),
    KeyboardLayer.NUMBERS: ('1234567890', '@#$%&*+=()', '!?:;/,._-'),
    KeyboardLayer.ACCENTS: ('áäčďéíľĺňó', 'ôŕřšťúůýž', 'ěöüßñç'),
}
LAYER_LABELS: dict[KeyboardLayer, str] = {
    KeyboardLayer.LETTERS: 'abc', KeyboardLayer.NUMBERS: '123', KeyboardLayer.ACCENTS: 'áč'}
HINT_KEYS: dict[KeyboardPurpose, str] = {
    KeyboardPurpose.ZONE_NAME: 'zone.rename',
    KeyboardPurpose.PROGRAM_NAME: 'prog.rename',
    KeyboardPurpose.ZONE_SEARCH: 'tz.search',
    KeyboardPurpose.WIFI_PASSPHRASE: 'wifi.pass',
    KeyboardPurpose.HOME_ASSISTANT_URL: 'ha.urlHint',
    KeyboardPurpose.HOME_ASSISTANT_USERNAME: 'ha.userHint',
    KeyboardPurpose.HOME_ASSISTANT_PASSWORD: 'ha.passHint',
}
HIDDEN_CHARACTER = '•'
EYE_ICON_SIZE = 18
EYE_BUTTON_WIDTH = 40

FULL_ROW_KEY_COUNT = 10
KEY_ROW_COUNT = 4
SECOND_ROW_INDEX = 1
# Key widths are relative; whole tenths keep the pixel split in integers.
WEIGHT_UNIT = 10
WIDE_FUNCTION_WEIGHT = 15  # Shift and Delete
LAYER_KEY_WEIGHT = 14
SPACE_WEIGHT = 40
OK_WEIGHT = 20
HINT_COUNTER_GAP = 8  # between the hint and the "n/max" counter

CONTENT_WIDTH = theme.SCREEN_WIDTH - 2 * theme.KEYBOARD_PADDING_X
INPUT_TOP = theme.KEYBOARD_PADDING_TOP
HINT_TOP = INPUT_TOP + theme.KEYBOARD_INPUT_HEIGHT + theme.KEYBOARD_GAP
KEY_ROWS_TOP = HINT_TOP + theme.KEYBOARD_HINT_HEIGHT + theme.KEYBOARD_GAP
KEY_ROWS_BOTTOM = theme.SCREEN_HEIGHT - theme.KEYBOARD_PADDING_BOTTOM


@dataclass(frozen=True)
class _Key:
    """What one key looks like and does; where it lies is decided when its row is laid out."""

    weight: int
    action: Action
    fill: Colour
    outline: Colour | None = None
    label: str = ''
    label_size: int = theme.FONT_KEY
    label_weight: Weight = Weight.BOLD
    foreground: Colour = theme.TEXT
    icon: str | None = None
    icon_size: int = 0


def spans(start: int, length: int, weights: tuple[int, ...], gap: int) -> tuple[tuple[int, int], ...]:
    """(offset, size) of consecutive cells that share `length` by weight with `gap` between them and tile it
    exactly. Each edge is rounded on its own, so sizes differ by at most one pixel and no rounding error adds up."""
    available = length - gap * (len(weights) - 1)
    total = sum(weights)
    cells = []
    passed = 0
    for weight in weights:
        left = start + (available * passed + total // 2) // total + gap * len(cells)
        passed += weight
        right = start + (available * passed + total // 2) // total + gap * len(cells)
        cells.append((left, right - left))
    return tuple(cells)


def displayed_character(character: str, is_shift_on: bool) -> str:
    """The controller's rule for Shift: upper case, unless that is not one character ('ß' becomes 'SS')."""
    shown = character.upper() if is_shift_on else character
    return shown if len(shown) == 1 else character


def _function_key(weight: int, action: Action, is_current: bool, label: str = '', icon: str | None = None,
                  icon_size: int = 0) -> _Key:
    return _Key(weight, action, theme.CARD, theme.OK if is_current else theme.BORDER, label, theme.FONT_SMALL,
                Weight.REGULAR, theme.OK if is_current else theme.TEXT_DIM, icon, icon_size)


def _character_key(character: str, is_shift_on: bool) -> _Key:
    # The action keeps the character as listed: the controller applies Shift.
    return _Key(WEIGHT_UNIT, Action(ActionKind.KEY_CHARACTER, character), theme.CARD_RAISED,
                label=displayed_character(character, is_shift_on))


def _third_row(keyboard: Keyboard) -> tuple[_Key, ...]:
    shift = _function_key(WIDE_FUNCTION_WEIGHT, Action(ActionKind.KEY_SHIFT), keyboard.shift,
                          icon='shift', icon_size=theme.KEYBOARD_SHIFT_ICON_SIZE)
    delete = _function_key(WIDE_FUNCTION_WEIGHT, Action(ActionKind.KEY_DELETE), False,
                           icon='erase', icon_size=theme.KEYBOARD_ERASE_ICON_SIZE)
    characters = tuple(_character_key(character, keyboard.shift) for character in LAYER_ROWS[keyboard.layer][2])
    return (shift, *characters, delete)


def _fourth_row(keyboard: Keyboard, translator: Translator) -> tuple[_Key, ...]:
    layer_keys = tuple(_function_key(LAYER_KEY_WEIGHT, Action(ActionKind.KEY_LAYER, layer), layer == keyboard.layer,
                                     label=LAYER_LABELS[layer]) for layer in KeyboardLayer)
    space = _Key(SPACE_WEIGHT, Action(ActionKind.KEY_CHARACTER, ' '), theme.CARD_RAISED,
                 label=translator.text('kb.space'), label_size=theme.FONT_SMALL, label_weight=Weight.REGULAR,
                 foreground=theme.TEXT_DIM)
    confirm = _Key(OK_WEIGHT, Action(ActionKind.KEY_OK), theme.OK, foreground=theme.TEXT_ON_LIGHT, icon='check',
                   icon_size=theme.KEYBOARD_CHECK_ICON_SIZE)
    return (*layer_keys, space, confirm)


def _key_rows(keyboard: Keyboard, translator: Translator) -> tuple[tuple[_Key, ...], ...]:
    first, second, _ = LAYER_ROWS[keyboard.layer]
    return (tuple(_character_key(character, keyboard.shift) for character in first),
            tuple(_character_key(character, keyboard.shift) for character in second),
            _third_row(keyboard),
            _fourth_row(keyboard, translator))


def _draw_key(canvas: Canvas, rect: Rect, key: _Key, pressed: Action | None) -> Target:
    canvas.rounded(rect, theme.RADIUS_KEY, fill=key.fill, outline=key.outline)
    if pressed == key.action:
        canvas.lighten(rect, theme.RADIUS_KEY, theme.PRESSED_BRIGHTNESS)
    if key.icon is not None:
        canvas.draw_image(icon_image(key.icon, key.icon_size, key.foreground),
                          rect.x + (rect.width - key.icon_size) // 2, rect.y + (rect.height - key.icon_size) // 2)
    else:
        canvas.text_in(rect, key.label, key.label_size, key.foreground, key.label_weight)
    return Target(rect, key.action)


def _draw_key_rows(canvas: Canvas, keyboard: Keyboard, pressed: Action | None,
                   translator: Translator) -> list[Target]:
    heights = spans(KEY_ROWS_TOP, KEY_ROWS_BOTTOM - KEY_ROWS_TOP, (1,) * KEY_ROW_COUNT, theme.KEYBOARD_GAP)
    targets = []
    for row_index, (keys, (top, height)) in enumerate(zip(_key_rows(keyboard, translator), heights)):
        is_short_second_row = row_index == SECOND_ROW_INDEX and len(keys) < FULL_ROW_KEY_COUNT
        inset = theme.KEYBOARD_SHORT_ROW_INSET if is_short_second_row else 0
        columns = spans(theme.KEYBOARD_PADDING_X + inset, CONTENT_WIDTH - 2 * inset,
                        tuple(key.weight for key in keys), theme.KEYBOARD_GAP)
        for key, (left, width) in zip(keys, columns):
            targets.append(_draw_key(canvas, Rect(left, top, width, height), key, pressed))
    return targets


def _end_of(canvas: Canvas, text: str, max_width: int) -> str:
    """`text`, or its end behind an ellipsis when it is wider: the caret, at the end, must stay visible."""
    if canvas.text_width(text, theme.FONT_TITLE) <= max_width:
        return text
    for start in range(1, len(text)):
        if unicodedata.combining(text[start]):  # never start on an accent that belongs to the letter before
            continue
        shown = ELLIPSIS + text[start:]
        if canvas.text_width(shown, theme.FONT_TITLE) <= max_width:
            return shown
    return ELLIPSIS


def text_limit(purpose: KeyboardPurpose) -> int:
    return KEYBOARD_TEXT_LIMITS.get(purpose, MAX_KEYBOARD_TEXT_LENGTH)


def field_text(keyboard: Keyboard) -> str:
    """What the field shows: the text, or one dot per character while a secret is hidden."""
    if keyboard.purpose in SECRET_PURPOSES and not keyboard.is_text_shown:
        return HIDDEN_CHARACTER * len(keyboard.text)
    return keyboard.text


def _draw_eye(canvas: Canvas, field: Rect, is_text_shown: bool, pressed: Action | None) -> Target:
    """The eye lies inside the field, against its right edge, so the text area has to end before it."""
    rect = Rect(field.right - EYE_BUTTON_WIDTH, field.y, EYE_BUTTON_WIDTH, field.height)
    action = Action(ActionKind.KEY_SHOW_TEXT)
    if pressed == action:
        canvas.lighten(rect, theme.RADIUS_BUTTON, theme.PRESSED_BRIGHTNESS)
    canvas.draw_image(icon_image('eye', EYE_ICON_SIZE, theme.OK if is_text_shown else theme.TEXT_DIM),
                      rect.x + (rect.width - EYE_ICON_SIZE) // 2, rect.y + (rect.height - EYE_ICON_SIZE) // 2)
    return Target(rect, action)


def _draw_input_row(canvas: Canvas, keyboard: Keyboard, pressed: Action | None) -> list[Target]:
    back_rect = Rect(theme.KEYBOARD_PADDING_X, INPUT_TOP, theme.KEYBOARD_BACK_WIDTH, theme.KEYBOARD_INPUT_HEIGHT)
    back = widgets.icon_button(canvas, back_rect, 'back', Action(ActionKind.KEY_CANCEL), pressed,
                               icon_size=theme.KEYBOARD_BACK_ICON_SIZE)
    field_left = back_rect.right + theme.KEYBOARD_INPUT_GAP
    field = Rect(field_left, INPUT_TOP, theme.SCREEN_WIDTH - theme.KEYBOARD_PADDING_X - field_left,
                 theme.KEYBOARD_INPUT_HEIGHT)
    canvas.rounded(field, theme.RADIUS_BUTTON, outline=theme.OK, outline_width=theme.KEYBOARD_FIELD_BORDER)
    text_left = field.x + theme.KEYBOARD_FIELD_BORDER + theme.KEYBOARD_FIELD_PADDING_X
    has_eye = keyboard.purpose in SECRET_PURPOSES
    text_end = field.right - (EYE_BUTTON_WIDTH if has_eye else theme.KEYBOARD_FIELD_BORDER)
    text_room = (text_end - theme.KEYBOARD_FIELD_PADDING_X - text_left - theme.KEYBOARD_CARET_GAP
                 - theme.KEYBOARD_CARET_WIDTH)
    shown = _end_of(canvas, field_text(keyboard), text_room)
    top = field.y + (field.height - canvas.line_height(theme.FONT_TITLE)) // 2
    text_width = canvas.text(text_left, top, shown, theme.FONT_TITLE, theme.TEXT)
    # Static on purpose: a blinking caret would redraw the whole frame twice a second.
    canvas.rectangle(Rect(text_left + text_width + theme.KEYBOARD_CARET_GAP,
                          field.y + (field.height - theme.KEYBOARD_CARET_HEIGHT) // 2,
                          theme.KEYBOARD_CARET_WIDTH, theme.KEYBOARD_CARET_HEIGHT), theme.OK)
    if not has_eye:
        return [back]
    return [back, _draw_eye(canvas, field, keyboard.is_text_shown, pressed)]


def _draw_hint_line(canvas: Canvas, keyboard: Keyboard, ui: UiState, translator: Translator) -> None:
    length = len(keyboard.text)
    limit = text_limit(keyboard.purpose)
    counter = f'{length}/{limit}'
    counter_colour = theme.WARN if length >= limit else theme.TEXT_DIM
    left = theme.KEYBOARD_PADDING_X + theme.KEYBOARD_HINT_PADDING_X
    right = theme.SCREEN_WIDTH - left
    line = Rect(left, HINT_TOP, right - left, theme.KEYBOARD_HINT_HEIGHT)
    canvas.text_in(line, counter, theme.FONT_LABEL, counter_colour, align=Align.RIGHT)
    counter_width = canvas.text_width(counter, theme.FONT_LABEL)
    if ui.toast is not None:  # e.g. "this name cannot be used": shown here, where no key is covered
        hint, colour = translator.text(ui.toast.key, **dict(ui.toast.values)), theme.WARN
    else:
        hint, colour = translator.text(HINT_KEYS[keyboard.purpose], ssid=ui.wifi_ssid), theme.TEXT_DIM
    canvas.text_in(Rect(left, HINT_TOP, line.width - counter_width - HINT_COUNTER_GAP, line.height), hint,
                   theme.FONT_LABEL, colour, align=Align.LEFT)


def draw(canvas: Canvas, data: DeviceData, ui: UiState, translator: Translator) -> Layout:
    """Paints the whole frame; returns only the keyboard's own targets, no scroll areas."""
    keyboard = ui.keyboard
    canvas.fill(theme.SURFACE)
    input_targets = _draw_input_row(canvas, keyboard, ui.pressed)
    _draw_hint_line(canvas, keyboard, ui, translator)
    return Layout((*input_targets, *_draw_key_rows(canvas, keyboard, ui.pressed, translator)))
