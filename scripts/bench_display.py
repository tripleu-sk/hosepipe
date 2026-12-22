#!/usr/bin/env python3
"""Display speed test: can Python + Pillow redraw the Hosepipe UI fast enough on this device?

Run it with no arguments. It draws realistic screens (photo tiles, lists, chart, keyboard),
times every step, prints a short plain-language verdict, a detailed table and one RESULT line,
and saves the same report to `<YYYYMMDD-HHMM>-bench-display.txt` in the current directory.

On a writable /dev/fb0 it really shows the scrolling frames and ends with a black screen. Anywhere
else it writes to a buffer in memory and says that the numbers are for comparison only.
"""
from __future__ import annotations

import dataclasses
import json
import os
import platform
import random
import resource
import signal
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path

SCRIPT_DIRECTORY = Path(__file__).resolve().parent
# On the repository the package lives in ../service; on the device it is copied next to the script.
for _candidate in (SCRIPT_DIRECTORY.parent / 'service', SCRIPT_DIRECTORY):
    if (_candidate / 'hosepipe').is_dir():
        sys.path.insert(0, str(_candidate))

try:
    from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps
    from PIL import __version__ as PILLOW_VERSION
except ImportError:
    raise SystemExit('Pillow is missing: install it with "apt install python3-pil".')

try:
    from hosepipe.display.framebuffer import PixelFormat, encode_frame, read_pixel_format
except ImportError:
    raise SystemExit('The hosepipe package was not found next to this script or in ../service.')

# --- screen layout (480x272 LCD, matches the approved UI prototype) ---
SCREEN_SIZE = (480, 272)
RAIL_WIDTH = 64
HEADER_HEIGHT = 32
TILE_SIZE = (98, 112)
PHOTO_SIZE = (196, 224)  # twice the tile size, like a real camera photo scaled down
PHOTO_COUNT = 12
TILE_COLUMNS = 4
TILE_GAP = 6
RAIL_ICON_COUNT = 5
LIST_ROW_COUNT = 6
LIST_ROW_HEIGHT = 38
CHART_BAR_COUNT = 14
KEYBOARD_ROWS = ('QWERTYUIOP', 'ASDFGHJKL', 'ZXCVBNM', ' .-_@')
KEY_SIZE = (40, 40)
KEYBOARD_TOP = HEADER_HEIGHT + 20
DIRTY_ROW_RANGE = (100, 140)  # a typical changed strip: a progress bar or one list row
BACKGROUND = (15, 14, 16)
CARD = (26, 25, 28)
ACCENT = (0, 173, 238)
TEXT_COLOR = (230, 230, 232)
THUMBNAIL_RESAMPLING = Image.Resampling.BILINEAR

# --- measurement rules ---
FRAME_TARGET = 30
SECONDS_CAP = 3.0
FRAME_FLOOR = 10  # even a very slow device gets this many samples
SCROLL_POSITIONS = 60
LABEL_COUNT = 40
LABEL_SIZES = (12, 14, 17)
FONT_PATH = Path('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf')
FRAMEBUFFER_PATH = '/dev/fb0'
MILLISECONDS = 1000.0
PERCENTILE = 95

# --- verdict thresholds for one scrolling frame (compose + encode + write), median ---
SMOOTH_MAX_MS = 50.0
ACCEPTABLE_MAX_MS = 100.0
VERDICT_SMOOTH = 'smooth (20+ frames per second)'
VERDICT_ACCEPTABLE = 'acceptable (10+ fps)'
VERDICT_TOO_SLOW = 'too slow: use another drawing library'

PIXEL_FORMAT_32_BIT = PixelFormat(
    width=SCREEN_SIZE[0], height=SCREEN_SIZE[1], bits_per_pixel=32, line_length_bytes=SCREEN_SIZE[0] * 4,
    red_offset=16, red_length=8, green_offset=8, green_length=8, blue_offset=0, blue_length=8)
PIXEL_FORMAT_16_BIT = PixelFormat(
    width=SCREEN_SIZE[0], height=SCREEN_SIZE[1], bits_per_pixel=16, line_length_bytes=SCREEN_SIZE[0] * 2,
    red_offset=11, red_length=5, green_offset=5, green_length=6, blue_offset=0, blue_length=5)


