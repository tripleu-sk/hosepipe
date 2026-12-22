"""Touch and bezel-key input from the Linux evdev interface, without the evdev package.

`TouchDecoder` is pure: it turns raw `struct input_event` bytes into input_events types. Only
`find_touch_device`, `open_nonblocking` and `read_available` touch the operating system.
"""
from __future__ import annotations

import os
import enum
import struct
from dataclasses import dataclass

from hosepipe.display.input_events import SCREEN_HEIGHT, SCREEN_WIDTH, InputEvent, Key, KeyPress, TouchDown, TouchMove, TouchUp

# struct input_event on 32-bit ARM: seconds, microseconds, type, code, value.
_EVENT_FORMAT = struct.Struct('<IIHHi')

EV_SYN = 0
EV_KEY = 1
EV_ABS = 3
SYN_REPORT = 0
SYN_DROPPED = 3
ABS_X = 0
ABS_Y = 1
ABS_MT_SLOT = 0x2F
ABS_MT_POSITION_X = 0x35
ABS_MT_POSITION_Y = 0x36
ABS_MT_TRACKING_ID = 0x39
BTN_TOUCH = 0x14A

KEY_DOWN = 1
# Only the first finger is tracked; one finger is enough for this display.
TRACKED_SLOT = 0

# Raw controller coordinates of the screen edges, measured under the vendor system on the
# display corners. They will be re-measured on the new system.
RAW_X_LEFT = 28
RAW_X_RIGHT = 1014
RAW_Y_TOP = 59
RAW_Y_BOTTOM = 583
# Touches this far (in screen pixels) beyond an edge are clamped; further out is not a display touch.
OVERSHOOT_TOLERANCE_PIXELS = 12


@dataclass(frozen=True)
class Calibration:
    raw_x_left: int = RAW_X_LEFT
    raw_x_right: int = RAW_X_RIGHT
    raw_y_top: int = RAW_Y_TOP
    raw_y_bottom: int = RAW_Y_BOTTOM

    def to_screen(self, raw_x: int, raw_y: int) -> tuple[int, int] | None:
        screen_x = _scale(raw_x, self.raw_x_left, self.raw_x_right, SCREEN_WIDTH)
        screen_y = _scale(raw_y, self.raw_y_top, self.raw_y_bottom, SCREEN_HEIGHT)
        if screen_x is None or screen_y is None:
            return None
        return screen_x, screen_y


def _scale(raw: int, raw_start: int, raw_end: int, size: int) -> int | None:
    position = round((raw - raw_start) * (size - 1) / (raw_end - raw_start))
    if position < -OVERSHOOT_TOLERANCE_PIXELS or position > size - 1 + OVERSHOOT_TOLERANCE_PIXELS:
        return None
    return min(max(position, 0), size - 1)


@dataclass(frozen=True)
class KeyZone:
    """A raw-coordinate rectangle (right/bottom exclusive) that acts as a bezel key."""

    raw_left: int
    raw_top: int
    raw_right: int
    raw_bottom: int
    key: Key

    def contains(self, raw_x: int, raw_y: int) -> bool:
        return self.raw_left <= raw_x < self.raw_right and self.raw_top <= raw_y < self.raw_bottom


# The board's five bezel keys are fixed points of the touch controller, right of the screen's raw range. Measured on
# the board, one tap each: help (1120, 767), zones (1184, 767), settings (1279, 767), back (1120, 672),
# home (1180, 669). The zones split the rows and columns halfway between those points.
_KEY_COLUMN_EDGES = (1060, 1152, 1232, 1340)
_KEY_ROW_EDGES = (620, 720, 820)
_KEY_ROWS = ((Key.BACK, Key.HOME), (Key.HELP, Key.ZONES, Key.SETTINGS))
BEZEL_KEY_ZONES: tuple[KeyZone, ...] = tuple(
    KeyZone(_KEY_COLUMN_EDGES[column], _KEY_ROW_EDGES[row], _KEY_COLUMN_EDGES[column + 1], _KEY_ROW_EDGES[row + 1], key)
    for row, keys in enumerate(_KEY_ROWS) for column, key in enumerate(keys))


class _Contact(enum.Enum):
    NONE = 'none'  # no finger down
    WAITING = 'waiting'  # down, but no coordinates have ever been reported (first touch after start-up)
    ON_SCREEN = 'on_screen'  # TouchDown was emitted; moves and the up follow
    IGNORED = 'ignored'  # started on a bezel key or outside the screen: silent until it ends


