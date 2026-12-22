#!/usr/bin/env python3
"""Developer tool: draws every widget and the chrome of the display on three frames and saves them as PNGs.

Usage: render_display_gallery.py <output.png> [--fonts <directory with DejaVuSans.ttf and DejaVuSans-Bold.ttf>]
Writes <output.png> (the basic widgets and the chrome), <output>-2.png (the program editor's widgets) and
<output>-3.png (the delete dialog over a screen). The PNGs are scaled 2x with nearest-neighbour, so single pixels
stay visible.
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'service'))

from PIL import Image  # noqa: E402

from hosepipe.display import theme  # noqa: E402
from hosepipe.display.canvas import Canvas  # noqa: E402
from hosepipe.contract import Program  # noqa: E402
from hosepipe.display.chrome import (begin_frame, brand_strip, header, rail, status_text,  # noqa: E402
                                     toast)
from hosepipe.display.screens import draw_screen  # noqa: E402
from hosepipe.display.ui import (Action, ActionKind, DeviceData, ProgramTab, Rect, Screen, Toast,  # noqa: E402
                                 UiState)
from hosepipe.display.widgets import (ButtonStyle, button, card, chip, day_button, icon_button,  # noqa: E402
                                      number_badge, picture, progress_bar, segmented, small_button, stepper_row,
                                      switch, toggle_row)
from hosepipe.i18n import Translator, load_catalogs  # noqa: E402

OUTPUT_SCALE = 2
PRESSED = Action(ActionKind.STOP)
OTHER = Action(ActionKind.BACK)
ROW_HEIGHT = 44
BUTTON_WIDTH = 74
STEPPER_ROW_HEIGHT = 46
DAY_GAP = 4
SMALL_BUTTON_WIDTH = 70
WIDGETS_PAGE_HEIGHT = 330
NOW = datetime(2026, 12, 10, 13, 5, tzinfo=timezone.utc)


def draw_buttons(canvas: Canvas, left: int, top: int) -> None:
    labels = {ButtonStyle.NORMAL: 'Plain', ButtonStyle.GO: 'Go', ButtonStyle.STOP: 'Stop',
              ButtonStyle.SELECTED: 'Sel'}
    for column, style in enumerate(labels):
        button(canvas, Rect(left + column * (BUTTON_WIDTH + theme.GAP), top, BUTTON_WIDTH, ROW_HEIGHT),
               labels[style], OTHER, None, style, icon='play' if style is ButtonStyle.GO else None)
    button(canvas, Rect(left + 4 * (BUTTON_WIDTH + theme.GAP), top, BUTTON_WIDTH, ROW_HEIGHT), 'Held', PRESSED,
           PRESSED, ButtonStyle.GO)


def draw_second_row(canvas: Canvas, left: int, top: int) -> None:
    icon_button(canvas, Rect(left, top, ROW_HEIGHT, ROW_HEIGHT), 'minus', OTHER, None)
    icon_button(canvas, Rect(left + 50, top, ROW_HEIGHT, ROW_HEIGHT), 'plus', PRESSED, PRESSED)
    button(canvas, Rect(left + 100, top, 110, ROW_HEIGHT), 'A very long label that is cut', OTHER, None,
           icon='undo')
    switch(canvas, Rect(left + 216, top, theme.SWITCH_WIDTH, ROW_HEIGHT), False, OTHER, None)
    switch(canvas, Rect(left + 276, top, theme.SWITCH_WIDTH, ROW_HEIGHT), True, OTHER, None)
    switch(canvas, Rect(left + 336, top, theme.SWITCH_WIDTH, ROW_HEIGHT), True, PRESSED, PRESSED)


def draw_third_row(canvas: Canvas, left: int, top: int) -> None:
    card(canvas, Rect(left, top, 90, 56))
    progress_bar(canvas, Rect(left + 10, top + 24, 70, theme.PROGRESS_HEIGHT), 0.35)
    chip_x = left + 98
    for text, fill in (('OK', theme.OK), ('Warn', theme.WARN), ('Sun', theme.SUN)):
        chip_x = chip(canvas, chip_x, top, text, fill, 80).right + 4
    chip(canvas, left + 98, top + 28, 'A very long chip text', theme.OK, 100)
    picture(canvas, Rect(left + 276, top, 60, 56), None, theme.RADIUS_PHOTO)
    number_badge(canvas, left + 281, top + 5, '7')
    picture(canvas, Rect(left + 342, top, 60, 56), None, theme.RADIUS_PHOTO, is_dimmed=True)
    number_badge(canvas, left + 347, top + 5, '12')


def render(font_directory: str | None) -> Image.Image:
    translator = Translator(load_catalogs(), 'en')
    canvas = Canvas(font_directory=font_directory)
    begin_frame(canvas)
    header(canvas, 'Zone 3', status_text(DeviceData(reachable=True, now=NOW), translator),
           None, back=OTHER)
    rail(canvas, Screen.ZONE, Action(ActionKind.OPEN_TOP_SCREEN, Screen.WEATHER), translator)
    draw_buttons(canvas, theme.CONTENT_LEFT, theme.BODY_TOP + 4)
    draw_second_row(canvas, theme.CONTENT_LEFT, theme.BODY_TOP + 4 + 50)
    draw_third_row(canvas, theme.CONTENT_LEFT, theme.BODY_TOP + 4 + 100)
    toast(canvas, UiState(toast=Toast('toast.stopped')), translator)
    brand_strip(canvas)
    return canvas.image


def draw_segmented_and_steppers(canvas: Canvas, top: int) -> int:
    tabs = tuple((label, Action(ActionKind.SELECT_PROGRAM_TAB, tab))
                 for label, tab in (('When', ProgramTab.WHEN), ('Zones', ProgramTab.ZONES),
                                    ('A very long tab name', ProgramTab.WEATHER)))
    segmented(canvas, Rect(theme.CONTENT_LEFT, top, theme.CONTENT_WIDTH, 44), tabs, tabs[1][1], tabs[2][1])
    hour, minute = Action(ActionKind.CHANGE_PROGRAM_HOUR, 1), Action(ActionKind.CHANGE_PROGRAM_MINUTE, 5)
    row_top = top + 44 + 2
    stepper_row(canvas, Rect(theme.CONTENT_LEFT, row_top, theme.CONTENT_WIDTH, STEPPER_ROW_HEIGHT), 'Hour', '06',
                hour, hour, None)
    stepper_row(canvas, Rect(theme.CONTENT_LEFT, row_top + STEPPER_ROW_HEIGHT, theme.CONTENT_WIDTH,
                             STEPPER_ROW_HEIGHT), 'Minutes, with a label too long to fit', 'none',
                minute, minute, minute, is_value_dimmed=True)
    return row_top + 2 * STEPPER_ROW_HEIGHT


def draw_days(canvas: Canvas, top: int) -> None:
    day_width = (theme.CONTENT_WIDTH - 6 * DAY_GAP) // 7
    for index, label in enumerate(('Mo', 'Tu', 'We', 'Th', 'Fr', 'Sa', 'Su')):
        day = Action(ActionKind.TOGGLE_PROGRAM_DAY, index)
        day_button(canvas, Rect(theme.CONTENT_LEFT + index * (day_width + DAY_GAP), top, day_width, ROW_HEIGHT),
                   label, index in (0, 2, 3, 6), day, day if index == 3 else None)


def draw_small_buttons(canvas: Canvas, top: int) -> None:
    for column, (label, style, icon) in enumerate((('New', ButtonStyle.NORMAL, 'plus'), ('Run', ButtonStyle.GO, 'play'),
                                                   ('Held', ButtonStyle.STOP, None))):
        small_button(canvas, Rect(theme.CONTENT_LEFT + column * (SMALL_BUTTON_WIDTH + theme.GAP), top,
                                  SMALL_BUTTON_WIDTH, theme.HEADER_BUTTON_HEIGHT), label, OTHER, OTHER if label == 'Held' else None, style, icon)


def render_widgets_page(font_directory: str | None) -> Image.Image:
    """The program editor's building blocks and a toast with its undo link; taller than the screen to fit them."""
    translator = Translator(load_catalogs(), 'en')
    canvas = Canvas(theme.SCREEN_WIDTH, WIDGETS_PAGE_HEIGHT, font_directory=font_directory)
    begin_frame(canvas)
    rail(canvas, Screen.PROGRAM, None, translator)
    header(canvas, 'Morning', '', None, back=OTHER)
    after_steppers = draw_segmented_and_steppers(canvas, theme.BODY_TOP)
    toggle_row(canvas, Rect(theme.CONTENT_LEFT, after_steppers + 4, theme.CONTENT_WIDTH, STEPPER_ROW_HEIGHT),
               'Scale by weather', 'Now: 80 % of the dose', True, OTHER, None)
    days_top = after_steppers + 4 + STEPPER_ROW_HEIGHT + 4
    draw_days(canvas, days_top)
    draw_small_buttons(canvas, days_top + ROW_HEIGHT + 8)
    toast(canvas, UiState(toast=Toast('prog.deleted', action=Action(ActionKind.UNDO_DELETE_PROGRAM))), translator)
    brand_strip(canvas)
    return canvas.image


def render_dialog_page(font_directory: str | None) -> Image.Image:
    translator = Translator(load_catalogs(), 'en')
    canvas = Canvas(font_directory=font_directory)
    program = Program(1, 'Morning lawn and the hedge behind the garden shed', True, 360, frozenset({0}), ((1, 10),))
    data = DeviceData(reachable=True, now=NOW, programs=(program,))
    draw_screen(canvas, data, UiState(screen=Screen.PROGRAM, confirm_delete_program_id=1), translator)
    return canvas.image


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('output', help='PNG file to write')
    parser.add_argument('--fonts', default=None, help='directory with the DejaVu Sans fonts')
    arguments = parser.parse_args()
    output = Path(arguments.output)
    pages = ((output, render), (output.with_name(f'{output.stem}-2{output.suffix}'), render_widgets_page),
             (output.with_name(f'{output.stem}-3{output.suffix}'), render_dialog_page))
    for path, render_page in pages:
        image = render_page(arguments.fonts)
        image.resize((image.width * OUTPUT_SCALE, image.height * OUTPUT_SCALE), Image.NEAREST).save(path)


if __name__ == '__main__':
    main()
