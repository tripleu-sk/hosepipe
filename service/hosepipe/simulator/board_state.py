"""What the simulated valve outputs show: written by the simulated valve daemon, read by the simulator's web page.

A file, not a socket: the valve daemon's unit allows it no network and no directory but its own runtime
directory, and the simulator must not loosen that.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass

from hosepipe.hardware.contract import ALL_OUTPUTS_OFF, REGISTER_BITS, ZONE_TO_BIT

BOARD_FILE_ENVIRONMENT_VARIABLE = 'HOSEPIPE_SIMULATOR_BOARD_FILE'
DEFAULT_BOARD_FILE = '/run/hosepipe-valves/simulated-board.json'

_BIT_TO_ZONE = {bit: zone for zone, bit in ZONE_TO_BIT.items()}


@dataclass(frozen=True)
class BoardState:
    """The storage stage of the two shift registers and their output-enable line."""

    outputs_enabled: bool
    latched: int  # 0 .. 2**REGISTER_BITS - 1

    @property
    def valve_outputs(self) -> int:
        """The bits that energise an output right now: nothing while the outputs are disabled."""
        return self.latched if self.outputs_enabled else ALL_OUTPUTS_OFF

    @property
    def energised_bits(self) -> tuple[int, ...]:
        return tuple(bit for bit in range(REGISTER_BITS) if self.valve_outputs >> bit & 1)

    @property
    def energised_zones(self) -> tuple[int, ...]:
        """Zone terminals under power, ascending. More than one means the one-valve rule was broken."""
        return tuple(sorted(_BIT_TO_ZONE[bit] for bit in self.energised_bits if bit in _BIT_TO_ZONE))

    @property
    def energised_unwired_bits(self) -> tuple[int, ...]:
        """Energised outputs that lead to no zone terminal: always a fault of the software under test."""
        return tuple(bit for bit in self.energised_bits if bit not in _BIT_TO_ZONE)


def write_board_state(path: str, state: BoardState) -> None:
    """Replaces the file in one step, so a reader never sees half of it."""
    temporary_path = f'{path}.new'
    with open(temporary_path, 'w', encoding='utf-8') as file:
        json.dump({'outputs_enabled': state.outputs_enabled, 'latched': state.latched}, file)
    os.replace(temporary_path, path)


def read_board_state(path: str) -> BoardState | None:
    """None while the file does not exist (the simulated valve daemon is not running). ValueError when it is
    not what write_board_state writes."""
    try:
        with open(path, encoding='utf-8') as file:
            content = json.load(file)
    except FileNotFoundError:
        return None
    except json.JSONDecodeError as error:
        raise ValueError(f'{path} is not JSON: {error}') from error
    if not isinstance(content, dict):
        raise ValueError(f'{path} does not hold an object')
    outputs_enabled, latched = content.get('outputs_enabled'), content.get('latched')
    if not isinstance(outputs_enabled, bool):
        raise ValueError(f'{path}: outputs_enabled must be true or false')
    if isinstance(latched, bool) or not isinstance(latched, int) or not 0 <= latched < 1 << REGISTER_BITS:
        raise ValueError(f'{path}: latched must be an integer of {REGISTER_BITS} bits')
    return BoardState(outputs_enabled, latched)
