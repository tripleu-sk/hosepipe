"""Pure summaries of the run history: watered minutes per local day and the latest run per zone."""
from __future__ import annotations

import math
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from hosepipe.contract import RunRecord, ValidationError
from hosepipe.schedule import local_day_bounds

SECONDS_PER_MINUTE = 60
ONE_DAY = timedelta(days=1)


def _require_aware(instant: datetime, field: str) -> None:
    if not isinstance(instant, datetime) or instant.utcoffset() is None:
        raise ValidationError(f'{field} must be a timezone-aware datetime')


def _counted_end(record: RunRecord, started_at: datetime, now: datetime) -> datetime:
    """Where a run stops counting. An open record is capped at its plan: one left open by a failed recovery
    would otherwise count as watering for days."""
    if record.ended_at is not None:
        return record.ended_at.astimezone(timezone.utc)
    return min(now, started_at + timedelta(seconds=record.planned_seconds))


def _seconds_per_day(
    record: RunRecord, first_day: date, last_day: date, zone: ZoneInfo, now: datetime
) -> dict[date, float]:
    """Seconds of one run on each local day of the range; a run still going counts up to `now`, at most its plan."""
    _require_aware(record.started_at, 'started_at')
    if record.ended_at is not None:
        _require_aware(record.ended_at, 'ended_at')
    # Same-zone aware datetimes subtract by wall clock, which is wrong across a clock change; use UTC.
    started_at = record.started_at.astimezone(timezone.utc)
    ended_at = _counted_end(record, started_at, now.astimezone(timezone.utc))
    seconds: dict[date, float] = {}
    day = max(first_day, record.started_at.astimezone(zone).date())
    while day <= last_day:
        day_start, day_end = (bound.astimezone(timezone.utc) for bound in local_day_bounds(day, zone))
        if day_start >= ended_at:
            break
        overlap = (min(ended_at, day_end) - max(started_at, day_start)).total_seconds()
        if overlap > 0:
            seconds[day] = overlap
        day += ONE_DAY
    return seconds


def daily_minutes(
    records: list[RunRecord], first_day: date, last_day: date, zone: ZoneInfo, now: datetime
) -> dict[date, int]:
    """Watered minutes for every local day in [first_day, last_day], 0 where nothing ran."""
    _require_aware(now, 'now')
    if first_day > last_day:
        raise ValidationError('first_day must not be after last_day')
    total_seconds: dict[date, float] = defaultdict(float)
    for record in records:
        for day, seconds in _seconds_per_day(record, first_day, last_day, zone, now).items():
            total_seconds[day] += seconds
    minutes = {}
    day = first_day
    while day <= last_day:
        # Round half up once per day, not per run, so many short runs do not drift.
        minutes[day] = math.floor(total_seconds[day] / SECONDS_PER_MINUTE + 0.5)
        day += ONE_DAY
    return minutes


def last_run_by_zone(records: list[RunRecord]) -> dict[int, RunRecord]:
    """The most recent record per zone: latest started_at, then highest id."""
    latest: dict[int, RunRecord] = {}
    for record in records:
        current = latest.get(record.zone)
        if current is None or (record.started_at, record.id) > (current.started_at, current.id):
            latest[record.zone] = record
    return latest
