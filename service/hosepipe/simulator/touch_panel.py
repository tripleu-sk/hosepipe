"""The simulator's touch panel: a virtual evdev device that behaves like the board's edt-ft5x06 controller.

The pure part builds the event sequences of a touch in raw panel coordinates (the inverse of
`touch_input.Calibration.to_screen`) and keeps the phase state. Only `open_uinput_device` touches the operating
system: it creates the device through /dev/uinput with raw ioctls, as the rest of the code base reads evdev
without the evdev package.
"""
from __future__ import annotations

import fcntl
import os
import struct
from typing import Callable

from hosepipe.display.input_events import BEZEL_KEY_CODES, SCREEN_HEIGHT, SCREEN_WIDTH, Key
from hosepipe.display.touch_input import (ABS_MT_POSITION_X, ABS_MT_POSITION_Y, ABS_MT_SLOT, ABS_MT_TRACKING_ID,
                                          ABS_X, ABS_Y, BTN_TOUCH, EV_ABS, EV_KEY, EV_SYN, SYN_REPORT,
                                          TRACKED_SLOT, Calibration)

# One event: (type, code, value).
Event = tuple[int, int, int]
EventWriter = Callable[[list[Event]], None]

KEY_CODE_OF = {key: code for code, key in BEZEL_KEY_CODES.items()}
KEY_RELEASED = 0
KEY_PRESSED = 1

# Tracking ids count up per touch, as a real controller does, and wrap inside the range the device declares.
TRACKING_ID_RELEASED = -1
MAX_TRACKING_ID = 65535
# The controller reports 10 bits; the calibration constants all lie inside.
RAW_AXIS_MAXIMUM = 1023

UINPUT_PATH = '/dev/uinput'
DEVICE_NAME = 'Hosepipe simulated edt-ft5x06 touch'  # contains 'edt', so find_touch_device finds it
BUS_VIRTUAL = 0x06
INPUT_PROP_DIRECT = 0x01  # a touch screen, not a touch pad

# The ioctl numbers use the generic encoding that 32-bit ARM shares with most architectures:
# direction (2 bits) << 30 | argument size (14 bits) << 16 | type << 8 | number.
_IOC_NONE = 0
_IOC_WRITE = 1
_UINPUT_TYPE = ord('U')


def ioctl_number(direction: int, number: int, size: int) -> int:
    return direction << 30 | size << 16 | _UINPUT_TYPE << 8 | number


# struct uinput_setup: struct input_id {u16 bustype, vendor, product, version}, char name[80], u32 ff_effects_max.
_SETUP_FORMAT = struct.Struct('<HHHH80sI')
# struct uinput_abs_setup: u16 code, 2 bytes padding, struct input_absinfo {s32 value, minimum, maximum, fuzz,
# flat, resolution}.
_ABS_SETUP_FORMAT = struct.Struct('<H2x6i')
# struct input_event on 32-bit ARM: seconds, microseconds, type, code, value.
_EVENT_FORMAT = struct.Struct('<IIHHi')

UI_DEV_CREATE = ioctl_number(_IOC_NONE, 1, 0)
UI_DEV_DESTROY = ioctl_number(_IOC_NONE, 2, 0)
UI_DEV_SETUP = ioctl_number(_IOC_WRITE, 3, _SETUP_FORMAT.size)
UI_ABS_SETUP = ioctl_number(_IOC_WRITE, 4, _ABS_SETUP_FORMAT.size)
UI_SET_EVBIT = ioctl_number(_IOC_WRITE, 100, struct.calcsize('i'))
UI_SET_KEYBIT = ioctl_number(_IOC_WRITE, 101, struct.calcsize('i'))
UI_SET_ABSBIT = ioctl_number(_IOC_WRITE, 103, struct.calcsize('i'))
UI_SET_PROPBIT = ioctl_number(_IOC_WRITE, 110, struct.calcsize('i'))

