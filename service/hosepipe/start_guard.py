"""StartGuard: a program is not started by the schedule twice within MIN_SECONDS_BETWEEN_SCHEDULED_STARTS.

The occurrence claim de-duplicates by (program_id, local_date) only, so a wall clock stepped forward (a broken or
hostile NTP or DHCP server) lands in another day's start window and claims again. The guard measures on the
monotonic clock instead, which no wall-clock step moves.

It survives a restart of the service: on Linux time.monotonic() counts for the whole boot, across process
restarts, and /proc/sys/kernel/random/boot_id names the boot. So for every program the pair (boot id, monotonic
seconds of its last guarded scheduled start) is kept durably in the SettingsStore, one key per program. An
attacker who steps the wall clock and makes the service restart (any crash or the watchdog does) still meets the
guard. The verdict for a start:
- no entry, or an entry of another boot (the device rebooted: that needs physical access or a power cut): allowed;
- the same boot and at least the minimum later on the monotonic clock: allowed;
- the same boot and less than the minimum later: refused, the wall clock has been stepped forward;
- the same boot and the monotonic clock BEHIND the entry: refused, that clock cannot be trusted.

A person who moves a program (another start time or other weekdays) or changes the device zone clears the guard
through the core: such a move may bring the next start closer than the minimum (20:00 -> 06:00 is 10 h). A program
deleted and created again gets a new id and so no guard; that needs API access, like the moves, and is accepted.

A damaged entry (a value this module never writes) counts as no entry: it is logged once and the program's next
start overwrites it. Refusing on it instead would stop that program for good, since only a passing start writes.

Without a durable store (MemorySettings) the guard lives in this process only, as it did before it was persisted.
"""
from __future__ import annotations

import logging
import math
import re
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timezone

from hosepipe.contract import MIN_SECONDS_BETWEEN_SCHEDULED_STARTS, SettingsStore, ValidationError

# The guard runs inside the core's tick, so its notes belong in the core's log.
_LOG = logging.getLogger('hosepipe.core')

GUARD_KEY_PREFIX = 'guard_program_'
# A boot id is a UUID on Linux; anything without white space up to this length is accepted.
MAX_BOOT_ID_LENGTH = 64
_BOOT_ID_PATTERN = re.compile(r'\S*')
# Stored value: "<monotonic seconds> <wall-clock start, epoch seconds> <boot id>"; the boot id may be empty.
_FIELD_SEPARATOR = ' '
_FIELD_COUNT = 3


@dataclass(frozen=True)
class GuardedStart:
    """The last scheduled start of a program that passed the guard."""

    boot_id: str
    monotonic: float  # seconds on the monotonic clock of that boot
    starts_at: datetime  # the start's wall-clock instant, kept for the log only


class MemorySettings:
    """A SettingsStore in memory: the guard without a durable store lives only as long as this process."""

    def __init__(self) -> None:
        self._values: dict[str, str] = {}

    def setting(self, key: str) -> str | None:
        return self._values.get(key)

    def save_setting(self, key: str, value: str) -> None:
        self._values[key] = value

    def delete_setting(self, key: str) -> None:
        self._values.pop(key, None)

    def setting_keys(self, prefix: str) -> list[str]:
        return sorted(key for key in self._values if key.startswith(prefix))


def _key(program_id: int) -> str:
    return f'{GUARD_KEY_PREFIX}{program_id}'


def _encoded(start: GuardedStart) -> str:
    return _FIELD_SEPARATOR.join((repr(start.monotonic), str(math.floor(start.starts_at.timestamp())), start.boot_id))


def _decoded(key: str, value: str) -> GuardedStart:
    """Raises ValueError for a value this module never writes: the database row is damaged."""
    fields = value.split(_FIELD_SEPARATOR, _FIELD_COUNT - 1)
    if len(fields) != _FIELD_COUNT:
        raise ValueError(f'setting {key} holds a damaged clock-step guard: {value!r}')
    monotonic_text, starts_at_text, boot_id = fields
    monotonic = float(monotonic_text)
    if not math.isfinite(monotonic):
        raise ValueError(f'setting {key} holds a damaged clock-step guard: {value!r}')
    try:
        starts_at = datetime.fromtimestamp(int(starts_at_text), timezone.utc)
    except (OverflowError, OSError) as error:
        raise ValueError(f'setting {key} holds a damaged clock-step guard: {value!r}') from error
    return GuardedStart(boot_id, monotonic, starts_at)


def _require_boot_id(boot_id: object) -> str:
    if not isinstance(boot_id, str) or len(boot_id) > MAX_BOOT_ID_LENGTH or not _BOOT_ID_PATTERN.fullmatch(boot_id):
        raise ValidationError(f'boot_id must be text without white space of at most {MAX_BOOT_ID_LENGTH} characters')
    return boot_id


class StartGuard:
    """Every read and write goes to the settings store at once; its errors (StoreBusyError included) are raised."""

    def __init__(self, settings: SettingsStore, boot_id: str = '') -> None:
        self._settings = settings
        self._boot_id = _require_boot_id(boot_id)
        self._logged_damaged_keys: set[str] = set()

    def refusal(self, program_id: int, now_monotonic: float) -> str | None:
        """Why a scheduled start of the program must be refused now (for the log), or None when it may start."""
        previous = self._previous_start(program_id)
        if previous is None:
            return None
        if previous.boot_id != self._boot_id:
            return None
        elapsed = now_monotonic - previous.monotonic
        if elapsed < 0:
            return (f'the monotonic clock is {-elapsed:.0f} s behind its previous scheduled start at '
                    f'{previous.starts_at.isoformat()} in the same boot, so the clocks cannot be trusted')
        if elapsed < MIN_SECONDS_BETWEEN_SCHEDULED_STARTS:
            return (f'its previous scheduled start at {previous.starts_at.isoformat()} was only {elapsed:.0f} s ago '
                    'on the monotonic clock; the wall clock has been stepped forward')
        return None

    def record(self, program_id: int, now_monotonic: float, starts_at: datetime) -> None:
        """Make this start the program's last guarded one. Durable before it returns."""
        start = GuardedStart(self._boot_id, now_monotonic, starts_at)
        self._settings.save_setting(_key(program_id), _encoded(start))
        self._logged_damaged_keys.discard(_key(program_id))

    def _previous_start(self, program_id: int) -> GuardedStart | None:
        """The stored entry of the program; None when there is none or it is damaged (logged once)."""
        key = _key(program_id)
        value = self._settings.setting(key)
        if value is None:
            return None
        try:
            return _decoded(key, value)
        except ValueError as error:
            # Not raised: a damaged entry would otherwise refuse the program every day; the next start overwrites it.
            if key not in self._logged_damaged_keys:
                self._logged_damaged_keys.add(key)
                _LOG.warning('ignoring the damaged clock-step guard; the next start replaces it: %s', error)
            return None

    def forget(self, program_id: int) -> None:
        self._settings.delete_setting(_key(program_id))

    def forget_all(self) -> None:
        for key in self._settings.setting_keys(GUARD_KEY_PREFIX):
            self._settings.delete_setting(key)

    def forget_all_except(self, program_ids: Collection[int]) -> None:
        """Remove the entries of programs that no longer exist."""
        kept = {_key(program_id) for program_id in program_ids}
        for key in self._settings.setting_keys(GUARD_KEY_PREFIX):
            if key not in kept:
                _LOG.info('removing the clock-step guard %s of a program that no longer exists', key)
                self._settings.delete_setting(key)
