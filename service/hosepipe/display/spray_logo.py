"""The Hosepipe logo: five jets of drops in the brand colours, and its animation (the drops fly outward along
the jets, a new one grows at the nozzle while the outermost shrinks away). Phase 0 is the still logo.

Pure drawing with Pillow; used by the display while a zone waters, by the boot animation and by the build of
the boot loader's splash image (scripts/make_splash.py).
"""
from __future__ import annotations

import functools
import math

from PIL import Image, ImageDraw, ImageFont

from hosepipe.display import theme
from hosepipe.display.canvas import BOLD_FONT_FILE, DEFAULT_FONT_DIRECTORY
from hosepipe.display.ui import Rect

JETS = 5
FIRST_JET_DEGREES = -84  # screen angles: 0 = right, -90 = up
JET_STEP_DEGREES = 17
ROW_DISTANCES = (0.30, 0.21)  # distance of the first row from the nozzle and the step between rows, in sizes
ROW_RADII = (0.038, 0.019)  # radius of a first-row drop and its growth per row, in sizes
TIP = 1.75  # a drop's tip lies this many radii behind its centre
# Animation frames per step of one row. Eight: the display's loop runs every 0.1 s, and with more phases it
# skipped some unevenly, which looked jerky on the board.
PHASES = 8
PERIOD_SECONDS = 1.0  # one step of one row
SUPERSAMPLE = 4

SPLASH_SIZE = (theme.SCREEN_WIDTH, theme.SCREEN_HEIGHT)
SPLASH_SPRAY = Rect(150, 22, 180, 168)  # where the logo's spray sits on the splash
SPLASH_WORD_CENTRE = (240, 222)
SPLASH_WORD_PIXELS = 34
SPLASH_PROGRESS = Rect(160, 250, 160, 4)  # the boot progress bar under the name
WORDMARK = 'hosepipe'


def _gradient(position: float) -> tuple[int, int, int]:
    stops = theme.BRAND_GRADIENT
    for (start, start_colour), (end, end_colour) in zip(stops, stops[1:]):
        if position <= end:
            amount = (position - start) / (end - start)
            return tuple(round(a + (b - a) * amount) for a, b in zip(start_colour, end_colour))
    return stops[-1][1]


def _drop(draw: ImageDraw.ImageDraw, x: float, y: float, radius: float, direction: float, colour) -> None:
    """A drop flying along `direction` (radians): round front, tip pointing back."""
    if radius <= 0:
        return
    back = direction + math.pi
    tip = (x + TIP * radius * math.cos(back), y + TIP * radius * math.sin(back))
    half = math.acos(1 / TIP)
    left = (x + radius * math.cos(back + half), y + radius * math.sin(back + half))
    right = (x + radius * math.cos(back - half), y + radius * math.sin(back - half))
    draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=colour)
    draw.polygon([left, tip, right], fill=colour)


def _jet_angle(jet: int) -> float:
    return math.radians(FIRST_JET_DEGREES + jet * JET_STEP_DEGREES)


def _row_radius(row: float) -> float:
    """Radius of a drop at a (fractional) row, size 1: it grows in from the nozzle and shrinks away past row 2."""
    radius = ROW_RADII[0] + ROW_RADII[1] * min(max(row, 0.0), 2.0)
    if row < 0:
        return radius * (row + 1.0)
    if row > 2:
        return radius * (3.0 - row)
    return radius


@functools.cache
def _flight_extent() -> tuple[float, float, float, float]:
    """Bounding box of every drop in every phase for size 1, relative to the nozzle: left, top, right, bottom.

    The animation must stay inside the box it is given, so the logo is sized by this, not by its still picture.
    """
    xs, ys = [], []
    for jet in range(JETS):
        angle = _jet_angle(jet)
        for step in range(81):
            row = -1.0 + step * 0.05
            distance = ROW_DISTANCES[0] + ROW_DISTANCES[1] * row
            radius = _row_radius(row)
            x, y = distance * math.cos(angle), distance * math.sin(angle)
            # The tip points back along the jet: down and left of the drop for these angles.
            xs += [x - TIP * radius, x + radius]
            ys += [y - radius, y + TIP * radius]
    return min(xs), min(ys), max(xs), max(ys)