@dataclasses.dataclass(frozen=True)
class Limits:
    frame_target: int = FRAME_TARGET
    seconds_cap: float = SECONDS_CAP
    frame_floor: int = FRAME_FLOOR
    scroll_positions: int = SCROLL_POSITIONS
    label_count: int = LABEL_COUNT


FAST_LIMITS = Limits(frame_target=3, seconds_cap=1.0, frame_floor=3, scroll_positions=6, label_count=4)


@dataclasses.dataclass(frozen=True)
class Timing:
    median_ms: float
    p95_ms: float
    worst_ms: float
    frames: int


def summarize(samples_seconds: list[float]) -> Timing:
    milliseconds = sorted(sample * MILLISECONDS for sample in samples_seconds)
    p95_index = min(len(milliseconds) - 1, int(len(milliseconds) * PERCENTILE / 100))
    return Timing(statistics.median(milliseconds), milliseconds[p95_index], milliseconds[-1], len(milliseconds))


def measure(action, limits: Limits, frame_target: int | None = None) -> Timing:
    """Run `action(frame_index)` until the frame target or the time cap; time every call."""
    target = frame_target or limits.frame_target
    samples: list[float] = []
    started = time.perf_counter()
    while len(samples) < limits.frame_floor or (
            len(samples) < target and time.perf_counter() - started < limits.seconds_cap):
        before = time.perf_counter()
        action(len(samples))
        samples.append(time.perf_counter() - before)
    return summarize(samples)


# ---------------------------------------------------------------- display sink

class DisplaySink:
    """Either the real framebuffer or a memory buffer with the same write interface."""

    def __init__(self, path: str = FRAMEBUFFER_PATH, force_memory: bool = False):
        self._file_descriptor = None
        self.pixel_formats = [PIXEL_FORMAT_32_BIT, PIXEL_FORMAT_16_BIT]
        self.is_real = False
        if not force_memory:
            self._try_open(path)
        self.pixel_format = self.pixel_formats[0]
        self._memory = bytearray(SCREEN_SIZE[0] * SCREEN_SIZE[1] * 4)

    def _try_open(self, path: str) -> None:
        try:
            descriptor = os.open(path, os.O_RDWR)
        except OSError:
            return
        try:
            real_format = read_pixel_format(descriptor)
        except (OSError, ValueError, ImportError):
            os.close(descriptor)
            return
        self._file_descriptor = descriptor
        self.pixel_formats = [real_format]
        self.is_real = True

    def write_at(self, data: bytes, offset: int = 0) -> None:
        if self._file_descriptor is None:
            self._memory[offset:offset + len(data)] = data
            return
        written = os.pwrite(self._file_descriptor, data, offset)
        if written != len(data):
            raise OSError(f'short framebuffer write: {written} of {len(data)} bytes')

    def show(self, image: Image.Image) -> None:
        self.write_at(encode_frame(image, self.pixel_format))

    def show_black(self) -> None:
        self.show(Image.new('RGB', SCREEN_SIZE, (0, 0, 0)))

    def close(self) -> None:
        if self._file_descriptor is not None:
            os.close(self._file_descriptor)
            self._file_descriptor = None


# ---------------------------------------------------------------- fonts and assets

def load_font(size: int):
    if FONT_PATH.exists():
        return ImageFont.truetype(str(FONT_PATH), size)
    return ImageFont.load_default(size)


def font_description() -> str:
    return str(FONT_PATH) if FONT_PATH.exists() else "Pillow's default font (DejaVu Sans not found)"


def make_photo(index: int) -> Image.Image:
    """A procedural 'photo': colored gradient, shapes and noise so resizing has real detail to chew."""
    generator = random.Random(index)
    gradient = Image.linear_gradient('L').resize(PHOTO_SIZE)
    low = tuple(generator.randrange(20, 120) for _ in range(3))
    high = tuple(generator.randrange(120, 255) for _ in range(3))
    photo = ImageOps.colorize(gradient, low, high)
    draw = ImageDraw.Draw(photo)
    for _ in range(14):
        x, y = generator.randrange(PHOTO_SIZE[0]), generator.randrange(PHOTO_SIZE[1])
        radius = generator.randrange(8, 50)
        color = tuple(generator.randrange(256) for _ in range(3))
        draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=color)
    noise = Image.effect_noise(PHOTO_SIZE, 40).convert('RGB')
    return ImageChops.blend(photo, noise, 0.25)


