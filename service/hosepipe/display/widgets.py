"""The building blocks every screen is made of: cards, buttons, the switch, bars, chips and pictures.

Each function draws on a Canvas and returns the Target it creates, so a screen is a list of calls. A widget that
gets `pressed` (the screen passes `ui.pressed`) draws itself lighter while its own action is the one being held.
"""
from __future__ import annotations

import enum
from typing import TYPE_CHECKING

from hosepipe.display import theme
from hosepipe.display.canvas import Align, Canvas, Weight
from hosepipe.display.icons import icon_image
from hosepipe.display.theme import Colour
from hosepipe.display.ui import Action, Rect, Target
from hosepipe.display.zone_placeholder import placeholder_image

if TYPE_CHECKING:
    from PIL.Image import Image

PLACEHOLDER_CACHE_KEY = 'placeholder'


class ButtonStyle(enum.Enum):
    NORMAL = 'normal'  # raised card colour
    GO = 'go'  # OK fill, dark text
    STOP = 'stop'  # DANGER fill, white text
    SELECTED = 'selected'  # looks like GO


_FILL = {
    ButtonStyle.NORMAL: theme.CARD_RAISED,
    ButtonStyle.GO: theme.OK,
    ButtonStyle.STOP: theme.DANGER,
    ButtonStyle.SELECTED: theme.OK,
}
_FOREGROUND = {
    ButtonStyle.NORMAL: theme.TEXT,
    ButtonStyle.GO: theme.TEXT_ON_LIGHT,
    ButtonStyle.STOP: theme.WHITE,
    ButtonStyle.SELECTED: theme.TEXT_ON_LIGHT,
}


def card(canvas: Canvas, rect: Rect) -> None:
    canvas.rounded(rect, theme.RADIUS_CARD, fill=theme.CARD, outline=theme.BORDER)


def _draw_button_face(canvas: Canvas, rect: Rect, action: Action, pressed: Action | None,
                      style: ButtonStyle) -> Colour:
    """Fill (and lighten when held) a button; returns the colour its label and icon take."""
    canvas.rounded(rect, theme.RADIUS_BUTTON, fill=_FILL[style])
    if pressed == action:
        canvas.lighten(rect, theme.RADIUS_BUTTON, theme.PRESSED_BRIGHTNESS)
    return _FOREGROUND[style]


