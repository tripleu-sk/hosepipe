"""The two chained 74HC595 shift registers behind the five GPIO lines, as a LineDriver.

The valve daemon's real code drives this instead of libgpiod, so a wrong line order or a missing clear shows up
here the way it would on the board.
"""
from __future__ import annotations

from typing import Callable

from hosepipe.hardware.contract import REGISTER_BITS
from hosepipe.hardware.gpio_lines import CLOCK, DATA, LATCH, OUTPUT_ENABLE, RESET, SAFE_PHYSICAL_LEVELS
from hosepipe.simulator.board_state import BoardState

REGISTER_MASK = (1 << REGISTER_BITS) - 1
# A real register powers up with undefined content; a recognisable pattern with several bits set exposes
# software that enables the outputs before latching zeros.
POWER_ON_LATCHED = 0xA5A5


class SimulatedShiftRegisters:
    def __init__(self, on_change: Callable[[BoardState], None], power_on_latched: int = POWER_ON_LATCHED) -> None:
        self._on_change = on_change
        self._levels = dict(SAFE_PHYSICAL_LEVELS)
        self._shifted = 0
        self._latched = power_on_latched & REGISTER_MASK
        self._closed = False
        self._published = self.state
        on_change(self._published)

    @property
    def state(self) -> BoardState:
        return BoardState(outputs_enabled=not self._levels[OUTPUT_ENABLE], latched=self._latched)

    def set_physical_level(self, line_name: str, high: bool) -> None:
        if line_name not in self._levels:
            raise ValueError(f'unknown line {line_name!r}')
        if self._closed:
            raise RuntimeError('the lines are released')
        was_high = self._levels[line_name]
        self._levels[line_name] = high
        rising = high and not was_high
        if line_name == RESET and not high:
            self._shifted = 0  # asynchronous clear, active low
        elif line_name == CLOCK and rising and self._levels[RESET]:
            self._shifted = ((self._shifted << 1) | self._levels[DATA]) & REGISTER_MASK
        elif line_name == LATCH and rising:
            self._latched = self._shifted
        self._publish_if_changed()

    def close(self) -> None:
        # Released lines float and the board's pull-up keeps the outputs disabled.
        self._closed = True
        self._levels[OUTPUT_ENABLE] = True
        self._publish_if_changed()

    def _publish_if_changed(self) -> None:
        if self.state != self._published:
            self._published = self.state
            self._on_change(self._published)