@dataclasses.dataclass
class Scene:
    photos: list
    thumbnails: list
    caption_shade: Image.Image  # dark gradient strip under captions
    fonts: dict

    @classmethod
    def build(cls) -> 'Scene':
        photos = [make_photo(index) for index in range(PHOTO_COUNT)]
        strip = Image.linear_gradient('L').resize((TILE_SIZE[0], 36)).point(lambda value: value * 220 // 255)
        return cls(photos, [scale_photo(photo) for photo in photos], strip,
                   {size: load_font(size) for size in LABEL_SIZES})


def scale_photo(photo: Image.Image) -> Image.Image:
    return photo.resize(TILE_SIZE, THUMBNAIL_RESAMPLING)


# ---------------------------------------------------------------- drawing the screens

def draw_rail(canvas: Image.Image, scene: Scene) -> None:
    draw = ImageDraw.Draw(canvas)
    draw.rectangle((0, 0, RAIL_WIDTH - 1, SCREEN_SIZE[1]), fill=CARD)
    step = SCREEN_SIZE[1] // RAIL_ICON_COUNT
    for index in range(RAIL_ICON_COUNT):
        top = index * step
        color = ACCENT if index == 0 else (120, 120, 126)
        center = (RAIL_WIDTH // 2, top + 20)
        if index % 3 == 0:
            draw.ellipse((center[0] - 11, center[1] - 11, center[0] + 11, center[1] + 11), outline=color, width=3)
        elif index % 3 == 1:
            draw.rectangle((center[0] - 11, center[1] - 11, center[0] + 11, center[1] + 11), outline=color, width=3)
        else:
            draw.polygon([(center[0], center[1] - 12), (center[0] + 12, center[1] + 10),
                          (center[0] - 12, center[1] + 10)], outline=color)
        draw.text((RAIL_WIDTH // 2, top + 42), f'Menu {index + 1}', font=scene.fonts[12], fill=color, anchor='mm')


def draw_header(canvas: Image.Image, scene: Scene, title: str) -> None:
    draw = ImageDraw.Draw(canvas)
    draw.rectangle((RAIL_WIDTH, 0, SCREEN_SIZE[0], HEADER_HEIGHT - 1), fill=BACKGROUND)
    draw.text((RAIL_WIDTH + 12, HEADER_HEIGHT // 2), title, font=scene.fonts[17], fill=TEXT_COLOR, anchor='lm')


def new_screen(scene: Scene, title: str) -> Image.Image:
    canvas = Image.new('RGB', SCREEN_SIZE, BACKGROUND)
    draw_rail(canvas, scene)
    draw_header(canvas, scene, title)
    return canvas


def tile_origin(index: int) -> tuple[int, int]:
    row, column = divmod(index, TILE_COLUMNS)
    return (TILE_GAP + column * (TILE_SIZE[0] + TILE_GAP), TILE_GAP + row * (TILE_SIZE[1] + TILE_GAP))


def draw_zone_tiles(canvas: Image.Image, scene: Scene, thumbnails: list, origin: tuple[int, int]) -> None:
    """Paste every tile with a shaded caption; `origin` is the top-left of the tile area on canvas."""
    draw = ImageDraw.Draw(canvas)
    for index, thumbnail in enumerate(thumbnails):
        x, y = tile_origin(index)
        x, y = x + origin[0], y + origin[1]
        canvas.paste(thumbnail, (x, y))
        canvas.paste((0, 0, 0), (x, y + TILE_SIZE[1] - 36), scene.caption_shade)
        draw.text((x + 6, y + TILE_SIZE[1] - 8), f'Zone {index + 1}', font=scene.fonts[14], fill=TEXT_COLOR, anchor='ls')


def grid_screen(scene: Scene, thumbnails: list) -> Image.Image:
    canvas = new_screen(scene, 'Zones')
    draw_zone_tiles(canvas, scene, thumbnails, (RAIL_WIDTH, HEADER_HEIGHT))
    return canvas


def tall_grid(scene: Scene) -> Image.Image:
    rows = -(-PHOTO_COUNT // TILE_COLUMNS)
    height = TILE_GAP + rows * (TILE_SIZE[1] + TILE_GAP)
    tall = Image.new('RGB', (SCREEN_SIZE[0] - RAIL_WIDTH, height), BACKGROUND)
    draw_zone_tiles(tall, scene, scene.thumbnails, (0, 0))
    return tall


def scroll_frame(static_layer: Image.Image, tall: Image.Image, offset: int) -> Image.Image:
    visible_height = SCREEN_SIZE[1] - HEADER_HEIGHT
    frame = static_layer.copy()
    frame.paste(tall.crop((0, offset, tall.width, offset + visible_height)), (RAIL_WIDTH, HEADER_HEIGHT))
    return frame


def list_screen(scene: Scene) -> Image.Image:
    canvas = new_screen(scene, 'Schedule')
    draw = ImageDraw.Draw(canvas)
    right = SCREEN_SIZE[0] - 8
    for index in range(LIST_ROW_COUNT):
        top = HEADER_HEIGHT + 4 + index * (LIST_ROW_HEIGHT + 4)
        draw.rounded_rectangle((RAIL_WIDTH + 8, top, right, top + LIST_ROW_HEIGHT), radius=6, fill=CARD)
        draw.text((RAIL_WIDTH + 18, top + 12), f'Lawn front, zone {index + 1}', font=scene.fonts[14], fill=TEXT_COLOR)
        draw.text((RAIL_WIDTH + 18, top + 27), 'Mon Wed Fri  06:30  12 min', font=scene.fonts[12], fill=(150, 150, 156))
        draw.rounded_rectangle((right - 72, top + 6, right - 8, top + LIST_ROW_HEIGHT - 6), radius=6, fill=ACCENT)
        draw.text((right - 40, top + LIST_ROW_HEIGHT // 2), 'Edit', font=scene.fonts[14], fill=BACKGROUND, anchor='mm')
    return canvas


def chart_screen(scene: Scene) -> Image.Image:
    canvas = new_screen(scene, 'Water used')
    draw = ImageDraw.Draw(canvas)
    left, bottom, top, right = RAIL_WIDTH + 30, SCREEN_SIZE[1] - 28, HEADER_HEIGHT + 16, SCREEN_SIZE[0] - 12
    for line in range(5):
        y = bottom - line * (bottom - top) // 4
        draw.line((left, y, right, y), fill=CARD)
        draw.text((left - 6, y), str(line * 25), font=scene.fonts[12], fill=(150, 150, 156), anchor='rm')
    slot = (right - left) // CHART_BAR_COUNT
    for index in range(CHART_BAR_COUNT):
        height = (bottom - top) * (20 + (index * 37) % 75) // 100
        x = left + index * slot + 4
        draw.rectangle((x, bottom - height, x + slot - 8, bottom), fill=ACCENT)
        draw.text((x + slot // 2 - 4, bottom + 10), str(index + 1), font=scene.fonts[12], fill=(150, 150, 156), anchor='mm')
    return canvas


def key_rectangles() -> list[tuple[str, tuple[int, int, int, int]]]:
    keys = []
    for row_index, row in enumerate(KEYBOARD_ROWS):
        row_left = RAIL_WIDTH + (SCREEN_SIZE[0] - RAIL_WIDTH - len(row) * (KEY_SIZE[0] + 2)) // 2
        for column, letter in enumerate(row):
            x, y = row_left + column * (KEY_SIZE[0] + 2), KEYBOARD_TOP + row_index * (KEY_SIZE[1] + 2)
            keys.append((letter, (x, y, x + KEY_SIZE[0], y + KEY_SIZE[1])))
    return keys


def draw_key(canvas: Image.Image, scene: Scene, letter: str, rectangle, highlighted: bool) -> None:
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle(rectangle, radius=5, fill=ACCENT if highlighted else CARD)
    center = ((rectangle[0] + rectangle[2]) // 2, (rectangle[1] + rectangle[3]) // 2)
    draw.text(center, letter, font=scene.fonts[17], fill=BACKGROUND if highlighted else TEXT_COLOR, anchor='mm')


def keyboard_screen(scene: Scene, highlighted_index: int) -> Image.Image:
    canvas = new_screen(scene, 'Name')
    for index, (letter, rectangle) in enumerate(key_rectangles()):
        draw_key(canvas, scene, letter, rectangle, index == highlighted_index)
    return canvas


# ---------------------------------------------------------------- measurements

def measure_screens(scene: Scene, limits: Limits) -> dict[str, Timing]:
    results = {
        'grid_full_cached': measure(lambda _: grid_screen(scene, scene.thumbnails), limits),
        'grid_full_rescaled': measure(lambda _: grid_screen(scene, [scale_photo(p) for p in scene.photos]), limits),
        'list_full': measure(lambda _: list_screen(scene), limits),
        'chart_full': measure(lambda _: chart_screen(scene), limits),
    }
    keys = key_rectangles()
    results['keyboard_full'] = measure(lambda index: keyboard_screen(scene, index % len(keys)), limits)
    canvas = keyboard_screen(scene, 0)

    def redraw_one_key(index: int) -> None:
        letter, rectangle = keys[index % len(keys)]
        draw_key(canvas, scene, letter, rectangle, True)

    results['keyboard_partial'] = measure(redraw_one_key, limits)
    return results


def measure_scroll(scene: Scene, sink: DisplaySink, limits: Limits) -> dict[str, Timing]:
    """Scroll with a pre-rendered tall grid; the person sees these frames on a real display."""
    tall = tall_grid(scene)
    static_layer = new_screen(scene, 'Zones')
    maximum_offset = tall.height - (SCREEN_SIZE[1] - HEADER_HEIGHT)
    offsets = [round(maximum_offset * step / (limits.scroll_positions - 1)) for step in range(limits.scroll_positions)]
    compose_seconds, total_seconds = [], []

    def one_frame(index: int) -> None:
        started = time.perf_counter()
        frame = scroll_frame(static_layer, tall, offsets[index % len(offsets)])
        composed = time.perf_counter()
        sink.show(frame)
        compose_seconds.append(composed - started)
        total_seconds.append(time.perf_counter() - started)

    measure(one_frame, limits, frame_target=limits.scroll_positions)
    return {'scroll_compose': summarize(compose_seconds), 'scroll_total': summarize(total_seconds)}


def measure_encoding_and_writing(sink: DisplaySink, limits: Limits) -> dict[str, Timing]:
    frame = Image.new('RGB', SCREEN_SIZE, ACCENT)
    results = {}
    for pixel_format in sink.pixel_formats:
        label = f'{pixel_format.bits_per_pixel}bit'
        encoded = encode_frame(frame, pixel_format)
        results[f'encode_{label}'] = measure(lambda _: encode_frame(frame, pixel_format), limits)
        saved_format, sink.pixel_format = sink.pixel_format, pixel_format
        try:
            results[f'write_{label}'] = measure(lambda _: sink.write_at(encoded), limits)
            results.update(measure_partial_write(sink, frame, limits, label))
        finally:
            sink.pixel_format = saved_format
    return results


def measure_partial_write(sink: DisplaySink, frame: Image.Image, limits: Limits, label: str) -> dict[str, Timing]:
    pixel_format = sink.pixel_format
    first_row, last_row = DIRTY_ROW_RANGE
    strip_format = dataclasses.replace(pixel_format, height=last_row - first_row)
    offset = first_row * pixel_format.line_length_bytes

    def partial(_: int) -> None:
        strip = frame.crop((0, first_row, SCREEN_SIZE[0], last_row))
        sink.write_at(encode_frame(strip, strip_format), offset)

    return {f'full_encode_write_{label}': measure(lambda _: sink.write_at(encode_frame(frame, pixel_format)), limits),
            f'partial_encode_write_{label}': measure(partial, limits)}


def measure_text(scene: Scene, limits: Limits) -> dict[str, Timing]:
    canvas = Image.new('RGB', SCREEN_SIZE, BACKGROUND)
    draw = ImageDraw.Draw(canvas)
    results = {}
    for size in LABEL_SIZES:
        def labels(font) -> None:
            for index in range(limits.label_count):
                draw.text((8, 8 + (index % 20) * 12), f'Label {index} Zone', font=font, fill=TEXT_COLOR)

        results[f'text_first_use_{size}px'] = measure(lambda _: labels(load_font(size)), limits)
        cached_font = scene.fonts[size]
        results[f'text_cached_{size}px'] = measure(lambda _: labels(cached_font), limits)
    return results


# ---------------------------------------------------------------- system facts

def cpu_model() -> str:
    try:
        for line in Path('/proc/cpuinfo').read_text().splitlines():
            if line.lower().startswith(('model name', 'hardware')):
                return line.split(':', 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or 'unknown'


def peak_memory_megabytes() -> float:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    bytes_per_unit = 1 if sys.platform == 'darwin' else 1024  # macOS reports bytes, Linux kilobytes
    return round(peak * bytes_per_unit / (1024 * 1024), 1)


def load_average() -> list[float]:
    try:
        return [round(value, 2) for value in os.getloadavg()]
    except OSError:
        return []


# ---------------------------------------------------------------- report

def verdict_for(median_ms: float) -> tuple[str, str]:
    if median_ms <= SMOOTH_MAX_MS:
        return VERDICT_SMOOTH, 'Scrolling the photos will feel fluid under a finger.'
    if median_ms <= ACCEPTABLE_MAX_MS:
        return VERDICT_ACCEPTABLE, 'Scrolling works but is slightly choppy.'
    return VERDICT_TOO_SLOW, 'Scrolling the photos would feel sluggish.'


def verdict_lines(timings: dict[str, Timing], is_real_display: bool) -> list[str]:
    median_ms = timings['scroll_total'].median_ms
    label, meaning = verdict_for(median_ms)
    ratio = timings['grid_full_rescaled'].median_ms / max(timings['grid_full_cached'].median_ms, 1e-9)
    where = ('Tested on the real display.' if is_real_display
             else 'This is not the real display: numbers are for comparison only.')
    return [
        f'VERDICT: {label}',
        f'One scrolling picture takes {median_ms:.1f} ms ({MILLISECONDS / max(median_ms, 1e-9):.0f} pictures per second).',
        meaning,
        f'Keeping ready-made small photos in memory makes a full redraw {ratio:.1f} times faster.',
        where,
    ]


def table_lines(timings: dict[str, Timing]) -> list[str]:
    lines = [f'{"measurement":<36}{"median ms":>11}{"p95 ms":>10}{"worst ms":>10}{"frames":>8}']
    lines += [f'{name:<36}{t.median_ms:>11.2f}{t.p95_ms:>10.2f}{t.worst_ms:>10.2f}{t.frames:>8}'
              for name, t in timings.items()]
    return lines


def report_file_name(now: datetime) -> str:
    return f'{now:%Y%m%d-%H%M}-bench-display.txt'


def result_line(timings: dict[str, Timing], system: dict) -> str:
    payload = {
        'verdict': verdict_for(timings['scroll_total'].median_ms)[0],
        'system': system,
        'timings_ms': {name: {'median': round(t.median_ms, 2), 'p95': round(t.p95_ms, 2),
                              'worst': round(t.worst_ms, 2)} for name, t in timings.items()},
    }
    return 'RESULT ' + json.dumps(payload, separators=(',', ':'))


def system_facts(sink: DisplaySink, load_before: list[float]) -> dict:
    return {
        'display': 'real framebuffer' if sink.is_real else 'memory buffer (not the real display)',
        'pixel_format_for_scroll': f'{sink.pixel_format.bits_per_pixel}bit',
        'python': platform.python_version(), 'pillow': PILLOW_VERSION, 'cpu': cpu_model(),
        'font': font_description(), 'load_before': load_before, 'load_after': load_average(),
        'peak_memory_mb': peak_memory_megabytes(),
    }


def run_benchmark(sink: DisplaySink, limits: Limits) -> tuple[dict[str, Timing], dict]:
    load_before = load_average()
    scene = Scene.build()
    timings: dict[str, Timing] = {}
    timings.update(measure_screens(scene, limits))
    timings.update(measure_scroll(scene, sink, limits))
    timings.update(measure_encoding_and_writing(sink, limits))
    timings.update(measure_text(scene, limits))
    return timings, system_facts(sink, load_before)


def build_report(timings: dict[str, Timing], system: dict, is_real_display: bool) -> str:
    facts = [f'{key}: {value}' for key, value in system.items()]
    sections = [verdict_lines(timings, is_real_display), table_lines(timings), facts,
                [result_line(timings, system)]]
    return '\n\n'.join('\n'.join(section) for section in sections) + '\n'


def main() -> int:
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))  # so `timeout` and ssh drops still restore the screen
    sink = DisplaySink()
    print('Display speed test running, about one minute. Please do not touch the screen.', flush=True)
    try:
        timings, system = run_benchmark(sink, Limits())
        report = build_report(timings, system, sink.is_real)
    finally:
        try:
            sink.show_black()
        finally:
            sink.close()
    path = Path(report_file_name(datetime.now()))
    path.write_text(report)
    print(report)
    print(f'Report saved to: {path.resolve()}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
