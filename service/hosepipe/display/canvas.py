"""The drawing layer of the display: antialiased shapes, text and photos on one RGB image.

It knows nothing about irrigation; screens call it with rectangles and theme colours. Shapes are drawn at
SUPERSAMPLE times the size in a scratch image the size of the shape only (a full-frame scratch per button would be
far too slow on the device) and shrunk back, so corners and arcs are smooth.
"""
from __future__ import annotations

import enum
import math
import os
import re
import unicodedata
from collections import OrderedDict
from contextlib import contextmanager
from functools import lru_cache
from typing import Callable, Iterator

from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFont

from hosepipe.display.theme import SCREEN_HEIGHT, SCREEN_WIDTH, Colour
from hosepipe.display.ui import Rect

DEFAULT_FONT_DIRECTORY = '/usr/share/fonts/truetype/dejavu'  # Debian's fonts-dejavu-core
REGULAR_FONT_FILE = 'DejaVuSans.ttf'
BOLD_FONT_FILE = 'DejaVuSans-Bold.ttf'

SUPERSAMPLE = 4
REQUIRED_FONT_SIZE = 12  # any size: loading the file is the check
LINE_HEIGHT_FACTOR = 1.3
ELLIPSIS = '…'
OPAQUE = 255
MASK_LEVELS = 256  # the values of an 8-bit mask pixel
CHANNEL_COUNT = 4
CACHE_CAPACITY = 32
# A frame shows some forty strings and nearly all of them again in the next frame; the clock, the countdowns and
# scrolling add new ones, and the bounds keep those from piling up.
TEXT_CACHE_CAPACITY = 256
MEASURE_CACHE_CAPACITY = 1024
# A progress bar that grows by a pixel makes a new mask size; without the bound they add up for ever.
MASK_CACHE_CAPACITY = 256

# Pillow's layout engine raises on a newline, and a tab or other control character has no glyph worth drawing.
_CONTROL_CHARACTERS = re.compile('[\x00-\x1f\x7f]')


class FontsMissingError(Exception):
    """The DejaVu font files are not where they should be; there is deliberately no fallback to a bitmap font."""


class Weight(enum.Enum):
    REGULAR = 'regular'
    BOLD = 'bold'


class Align(enum.Enum):
    LEFT = 'left'
    CENTRE = 'centre'
    RIGHT = 'right'


_FONT_FILES = {Weight.REGULAR: REGULAR_FONT_FILE, Weight.BOLD: BOLD_FONT_FILE}


def _printable(text: str) -> str:
    return _CONTROL_CHARACTERS.sub(' ', text)


class _LeastRecentlyUsedCache:
    def __init__(self, capacity: int = CACHE_CAPACITY) -> None:
        self._capacity = capacity
        self._entries: OrderedDict[tuple, object] = OrderedDict()

    def __len__(self) -> int:
        return len(self._entries)

    def get(self, key: tuple) -> object | None:
        if key not in self._entries:
            return None
        self._entries.move_to_end(key)
        return self._entries[key]

    def put(self, key: tuple, value: object) -> None:
        self._entries[key] = value
        self._entries.move_to_end(key)
        while len(self._entries) > self._capacity:
            self._entries.popitem(last=False)


def _rgb(colour: Colour) -> tuple[int, int, int]:
    return colour[0], colour[1], colour[2]


def _alpha(colour: Colour) -> int:
    return colour[3] if len(colour) == CHANNEL_COUNT else OPAQUE


def _rgba(colour: Colour) -> tuple[int, int, int, int]:
    return colour[0], colour[1], colour[2], _alpha(colour)


