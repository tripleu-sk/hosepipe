"""What the touch screen and the bezel keys report, in screen pixels: the input side of the future display."""
from __future__ import annotations

import enum
from dataclasses import dataclass

from hosepipe.display.theme import SCREEN_HEIGHT, SCREEN_WIDTH  # one definition; re-exported for the input side

__all__ = ['SCREEN_HEIGHT', 'SCREEN_WIDTH', 'InputEvent', 'Key', 'KeyPress', 'BEZEL_KEY_CODES', 'TouchDown', 'TouchMove', 'TouchUp']


class Key(enum.Enum):
    """The five touch keys printed on the bezel."""

    HELP = 'help'
    ZONES = 'zones'
    SETTINGS = 'settings'
    BACK = 'back'
    HOME = 'home'


# Linux input key codes of the five keys. These are the simulator's codes (KEY_HELP, KEY_F1, KEY_SETUP, KEY_BACK,
# KEY_HOMEPAGE). The board sends no key codes: its keys are touch points (touch_input.BEZEL_KEY_ZONES).
BEZEL_KEY_CODES: dict[int, Key] = {
    138: Key.HELP,
    59: Key.ZONES,
    141: Key.SETTINGS,
    158: Key.BACK,
    172: Key.HOME,
}


@dataclass(frozen=True)
class TouchDown:
    """A finger went down at this screen pixel (already calibrated to 0..SCREEN_WIDTH-1 x 0..SCREEN_HEIGHT-1)."""

    x: int
    y: int


@dataclass(frozen=True)
class TouchMove:
    """The finger that is down moved to this screen pixel."""

    x: int
    y: int


@dataclass(frozen=True)
class TouchUp:
    """The finger was lifted."""


@dataclass(frozen=True)
class KeyPress:
    key: Key


InputEvent = TouchDown | TouchMove | TouchUp | KeyPress
