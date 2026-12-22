"""Screen 'help': three tips for the screen the Help key was pressed on. Back returns to that screen."""
from __future__ import annotations

from hosepipe.display import theme, widgets
from hosepipe.display.canvas import Align, Canvas
from hosepipe.display.icons import icon_image
from hosepipe.display.screens import frame
from hosepipe.display.text_layout import wrap_words
from hosepipe.display.ui import Action, ActionKind, DeviceData, Layout, Rect, Screen, UiState
from hosepipe.i18n import Translator

# The icon beside each tip; tip N of a screen is the text 'help.<screen>.<N>'.
TIP_ICONS = {
    Screen.HOME: ('play', 'programs', 'weather'),
    Screen.ZONES: ('zones', 'play', 'check'),
    Screen.ZONE: ('play', 'check', 'pencil'),
    Screen.PROGRAMS: ('programs', 'check', 'plus'),
    Screen.PROGRAM: ('programs', 'zones', 'weather'),
    Screen.WEATHER: ('weather', 'check', 'programs'),
    Screen.SETTINGS: ('wifi', 'settings', 'undo'),
    Screen.LANGUAGE: ('check', 'back'),
    Screen.TIME_ZONE: ('search', 'check', 'settings'),
    Screen.NETWORK: ('wifi', 'undo', 'close'),
    Screen.WIFI: ('wifi', 'eye', 'search'),
    Screen.HOME_ASSISTANT: ('settings', 'check', 'eye'),
    Screen.CLOCK: ('wifi', 'pencil'),
}
TITLE_SEPARATOR = ' · '
CARD_PADDING_X = 12
CARD_PADDING_Y = 7
ICON_SIZE = 18
ICON_GAP = 10
TIP_GAP = 5
TIP_MAX_LINES = 2


def topic(ui: UiState) -> Screen:
    """The screen the tips are about: the one under help on the back stack, Home if there is none."""
    below = ui.back_stack[-1] if ui.back_stack else Screen.HOME
    return below if below in TIP_ICONS else Screen.HOME


def draw(canvas: Canvas, data: DeviceData, ui: UiState, translator: Translator) -> Layout:
    about = topic(ui)
    title = translator.text('help.title') + TITLE_SEPARATOR + translator.text(f'help.{about.value}.name')
    targets = frame.open_frame(canvas, data, ui, translator, title, '', Action(ActionKind.BACK))
    content = frame.content_rect(data)
    text_left = content.x + CARD_PADDING_X + ICON_SIZE + ICON_GAP
    text_width = content.right - CARD_PADDING_X - text_left
    line_height = canvas.line_height(theme.FONT_BODY)
    top = theme.BODY_TOP
    for number, icon in enumerate(TIP_ICONS[about], start=1):
        lines = wrap_words(canvas, translator.text(f'help.{about.value}.{number}'), theme.FONT_BODY, text_width,
                           TIP_MAX_LINES)
        tip = Rect(content.x, top, content.width, 2 * CARD_PADDING_Y + len(lines) * line_height)
        widgets.card(canvas, tip)
        canvas.draw_image(icon_image(icon, ICON_SIZE, theme.OK), tip.x + CARD_PADDING_X,
                          tip.y + (tip.height - ICON_SIZE) // 2)
        for index, line in enumerate(lines):
            canvas.text_in(Rect(text_left, tip.y + CARD_PADDING_Y + index * line_height, text_width, line_height),
                           line, theme.FONT_BODY, theme.TEXT, align=Align.LEFT)
        top = tip.bottom + TIP_GAP
    footer_height = canvas.line_height(theme.FONT_SMALL)
    canvas.text_in(Rect(content.x, content.bottom - footer_height, content.width, footer_height),
                   translator.text('help.footer'), theme.FONT_SMALL, theme.TEXT_DIM, align=Align.LEFT)
    frame.close_frame(canvas, ui, translator, data)
    return Layout(tuple(targets))
