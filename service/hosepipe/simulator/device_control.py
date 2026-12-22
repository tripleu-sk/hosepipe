"""The system commands behind the simulator's fault buttons: restart or kill a unit, step the clock, cut the
network or the power. Every command goes through one injectable `run_command`, so tests need no systemd."""
from __future__ import annotations

import os
import subprocess
import time
from typing import Callable

ALLOWED_UNITS = ('hosepipe-valved', 'hosepipe-irrigationd', 'hosepipe-display', 'hosepipe-system',
                 'hosepipe-fake-wifi')
_JOURNAL_UNITS = (*ALLOWED_UNITS, 'hosepipe-mqtt')
_JOURNAL_LINES = 200
_TIME_SYNC_UNIT = 'systemd-timesyncd'
# timesyncd leaves this file behind when it is stopped, and the system helper reads it as "the network keeps the clock".
_SYNCHRONISED_PATH = '/run/systemd/timesync/synchronized'
_NETWORK_INTERFACE = 'eth0'
_COMMAND_TIMEOUT_SECONDS = 10
_SYSRQ_IMMEDIATE_REBOOT = 'b'
_ACTIVE = 'active'
_LINK_UP = 'up'


class DeviceControlError(RuntimeError):
    """A system command failed. `output` is what it printed, which `systemctl is-active` needs on failure."""

    def __init__(self, message: str, output: str = '') -> None:
        super().__init__(message)
        self.output = output


def _one_line(text: str) -> str:
    return ' '.join(text.split()) or 'no output'


def run_subprocess(argv: list[str]) -> str:
    try:
        completed = subprocess.run(argv, check=True, capture_output=True, timeout=_COMMAND_TIMEOUT_SECONDS, text=True,
                                   errors='replace')  # a journal line may hold any bytes
    except subprocess.CalledProcessError as error:
        reason = _one_line(error.stderr or error.stdout or '')
        raise DeviceControlError(f'{" ".join(argv)} failed ({error.returncode}): {reason}', error.stdout or '') from error
    except (OSError, subprocess.TimeoutExpired) as error:
        raise DeviceControlError(f'{" ".join(argv)} could not run: {_one_line(str(error))}') from error
    return completed.stdout


class DeviceControl:
    def __init__(self, run_command: Callable[[list[str]], str] = run_subprocess,
                 operstate_path: str = f'/sys/class/net/{_NETWORK_INTERFACE}/operstate',
                 sysrq_path: str = '/proc/sysrq-trigger',
                 now: Callable[[], float] = time.time, synchronised_path: str = _SYNCHRONISED_PATH) -> None:
        self._run_command = run_command
        self._operstate_path = operstate_path
        self._sysrq_path = sysrq_path
        self._now = now
        self._synchronised_path = synchronised_path

    def unit_state(self, unit: str) -> str:
        _require_allowed(unit)
        return self._active_state(unit)

    def restart_unit(self, unit: str) -> None:
        _require_allowed(unit)
        self._run_command(['systemctl', 'restart', unit])

    def kill_unit(self, unit: str) -> None:
        _require_allowed(unit)
        self._run_command(['systemctl', 'kill', '--signal=SIGKILL', unit])

    def network_time_active(self) -> bool:
        return self._active_state(_TIME_SYNC_UNIT) == _ACTIVE

    def start_network_time(self) -> None:
        self._run_command(['systemctl', 'start', _TIME_SYNC_UNIT])

    def stop_network_time(self) -> None:
        self._run_command(['systemctl', 'stop', _TIME_SYNC_UNIT])
        try:
            os.unlink(self._synchronised_path)
        except FileNotFoundError:
            pass  # already gone: the clock was never synchronised
        except OSError as error:
            raise DeviceControlError(f'cannot remove {self._synchronised_path}: {error.strerror or error}') from error

    def shift_clock(self, seconds: int) -> None:
        # Left running, the time sync would undo the step within seconds.
        self.stop_network_time()
        self._run_command(['date', '-u', '-s', f'@{int(self._now()) + seconds}'])

    def network_up(self) -> bool:
        try:
            with open(self._operstate_path, encoding='ascii') as file:
                return file.read().strip() == _LINK_UP
        except OSError as error:
            raise DeviceControlError(f'cannot read {self._operstate_path}: {error.strerror or error}') from error

    def bring_network_up(self) -> None:
        self._run_command(['ip', 'link', 'set', _NETWORK_INTERFACE, 'up'])

    def bring_network_down(self) -> None:
        self._run_command(['ip', 'link', 'set', _NETWORK_INTERFACE, 'down'])

    def power_cut(self) -> None:
        try:
            with open(self._sysrq_path, 'w', encoding='ascii') as file:
                file.write(_SYSRQ_IMMEDIATE_REBOOT)
        except OSError as error:
            raise DeviceControlError(f'cannot write {self._sysrq_path}: {error.strerror or error}') from error

    def journal(self) -> str:
        unit_options = [option for unit in _JOURNAL_UNITS for option in ('-u', unit)]
        return self._run_command(['journalctl', *unit_options, '-n', str(_JOURNAL_LINES), '--no-pager',
                                  '-o', 'short-iso'])

    def _active_state(self, unit: str) -> str:
        # `is-active` exits non-zero for every state but "active" and still prints the state.
        try:
            return self._run_command(['systemctl', 'is-active', unit]).strip()
        except DeviceControlError as error:
            state = error.output.strip()
            if not state:
                raise
            return state


def _require_allowed(unit: str) -> None:
    if unit not in ALLOWED_UNITS:
        raise ValueError(f'unit {unit!r} is not one of {", ".join(ALLOWED_UNITS)}')
