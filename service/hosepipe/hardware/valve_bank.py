"""Turns zone numbers into shift-register writes; at most one valve output is ever energised."""
from __future__ import annotations

from .contract import ALL_OUTPUTS_OFF, ZONE_COUNT, ZONE_TO_BIT, RegisterLines, ZoneError


class ValveBank:
    def __init__(self, lines: RegisterLines) -> None:
        self._lines = lines
        self._started = False
        self._open_zone_number: int | None = None

    @property
    def open_zone_number(self) -> int | None:
        return self._open_zone_number

    def start(self) -> None:
        # The registers power up with undefined content, so outputs may only be enabled
        # after zeros have been latched.
        self._lines.set_outputs_enabled(False)
        self._lines.set_reset_asserted(True)
        self._lines.write(ALL_OUTPUTS_OFF)
        self._lines.set_reset_asserted(False)
        self._lines.write(ALL_OUTPUTS_OFF)
        self._lines.set_outputs_enabled(True)
        self._started = True

    def open_zone(self, zone: int) -> None:
        self._require_started()
        # bool is an int subclass, so True would otherwise pass as zone 1.
        if isinstance(zone, bool) or not isinstance(zone, int) or not 1 <= zone <= ZONE_COUNT:
            raise ZoneError(f'zone must be an int in 1..{ZONE_COUNT}, got {zone!r}')
        # One write: the previously open zone closes in the same latch.
        self._lines.write(1 << ZONE_TO_BIT[zone])
        self._open_zone_number = zone

    def close_all(self) -> None:
        self._require_started()
        self._lines.write(ALL_OUTPUTS_OFF)
        self._open_zone_number = None

    def shutdown(self) -> None:
        try:
            if self._started:
                self._lines.write(ALL_OUTPUTS_OFF)
        finally:
            # Release the lines even if the final write failed.
            self._started = False
            self._open_zone_number = None
            self._lines.close()

    def _require_started(self) -> None:
        if not self._started:
            raise RuntimeError('ValveBank is not started')
