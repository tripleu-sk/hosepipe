"""The page shown while a slow request to the system helper runs: a still ring and one line, no input.

The frame is drawn once and then the display waits for the result, so the ring does not spin."""
from __future__ import annotations

import math

from hosepipe.display import theme
from hosepipe.display.canvas import Canvas, Weight
from hosepipe.display.screens import frame, layout
from hosepipe.display.ui import Busy, DeviceData, Layout, Rect, UiState
from hosepipe.i18n import Translator

RING_SIZE = 36
RING_STROKE = 4
RING_TEXT_GAP = 14
ARC_SEGMENT_COUNT = 12  # short straight pieces that follow the quarter circle closely enough at this size
ARC_START_DEGREES = -90  # at the top, clockwise to the right
ARC_SWEEP_DEGREES = 90


def _text(ui: UiState, translator: Translator) -> str:
    if ui.busy is Busy.SCANNING:
        return translator.text('wifi.scanning')
    return translator.text('wifi.connecting', ssid=ui.wifi_ssid)


def _draw_ring(canvas: Canvas, centre_x: float, centre_y: float) -> None:
    outer = RING_SIZE / 2
    canvas.circle(centre_x, centre_y, outer, theme.CARD_RAISED)
    canvas.circle(centre_x, centre_y, outer - RING_STROKE, theme.SURFACE)
    middle = outer - RING_STROKE / 2
    angles = [math.radians(ARC_START_DEGREES + ARC_SWEEP_DEGREES * step / ARC_SEGMENT_COUNT)
              for step in range(ARC_SEGMENT_COUNT + 1)]
    points = [(centre_x + middle * math.cos(angle), centre_y + middle * math.sin(angle)) for angle in angles]
    for start, end in zip(points, points[1:]):
        canvas.line(start, end, theme.OK, RING_STROKE)


def draw(canvas: Canvas, data: DeviceData, ui: UiState, translator: Translator) -> Layout:
    """The frame of the Wi-Fi page without a way out: nothing reacts while the helper works."""
    frame.open_frame(canvas, data, ui, translator, translator.text('wifi.title'))
    content = layout.body_rect(data)
    line_height = canvas.line_height(theme.FONT_VALUE)
    top = content.y + (content.height - RING_SIZE - RING_TEXT_GAP - line_height) // 2
    _draw_ring(canvas, content.x + content.width / 2, top + RING_SIZE / 2)
    canvas.text_in(Rect(content.x, top + RING_SIZE + RING_TEXT_GAP, content.width, line_height),
                   _text(ui, translator), theme.FONT_VALUE, theme.TEXT, Weight.REGULAR)
    frame.close_frame(canvas, ui, translator)
    return Layout()
