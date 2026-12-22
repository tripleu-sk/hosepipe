"""Hardware contract of the valve daemon: register layout, types and interfaces of the valve outputs.

Hardware facts (measured on the device):
two chained MC74HC595A shift registers drive 16 opto-triac outputs; 12 are wired to zone terminals.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from hosepipe.contract import ZONE_COUNT  # noqa: F401 (defined once there; re-exported for this package)

REGISTER_BITS = 16
ALL_OUTPUTS_OFF = 0

# Zone terminal -> register bit. From the vendor app (rmGPIOAndroid.py, 12-valve table):
# zone n used /sys/class/gpio/gpio<128+bit>.
ZONE_TO_BIT: dict[int, int] = {
    1: 15, 2: 8, 3: 13, 4: 14, 5: 11, 6: 12,
    7: 7, 8: 0, 9: 5, 10: 6, 11: 3, 12: 4,
}


class RegisterLines(Protocol):
    """The five control lines of the shift-register pair. I/O edge; implementations hold no valve logic.

    After construction the outputs must be DISABLED and nothing may have been clocked.
    """

    def set_outputs_enabled(self, enabled: bool) -> None:
        """Drive OE. enabled=False forces every valve output off regardless of register content."""

    def set_reset_asserted(self, asserted: bool) -> None:
        """Drive the asynchronous shift-register clear. asserted=True holds the shift stage at zero."""

    def write(self, bits: int) -> None:
        """Shift REGISTER_BITS bits (bit 15 first) into the shift stage and latch them to the outputs."""

    def close(self) -> None:
        """Disable the outputs and release the lines."""


class ZoneError(ValueError):
    """A request named a zone or duration that is not allowed."""


@dataclass(frozen=True)
class ZoneRun:
    """A zone that is currently open."""

    zone: int
    started_at: float  # monotonic seconds
    ends_at: float  # monotonic seconds


@dataclass(frozen=True)
class Settings:
    """Limits of the zone controller."""

    max_zone_seconds: int  # an open request for longer is cut to this
