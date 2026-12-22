"""In-memory model of the two chained 74HC595 registers, for tests and development without the board."""
from __future__ import annotations

from .contract import ALL_OUTPUTS_OFF, REGISTER_BITS


class SimulatedRegisterLines:
    """Implements RegisterLines and records what the valves would see.

    `history` lists every distinct value of `valve_outputs` in order, so a test can assert that
    no output was ever energised at the wrong moment.
    """

    def __init__(self, power_on_garbage: int = 0xA5A5) -> None:
        self.outputs_enabled = False
        self.reset_asserted = True
        self.latched = power_on_garbage  # a real register powers up with undefined content
        self.closed = False
        self.history: list[int] = [ALL_OUTPUTS_OFF]

    @property
    def valve_outputs(self) -> int:
        return self.latched if self.outputs_enabled else ALL_OUTPUTS_OFF

    def _record(self) -> None:
        if self.history[-1] != self.valve_outputs:
            self.history.append(self.valve_outputs)

    def set_outputs_enabled(self, enabled: bool) -> None:
        self.outputs_enabled = enabled
        self._record()

    def set_reset_asserted(self, asserted: bool) -> None:
        self.reset_asserted = asserted

    def write(self, bits: int) -> None:
        if not 0 <= bits < (1 << REGISTER_BITS):
            raise ValueError(f'bits out of range: {bits:#x}')
        # While clear is asserted the shift stage stays zero, so latching stores zeros.
        self.latched = ALL_OUTPUTS_OFF if self.reset_asserted else bits
        self._record()

    def close(self) -> None:
        self.set_outputs_enabled(False)
        self.closed = True