# (axis code, minimum, maximum) of every axis the device declares.
ABS_AXES = (
    (ABS_X, 0, RAW_AXIS_MAXIMUM),
    (ABS_Y, 0, RAW_AXIS_MAXIMUM),
    (ABS_MT_SLOT, TRACKED_SLOT, TRACKED_SLOT),
    (ABS_MT_TRACKING_ID, 0, MAX_TRACKING_ID),
    (ABS_MT_POSITION_X, 0, RAW_AXIS_MAXIMUM),
    (ABS_MT_POSITION_Y, 0, RAW_AXIS_MAXIMUM),
)


class TouchSequenceError(ValueError):
    """A move or an up arrived while no finger was down."""


class TouchPanelError(RuntimeError):
    """The virtual device cannot be created or written to."""


def pack_device_setup(name: str = DEVICE_NAME) -> bytes:
    return _SETUP_FORMAT.pack(BUS_VIRTUAL, 0, 0, 0, name.encode('ascii'), 0)


def pack_abs_setup(code: int, minimum: int, maximum: int) -> bytes:
    return _ABS_SETUP_FORMAT.pack(code, 0, minimum, maximum, 0, 0, 0)


def pack_event(event: Event) -> bytes:
    event_type, code, value = event
    return _EVENT_FORMAT.pack(0, 0, event_type, code, value)  # the kernel stamps the time


# Raw coordinates

def _raw(pixel: int, raw_start: int, raw_end: int, size: int) -> int:
    return raw_start + round(pixel * (raw_end - raw_start) / (size - 1))


def raw_position(x: int, y: int, calibration: Calibration) -> tuple[int, int]:
    return (_raw(x, calibration.raw_x_left, calibration.raw_x_right, SCREEN_WIDTH),
            _raw(y, calibration.raw_y_top, calibration.raw_y_bottom, SCREEN_HEIGHT))


# The three phases, as the kernel's multitouch protocol B delivers them for one finger.

def down_events(x: int, y: int, tracking_id: int, calibration: Calibration = Calibration()) -> list[Event]:
    raw_x, raw_y = raw_position(x, y, calibration)
    return [(EV_ABS, ABS_MT_SLOT, TRACKED_SLOT), (EV_ABS, ABS_MT_TRACKING_ID, tracking_id),
            (EV_ABS, ABS_MT_POSITION_X, raw_x), (EV_ABS, ABS_MT_POSITION_Y, raw_y), (EV_KEY, BTN_TOUCH, 1),
            (EV_ABS, ABS_X, raw_x), (EV_ABS, ABS_Y, raw_y), (EV_SYN, SYN_REPORT, 0)]


def move_events(x: int, y: int, calibration: Calibration = Calibration()) -> list[Event]:
    raw_x, raw_y = raw_position(x, y, calibration)
    return [(EV_ABS, ABS_MT_SLOT, TRACKED_SLOT), (EV_ABS, ABS_MT_POSITION_X, raw_x),
            (EV_ABS, ABS_MT_POSITION_Y, raw_y), (EV_ABS, ABS_X, raw_x), (EV_ABS, ABS_Y, raw_y),
            (EV_SYN, SYN_REPORT, 0)]


def up_events() -> list[Event]:
    return [(EV_ABS, ABS_MT_SLOT, TRACKED_SLOT), (EV_ABS, ABS_MT_TRACKING_ID, TRACKING_ID_RELEASED),
            (EV_KEY, BTN_TOUCH, 0), (EV_SYN, SYN_REPORT, 0)]


