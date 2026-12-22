"""Screen 'setup_done': the last page of the first-run setup. It sums up what was chosen and starts the device."""
from __future__ import annotations

from hosepipe.display import theme, time_zones, widgets
from hosepipe.display.canvas import Align, Canvas
from hosepipe.display.screens import frame
from hosepipe.display.text_layout import wrap_words
from hosepipe.display.ui import Action, ActionKind, DeviceData, Layout, Rect, UiState
from hosepipe.i18n import Translator

CARD_PADDING = 12
LINE_GAP = 6
START_BUTTON_HEIGHT = 50
NETWORK_LINE_MAX_LINES = 2
TIME_FORMAT = '%H:%M'
SUMMARY_SEPARATOR = ' · '


def choices_text(data: DeviceData, translator: Translator) -> str:
    """The language, the time zone's city and the time, as chosen in the setup."""
    city, _ = time_zones.city_and_region(data.time_zone)
    parts = [translator.language_name(data.language), city]
    if data.now is not None:
        parts.append(data.now.strftime(TIME_FORMAT))
    return SUMMARY_SEPARATOR.join(parts)


def network_text(data: DeviceData, translator: Translator) -> str:
    if data.wifi is not None and data.wifi.connected:
        return translator.text('wiz.doneNet', ssid=data.wifi.ssid or '')
    return translator.text('wiz.doneNoNet')


def draw(canvas: Canvas, data: DeviceData, ui: UiState, translator: Translator) -> Layout:
    targets = frame.open_frame(canvas, data, ui, translator, translator.text('wiz.done'), '',
                               Action(ActionKind.BACK))
    content = frame.content_rect(data)
    inner_width = content.width - 2 * CARD_PADDING
    line_height = canvas.line_height(theme.FONT_BODY)
    # "wiz.donePhone" (open the phone page to add photos) is left out: the device has no such web page yet.
    lines = [canvas.fitted(choices_text(data, translator), theme.FONT_BODY, inner_width)]
    lines.extend(wrap_words(canvas, network_text(data, translator), theme.FONT_BODY, inner_width,
                            NETWORK_LINE_MAX_LINES))
    card_height = 2 * CARD_PADDING + len(lines) * line_height + (len(lines) - 1) * LINE_GAP
    card_rect = Rect(content.x, theme.BODY_TOP, content.width, card_height)
    widgets.card(canvas, card_rect)
    top = card_rect.y + CARD_PADDING
    for line in lines:
        canvas.text_in(Rect(card_rect.x + CARD_PADDING, top, inner_width, line_height), line, theme.FONT_BODY,
                       theme.TEXT, align=Align.LEFT)
        top += line_height + LINE_GAP
    start = Rect(content.x, content.bottom - START_BUTTON_HEIGHT, content.width, START_BUTTON_HEIGHT)
    targets.append(widgets.button(canvas, start, translator.text('wiz.start'), Action(ActionKind.FINISH_SETUP),
                                  ui.pressed, widgets.ButtonStyle.GO))
    frame.close_frame(canvas, ui, translator, data)
    return Layout(tuple(targets))