@lru_cache(maxsize=MASK_LEVELS)
def _alpha_table(alpha: int) -> list[int]:
    return [value * alpha // OPAQUE for value in range(MASK_LEVELS)]


def _scaled(mask: Image.Image, alpha: int) -> Image.Image:
    if alpha >= OPAQUE:
        return mask
    # A ready table: given a function, Pillow calls it from Python for each of the 256 levels on every call.
    return mask.point(_alpha_table(alpha))


# What a clip that lies wholly outside the canvas or its parent clip becomes: nothing may be drawn.
EMPTY_CLIP = Rect(0, 0, 0, 0)


class Canvas:
    def __init__(self, width: int = SCREEN_WIDTH, height: int = SCREEN_HEIGHT,
                 font_directory: str | None = None) -> None:
        self._image = Image.new('RGB', (width, height))
        self._font_directory = DEFAULT_FONT_DIRECTORY if font_directory is None else font_directory
        self._fonts: dict[tuple[Weight, int], ImageFont.FreeTypeFont] = {}
        self._masks = _LeastRecentlyUsedCache(MASK_CACHE_CAPACITY)
        self._gradients = _LeastRecentlyUsedCache()
        self._photos = _LeastRecentlyUsedCache()
        self._text_masks = _LeastRecentlyUsedCache(TEXT_CACHE_CAPACITY)
        self._text_widths = _LeastRecentlyUsedCache(MEASURE_CACHE_CAPACITY)
        self._fitted_texts = _LeastRecentlyUsedCache(MEASURE_CACHE_CAPACITY)
        self._regions = _LeastRecentlyUsedCache()
        self._clips: list[Rect] = []

    @property
    def image(self) -> Image.Image:
        return self._image

    # ---- compositing -------------------------------------------------------------------------------------------

    def _paint(self, colour: Colour, x: int, y: int, mask: Image.Image) -> None:
        """Blend `colour` through `mask` (L) with its top-left corner at x, y; parts off the canvas are dropped."""
        self._image.paste(_rgb(colour), (x, y), _scaled(mask, _alpha(colour)))

    def _paint_shape(self, colour: Colour, left: float, top: float, right: float, bottom: float,
                     draw: Callable[[ImageDraw.ImageDraw, float, float], None]) -> None:
        """Draw a shape given in canvas coordinates through a supersampled scratch mask of its bounding box.

        `draw(drawer, origin_x, origin_y)` gets the scratch's drawer and its origin in canvas pixels."""
        origin_x = math.floor(left)
        origin_y = math.floor(top)
        width = math.ceil(right) - origin_x
        height = math.ceil(bottom) - origin_y
        if width <= 0 or height <= 0:
            return
        scratch = Image.new('L', (width * SUPERSAMPLE, height * SUPERSAMPLE), 0)
        draw(ImageDraw.Draw(scratch), origin_x, origin_y)
        self._paint(colour, origin_x, origin_y, scratch.resize((width, height), Image.BOX))

    def _rounded_mask(self, width: int, height: int, radius: int, alpha: int = OPAQUE) -> Image.Image:
        if width <= 0 or height <= 0:
            return Image.new('L', (max(width, 0), max(height, 0)), 0)
        radius = max(0, min(radius, width // 2, height // 2))
        key = ('rounded', width, height, radius)
        mask = self._masks.get(key)
        if mask is None:
            if radius == 0:
                mask = Image.new('L', (width, height), OPAQUE)
            else:
                scratch = Image.new('L', (width * SUPERSAMPLE, height * SUPERSAMPLE), 0)
                ImageDraw.Draw(scratch).rounded_rectangle(
                    (0, 0, width * SUPERSAMPLE - 1, height * SUPERSAMPLE - 1), radius * SUPERSAMPLE, fill=OPAQUE)
                mask = scratch.resize((width, height), Image.BOX)
            self._masks.put(key, mask)
        return self._at_alpha(key, mask, alpha)

    def _ring_mask(self, width: int, height: int, radius: int, outline_width: int,
                   alpha: int = OPAQUE) -> Image.Image:
        key = ('ring', width, height, radius, outline_width)
        mask = self._masks.get(key)
        if mask is None:
            outer = self._rounded_mask(width, height, radius)
            inner = Image.new('L', (width, height), 0)
            inner.paste(self._rounded_mask(width - 2 * outline_width, height - 2 * outline_width,
                                           radius - outline_width), (outline_width, outline_width))
            mask = ImageChops.subtract(outer, inner)
            self._masks.put(key, mask)
        return self._at_alpha(key, mask, alpha)

    def _at_alpha(self, key: tuple, mask: Image.Image, alpha: int) -> Image.Image:
        """`mask` (cached under `key`) scaled to `alpha`, cached as well: translucent borders and badges come back
        in every frame, and scaling a card-sized mask each time cost more than drawing it."""
        if alpha >= OPAQUE:
            return mask
        scaled_key = (*key, alpha)
        scaled = self._masks.get(scaled_key)
        if scaled is None:
            scaled = _scaled(mask, alpha)
            self._masks.put(scaled_key, scaled)
        return scaled

    # ---- shapes ------------------------------------------------------------------------------------------------

    def fill(self, colour: Colour) -> None:
        self.rectangle(Rect(0, 0, self._image.width, self._image.height), colour)

    def rectangle(self, rect: Rect, colour: Colour) -> None:
        if rect.width <= 0 or rect.height <= 0:
            return
        alpha = _alpha(colour)
        if alpha >= OPAQUE:  # a plain fill: no mask to build and blend through (the background is a full frame)
            self._image.paste(_rgb(colour), (rect.x, rect.y, rect.right, rect.bottom))
            return
        # A uniform mask of the colour's alpha is what scaling an opaque one gives, without building and scaling it.
        self._image.paste(_rgb(colour), (rect.x, rect.y), Image.new('L', (rect.width, rect.height), alpha))

    def rounded(self, rect: Rect, radius: int, fill: Colour | None = None, outline: Colour | None = None,
                outline_width: int = 1) -> None:
        if rect.width <= 0 or rect.height <= 0:
            return
        if fill is not None:
            self._image.paste(_rgb(fill), (rect.x, rect.y),
                              self._rounded_mask(rect.width, rect.height, radius, _alpha(fill)))
        if outline is not None:
            self._image.paste(_rgb(outline), (rect.x, rect.y),
                              self._ring_mask(rect.width, rect.height, radius, outline_width, _alpha(outline)))

    def circle(self, centre_x: float, centre_y: float, radius: float, colour: Colour) -> None:
        def draw(drawer: ImageDraw.ImageDraw, origin_x: int, origin_y: int) -> None:
            x = (centre_x - origin_x) * SUPERSAMPLE
            y = (centre_y - origin_y) * SUPERSAMPLE
            reach = radius * SUPERSAMPLE
            drawer.ellipse((x - reach, y - reach, x + reach, y + reach), fill=OPAQUE)

        self._paint_shape(colour, centre_x - radius, centre_y - radius, centre_x + radius, centre_y + radius, draw)

    def line(self, start: tuple[float, float], end: tuple[float, float], colour: Colour, width: float = 1) -> None:
        half = width / 2

        def draw(drawer: ImageDraw.ImageDraw, origin_x: int, origin_y: int) -> None:
            points = [((x - origin_x) * SUPERSAMPLE, (y - origin_y) * SUPERSAMPLE) for x, y in (start, end)]
            drawer.line(points, fill=OPAQUE, width=max(1, round(width * SUPERSAMPLE)))
            for x, y in points:  # round caps
                reach = half * SUPERSAMPLE
                drawer.ellipse((x - reach, y - reach, x + reach, y + reach), fill=OPAQUE)

        self._paint_shape(colour, min(start[0], end[0]) - half, min(start[1], end[1]) - half,
                          max(start[0], end[0]) + half, max(start[1], end[1]) + half, draw)

    def horizontal_gradient(self, rect: Rect, stops: tuple[tuple[float, Colour], ...]) -> None:
        if rect.width <= 0 or rect.height <= 0:
            return
        key = (rect.width, rect.height, stops)
        layer = self._gradients.get(key)
        if layer is None:
            layer = self._render_gradient(rect.width, rect.height, stops)
            self._gradients.put(key, layer)
        self._image.paste(layer.convert('RGB'), (rect.x, rect.y), layer.getchannel('A'))

    def _render_gradient(self, width: int, height: int, stops: tuple[tuple[float, Colour], ...]) -> Image.Image:
        row = Image.new('RGBA', (width, 1))
        row.putdata([self._gradient_colour(stops, (column + 0.5) / width) for column in range(width)])
        return row.resize((width, height), Image.NEAREST)

    @staticmethod
    def _gradient_colour(stops: tuple[tuple[float, Colour], ...], position: float) -> tuple[int, int, int, int]:
        if position <= stops[0][0]:
            return _rgba(stops[0][1])
        for (start, first), (end, second) in zip(stops, stops[1:]):
            if position <= end:
                share = (position - start) / (end - start)
                return tuple(round(a + (b - a) * share) for a, b in zip(_rgba(first), _rgba(second)))
        return _rgba(stops[-1][1])

    def vertical_fade(self, rect: Rect, colour: Colour, top_alpha: int, bottom_alpha: int) -> None:
        """The alpha of `colour` is ignored; the fade runs from `top_alpha` to `bottom_alpha`."""
        if rect.width <= 0 or rect.height <= 0:
            return
        key = ('fade', rect.width, rect.height, top_alpha, bottom_alpha)  # every zone tile has the same fade
        mask = self._masks.get(key)
        if mask is None:
            column = Image.new('L', (1, rect.height))
            column.putdata([round(top_alpha + (bottom_alpha - top_alpha) * (row + 0.5) / rect.height)
                            for row in range(rect.height)])
            mask = column.resize((rect.width, rect.height), Image.NEAREST)
            self._masks.put(key, mask)
        self._image.paste(_rgb(colour), (rect.x, rect.y), mask)

    # ---- text --------------------------------------------------------------------------------------------------

    def _font(self, weight: Weight, size: int) -> ImageFont.FreeTypeFont:
        key = (weight, size)
        if key not in self._fonts:
            path = os.path.join(self._font_directory, _FONT_FILES[weight])
            if not os.path.isfile(path):
                raise FontsMissingError(f'font file not found: {path}')
            self._fonts[key] = ImageFont.truetype(path, size)
        return self._fonts[key]

    def require_fonts(self) -> None:
        """Loads both weights now, so missing fonts fail at start-up instead of at the first frame."""
        self._font(Weight.REGULAR, REQUIRED_FONT_SIZE)
        self._font(Weight.BOLD, REQUIRED_FONT_SIZE)

    def line_height(self, size: int) -> int:
        return round(size * LINE_HEIGHT_FACTOR)

    def text_width(self, text: str, size: int, weight: Weight = Weight.REGULAR) -> int:
        key = (text, size, weight)
        width = self._text_widths.get(key)
        if width is None:
            width = round(self._font(weight, size).getlength(_printable(text)))
            self._text_widths.put(key, width)
        return width

    def text(self, x: int, y: int, text: str, size: int, colour: Colour, weight: Weight = Weight.REGULAR,
             align: Align = Align.LEFT) -> int:
        text = _printable(text)
        width = self.text_width(text, size, weight)
        left = {Align.LEFT: x, Align.CENTRE: x - width // 2, Align.RIGHT: x - width}[align]
        mask, offset_x, offset_y = self._text_mask(text, size, weight, width)
        self._paint(colour, left + offset_x, y + offset_y, mask)
        return width

    def _text_mask(self, text: str, size: int, weight: Weight, width: int) -> tuple[Image.Image, int, int]:
        """The coverage of `text`, cropped to its ink, and where the crop lies from the line box's top left.

        Rendering is the costly part, hence the cache; the crop keeps the paste to the pixels that change."""
        key = (text, size, weight)
        entry = self._text_masks.get(key)
        if entry is not None:
            return entry
        margin = size  # room for glyphs that overhang the advance width
        font = self._font(weight, size)
        box_height = self.line_height(size)
        ascent, descent = font.getmetrics()
        # Position by font metrics, not by the glyphs drawn, so a line does not jump between 'aaa' and 'Ág'.
        baseline = (box_height - (ascent + descent)) / 2 + ascent
        scratch = Image.new('L', (width + 2 * margin, box_height + 2 * margin), 0)
        ImageDraw.Draw(scratch).text((margin, margin + baseline), text, font=font, fill=OPAQUE, anchor='ls')
        left, top, right, bottom = scratch.getbbox() or (margin, margin, margin, margin)  # None: nothing to draw
        entry = (scratch.crop((left, top, right, bottom)), left - margin, top - margin)
        self._text_masks.put(key, entry)
        return entry

    def fitted(self, text: str, size: int, max_width: int, weight: Weight = Weight.REGULAR) -> str:
        key = (text, size, max_width, weight)
        shown = self._fitted_texts.get(key)
        if shown is None:
            shown = self._fit(_printable(text), size, max_width, weight)
            self._fitted_texts.put(key, shown)
        return shown

    def _fit(self, text: str, size: int, max_width: int, weight: Weight) -> str:
        if self.text_width(text, size, weight) <= max_width:
            return text
        if self.text_width(ELLIPSIS, size, weight) > max_width:
            return ''
        low, high = 0, len(text)  # the longest prefix length that fits is in [low, high)
        while low < high - 1:
            middle = (low + high) // 2
            if self.text_width(self._cut(text, middle), size, weight) <= max_width:
                low = middle
            else:
                high = middle
        return self._cut(text, low)

    @staticmethod
    def _cut(text: str, length: int) -> str:
        while length < len(text) and unicodedata.combining(text[length]):  # keep a letter with its accent
            length += 1
        return text[:length].rstrip() + ELLIPSIS

    def text_in(self, rect: Rect, text: str, size: int, colour: Colour, weight: Weight = Weight.REGULAR,
                align: Align = Align.CENTRE) -> None:
        text = _printable(text)
        anchor_x = {Align.LEFT: rect.x, Align.CENTRE: rect.x + rect.width // 2, Align.RIGHT: rect.right}[align]
        top = rect.y + (rect.height - self.line_height(size)) // 2
        self.text(anchor_x, top, self.fitted(text, size, rect.width, weight), size, colour, weight, align)

    # ---- images ------------------------------------------------------------------------------------------------

    def draw_image(self, image: Image.Image, x: int, y: int) -> None:
        layer = image if image.mode == 'RGBA' else image.convert('RGBA')
        # Pasted as it is, the RGBA image is its own mask: no copies of its colour and alpha bands per call.
        self._image.paste(layer, (x, y), layer)

    def cover(self, image: Image.Image, rect: Rect, radius: int = 0, opacity: int = OPAQUE,
              cache_key: str | None = None) -> None:
        """Fill `rect` with `image` scaled to cover it and centre-cropped, corners rounded by `radius`.

        With a `cache_key` the scaled and cropped photo is kept per (key, size, radius) and reused; the key must
        name one image for good (an object id is no key: ids are reused after garbage collection)."""
        if rect.width <= 0 or rect.height <= 0:
            return
        cache_entry = None if cache_key is None else (cache_key, rect.width, rect.height, radius)
        photo = None if cache_entry is None else self._photos.get(cache_entry)
        if photo is None:
            photo = self._scale_and_crop(image, rect.width, rect.height)
            if cache_entry is not None:
                self._photos.put(cache_entry, photo)
        mask = self._rounded_mask(rect.width, rect.height, radius, opacity)
        self._image.paste(photo, (rect.x, rect.y), mask)

    @staticmethod
    def _scale_and_crop(image: Image.Image, width: int, height: int) -> Image.Image:
        scale = max(width / image.width, height / image.height)
        scaled_width = max(width, math.ceil(image.width * scale))
        scaled_height = max(height, math.ceil(image.height * scale))
        scaled = image.convert('RGB').resize((scaled_width, scaled_height), Image.LANCZOS)
        left = (scaled_width - width) // 2
        top = (scaled_height - height) // 2
        return scaled.crop((left, top, left + width, top + height))

    def lighten(self, rect: Rect, radius: int, amount: float) -> None:
        if rect.width <= 0 or rect.height <= 0:
            return
        region = self._image.crop((rect.x, rect.y, rect.right, rect.bottom))
        brighter = ImageEnhance.Brightness(region).enhance(amount)
        self._image.paste(brighter, (rect.x, rect.y), self._rounded_mask(rect.width, rect.height, radius))

    def copy_region(self, rect: Rect) -> Image.Image:
        """The pixels of `rect`, to put back with paste_region: press feedback undoes itself this way."""
        return self._image.crop((rect.x, rect.y, rect.right, rect.bottom))

    def paste_region(self, rect: Rect, pixels: Image.Image) -> None:
        self._image.paste(pixels, (rect.x, rect.y))

    def draw_remembered(self, key: tuple, rect: Rect, draw: Callable[[], None]) -> None:
        """Paints `rect` by calling `draw` the first time for `key` and by pasting the pixels it left afterwards.

        `draw` must cover `rect` opaquely and paint nothing outside it, so the pixels depend on `key` alone."""
        cache_key = (key, rect)
        pixels = self._regions.get(cache_key)
        if pixels is not None:
            self.paste_region(rect, pixels)
            return
        draw()
        self._regions.put(cache_key, self.copy_region(rect))

    # ---- clipping ----------------------------------------------------------------------------------------------

    @contextmanager
    def clipped(self, rect: Rect) -> Iterator[None]:
        """Whatever is drawn outside `rect` inside the context is undone afterwards (nested clips intersect).

        Restoring pixels is correct for every drawing method without each one knowing about clips."""
        canvas_rect = Rect(0, 0, self._image.width, self._image.height)
        clip = self._visible_part(rect, canvas_rect)
        # Only the strips around the clip are kept: a copy of the whole frame cost a tenth of the zones screen.
        outside = [(box, self._image.crop(box)) for box in self._strips_outside(clip)]
        self._clips.append(clip)
        try:
            yield
        finally:
            self._clips.pop()
            for (left, top, _, _), pixels in outside:
                self._image.paste(pixels, (left, top))

    def _visible_part(self, rect: Rect, canvas_rect: Rect) -> Rect:
        """`rect` limited to the enclosing clip and the canvas."""
        bounds = (self._clips[-1], canvas_rect) if self._clips else (canvas_rect,)
        visible: Rect | None = rect
        for bound in bounds:
            visible = visible.intersection(bound)
            if visible is None:
                return EMPTY_CLIP
        return visible

    def _strips_outside(self, clip: Rect) -> list[tuple[int, int, int, int]]:
        """The canvas around `clip` as non-empty (left, top, right, bottom) boxes."""
        width, height = self._image.size
        strips = (
            (0, 0, width, clip.y),
            (0, clip.bottom, width, height),
            (0, clip.y, clip.x, clip.bottom),
            (clip.right, clip.y, width, clip.bottom),
        )
        return [(left, top, right, bottom) for left, top, right, bottom in strips if right > left and bottom > top]