class VirtualTouchPanel:
    """One finger on the panel. Not thread-safe: the web server calls it under its action lock."""

    def __init__(self, write_events: EventWriter, calibration: Calibration = Calibration()) -> None:
        self._write_events = write_events
        self._calibration = calibration
        self._next_tracking_id = 0
        self._finger_down = False

    def down(self, x: int, y: int) -> None:
        _require_on_screen(x, y)
        # The page lost a release (a closed tab, a missed event): lift the old finger first.
        lifted = up_events() if self._finger_down else []
        events = [*lifted, *down_events(x, y, self._next_tracking_id, self._calibration)]
        self._write_events(events)
        self._finger_down = True
        self._next_tracking_id = (self._next_tracking_id + 1) % (MAX_TRACKING_ID + 1)

    def move(self, x: int, y: int) -> None:
        _require_on_screen(x, y)
        self._require_finger_down('move')
        self._write_events(move_events(x, y, self._calibration))

    def up(self) -> None:
        self._require_finger_down('up')
        self._write_events(up_events())
        self._finger_down = False

    def press_key(self, key: Key) -> None:
        code = KEY_CODE_OF[key]
        self._write_events([(EV_KEY, code, KEY_PRESSED), (EV_SYN, SYN_REPORT, 0),
                            (EV_KEY, code, KEY_RELEASED), (EV_SYN, SYN_REPORT, 0)])

    def _require_finger_down(self, phase: str) -> None:
        if not self._finger_down:
            raise TouchSequenceError(f'{phase} without a finger down')


def _require_on_screen(x: int, y: int) -> None:
    if not 0 <= x < SCREEN_WIDTH or not 0 <= y < SCREEN_HEIGHT:
        raise ValueError(f'the touch ({x}, {y}) is outside the {SCREEN_WIDTH} x {SCREEN_HEIGHT} screen')


# Operating system edge

def open_uinput_device(path: str = UINPUT_PATH) -> EventWriter:
    """Creates the virtual device and returns the function that writes events to it.

    The device lives as long as the file descriptor, that is, as long as the web server.
    """
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
    except OSError as error:
        raise TouchPanelError(f'cannot open {path} (is the uinput module loaded?): {error}') from error
    try:
        _declare_device(descriptor)
    except OSError as error:
        os.close(descriptor)
        raise TouchPanelError(f'cannot create the virtual touch device: {error}') from error

    def write_events(events: list[Event]) -> None:
        try:
            os.write(descriptor, b''.join(pack_event(event) for event in events))
        except OSError as error:
            raise TouchPanelError(f'cannot write touch events: {error}') from error

    return write_events


def _declare_device(descriptor: int) -> None:
    fcntl.ioctl(descriptor, UI_SET_EVBIT, EV_KEY)
    fcntl.ioctl(descriptor, UI_SET_KEYBIT, BTN_TOUCH)
    for code in BEZEL_KEY_CODES:
        fcntl.ioctl(descriptor, UI_SET_KEYBIT, code)
    fcntl.ioctl(descriptor, UI_SET_EVBIT, EV_ABS)
    for code, _, _ in ABS_AXES:
        fcntl.ioctl(descriptor, UI_SET_ABSBIT, code)
    fcntl.ioctl(descriptor, UI_SET_PROPBIT, INPUT_PROP_DIRECT)
    fcntl.ioctl(descriptor, UI_DEV_SETUP, pack_device_setup())
    for code, minimum, maximum in ABS_AXES:
        fcntl.ioctl(descriptor, UI_ABS_SETUP, pack_abs_setup(code, minimum, maximum))
    fcntl.ioctl(descriptor, UI_DEV_CREATE)


class LazyWriter:
    """Opens the device on the first write, so a missing /dev/uinput does not stop the web server from starting.

    A failed open is not remembered: the next write, or the next `open_now`, tries again.
    """

    def __init__(self, open_writer: Callable[[], EventWriter]) -> None:
        self._open_writer = open_writer
        self._writer: EventWriter | None = None

    def open_now(self) -> EventWriter:
        """Creates the device without waiting for a write; raises TouchPanelError when it cannot."""
        if self._writer is None:
            self._writer = self._open_writer()
        return self._writer

    def __call__(self, events: list[Event]) -> None:
        self.open_now()(events)


def lazy_writer(open_writer: Callable[[], EventWriter]) -> LazyWriter:
    return LazyWriter(open_writer)
