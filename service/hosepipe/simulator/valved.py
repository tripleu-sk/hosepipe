"""The valve daemon on simulated hardware: python3 -m hosepipe.simulator.valved.

Everything above the line driver is the real daemon; what the outputs show goes to the board file.
"""
from __future__ import annotations

import logging
import os
from typing import Callable

from hosepipe import valved
from hosepipe.simulator.board_state import (
    BOARD_FILE_ENVIRONMENT_VARIABLE, DEFAULT_BOARD_FILE, BoardState, write_board_state)
from hosepipe.simulator.shift_registers import SimulatedShiftRegisters

_LOG = logging.getLogger('hosepipe.simulator.valved')


def board_file_writer(path: str) -> Callable[[BoardState], None]:
    def write(state: BoardState) -> None:
        try:
            write_board_state(path, state)
        except OSError as error:
            # The valves matter more than the picture: log and carry on.
            _LOG.error('cannot write the board file %s: %s', path, error)

    return write


def remove_board_file(path: str) -> None:
    """A missing file tells the page the valve daemon is down."""
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError as error:
        _LOG.error('cannot remove the board file %s: %s', path, error)


def main() -> None:
    path = os.environ.get(BOARD_FILE_ENVIRONMENT_VARIABLE, DEFAULT_BOARD_FILE)
    write = board_file_writer(path)
    try:
        valved.main(lambda: SimulatedShiftRegisters(write))
    finally:
        remove_board_file(path)


if __name__ == '__main__':
    main()
