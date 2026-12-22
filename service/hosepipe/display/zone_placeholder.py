"""What a zone shows until it has a photo: a dashed square with a plus on the card colour."""
from __future__ import annotations

import bisect
import math
from functools import lru_cache
from typing import TYPE_CHECKING

from hosepipe.display import theme

if TYPE_CHECKING:
    from PIL.Image import Image

# The prototype's `empty` scene, in its 100 x 70 box. The scene is scaled by the shorter side, so the square keeps
# its proportions and stays centred on a tall or a wide picture alike.
SCENE_WIDTH = 100
SCENE_HEIGHT = 70
SQUARE_SIZE = 40
SQUARE_RADIUS = 8
STROKE_WIDTH = 3
DASH_LENGTH = 7
GAP_LENGTH = 5
PLUS_HALF_LENGTH = 8
SUPERSAMPLING = 4
CORNER_STEPS = 16  # polyline segments per quarter circle; at 4 x supersampling the chord error stays under a pixel

Point = tuple[float, float]


@lru_cache(maxsize=None)
def placeholder_image(width: int, height: int) -> Image:
    """RGB image of the given size; callers must not modify the cached image."""
    from PIL import Image, ImageDraw

    if width <= 0 or height <= 0:
        raise ValueError(f'placeholder size must be positive, got {width}x{height}')
    big_width, big_height = width * SUPERSAMPLING, height * SUPERSAMPLING
    scale = min(big_width, big_height) / SCENE_HEIGHT
    offset_x = (big_width - SCENE_WIDTH * scale) / 2
    offset_y = (big_height - SCENE_HEIGHT * scale) / 2

    def to_pixels(point: Point) -> Point:
        return offset_x + point[0] * scale, offset_y + point[1] * scale

    image = Image.new('RGB', (big_width, big_height), theme.CARD)
    draw = ImageDraw.Draw(image)
    stroke = max(1, round(STROKE_WIDTH * scale))
    left = (SCENE_WIDTH - SQUARE_SIZE) / 2
    top = (SCENE_HEIGHT - SQUARE_SIZE) / 2
    for dash in _dashes(_rounded_square_outline(left, top)):
        draw.line([to_pixels(point) for point in dash], fill=theme.PLACEHOLDER, width=stroke, joint='curve')
    centre_x, centre_y = SCENE_WIDTH / 2, SCENE_HEIGHT / 2
    draw.line([to_pixels((centre_x, centre_y - PLUS_HALF_LENGTH)), to_pixels((centre_x, centre_y + PLUS_HALF_LENGTH))],
              fill=theme.PLACEHOLDER, width=stroke)
    draw.line([to_pixels((centre_x - PLUS_HALF_LENGTH, centre_y)), to_pixels((centre_x + PLUS_HALF_LENGTH, centre_y))],
              fill=theme.PLACEHOLDER, width=stroke)
    return image.resize((width, height), Image.LANCZOS)


def _dashes(outline: list[Point]) -> list[list[Point]]:
    """Cuts the closed outline into dashes, each a polyline that follows the corner arcs.

    The period is stretched a little so a whole number of dashes fits and no dash is cut short at the seam.
    """
    lengths = [0.0]
    for start, end in zip(outline, outline[1:]):
        lengths.append(lengths[-1] + math.dist(start, end))
    perimeter = lengths[-1]
    period_count = max(1, round(perimeter / (DASH_LENGTH + GAP_LENGTH)))
    period = perimeter / period_count
    dash_length = period * DASH_LENGTH / (DASH_LENGTH + GAP_LENGTH)
    return [_stretch(outline, lengths, index * period, index * period + dash_length) for index in range(period_count)]


def _stretch(outline: list[Point], lengths: list[float], start: float, end: float) -> list[Point]:
    """The outline between two distances along it: both end points plus every vertex in between."""
    first = bisect.bisect_right(lengths, start)
    last = bisect.bisect_left(lengths, end)
    return [_point_at(outline, lengths, start), *outline[first:last], _point_at(outline, lengths, end)]


def _point_at(outline: list[Point], lengths: list[float], distance: float) -> Point:
    index = min(bisect.bisect_right(lengths, distance) - 1, len(outline) - 2)
    span = lengths[index + 1] - lengths[index]
    return _lerp(outline[index], outline[index + 1], (distance - lengths[index]) / span if span else 0.0)


def _lerp(a: tuple[float, float], b: tuple[float, float], fraction: float) -> tuple[float, float]:
    return a[0] + (b[0] - a[0]) * fraction, a[1] + (b[1] - a[1]) * fraction


def _rounded_square_outline(left: float, top: float) -> list[tuple[float, float]]:
    """Closed outline, clockwise, starting where the top edge meets the top right corner, corners as short polylines."""
    right, bottom = left + SQUARE_SIZE, top + SQUARE_SIZE
    corners = [  # corner centre, start angle in degrees
        (right - SQUARE_RADIUS, top + SQUARE_RADIUS, -90),
        (right - SQUARE_RADIUS, bottom - SQUARE_RADIUS, 0),
        (left + SQUARE_RADIUS, bottom - SQUARE_RADIUS, 90),
        (left + SQUARE_RADIUS, top + SQUARE_RADIUS, 180),
    ]
    outline = []
    for centre_x, centre_y, start_degrees in corners:
        for step in range(CORNER_STEPS + 1):
            angle = math.radians(start_degrees + 90 * step / CORNER_STEPS)
            outline.append((centre_x + SQUARE_RADIUS * math.cos(angle), centre_y + SQUARE_RADIUS * math.sin(angle)))
    outline.append(outline[0])
    return outline