class TouchDecoder:
    def __init__(self, calibration: Calibration = Calibration(),
                 key_zones: tuple[KeyZone, ...] = (), key_codes: dict[int, Key] | None = None):
        self._calibration = calibration
        self._key_zones = key_zones
        self._key_codes = key_codes or {}
        self._buffer = b''
        self._current_slot = TRACKED_SLOT
        self._touching = False
        self._contact = _Contact.NONE
        self._up_pending = False
        self._last_point: tuple[int, int] | None = None
        self._raw_x: int | None = None
        self._raw_y: int | None = None

    def feed(self, data: bytes) -> list[InputEvent]:
        self._buffer += data
        complete = len(self._buffer) - len(self._buffer) % _EVENT_FORMAT.size
        events: list[InputEvent] = []
        for _, _, event_type, code, value in _EVENT_FORMAT.iter_unpack(self._buffer[:complete]):
            events.extend(self._handle(event_type, code, value))
        self._buffer = self._buffer[complete:]
        return events

    def reset(self) -> None:
        """Forgets a contact in progress and any half-read event, for when the device that sent them is gone: its
        lift-up will never arrive. The raw coordinates stay, as after a lift-up."""
        self._buffer = b''
        self._touching = False
        self._contact = _Contact.NONE
        self._up_pending = False
        self._last_point = None

    def _handle(self, event_type: int, code: int, value: int) -> list[InputEvent]:
        if event_type == EV_SYN:
            if code == SYN_REPORT:
                return self._on_report()
            return self._on_events_dropped() if code == SYN_DROPPED else []
        if event_type == EV_KEY:
            return self._on_key(code, value)
        if event_type == EV_ABS:
            self._on_axis(code, value)
        return []

    def _on_key(self, code: int, value: int) -> list[InputEvent]:
        if code == BTN_TOUCH:
            self._set_touching(value != 0)
        elif value == KEY_DOWN and code in self._key_codes:
            return [KeyPress(self._key_codes[code])]
        return []

    def _on_axis(self, code: int, value: int) -> None:
        if code == ABS_MT_SLOT:
            self._current_slot = value
        elif code == ABS_X:
            self._raw_x = value
        elif code == ABS_Y:
            self._raw_y = value
        elif self._current_slot != TRACKED_SLOT:
            return
        elif code == ABS_MT_TRACKING_ID:
            self._set_touching(value >= 0)
        elif code == ABS_MT_POSITION_X:
            self._raw_x = value
        elif code == ABS_MT_POSITION_Y:
            self._raw_y = value

    def _set_touching(self, touching: bool) -> None:
        # A multi-touch controller reports the same contact twice (slot and BTN_TOUCH emulation).
        if touching == self._touching:
            return
        self._touching = touching
        # The raw coordinates are kept: the kernel does not resend an axis whose value is unchanged,
        # so a touch at the same X, Y or point as the last one would otherwise never get both.
        if touching:
            self._contact = _Contact.WAITING
        else:
            self._up_pending = True

    def _on_report(self) -> list[InputEvent]:
        if self._up_pending:
            return self._on_contact_end()
        if self._contact is _Contact.WAITING:
            return self._on_contact_start()
        if self._contact is _Contact.ON_SCREEN:
            return self._on_contact_move()
        return []

    def _on_contact_end(self) -> list[InputEvent]:
        was_on_screen = self._contact is _Contact.ON_SCREEN
        self._up_pending = False
        self._contact = _Contact.NONE
        self._last_point = None
        return [TouchUp()] if was_on_screen else []

    def _on_events_dropped(self) -> list[InputEvent]:
        # The kernel lost events, so the contact state cannot be trusted: end the gesture cleanly.
        was_on_screen = self._contact is _Contact.ON_SCREEN
        self._touching = False
        self._up_pending = False
        self._contact = _Contact.NONE
        self._last_point = None
        return [TouchUp()] if was_on_screen else []

    def _on_contact_start(self) -> list[InputEvent]:
        if self._raw_x is None or self._raw_y is None:
            return []
        key_zone = next((zone for zone in self._key_zones if zone.contains(self._raw_x, self._raw_y)), None)
        if key_zone is not None:
            self._contact = _Contact.IGNORED
            return [KeyPress(key_zone.key)]
        point = self._calibration.to_screen(self._raw_x, self._raw_y)
        if point is None:
            self._contact = _Contact.IGNORED
            return []
        self._contact = _Contact.ON_SCREEN
        self._last_point = point
        return [TouchDown(*point)]

    def _on_contact_move(self) -> list[InputEvent]:
        point = self._calibration.to_screen(self._raw_x, self._raw_y)
        # Off the screen: keep the last valid position, so the finger sliding off the edge does not jump.
        if point is None or point == self._last_point:
            return []
        self._last_point = point
        return [TouchMove(*point)]


def find_touch_device(sysfs_input_directory: str = '/sys/class/input',
                      device_directory: str = '/dev/input',
                      name_fragments: tuple[str, ...] = ('ft5', 'edt', 'touch')) -> str:
    names_found = []
    for entry in sorted(os.listdir(sysfs_input_directory)):
        if not entry.startswith('event'):
            continue
        with open(os.path.join(sysfs_input_directory, entry, 'device', 'name')) as name_file:
            name = name_file.read().strip()
        names_found.append(f'{entry}: {name}')
        if any(fragment.lower() in name.lower() for fragment in name_fragments):
            return os.path.join(device_directory, entry)
    raise LookupError(f'no touch device among: {", ".join(names_found) or "no input devices"}')


def open_nonblocking(path: str) -> int:
    return os.open(path, os.O_RDONLY | os.O_NONBLOCK)


def read_available(file_descriptor: int) -> bytes:
    try:
        return os.read(file_descriptor, _EVENT_FORMAT.size * 64)
    except BlockingIOError:
        return b''
