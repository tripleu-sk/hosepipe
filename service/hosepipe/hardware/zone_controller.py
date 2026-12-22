import math
import time
from typing import Callable, Protocol

from hosepipe.hardware.contract import ZONE_COUNT, Settings, ZoneError, ZoneRun
from hosepipe.line_protocol import is_whole_number


class ZoneOutputs(Protocol):
    def open_zone(self, zone: int) -> None: ...

    def close_all(self) -> None: ...


class ZoneController:
    """Opens one zone for a bounded time; the caller polls close_if_expired."""

    def __init__(
        self,
        outputs: ZoneOutputs,
        settings: Settings,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._outputs = outputs
        self._settings = settings
        self._clock = clock
        self._current_run: ZoneRun | None = None

    @property
    def current_run(self) -> ZoneRun | None:
        return self._current_run

    def open_zone(self, zone: int, seconds: int) -> ZoneRun:
        if not is_whole_number(zone) or not 1 <= zone <= ZONE_COUNT:
            raise ZoneError(f'zone must be an integer 1..{ZONE_COUNT}, got {zone!r}')
        if not is_whole_number(seconds) or seconds < 1:
            raise ZoneError(f'seconds must be an integer >= 1, got {seconds!r}')
        # The last line of defence: the core never asks for more than the contract allows.
        seconds = min(seconds, self._settings.max_zone_seconds)

        try:
            self._outputs.open_zone(zone)
        except Exception:
            # Fail closed: an unknown valve state must not stay open.
            self._outputs.close_all()
            self._current_run = None
            raise
        now = self._clock()
        self._current_run = ZoneRun(zone, now, now + seconds)
        return self._current_run

    def close_zone(self) -> None:
        # Always closes, even with no run, so a caller can force a safe state.
        self._outputs.close_all()
        self._current_run = None

    def remaining_seconds(self) -> int:
        if self._current_run is None:
            return 0
        return max(0, math.ceil(self._current_run.ends_at - self._clock()))

    def close_if_expired(self) -> bool:
        if self._current_run is None or self._clock() < self._current_run.ends_at:
            return False
        self.close_zone()
        return True
