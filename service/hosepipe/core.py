"""IrrigationCore: decides what waters when, by wiring the store, the schedule, the weather rules and the runner.

Pure like the runner: no clock reads, no threads, no sockets. Every method that needs time takes the wall
clock `now` (timezone-aware) and `now_monotonic` seconds. Programs keep running with no network and no
weather: missing or stale weather simply means the full dose. Each weather source keeps its own reading;
which one decides is chosen when it is used (see weather_readings.py).

Scheduled starts are found, claimed once and started by ScheduledStarts (see scheduled_starts.py), which
the core owns. The core owns the device zone, the weather and the store-failure latch and passes them on.
The clock-step guard (start_guard.py) survives a restart only when the core gets `settings` and `boot_id`;
the daemon must pass both. A person moving a program or changing the zone clears the guards it concerns.

A scheduled program never interrupts what runs: it queues behind it. Queued work follows the catalog:
- marking a zone unused drops its queued steps; if that zone is watering, its step is skipped and the rest
  of the plan goes on;
- deleting a program drops its queued steps; a step of it that is watering is skipped on the next tick
  (delete_program has no clock) and the rest of the plan goes on;
- disabling a program drops its queued steps but lets a step of it that already waters finish.
A scheduled start whose steps are removed before they ran is reported as CANCELLED or CUT_SHORT.

Robustness: tick(), start() and status() raise only for a programming error of the caller (a naive `now`).
Any failure of the valve port counts as a ValveError. A failure while handling one program (a damaged row,
an unexpected error) marks that program FAILED and is logged once per program and local day; the other
programs still start. A close that failed is owed (TrackedValves remembers it): while nothing runs, the tick
sends it again every tracked_valves.CLOSE_RETRY_INTERVAL_SECONDS until the daemon accepts it, so a zone left
open by a failed close does not water on until the daemon's own deadline. With nothing owed but the daemon
unreachable, the idle tick asks for its state as often instead, so valves_reachable notices its return.
While a step runs, RunWatch compares it with the daemon's state as often, so a daemon that restarted (and
closed every valve) ends the run as INTERRUPTED instead of letting it be counted as watered.

Store failure: any StoreError latches the core into "store failed". From then on nothing starts, neither
automatically nor by hand, until a new core is created (the service restarts); stop still works.
`last_decisions` lives in memory only and is lost on restart.

A busy store (StoreBusyError: another process held the database lock) is not a failure and latches nothing.
A command that hits it raises it; the runner's rules still apply, so a valve whose run cannot be recorded is
closed. In the tick, a busy claim leaves its start unhandled and the next tick claims again inside the grace
window; a busy history write ends the plan like any history failure. One warning is logged per busy episode.
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TypeVar
from zoneinfo import ZoneInfo

from hosepipe import schedule, weather_rules
from hosepipe.contract import (
    FULL_PERCENT, INTERNET_WEATHER_SOURCE, MAX_MANUAL_SECONDS, MIN_MANUAL_SECONDS, SECONDS_PER_MINUTE, CatalogStore,
    Journal, Program,
    RunStep, SettingsStore, StoreBusyError, StoreError, ValidationError, ValveError, ValvePort, Weather, Zone,
)
from hosepipe.run_watch import RunWatch
from hosepipe.runner import ActiveRun, Runner
from hosepipe.scheduled_starts import ScheduledStarts, UpcomingStart, used_zone_ids
from hosepipe.start_guard import MemorySettings, StartGuard
# StartOutcome is imported for callers too: it is how they read the results in CoreStatus.last_decisions.
from hosepipe.start_results import StartOutcome, StartResult, StartResults
from hosepipe.tracked_valves import TrackedValves
from hosepipe.weather_readings import WeatherReadings

Result = TypeVar('Result')

_LOG = logging.getLogger('hosepipe.core')


@dataclass(frozen=True)
class CoreStatus:
    active: ActiveRun | None
    clock_valid: bool
    store_failed: bool
    store_error: str  # why watering stopped: the StoreError that latched store_failed; '' when healthy
    valves_reachable: bool  # False after the last valve call failed, True after one succeeded
    automatic_allowed: bool
    weather: Weather | None  # the reading decisions use now: fresh and sane; None = unknown
    upcoming: UpcomingStart | None
    last_decisions: Mapping[int, StartResult]  # program id -> its latest scheduled start
    close_pending: bool = False  # a close failed and is retried by the tick; a zone may still be open
    weather_source: str = ''  # the source of `weather`; '' when weather is None


def _is_whole_number(value: object) -> bool:
    # bool is a subclass of int, but True is not a zone or a duration.
    return isinstance(value, int) and not isinstance(value, bool)


def _require_aware(now: datetime) -> None:
    if not isinstance(now, datetime) or now.utcoffset() is None:
        raise ValidationError(f'now must be a timezone-aware datetime, got {now!r}')


class IrrigationCore:
    def __init__(
        self,
        catalog: CatalogStore,
        journal: Journal,
        valves: ValvePort,
        zone: ZoneInfo,
        new_request_id: Callable[[], str],
        *,
        settings: SettingsStore | None = None,
        boot_id: str = '',
    ) -> None:
        """`settings` and `boot_id` (/proc/sys/kernel/random/boot_id) make the clock-step guard survive a restart
        of the service; the daemon must pass both. Without `settings` the guard lives in memory only."""
        if settings is not None and not boot_id:
            # One boot id for every boot would make the monotonic clock seem to run backwards after a reboot
            # and refuse the programs for up to MIN_SECONDS_BETWEEN_SCHEDULED_STARTS.
            raise ValidationError('a durable clock-step guard needs the boot id')
        self._catalog = catalog
        self._valves = TrackedValves(valves, new_request_id)
        self._zone = zone
        self._runner = Runner(self._valves, journal, new_request_id)
        self._run_watch = RunWatch(self._runner, self._valves)
        self._weather = WeatherReadings()
        self._store_failed = False
        self._store_error = ''
        self._results = StartResults()
        start_guard = StartGuard(settings or MemorySettings(), boot_id)
        self._scheduled_starts = ScheduledStarts(catalog, journal, self._runner, self._results, start_guard)
        self._deleted_program_ids: set[int] = set()  # a running step of these is skipped on the next tick
        self._store_busy = False  # the last tick that used the store found it locked by another process

    # Life cycle

    def start(self, now: datetime, now_monotonic: float) -> None:
        """Call once, before the first tick. Raises only for a naive `now`: status shows valve and store problems."""
        _require_aware(now)
        try:
            self._runner.recover(now)
        except StoreBusyError as error:
            # Not raised: the valve has been closed; only the old records stay open until the next start.
            _LOG.warning('could not mark the interrupted runs at start-up: %s', error)
        except StoreError as error:
            self._enter_store_failed(error, now, now_monotonic)
        except ValveError as error:
            # Not raised: the daemon may simply come up later. valves_reachable already shows it, and
            # the close stays owed: the first ticks send it again until the daemon accepts it.
            _LOG.warning('valve daemon not reachable at start-up: %s', error)
        except Exception:
            # Not raised: the tick loop must still start; the runner has already closed the valve.
            _LOG.exception('recovering the previous run failed')
        try:
            self._scheduled_starts.forget_guards_of_deleted_programs()
        except StoreError as error:
            self._enter_store_failed(error, now, now_monotonic)

    def tick(self, now: datetime, now_monotonic: float) -> None:
        """Call at least once a second. Raises only for a naive `now`: the tick loop must not die."""
        _require_aware(now)
        try:
            self._tick_safely(now, now_monotonic)
            self._follow_up_valves(now_monotonic)
        finally:
            self._observe_runner(now_monotonic)

    # Manual commands

    def start_zone(self, zone_id: int, seconds: int, now: datetime, now_monotonic: float) -> None:
        """Water one zone by hand. Replaces whatever runs, including anything queued."""
        self._refuse_after_store_failure()
        if not _is_whole_number(seconds) or not MIN_MANUAL_SECONDS <= seconds <= MAX_MANUAL_SECONDS:
            raise ValidationError(
                f'seconds must be a whole number in {MIN_MANUAL_SECONDS}..{MAX_MANUAL_SECONDS}, got {seconds!r}')
        step = RunStep(zone_id, seconds)

        def water_zone() -> None:
            if zone_id not in used_zone_ids(self._catalog):
                raise ValidationError(f'zone {zone_id!r} does not exist or is not marked used')
            self._runner.start_steps((step,), None, now, now_monotonic)
            self._results.plan_replaced()

        self._guarded(water_zone, now, now_monotonic)

    def run_program(self, program_id: int, now: datetime, now_monotonic: float) -> None:
        """Run a program now at the full dose, whatever the weather and `enabled` say.

        Replaces whatever runs. No claim is made: a manual run does not replace that day's scheduled run,
        which still happens at its time. A program longer than MAX_QUEUED_SECONDS (or with more steps than
        MAX_QUEUED_STEPS + 1) is refused with QueueFullError, a ValidationError, and nothing changes.
        """
        self._refuse_after_store_failure()

        def water_program() -> None:
            program = self._program_by_id(program_id)
            steps = weather_rules.plan_steps(program, used_zone_ids(self._catalog), FULL_PERCENT)
            if not steps:
                raise ValidationError(f'program {program_id} has no zone marked used')
            self._runner.start_steps(steps, program.id, now, now_monotonic)
            # Only once the runner took the plan: a refused one (QueueFullError) leaves the queued starts as they
            # were. A plan that failed after it replaced the old one left the runner idle, which observe sees.
            self._results.plan_replaced()

        self._guarded(water_program, now, now_monotonic)

    def stop(self, now: datetime, now_monotonic: float) -> None:
        self._guarded(lambda: self._runner.stop(now, now_monotonic), now, now_monotonic)

    def skip_step(self, now: datetime, now_monotonic: float) -> None:
        self._guarded(lambda: self._runner.skip_step(now, now_monotonic), now, now_monotonic)

    def extend(self, seconds: int, now: datetime, now_monotonic: float) -> None:
        self._guarded(lambda: self._runner.extend(seconds, now, now_monotonic), now, now_monotonic)

    # Settings

    def save_zone(self, zone: Zone, now: datetime, now_monotonic: float) -> None:
        """Store a zone. Marking a zone unused drops its queued steps and skips its step if it is watering:
        the rest of the plan goes on, or the run stops when that step was the last."""

        def save() -> None:
            self._catalog.save_zone(zone)
            if zone.used:
                return
            self._runner.drop_queued_zone(zone.id)
            active = self._runner.snapshot(now_monotonic)
            if active is not None and active.zone == zone.id:
                self._runner.skip_step(now, now_monotonic)

        self._guarded(save, now, now_monotonic)

    def save_program(self, program: Program) -> Program:
        """Store a program. Disabling it drops its queued steps; a step of it that already waters finishes.

        Another start time or other weekdays clear the program's clock-step guard once the save succeeded: a
        person moved it, and its next start may come sooner than the guard's minimum (20:00 -> 06:00 the next
        morning). A refused edit changes nothing, so it leaves the guard as it was.
        """

        def save() -> Program:
            stored = self._stored_program(program.id)
            saved = self._catalog.save_program(program)
            if stored is not None and (stored.start_minute, stored.weekdays) != (saved.start_minute, saved.weekdays):
                self._forget_guard_of_moved_program(saved.id)
            if stored is not None and stored.enabled and not saved.enabled:
                self._runner.drop_queued_program(saved.id)
            return saved

        return self._latching_store_failure(save)

    def _forget_guard_of_moved_program(self, program_id: int) -> None:
        try:
            self._scheduled_starts.forget_guard(program_id)
        except StoreBusyError as error:
            # Not raised: the move is saved, so a repeated request would no longer see it. The guard stays, and the
            # program's next start may be refused once as a clock jump if it comes sooner than the guard's minimum.
            _LOG.warning('database busy; program %s keeps its clock-step guard after the move: %s', program_id, error)

    def delete_program(self, program_id: int) -> None:
        """Delete a program. Its queued steps are dropped now; a step of it that is watering is skipped on the
        next tick (this method has no clock), and the rest of the plan goes on."""

        def delete() -> None:
            self._catalog.delete_program(program_id)
            self._runner.drop_queued_program(program_id)
            self._deleted_program_ids.add(program_id)
            self._scheduled_starts.forget_guard(program_id)

        self._latching_store_failure(delete)

    def set_weather(
        self, weather: Weather | None, source: str = INTERNET_WEATHER_SOURCE, now: datetime | None = None
    ) -> None:
        """Keep the latest submitted reading of `source` (a-z and _, 1..32 characters; a source beyond
        contract.MAX_WEATHER_SOURCES is refused with ValidationError). None clears that source only.

        With `now`, a reading measured more than weather_rules.FUTURE_TOLERANCE_SECONDS after it is refused
        with ValidationError and nothing is stored. Which source's reading decides is chosen when it is used.
        """
        self._weather.set(weather, source, now)

    def set_time_zone(self, new_zone: ZoneInfo, now: datetime) -> None:
        """Switch the device zone without giving the same day's watering twice.

        The starts in the new zone that would repeat a watering already due today in the old one are claimed
        (ScheduledStarts.claim_repeated_starts: the zone moved west and the wall time comes back); a later
        start is a new day's watering and runs (e.g. a move east across midnight). Limitation: after a large
        westward move the next start can fall on a local date that is already claimed, so it is skipped.
        Every clock-step guard is cleared: a person changed the zone, so the next starts may come sooner.

        The zone always changes. A claim failing with StoreError latches the store failure and is raised;
        a busy store is logged and the remaining starts are remembered in memory only; any other failure of
        a claim is logged and only that program's claim is skipped.
        """
        if not isinstance(new_zone, ZoneInfo):
            raise ValidationError(f'new_zone must be a ZoneInfo, got {new_zone!r}')
        _require_aware(now)
        try:
            if schedule.clock_is_valid(now):
                self._latching_store_failure(
                    lambda: self._scheduled_starts.claim_repeated_starts(self._zone, new_zone, now))
            self._latching_store_failure(self._scheduled_starts.forget_all_guards)
        finally:
            # The device is in the new zone whatever the claims did; a failed store is raised after this.
            self._zone = new_zone

    # Read-only views

    @property
    def time_zone(self) -> ZoneInfo:
        """The device zone the schedule uses now (changed only by set_time_zone)."""
        return self._zone

    def zones(self) -> list[Zone]:
        return self._latching_store_failure(self._catalog.zones)

    def programs(self) -> list[Program]:
        return self._latching_store_failure(self._catalog.programs)

    def status(self, now: datetime, now_monotonic: float) -> CoreStatus:
        """Raises only for a naive `now`. The weather shown is the reading the upcoming decision is made with."""
        weather_source, weather = self._weather.current(now) or ('', None)
        upcoming = self._upcoming(now, now_monotonic, weather) if self._automatic_allowed(now) else None
        self._observe_runner(now_monotonic)
        return CoreStatus(
            active=self._runner.snapshot(now_monotonic),
            clock_valid=schedule.clock_is_valid(now),
            store_failed=self._store_failed,
            store_error=self._store_error,
            valves_reachable=self._valves.reachable,
            automatic_allowed=self._automatic_allowed(now),
            weather=weather,
            upcoming=upcoming,
            last_decisions=self._results.latest(),
            close_pending=self._valves.close_owed,
            weather_source=weather_source,
        )

    # Ticking

    def _tick_safely(self, now: datetime, now_monotonic: float) -> None:
        if self._store_failed:
            # A failure latched by a method without a clock is made safe here, at most one tick later.
            self._stop_after_store_failure(now, now_monotonic)
            return
        try:
            self._tick_runner(now, now_monotonic)
            if self._automatic_allowed(now):
                self._scheduled_starts.start_due(now, now_monotonic, self._zone, self._current_weather(now))
        except StoreBusyError as error:
            # Not raised and not latched: nothing is damaged. Unclaimed starts are claimed on the next tick.
            self._note_busy_store(error)
        except StoreError as error:
            # Not raised: store_failed in the status is the report, and watering has been stopped.
            self._enter_store_failed(error, now, now_monotonic)
        except Exception as error:
            # Not raised: the loop must survive a failure that belongs to no single program (e.g. the
            # catalog cannot be read). The runner has made itself safe; due starts are retried next tick.
            if self._scheduled_starts.is_first_tick_failure(now.astimezone(self._zone).date()):
                _LOG.error('tick failed; retrying on the next tick', exc_info=error)
        else:
            self._note_store_answers()

    def _note_busy_store(self, error: StoreBusyError) -> None:
        if not self._store_busy:
            _LOG.warning('the database is locked by another process; retrying on the next ticks: %s', error)
        self._store_busy = True

    def _note_store_answers(self) -> None:
        if self._store_busy:
            _LOG.info('the database answers again')
        self._store_busy = False

    def _tick_runner(self, now: datetime, now_monotonic: float) -> None:
        try:
            self._runner.tick(now, now_monotonic)
            self._skip_steps_of_deleted_programs(now, now_monotonic)
            self._run_watch.check(now, now_monotonic)
        except ValveError as error:
            # Not raised: the runner has already gone idle and sent a close (retried by the tick if it
            # failed), valves_reachable shows it, and the programs due now must still be started.
            _LOG.warning('valve call failed while watering; the plan was abandoned: %s', error)

    def _follow_up_valves(self, now_monotonic: float) -> None:
        # While a step runs it owns the valve: its own close or next open settles what is owed.
        if self._runner.snapshot(now_monotonic) is None:
            self._valves.follow_up_when_idle(now_monotonic)

    def _skip_steps_of_deleted_programs(self, now: datetime, now_monotonic: float) -> None:
        deleted, self._deleted_program_ids = self._deleted_program_ids, set()
        active = self._runner.snapshot(now_monotonic)
        if active is not None and active.program_id in deleted:
            self._runner.skip_step(now, now_monotonic)

    def _observe_runner(self, now_monotonic: float) -> None:
        self._results.observe(self._runner.snapshot(now_monotonic))

    # Scheduling

    def _current_weather(self, now: datetime) -> Weather | None:
        chosen = self._weather.current(now)
        return None if chosen is None else chosen[1]

    def _automatic_allowed(self, now: datetime) -> bool:
        return schedule.clock_is_valid(now) and not self._store_failed

    def _upcoming(self, now: datetime, now_monotonic: float, weather: Weather | None) -> UpcomingStart | None:
        try:
            return self._scheduled_starts.upcoming(now, self._zone, weather)
        except StoreError as error:
            # Not raised: the status is how a failed store is reported, and it says store_failed now.
            self._enter_store_failed(error, now, now_monotonic)
            return None

    # Store access and failure handling

    def _program_by_id(self, program_id: int) -> Program:
        program = self._stored_program(program_id)
        if program is None:
            raise ValidationError(f'program {program_id!r} does not exist')
        return program

    def _stored_program(self, program_id: int) -> Program | None:
        return next((program for program in self._catalog.programs() if program.id == program_id), None)

    def _refuse_after_store_failure(self) -> None:
        # A run that cannot be recorded must not water; the runner applies the same rule to a single write.
        if self._store_failed:
            raise StoreError('the database failed earlier; restart the service before watering')

    def _latching_store_failure(self, action: Callable[[], Result]) -> Result:
        """For methods without a clock: latch the failure; the next tick stops whatever runs. Busy is no failure."""
        try:
            return action()
        except StoreBusyError:
            raise
        except StoreError as error:
            self._latch_store_failure(error)
            raise

    def _guarded(self, action: Callable[[], Result], now: datetime, now_monotonic: float) -> Result:
        """Run a command; on a store failure make the core safe at once, then raise. Busy is no failure."""
        try:
            return action()
        except StoreBusyError:
            raise
        except StoreError as error:
            self._enter_store_failed(error, now, now_monotonic)
            raise
        finally:
            self._observe_runner(now_monotonic)

    def _latch_store_failure(self, error: StoreError) -> None:
        # The first failure is the reason watering stopped; later ones are its consequences.
        if not self._store_failed:
            self._store_error = str(error)
            _LOG.error('store failed; automatic watering stopped until the service restarts: %s', error)
        self._store_failed = True

    def _enter_store_failed(self, error: StoreError, now: datetime, now_monotonic: float) -> None:
        self._latch_store_failure(error)
        try:
            self._runner.stop(now, now_monotonic)
        except Exception as stop_error:
            # Not raised: the store failure is what matters and the runner has sent its close anyway;
            # a close that failed is owed and retried by the tick. Kept on the store error so it is not lost.
            error.add_note(f'stopping the run afterwards also failed: {stop_error!r}')
            _LOG.warning('stopping the run after the store failed also failed: %s', stop_error)

    def _stop_after_store_failure(self, now: datetime, now_monotonic: float) -> None:
        try:
            self._runner.stop(now, now_monotonic)
        except Exception as error:
            # Not raised: the store is already known to be broken and the runner has sent its close;
            # a close that did not arrive is owed and retried by the tick.
            _LOG.warning('stopping the run after the store failed did not complete: %s', error)
