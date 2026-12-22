"""Line icons of the display, drawn from the prototype's SVG paths."""
from __future__ import annotations

from functools import lru_cache
from typing import TYPE_CHECKING

from hosepipe.display.svg_path import flatten
from hosepipe.display.theme import Colour
from hosepipe.display.ui import Rect

if TYPE_CHECKING:
    from PIL.Image import Image

    from hosepipe.display.canvas import Canvas

ICON_GRID = 24
STROKE_WIDTH = 2  # in grid units
SUPERSAMPLING = 4  # drawn this much larger, then reduced, for smooth edges

# Signal strength (dBm) from which a network lights this many bars; weaker than the last is one bar.
BAR_THRESHOLDS_DBM = ((-55, 4), (-67, 3), (-78, 2))
BAR_COUNT = 4
BAR_WIDTH = 4
BAR_GAP = 1
BAR_MAX_HEIGHT = 16
SIGNAL_ICON_WIDTH = BAR_COUNT * BAR_WIDTH + (BAR_COUNT - 1) * BAR_GAP

ICON_PATHS: dict[str, str] = {
    'home': 'M3 11l9-8 9 8M5 10v10h14V10',
    'zones': 'M12 3c3 4 5 6.5 5 9.5a5 5 0 0 1-10 0C7 9.5 9 7 12 3z',
    'programs': 'M4 6h16v14H4zM4 10h16M8 3v4M16 3v4',
    'weather': 'M7 16a4 4 0 0 1 .5-8 5.5 5.5 0 0 1 10.6 1.5A3.5 3.5 0 0 1 17 16M9 19v2M13 19v2M17 19v2',
    'settings': ('M12 9a3 3 0 1 0 0 6 3 3 0 0 0 0-6zM12 2v3M12 19v3M2 12h3M19 12h3M5 5l2 2M17 17l2 2M19 5l-2 2'
                 'M7 17l-2 2'),
    'back': 'M15 5l-7 7 7 7',
    'forward': 'M9 5l7 7-7 7',
    'play': 'M7 4l13 8-13 8z',
    'stop': 'M6 6h12v12H6z',
    'plus': 'M12 5v14M5 12h14',
    'minus': 'M5 12h14',
    'trash': 'M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 11v6M14 11v6',
    'help': 'M9 9a3 3 0 1 1 4.5 2.6c-1 .6-1.5 1.2-1.5 2.4M12 18v.5',
    'undo': 'M9 7L4 12l5 5M4 12h11a5 5 0 0 1 0 10h-2',
    'wifi': 'M3 9a14 14 0 0 1 18 0M6 12.5a9.5 9.5 0 0 1 12 0M9 16a5 5 0 0 1 6 0M12 19.5v.1',
    'wifiOff': 'M3 9a14 14 0 0 1 18 0M9 16a5 5 0 0 1 6 0M12 19.5v.1M4 4l16 16',
    'lock': 'M7 11V8a5 5 0 0 1 10 0v3M5 11h14v10H5z',
    'eye': 'M2 12s4-7 10-7 10 7 10 7-4 7-10 7S2 12 2 12zM12 9a3 3 0 1 0 0 6 3 3 0 0 0 0-6z',
    'search': 'M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14zM16 16l5 5',
    'close': 'M6 6l12 12M18 6L6 18',
    'pencil': 'M4 20l4-1 11-11-3-3L5 16zM14 6l3 3',
    'check': 'M5 12l5 5 9-10',
    'erase': 'M9 6h11v12H9l-6-6zM13 10l4 4M17 10l-4 4',
    'shift': 'M12 4l8 9h-5v7H9v-7H4z',
}


@lru_cache(maxsize=None)
def icon_image(name: str, size: int, colour: Colour) -> Image:
    """RGBA `size` x `size` icon on a transparent background. Callers must not modify the cached image."""
    from PIL import Image, ImageDraw  # imported here so that the pure path code works without Pillow

    if name not in ICON_PATHS:
        raise KeyError(name)
    opaque = colour if len(colour) == 4 else (*colour, 255)
    big_size = size * SUPERSAMPLING
    scale = big_size / ICON_GRID
    stroke_width = STROKE_WIDTH * scale
    radius = stroke_width / 2
    # Drawn as a coverage mask so that overlapping strokes do not add up, then tinted.
    mask = Image.new('L', (big_size, big_size), 0)
    draw = ImageDraw.Draw(mask)
    for subpath in flatten(ICON_PATHS[name], tolerance=0.25 / scale):
        points = [(x * scale, y * scale) for x, y in subpath.points]
        if subpath.closed:
            points.append(points[0])
        for start, end in zip(points, points[1:]):
            draw.line([start, end], fill=255, width=round(stroke_width))
        for x, y in points:  # round joins and caps
            draw.ellipse([x - radius, y - radius, x + radius, y + radius], fill=255)
    mask = mask.resize((size, size), Image.LANCZOS)
    alpha = mask.point(lambda value: value * opaque[3] // 255)
    icon = Image.new('RGBA', (size, size), opaque[:3] + (0,))
    icon.putalpha(alpha)
    return icon


def bars_lit(signal_dbm: int) -> int:
    for threshold, bars in BAR_THRESHOLDS_DBM:
        if signal_dbm >= threshold:
            return bars
    return 1


def draw_signal_bars(canvas: Canvas, left: int, bottom: int, lit: int, lit_colour: Colour,
                     unlit_colour: Colour) -> None:
    for index in range(BAR_COUNT):
        height = BAR_MAX_HEIGHT * (index + 1) // BAR_COUNT
        canvas.rectangle(Rect(left + index * (BAR_WIDTH + BAR_GAP), bottom - height, BAR_WIDTH, height),
                         lit_colour if index < lit else unlit_colour)