def draw_spray(draw: ImageDraw.ImageDraw, box: tuple[float, float, float, float], phase: float) -> None:
    """Draws the spray as large as fits, centred in `box` (left, top, right, bottom), at phase 0..1.

    Drops keep their colour: the one entering grows out of the nozzle, the one leaving shrinks away. The outermost
    is drawn first, so no drop paints over the one behind it.
    """
    left, top, right, bottom = _flight_extent()
    size = min((box[2] - box[0]) / (right - left), (box[3] - box[1]) / (bottom - top))
    nozzle_x = (box[0] + box[2]) / 2 - size * (left + right) / 2
    nozzle_y = (box[1] + box[3]) / 2 - size * (top + bottom) / 2
    for jet in range(JETS):
        angle = _jet_angle(jet)
        colour = _gradient(jet / (JETS - 1))
        for slot in (3, 2, 1, 0):
            row = slot - 1 + phase  # rows 0, 1 and 2 are the still logo's
            if row <= -1 or row >= 3:
                continue
            radius = size * _row_radius(row)
            distance = size * (ROW_DISTANCES[0] + ROW_DISTANCES[1] * row)
            _drop(draw, nozzle_x + distance * math.cos(angle), nozzle_y + distance * math.sin(angle), radius, angle,
                  colour)


@functools.lru_cache(maxsize=64)
def spray_overlay(width: int, height: int, phase_index: int) -> Image.Image:
    """The spray at phase phase_index / PHASES on a transparent RGBA image, ready to paste with itself as mask."""
    if width <= 0 or height <= 0:
        raise ValueError(f'spray size must be positive, got {width}x{height}')
    large = Image.new('RGBA', (width * SUPERSAMPLE, height * SUPERSAMPLE), (0, 0, 0, 0))
    draw_spray(ImageDraw.Draw(large), (0, 0, large.width, large.height), (phase_index % PHASES) / PHASES)
    return large.resize((width, height), Image.LANCZOS)


def phase_index(monotonic_seconds: float) -> int:
    """The animation frame for a moment: PHASES frames per PERIOD_SECONDS."""
    return int(monotonic_seconds / PERIOD_SECONDS * PHASES) % PHASES


def splash_spray_crop(phase_index_value: int) -> Image.Image:
    """The splash's spray area (SPLASH_SPRAY) at one phase, on the screen background: what the boot animation
    writes, and exactly what splash_frame shows there."""
    spray = SPLASH_SPRAY
    large = Image.new('RGB', (spray.width * SUPERSAMPLE, spray.height * SUPERSAMPLE), theme.SURFACE)
    draw_spray(ImageDraw.Draw(large), (0, 0, large.width, large.height), (phase_index_value % PHASES) / PHASES)
    return large.resize((spray.width, spray.height), Image.LANCZOS)


def progress_bar(fraction: float) -> Image.Image:
    """The boot progress bar (SPLASH_PROGRESS) filled to `fraction` 0..1: a rounded track with the brand gradient."""
    bar = SPLASH_PROGRESS
    large = Image.new('RGB', (bar.width * SUPERSAMPLE, bar.height * SUPERSAMPLE), theme.SURFACE)
    draw = ImageDraw.Draw(large)
    radius = large.height // 2
    draw.rounded_rectangle((0, 0, large.width - 1, large.height - 1), radius=radius, fill=theme.CARD_RAISED)
    filled = round(large.width * min(max(fraction, 0.0), 1.0))
    if filled > 0:
        gradient = Image.new('RGB', (filled, large.height))
        gradient_draw = ImageDraw.Draw(gradient)
        for x in range(filled):
            gradient_draw.line((x, 0, x, large.height), fill=_gradient(x / max(large.width - 1, 1)))
        mask = Image.new('L', (filled, large.height), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, filled - 1, large.height - 1), radius=radius, fill=255)
        large.paste(gradient, (0, 0), mask)
    return large.resize((bar.width, bar.height), Image.LANCZOS)


def splash_frame(phase_index_value: int = 0, font_directory: str = DEFAULT_FONT_DIRECTORY) -> Image.Image:
    """The whole boot screen: the brand strip, the spray and the name. Phase 0 is what the boot loader shows."""
    width, height = SPLASH_SIZE
    large = Image.new('RGB', (width * SUPERSAMPLE, height * SUPERSAMPLE), theme.SURFACE)
    draw = ImageDraw.Draw(large)
    strip = theme.BRAND_STRIP_HEIGHT * SUPERSAMPLE
    for x in range(large.width):
        draw.line((x, 0, x, strip - 1), fill=_gradient(x / (large.width - 1)))
    font = ImageFont.truetype(f'{font_directory}/{BOLD_FONT_FILE}', SPLASH_WORD_PIXELS * SUPERSAMPLE)
    draw.text((SPLASH_WORD_CENTRE[0] * SUPERSAMPLE, SPLASH_WORD_CENTRE[1] * SUPERSAMPLE), WORDMARK, font=font,
              fill=theme.TEXT, anchor='mm')
    frame = large.resize((width, height), Image.LANCZOS)
    frame.paste(splash_spray_crop(phase_index_value), (SPLASH_SPRAY.x, SPLASH_SPRAY.y))
    frame.paste(progress_bar(0.0), (SPLASH_PROGRESS.x, SPLASH_PROGRESS.y))
    return frame
