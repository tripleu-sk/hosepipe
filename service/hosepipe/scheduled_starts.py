"""ScheduledStarts: the core's automatic side. Which scheduled starts are due, and starting each one once.

Owned by IrrigationCore and pure like it: no clock reads, no threads. The core owns the device zone, the
weather and the store-failure latch, and passes the zone and the weather into every call that needs them.
This class owns only what it alone uses: the occurrences it has handled and the failures it has reported.

Never twice: a scheduled start is claimed durably in the journal BEFORE any valve is touched, so a crash
can lose a run but never repeat one. Each occurrence is claimed at most once per core: the handled
occurrences of the last REMEMBERED_LOCAL_DAYS local days are remembered, so the tick loop does not take the
database's write lock again and again for a start it has already dealt with. A busy claim (StoreBusyError)
is the exception: nothing was written, so the start stays unhandled and the next tick claims it again
inside the grace window.

Never replayed by a stepped clock: the claim de-duplicates by (program_id, local_date) only, so a wall clock
stepped forward would land in another day's start window and claim again. So every start must first pass the
StartGuard (see start_guard.py: per program, the monotonic time of its last scheduled start, kept durably across
restarts of the service). The guard is asked BEFORE the claim. A start it refuses is reported as CLOCK_JUMP and
logged once per (program, local date), and is neither claimed nor remembered as handled: the guard refuses for
the whole grace window, so nothing replays, and when the clock is set right again the real day of that date
still waters. Claiming a refused start would let an attacker who steps the clock through thirty days use up
thirty real days of watering. A start that passes is claimed and becomes the program's last one in the guard
BEFORE it is handed to the runner, whether it then waters, is skipped by the weather or fails. A busy store
while the guard is read or written leaves the start unhandled like a busy claim; this core remembers that it
holds the claim, so the next tick goes straight to the guard instead of finding its own claim and giving up.

A scheduled program never interrupts what runs: it is appended behind it in the runner. A failure while
handling one program (a damaged row, an unexpected error) marks that program FAILED and is logged once per
program and local day; the other programs still start. Any other StoreError is raised: the core latches it.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from hosepipe import schedule, weather_rules
from hosepipe.contract import (
    CatalogStore, Decision, Journal, Occurrence, Program, QueueFullError, StoreBusyError, StoreError, ValveError,
    Weather,
)
from hosepipe.runner import Runner
from hosepipe.start_guard import MemorySettings, StartGuard
from hosepipe.start_results import NO_DOSE, StartOutcome, StartResult, StartResults

# Part of the core's tick, so its failures belong in the core's log.
_LOG = logging.getLogger('hosepipe.core')

# Occurrences and logged failures are remembered this many local days back; older ones can no longer be due.
REMEMBERED_LOCAL_DAYS = timedelta(days=2)
# After a time zone change, a start this soon after the one already due today is that day's watering again.
SAME_DAY_WATERING_WINDOW = timedelta(hours=12)

# (program id, local date): one scheduled start. A program id of None stands for "no single program".
_Identity = tuple[int | None, date]


@dataclass(frozen=True)
class UpcomingStart:
    program: Program
    occurrence: Occurrence
    decision: Decision  # what the weather rules would say if it started right now


@dataclass(frozen=True)
class _StartContext:
    """What one tick knows while it starts the due programs."""

    now: datetime
    now_monotonic: float
    weather: Weather | None
    used_zone_ids: frozenset[int]


def used_zone_ids(catalog: CatalogStore) -> frozenset[int]:
    return frozenset(zone.id for zone in catalog.zones() if zone.used)


def _identity(occurrence: Occurrence) -> _Identity:
    return occurrence.program_id, occurrence.local_date


class ScheduledStarts:
    def __init__(
        self, catalog: CatalogStore, journal: Journal, runner: Runner, results: StartResults,
        guard: StartGuard | None = None,
    ) -> None:
        """Without a `guard` the clock-step guard lives in memory, in this object only."""
        self._catalog = catalog
        self._journal = journal
        self._runner = runner
        self._results = results
        self._guard = guard or StartGuard(MemorySettings())
        self._handled_occurrences: set[_Identity] = set()
        self._reported_failures: set[_Identity] = set()
        self._reported_clock_jumps: set[_Identity] = set()
        self._claimed_unguarded: set[_Identity] = set()  # claimed by this core, the guard not passed yet

    def start_due(self, now: datetime, now_monotonic: float, zone: ZoneInfo, weather: Weather | None) -> None:
        """Start every due start not handled yet, earliest first. Raises a StoreError (busy included)."""
        today = now.astimezone(zone).date()
        self._forget_identities_before(today - REMEMBERED_LOCAL_DAYS)
        due = self._unhandled_due_starts(self._catalog.programs(), now, zone, today)
        if not due:
            return
        context = _StartContext(now, now_monotonic, weather, used_zone_ids(self._catalog))
        for program, occurrence in due:
            self._start_once(program, occurrence, context)

    def is_first_tick_failure(self, local_date: date) -> bool:
        """True once per local date: a tick failure that belongs to no single program is logged once a day."""
        return self._is_first_report((None, local_date))

    def upcoming(self, now: datetime, zone: ZoneInfo, weather: Weather | None) -> UpcomingStart | None:
        """The next start that would water. Raises only a StoreError that is not busy; the core latches it."""
        try:
            programs, used = self._catalog.programs(), used_zone_ids(self._catalog)
        except StoreBusyError as error:
            # Not raised: the status must always answer, and a busy store is no failure.
            _LOG.debug('upcoming start unknown while the database is busy: %s', error)
            return None
        except StoreError:
            raise
        except Exception as error:
            # Not raised: the status must always answer; the tick logs this failure once a day.
            _LOG.debug('upcoming start unknown: %s', error)
            return None
        starts = [self._upcoming_start(program, used, now, zone, weather) for program in programs]
        known = [start for start in starts if start is not None]
        if not known:
            return None
        return min(known, key=lambda start: (start.occurrence.starts_at, start.program.id))

    def claim_repeated_starts(self, old_zone: ZoneInfo, new_zone: ZoneInfo, now: datetime) -> None:
        """Claim the starts in the new zone that would give again a watering already due today in the old one.

        For every enabled program whose start in the old zone on the old local date was already due, the start
        of the new local date in the new zone is claimed if it begins less than SAME_DAY_WATERING_WINDOW after
        the old one. Raises a StoreError that is not busy; a busy store leaves the starts handled in memory only.
        """
        repeated_starts = self._repeated_starts(old_zone, new_zone, now)
        # All remembered first: even when a claim below fails, this core never gives that watering twice.
        self._handled_occurrences.update(_identity(repeated) for repeated in repeated_starts)
        for repeated in repeated_starts:
            try:
                self._journal.claim(repeated)
            except StoreBusyError as error:
                # Not raised: the zone change is already saved, so repeating the request would not claim again.
                # The starts stay handled in memory; only a restart today could give that watering twice.
                _LOG.warning('database busy; the time zone change claims only in memory: %s', error)
                return
            except StoreError:
                raise
            except Exception as error:
                # Not raised: the zone change and the other programs' claims must still happen. This core
                # remembers the start as handled, so only a restart today could give that watering twice.
                _LOG.error('program %s: claim after the time zone change failed', repeated.program_id, exc_info=error)

    # The clock-step guard

    def forget_guard(self, program_id: int) -> None:
        """A person moved or deleted the program. Raises the store's errors, busy included."""
        self._guard.forget(program_id)

    def forget_all_guards(self) -> None:
        """A person changed the device zone. Raises a StoreError that is not busy."""
        try:
            self._guard.forget_all()
        except StoreBusyError as error:
            # Not raised: the new zone is already saved, so a repeated request would not come here again. A start
            # refused as CLOCK_JUMP shows it in the status, and moving that program clears its guard.
            _LOG.warning('database busy; the clock-step guards stay after the time zone change: %s', error)

    def forget_guards_of_deleted_programs(self) -> None:
        """Remove the guards left behind by deleted programs. Raises a StoreError that is not busy."""
        try:
            self._guard.forget_all_except({program.id for program in self._catalog.programs()})
        except StoreBusyError as error:
            # Not raised: a leftover guard harms nothing (program ids are never reused); the next start retries.
            _LOG.warning('could not remove the clock-step guards of deleted programs: %s', error)
        except StoreError:
            raise
        except Exception:
            # Not raised: the service must still start, and a leftover guard harms nothing.
            _LOG.exception('removing the clock-step guards of deleted programs failed')

    # Due starts

    def _unhandled_due_starts(
        self, programs: list[Program], now: datetime, zone: ZoneInfo, today: date
    ) -> list[tuple[Program, Occurrence]]:
        due = []
        for program in programs:
            try:
                occurrences = schedule.due_occurrences([program], now, zone)
            except Exception as error:
                # Not raised: one damaged row must not keep the other programs from starting. Its start
                # cannot be computed, so it is reported for today at the moment it was noticed.
                self._report_failure(Occurrence(program.id, today, now), error)
                continue
            due += [(program, occurrence) for occurrence in occurrences
                    if _identity(occurrence) not in self._handled_occurrences]
        return sorted(due, key=lambda pair: (pair[1].starts_at, pair[1].program_id))

    def _start_once(self, program: Program, occurrence: Occurrence, context: _StartContext) -> None:
        identity = _identity(occurrence)
        # Remembered before the claim: at most one claim per occurrence per core, unless the store was busy or the
        # guard refused it.
        self._handled_occurrences.add(identity)
        try:
            refusal = self._guard.refusal(occurrence.program_id, context.now_monotonic)
            may_start = refusal is None and self._claim_and_record(occurrence, context.now_monotonic)
        except StoreBusyError:
            # Left unhandled, the next tick inside the grace window tries again: a busy claim wrote nothing,
            # and a claim already written waits in _claimed_unguarded for its guard.
            self._handled_occurrences.discard(identity)
            raise
        except StoreError:
            raise
        except Exception as error:
            # Not raised: the next due program must still get its chance.
            self._report_failure(occurrence, error)
            return
        if refusal is not None:
            # Unhandled and unclaimed: the next ticks ask the guard again (it refuses for the whole window), and
            # once the clock is right the real day of this date still waters.
            self._handled_occurrences.discard(identity)
            self._report_clock_jump(occurrence, refusal)
            return
        if may_start:
            self._start_claimed(program, occurrence, context)

    def _claim_and_record(self, occurrence: Occurrence, now_monotonic: float) -> bool:
        """True when this core claimed the start; the guard then holds it as the program's last one."""
        identity = _identity(occurrence)
        if identity not in self._claimed_unguarded:
            # The claim is durable before any valve opens: a crash can lose this start, never repeat it.
            if not self._journal.claim(occurrence):
                return False
            self._claimed_unguarded.add(identity)
        # Durable before the runner gets the start, so no restart can let it pass a second time.
        self._guard.record(occurrence.program_id, now_monotonic, occurrence.starts_at)
        self._claimed_unguarded.discard(identity)
        return True

    def _report_clock_jump(self, occurrence: Occurrence, refusal: str) -> None:
        identity = _identity(occurrence)
        if identity in self._reported_clock_jumps:
            return
        self._reported_clock_jumps.add(identity)
        self._results.record(StartResult(occurrence, StartOutcome.CLOCK_JUMP, NO_DOSE))
        _LOG.warning('program %s: the start at %s is refused: %s',
                     occurrence.program_id, occurrence.starts_at.isoformat(), refusal)

    def _start_claimed(self, program: Program, occurrence: Occurrence, context: _StartContext) -> None:
        try:
            self._start_occurrence(program, occurrence, context)
        except StoreBusyError as error:
            # Not raised: its run could not be recorded, so the runner closed the valve. The start is claimed,
            # so it is lost, never repeated; it is reported like any other failure of one program.
            self._report_failure(occurrence, error)
        except StoreError:
            raise
        except Exception as error:
            # Not raised: the next due program must still get its chance, and the runner has made itself safe.
            self._report_failure(occurrence, error)

    def _start_occurrence(self, program: Program, occurrence: Occurrence, context: _StartContext) -> None:
        decision = weather_rules.decide(program.rules, context.weather, context.now)
        if decision.skip_reason is not None:
            self._results.record(StartResult(occurrence, StartOutcome.SKIPPED, decision))
            return
        steps = weather_rules.plan_steps(program, context.used_zone_ids, decision.percent)
        if not steps:
            self._results.record(StartResult(occurrence, StartOutcome.NOTHING_TO_WATER, decision))
            return
        try:
            self._runner.append_steps(steps, program.id, context.now, context.now_monotonic)
        except QueueFullError as error:
            # Not raised: the runner changed nothing, and the next due program may still fit.
            _LOG.warning('program %s not started: %s', program.id, error)
            self._results.record(StartResult(occurrence, StartOutcome.QUEUE_FULL, decision))
            return
        except ValveError as error:
            # Not raised: the next due program must still get its chance. The runner has closed the valve
            # and the failure is kept as this program's result and in valves_reachable.
            _LOG.warning('program %s could not open its first zone: %s', program.id, error)
            self._results.record(StartResult(occurrence, StartOutcome.VALVE_FAILED, decision))
            return
        self._results.record_started(StartResult(occurrence, StartOutcome.STARTED, decision), len(steps))

    # Failure reports and memory

    def _report_failure(self, occurrence: Occurrence, error: Exception) -> None:
        if not self._is_first_report(_identity(occurrence)):
            return
        self._results.record(StartResult(occurrence, StartOutcome.FAILED, NO_DOSE))
        _LOG.error(
            'program %s could not be started on %s', occurrence.program_id, occurrence.local_date, exc_info=error
        )

    def _is_first_report(self, identity: _Identity) -> bool:
        if identity in self._reported_failures:
            return False
        self._reported_failures.add(identity)
        return True

    def _forget_identities_before(self, oldest_kept: date) -> None:
        for identities in (
            self._handled_occurrences, self._reported_failures, self._reported_clock_jumps, self._claimed_unguarded,
        ):
            identities -= {identity for identity in identities if identity[1] < oldest_kept}

    # Previews and time zone changes

    def _upcoming_start(
        self, program: Program, used: frozenset[int], now: datetime, zone: ZoneInfo, weather: Weather | None
    ) -> UpcomingStart | None:
        try:
            if weather_rules.program_total_minutes(program, used) == 0:
                return None
            occurrence = schedule.next_occurrence(program, now, zone)
            if occurrence is None:
                return None
            return UpcomingStart(program, occurrence, weather_rules.decide(program.rules, weather, now))
        except Exception as error:
            # Not raised: one damaged row must not hide the next start of the others; the tick reports it.
            _LOG.debug('program %s left out of the upcoming start: %s', program.id, error)
            return None

    def _repeated_starts(self, old_zone: ZoneInfo, new_zone: ZoneInfo, now: datetime) -> list[Occurrence]:
        """The starts in the new zone that would repeat a watering already due today, not yet handled."""
        repeated_starts = []
        for program in self._catalog.programs():
            if not program.enabled:
                continue
            try:
                repeated = _repeated_start(program, old_zone, new_zone, now)
            except Exception as error:
                # Not raised: a damaged row must not block the zone change; the tick reports it as FAILED.
                _LOG.warning('program %s left out of the time zone change: %s', program.id, error)
                continue
            if repeated is not None and _identity(repeated) not in self._handled_occurrences:
                repeated_starts.append(repeated)
        return repeated_starts


def _repeated_start(program: Program, old_zone: ZoneInfo, new_zone: ZoneInfo, now: datetime) -> Occurrence | None:
    """The new zone's start that would give again the watering already due today in the old zone."""
    old_occurrence = schedule.occurrence_on(program, now.astimezone(old_zone).date(), old_zone)
    if old_occurrence is None or old_occurrence.starts_at > now:
        return None
    new_occurrence = schedule.occurrence_on(program, now.astimezone(new_zone).date(), new_zone)
    if new_occurrence is None or new_occurrence.starts_at - old_occurrence.starts_at >= SAME_DAY_WATERING_WINDOW:
        return None
    return new_occurrence
