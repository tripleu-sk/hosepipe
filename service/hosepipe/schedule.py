"""Schedule arithmetic: when a program starts and which starts are due now.

Pure functions: no I/O and no clock reads. `now` is always passed in as a timezone-aware datetime and the
device zone as a ZoneInfo. Every returned instant is in UTC: Python compares and subtracts two datetimes
with the same ZoneInfo by wall time and ignores `fold`, which is wrong exactly on daylight-saving days.

Every start is identified by (program_id, local_date); the caller claims that identity durably
(Journal.claim) before opening a valve, so a start is never run twice.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from hosepipe.contract import (
    MIN_VALID_YEAR,
    MINUTES_PER_DAY,
    START_GRACE_SECONDS,
    Occurrence,
    Program,
    ValidationError,
)

MINUTES_PER_HOUR = 60
# Today plus the following seven days always contains every selected weekday at least once after `now`.
SEARCH_DAYS = 8
START_GRACE = timedelta(seconds=START_GRACE_SECONDS)
ONE_SECOND = timedelta(seconds=1)
ONE_DAY = timedelta(days=1)


def require_aware(value: datetime, label: str) -> None:
    """Raises ValidationError unless `value` carries its UTC offset; `label` names it in the message."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValidationError(f'{label} must be timezone-aware, got {value!r}')


def clock_is_valid(now: datetime) -> bool:
    """False while the clock has never been set (no network, empty RTC); then nothing is scheduled."""
    require_aware(now, 'now')
    # Judge the instant, not its label: the same moment must not be valid in one zone and invalid in another.
    return now.astimezone(timezone.utc).year >= MIN_VALID_YEAR


def _wall_time_exists(wall_time: datetime, zone: ZoneInfo) -> bool:
    aware = wall_time.replace(tzinfo=zone)
    round_trip = aware.astimezone(timezone.utc).astimezone(zone)
    return round_trip.replace(tzinfo=None) == wall_time


def _end_of_gap(wall_time: datetime, zone: ZoneInfo) -> datetime:
    # Inside a gap fold=1 reads the wall time with the offset after the change (an instant before the change)
    # and fold=0 with the offset before it (an instant after the change). The change lies between them.
    before_change = wall_time.replace(tzinfo=zone, fold=1).astimezone(timezone.utc)
    after_change = wall_time.replace(tzinfo=zone, fold=0).astimezone(timezone.utc)
    offset_after = after_change.astimezone(zone).utcoffset()
    while after_change - before_change > ONE_SECOND:
        middle = before_change + (after_change - before_change) // 2
        if middle.astimezone(zone).utcoffset() == offset_after:
            after_change = middle
        else:
            before_change = middle
    return after_change


def _instant_of_wall_time(wall_time: datetime, zone: ZoneInfo) -> datetime:
    """The instant a local wall time stands for: the end of the gap if it is skipped, the first if repeated.

    Why: a valve must open exactly once per start. A skipped wall time still gets its start (as early as
    the clock allows), and a repeated one maps to its first instant only, so the second pass is not a start.
    """
    if not _wall_time_exists(wall_time, zone):
        return _end_of_gap(wall_time, zone)
    return wall_time.replace(tzinfo=zone, fold=0).astimezone(timezone.utc)


def occurrence_on(program: Program, local_date: date, zone: ZoneInfo) -> Occurrence | None:
    """The start of `program` on `local_date` in `zone`, or None when that weekday is not selected.

    Daylight-saving changes:
    - a start whose wall time does not exist (spring-forward gap) runs at the first instant after the gap,
      e.g. 02:30 on a 02:00 -> 03:00 day runs at 03:00, still with that local_date;
    - a start whose wall time happens twice (autumn fold) runs only at the first of the two instants.
    """
    if not 0 <= program.start_minute < MINUTES_PER_DAY:
        raise ValidationError(f'start_minute must be 0..{MINUTES_PER_DAY - 1}, got {program.start_minute!r}')
    if local_date.weekday() not in program.weekdays:
        return None
    hour, minute = divmod(program.start_minute, MINUTES_PER_HOUR)
    wall_time = datetime.combine(local_date, time(hour, minute))
    return Occurrence(program.id, local_date, _instant_of_wall_time(wall_time, zone))


def next_occurrence(program: Program, now: datetime, zone: ZoneInfo) -> Occurrence | None:
    """The earliest start after `now` (today and the following 7 local days).

    None for a disabled program, a program without weekdays or an invalid clock.
    """
    if not clock_is_valid(now) or not program.enabled or not program.weekdays:
        return None
    now = now.astimezone(timezone.utc)
    today = now.astimezone(zone).date()
    for day_offset in range(SEARCH_DAYS):
        occurrence = occurrence_on(program, today + timedelta(days=day_offset), zone)
        if occurrence is not None and occurrence.starts_at > now:
            return occurrence
    return None


def due_occurrences(programs: list[Program], now: datetime, zone: ZoneInfo) -> list[Occurrence]:
    """Starts of enabled programs with starts_at <= now < starts_at + START_GRACE_SECONDS.

    Yesterday's local date is considered too, so a start just before midnight is still due just after it.
    Starts older than the grace window are missed on purpose: no catch-up after a power cut or a forward
    clock jump. Stateless: inside the window the same occurrence is returned on every call (and again after
    a backward clock jump); the caller de-duplicates by claiming (program_id, local_date) in the Journal.
    Ordered by starts_at, then program id. Empty when the clock is invalid.
    """
    if not clock_is_valid(now):
        return []
    now = now.astimezone(timezone.utc)
    today = now.astimezone(zone).date()
    due = []
    for program in programs:
        if not program.enabled:
            continue
        for local_date in (today - ONE_DAY, today):
            occurrence = occurrence_on(program, local_date, zone)
            if occurrence is not None and occurrence.starts_at <= now < occurrence.starts_at + START_GRACE:
                due.append(occurrence)
    return sorted(due, key=lambda occurrence: (occurrence.starts_at, occurrence.program_id))


def local_day_bounds(local_date: date, zone: ZoneInfo) -> tuple[datetime, datetime]:
    """The half-open interval [start, end) of a local calendar day; 23 or 25 hours on change days."""
    start = _instant_of_wall_time(datetime.combine(local_date, time()), zone)
    end = _instant_of_wall_time(datetime.combine(local_date + ONE_DAY, time()), zone)
    return start, end
