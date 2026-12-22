"""Reading and setting the system clock for the display.

Setting is refused while the network keeps the clock (systemd-timesyncd would undo it, and the irrigation
daemon's clock-step guard would count it as a jump). The time is not written to a hardware clock: the image
has no hwclock.
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

from hosepipe.system_protocol import MAX_EPOCH_SECONDS, MIN_EPOCH_SECONDS, ClockStatus, ErrorKind

SYNCHRONISED_PATH = '/run/systemd/timesync/synchronized'
DATE_PROGRAM = '/usr/bin/date'  # absolute: this runs as root
COMMAND_TIMEOUT_SECONDS = 5.0
MAX_ERROR_TEXT_CHARACTERS = 120


@dataclass(frozen=True)
class CommandResult:
    return_code: int
    error_text: str


class ClockError(Exception):
    def __init__(self, kind: ErrorKind, message: str) -> None:
        super().__init__(message)
        self.kind = kind


def run_without_shell(argv: list[str]) -> CommandResult:
    completed = subprocess.run(argv, capture_output=True, text=True, timeout=COMMAND_TIMEOUT_SECONDS, check=False)
    return CommandResult(completed.returncode, completed.stderr)


class ClockControl:
    def __init__(self, run_command: Callable[[list[str]], CommandResult], now: Callable[[], datetime],
                 synchronised_path: str = SYNCHRONISED_PATH) -> None:
        self._run_command = run_command
        self._now = now  # a timezone-aware instant
        self._synchronised_path = Path(synchronised_path)

    def status(self) -> ClockStatus:
        return ClockStatus(self._now().isoformat(timespec='seconds'), self._synchronised())

    def set(self, epoch_seconds: int) -> None:
        if isinstance(epoch_seconds, bool) or not isinstance(epoch_seconds, int) \
                or not MIN_EPOCH_SECONDS <= epoch_seconds <= MAX_EPOCH_SECONDS:
            raise ClockError(ErrorKind.INVALID, 'the time is out of range')
        if self._synchronised():
            raise ClockError(ErrorKind.SYNCHRONISED, 'the network keeps the clock')
        try:
            result = self._run_command([DATE_PROGRAM, '-u', '-s', f'@{epoch_seconds}'])
        except (OSError, subprocess.SubprocessError) as error:
            raise ClockError(ErrorKind.FAILED, f'cannot run date: {type(error).__name__}') from error
        if result.return_code != 0:
            text = ' '.join(result.error_text.split())[:MAX_ERROR_TEXT_CHARACTERS]
            raise ClockError(ErrorKind.FAILED, f'date failed ({result.return_code}): {text}')

    def _synchronised(self) -> bool:
        return self._synchronised_path.exists()