def _labelled_button(canvas: Canvas, rect: Rect, label: str, font_size: int, action: Action, pressed: Action | None,
                     style: ButtonStyle, icon: str | None) -> Target:
    foreground = _draw_button_face(canvas, rect, action, pressed, style)
    icon_space = 0 if icon is None else theme.BUTTON_ICON_SIZE + theme.BUTTON_ICON_GAP
    text = canvas.fitted(label, font_size, rect.width - 2 * theme.BUTTON_PADDING_X - icon_space, Weight.BOLD)
    text_width = canvas.text_width(text, font_size, Weight.BOLD)
    left = rect.x + (rect.width - icon_space - text_width) // 2  # the icon and the label are centred as a pair
    if icon is not None:
        canvas.draw_image(icon_image(icon, theme.BUTTON_ICON_SIZE, foreground), left,
                          rect.y + (rect.height - theme.BUTTON_ICON_SIZE) // 2)
    top = rect.y + (rect.height - canvas.line_height(font_size)) // 2
    canvas.text(left + icon_space, top, text, font_size, foreground, Weight.BOLD)
    return Target(rect, action)


def button(canvas: Canvas, rect: Rect, label: str, action: Action, pressed: Action | None,
           style: ButtonStyle = ButtonStyle.NORMAL, icon: str | None = None) -> Target:
    return _labelled_button(canvas, rect, label, theme.FONT_BUTTON, action, pressed, style, icon)


def small_button(canvas: Canvas, rect: Rect, label: str, action: Action, pressed: Action | None,
                 style: ButtonStyle = ButtonStyle.NORMAL, icon: str | None = None) -> Target:
    return _labelled_button(canvas, rect, label, theme.FONT_SMALL, action, pressed, style, icon)


def icon_button(canvas: Canvas, rect: Rect, icon: str, action: Action, pressed: Action | None,
                style: ButtonStyle = ButtonStyle.NORMAL, icon_size: int = theme.ICON_BUTTON_ICON_SIZE) -> Target:
    foreground = _draw_button_face(canvas, rect, action, pressed, style)
    canvas.draw_image(icon_image(icon, icon_size, foreground), rect.x + (rect.width - icon_size) // 2,
                      rect.y + (rect.height - icon_size) // 2)
    return Target(rect, action)


def switch(canvas: Canvas, rect: Rect, is_on: bool, action: Action, pressed: Action | None) -> Target:
    track = Rect(rect.x + (rect.width - theme.SWITCH_TRACK_WIDTH) // 2,
                 rect.y + (rect.height - theme.SWITCH_TRACK_HEIGHT) // 2,
                 theme.SWITCH_TRACK_WIDTH, theme.SWITCH_TRACK_HEIGHT)
    radius = theme.SWITCH_TRACK_HEIGHT // 2
    canvas.rounded(track, radius, fill=theme.OK if is_on else theme.SWITCH_TRACK_OFF)
    if pressed == action:
        canvas.lighten(track, radius, theme.PRESSED_BRIGHTNESS)
    travel = theme.SWITCH_TRACK_WIDTH - 2 * theme.SWITCH_KNOB_INSET - theme.SWITCH_KNOB_SIZE
    knob_left = track.x + theme.SWITCH_KNOB_INSET + (travel if is_on else 0)
    knob_radius = theme.SWITCH_KNOB_SIZE / 2
    canvas.circle(knob_left + knob_radius, track.y + theme.SWITCH_TRACK_HEIGHT / 2, knob_radius, theme.WHITE)
    return Target(rect, action)


def segmented(canvas: Canvas, rect: Rect, cells: tuple[tuple[str, Action], ...], current: Action,
              pressed: Action | None) -> tuple[Target, ...]:
    canvas.rounded(rect, theme.SEGMENT_TRACK_RADIUS, fill=theme.SHADE)
    inner = rect.inset(theme.SEGMENT_PADDING, theme.SEGMENT_PADDING)
    cell_width = (inner.width - theme.SEGMENT_GAP * (len(cells) - 1)) // len(cells)
    targets = []
    for index, (label, action) in enumerate(cells):
        cell = Rect(inner.x + index * (cell_width + theme.SEGMENT_GAP), inner.y, cell_width, inner.height)
        is_current = action == current
        if is_current:
            canvas.rounded(cell, theme.SEGMENT_CELL_RADIUS, fill=theme.CARD_RAISED)
        if pressed == action:
            canvas.lighten(cell, theme.SEGMENT_CELL_RADIUS, theme.PRESSED_BRIGHTNESS)
        canvas.text_in(cell.inset(theme.SEGMENT_CELL_PADDING_X, 0), label, theme.FONT_SMALL,
                       theme.TEXT if is_current else theme.TEXT_DIM, Weight.BOLD if is_current else Weight.REGULAR)
        targets.append(Target(cell, action))
    return tuple(targets)


def stepper_row(canvas: Canvas, rect: Rect, label: str, value: str, decrease: Action, increase: Action,
                pressed: Action | None, is_value_dimmed: bool = False) -> tuple[Target, Target]:
    controls_height = rect.height - 1  # the separator takes the last pixel row
    top = rect.y + (controls_height - theme.MIN_TOUCH_SIZE) // 2
    plus_rect = Rect(rect.right - theme.MIN_TOUCH_SIZE, top, theme.MIN_TOUCH_SIZE, theme.MIN_TOUCH_SIZE)
    value_rect = Rect(plus_rect.x - theme.ROW_CONTROL_GAP - theme.STEPPER_VALUE_WIDTH, top,
                      theme.STEPPER_VALUE_WIDTH, theme.MIN_TOUCH_SIZE)
    minus_rect = Rect(value_rect.x - theme.ROW_CONTROL_GAP - theme.MIN_TOUCH_SIZE, top, theme.MIN_TOUCH_SIZE,
                      theme.MIN_TOUCH_SIZE)
    canvas.rectangle(Rect(rect.x, rect.bottom - 1, rect.width, 1), theme.SEPARATOR)
    label_rect = Rect(rect.x, rect.y, minus_rect.x - theme.ROW_CONTROL_GAP - rect.x, controls_height)
    canvas.text_in(label_rect, label, theme.FONT_BODY, theme.TEXT, align=Align.LEFT)
    canvas.text_in(value_rect, value, theme.FONT_VALUE, theme.TEXT_DIM if is_value_dimmed else theme.TEXT,
                   Weight.BOLD)
    return (icon_button(canvas, minus_rect, 'minus', decrease, pressed),
            icon_button(canvas, plus_rect, 'plus', increase, pressed))


def toggle_row(canvas: Canvas, rect: Rect, label: str, sub_label: str, is_on: bool, action: Action,
               pressed: Action | None) -> Target:
    switch_rect = Rect(rect.right - theme.SWITCH_WIDTH, rect.y + (rect.height - theme.BUTTON_HEIGHT) // 2,
                       theme.SWITCH_WIDTH, theme.BUTTON_HEIGHT)
    text_width = switch_rect.x - theme.ROW_CONTROL_GAP - rect.x
    label_height = canvas.line_height(theme.FONT_BODY)
    sub_height = canvas.line_height(theme.FONT_LABEL) if sub_label else 0
    top = rect.y + (rect.height - label_height - sub_height) // 2
    canvas.text_in(Rect(rect.x, top, text_width, label_height), label, theme.FONT_BODY, theme.TEXT, align=Align.LEFT)
    if sub_label:
        canvas.text_in(Rect(rect.x, top + label_height, text_width, sub_height), sub_label, theme.FONT_LABEL,
                       theme.TEXT_DIM, align=Align.LEFT)
    return switch(canvas, switch_rect, is_on, action, pressed)


def day_button(canvas: Canvas, rect: Rect, label: str, is_on: bool, action: Action,
               pressed: Action | None) -> Target:
    canvas.rounded(rect, theme.RADIUS_BUTTON, fill=theme.OK if is_on else theme.CARD)
    if pressed == action:
        canvas.lighten(rect, theme.RADIUS_BUTTON, theme.PRESSED_BRIGHTNESS)
    canvas.text_in(rect, label, theme.FONT_BODY,
                   theme.TEXT_ON_LIGHT if is_on else theme.TEXT_DIM, Weight.BOLD if is_on else Weight.REGULAR)
    return Target(rect, action)


def progress_bar(canvas: Canvas, rect: Rect, fraction: float) -> None:
    canvas.rounded(rect, theme.RADIUS_BAR, fill=theme.SHADE)
    filled = round(rect.width * min(1.0, max(0.0, fraction)))
    canvas.rounded(Rect(rect.x, rect.y, filled, rect.height), theme.RADIUS_BAR, fill=theme.OK)


def _chip_text_and_width(canvas: Canvas, text: str, max_width: int) -> tuple[str, int]:
    text = canvas.fitted(text, theme.FONT_CHIP, max(0, max_width - 2 * theme.CHIP_PADDING_X), Weight.BOLD)
    width = min(max_width, canvas.text_width(text, theme.FONT_CHIP, Weight.BOLD) + 2 * theme.CHIP_PADDING_X)
    return text, width


def chip_width(canvas: Canvas, text: str, max_width: int) -> int:
    """The width `chip` gives this text, for a caller that aligns the chip to its right edge."""
    return _chip_text_and_width(canvas, text, max_width)[1]


def chip(canvas: Canvas, x: int, y: int, text: str, fill: Colour, max_width: int) -> Rect:
    text, width = _chip_text_and_width(canvas, text, max_width)
    rect = Rect(x, y, width, canvas.line_height(theme.FONT_CHIP) + 2 * theme.CHIP_PADDING_Y)
    canvas.rounded(rect, rect.height // 2, fill=fill)
    canvas.text(x + theme.CHIP_PADDING_X, y + theme.CHIP_PADDING_Y, text, theme.FONT_CHIP, theme.TEXT_ON_LIGHT,
                Weight.BOLD)
    return rect


def picture(canvas: Canvas, rect: Rect, image: Image | None, radius: int, is_dimmed: bool = False,
            cache_key: str | None = None) -> None:
    """`cache_key` names `image` for the canvas's photo cache; the placeholder has its own fixed key."""
    shown = placeholder_image(rect.width, rect.height) if image is None else image
    key = PLACEHOLDER_CACHE_KEY if image is None else cache_key
    if not is_dimmed:
        canvas.cover(shown, rect, radius, cache_key=key)
        return
    canvas.rounded(rect, radius, fill=theme.SURFACE)  # the picture fades into the screen, not into what was below
    canvas.cover(shown, rect, radius, theme.DIMMED_OPACITY, cache_key=key)


def number_badge(canvas: Canvas, x: int, y: int, text: str, fill: Colour = theme.BADGE_FILL) -> None:
    width = max(theme.BADGE_MIN_WIDTH, canvas.text_width(text, theme.FONT_LABEL) + 2 * theme.BADGE_PADDING_X)
    rect = Rect(x, y, width, theme.BADGE_HEIGHT)
    canvas.rounded(rect, theme.BADGE_HEIGHT // 2, fill=fill)
    canvas.text_in(rect, text, theme.FONT_LABEL, theme.TEXT, align=Align.CENTRE)
