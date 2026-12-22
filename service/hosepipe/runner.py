"""Runner: the single owner of "what is watering right now".

A pure state machine. It never reads a clock and never sleeps: the caller passes the wall-clock
`now` (for the history) and `now_monotonic` seconds (for durations, so a wall-clock jump can neither
lengthen nor shorten a run) into every method.

Ticking: the caller must tick at least once a second. A late tick delays the plan, it never shortens
or drops a step: it ends the current step at the late `now` and opens the next one for its full time.

Safety: every open request carries the exact remaining seconds of its step, so the valve daemon's own
deadline closes the valve if this service dies. When the daemon's reply to an open shows fewer seconds than
asked (it clamped to its own limit), the step is shortened to the daemon's figure: the runner must never
believe a zone waters longer than the daemon keeps it open. After the LAST step completes the runner still sends
a close: the daemon's deadline can be later than ours (an extend whose acknowledgement was lost,
rounding up to whole seconds), and the end of a plan must not depend on the two clocks agreeing.

The plan is bounded: start_steps and append_steps refuse (QueueFullError) a plan whose running and queued
seconds would exceed MAX_QUEUED_SECONDS or whose queued steps would exceed MAX_QUEUED_STEPS, before any
valve call or history write, so no flood of starts can queue days of watering.

Queued work can be pruned (drop_queued_zone, drop_queued_program) without touching the running step, so
the plan follows the catalog when a zone is marked unused or a program is disabled or deleted.

Invariant: after any method returns or raises, the runner either tracks the zone that is open at the
daemon or has sent a close for it. Any failure of the valve port or the journal while a plan runs
abandons the plan, sends a close and leaves the runner idle and reusable; the original error is raised.
"""
from __future__ import annotations

import logging
import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from .contract import (
    MAX_QUEUED_SECONDS,
    MAX_QUEUED_STEPS,
    MAX_ZONE_MINUTES,
    SECONDS_PER_MINUTE,
    ZONE_COUNT,
    Journal,
    QueueFullError,
    RunOutcome,
    RunStep,
    ValidationError,
    ValvePort,
    ValveState,
)

MAX_STEP_SECONDS = MAX_ZONE_MINUTES * SECONDS_PER_MINUTE

# The runner works for the core's tick and commands, so its notes belong in the core's log.
_LOG = logging.getLogger('hosepipe.core')


@dataclass(frozen=True)
class ActiveRun:
    zone: int
    program_id: int | None
    remaining_seconds: int
    total_seconds: int  # the step's length including extensions
    position: int  # 1-based position of the current step in the plan
    step_count: int
    queued_zones: tuple[int, ...]
    queued_program_ids: tuple[int | None, ...]  # one per queued step, in the order of queued_zones


@dataclass(frozen=True)
class _PlannedStep:
    # Each step keeps its own program: append_steps can queue another program's steps behind this one.
    step: RunStep
    program_id: int | None


def _planned(steps: tuple[RunStep, ...], program_id: int | None) -> tuple[_PlannedStep, ...]:
    return tuple(_PlannedStep(step, program_id) for step in steps)


@dataclass
class _CurrentStep:
    zone: int
    run_id: int
    ends_at: float  # monotonic seconds
    total_seconds: int


def _is_whole_number(value: object) -> bool:
    # bool is a subclass of int, but True is not a zone or a duration.
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_steps(steps: tuple[RunStep, ...]) -> None:
    if not steps:
        raise ValidationError('a plan needs at least one step')
    for step in steps:
        if not _is_whole_number(step.zone) or not 1 <= step.zone <= ZONE_COUNT:
            raise ValidationError(f'zone {step.zone!r} is not a whole number in 1..{ZONE_COUNT}')
        if not _is_whole_number(step.seconds) or not 1 <= step.seconds <= MAX_STEP_SECONDS:
            raise ValidationError(f'{step.seconds!r} seconds is not a whole number in 1..{MAX_STEP_SECONDS}')


def _refuse_beyond_capacity(queued_step_count: int, total_seconds: int) -> None:
    if queued_step_count > MAX_QUEUED_STEPS:
        raise QueueFullError(f'{queued_step_count} queued steps would exceed the limit of {MAX_QUEUED_STEPS}')
    if total_seconds > MAX_QUEUED_SECONDS:
        raise QueueFullError(f'{total_seconds} s of planned watering would exceed the limit of {MAX_QUEUED_SECONDS} s')


def _total_seconds(planned_steps: tuple[_PlannedStep, ...]) -> int:
    return sum(planned.step.seconds for planned in planned_steps)


def _granted_seconds(zone: int, requested: int, valve_state: object) -> int:
    """The daemon's remaining seconds when its reply shows `zone` open for less than `requested`, else `requested`.

    A reply without a state (None) or showing another zone is not a clamp; RunWatch notices such a mismatch.
    """
    if not isinstance(valve_state, ValveState) or valve_state.zone != zone:
        return requested
    if not 1 <= valve_state.remaining_seconds < requested:
        return requested
    _LOG.warning('the valve daemon keeps zone %s open for %s s instead of the %s s asked; using its figure',
                 zone, valve_state.remaining_seconds, requested)
    return valve_state.remaining_seconds


def _validate_extension(seconds: int) -> None:
    if not _is_whole_number(seconds) or seconds < 1:
        raise ValidationError(f'an extension must be a whole number of at least 1 second, got {seconds!r}')


class Runner:
    def __init__(self, valves: ValvePort, journal: Journal, new_request_id: Callable[[], str]) -> None:
        self._valves = valves
        self._journal = journal
        self._new_request_id = new_request_id
        self._plan: tuple[_PlannedStep, ...] = ()
        self._index = 0
        self._current: _CurrentStep | None = None

    def recover(self, now: datetime) -> None:
        """Call once at start-up. Whatever the daemon holds belongs to a previous life; never resume it.

        The open history records are interrupted even when the close fails; the close error is raised
        afterwards, because an unreachable daemon at start-up must be visible to the caller.
        """
        self._reset()
        self._close_then_record(lambda: self._journal.interrupt_open_runs(now))

    def start_steps(
        self, steps: tuple[RunStep, ...], program_id: int | None, now: datetime, now_monotonic: float
    ) -> None:
        _validate_steps(steps)
        # The new plan replaces the old one: only its own steps count, its first one running.
        _refuse_beyond_capacity(len(steps) - 1, sum(step.seconds for step in steps))
        self._finish_current(now, RunOutcome.STOPPED)
        self._plan = _planned(steps, program_id)
        self._open_step(0, now, now_monotonic)

    def append_steps(
        self, steps: tuple[RunStep, ...], program_id: int | None, now: datetime, now_monotonic: float
    ) -> None:
        """Queue `steps` behind everything already planned, without touching the running step.

        When nothing runs this is exactly start_steps.
        """
        if self._current is None:
            self.start_steps(steps, program_id, now, now_monotonic)
            return
        _validate_steps(steps)
        queued = self._queued() + _planned(steps, program_id)
        running_seconds = max(0, math.ceil(self._current.ends_at - now_monotonic))
        _refuse_beyond_capacity(len(queued), running_seconds + _total_seconds(queued))
        self._plan += _planned(steps, program_id)

    def drop_queued_zone(self, zone: int) -> int:
        """Remove the queued steps of `zone`; the running step is left alone. Returns how many were removed."""
        return self._drop_queued(lambda planned: planned.step.zone == zone)

    def drop_queued_program(self, program_id: int) -> int:
        """Remove the queued steps of `program_id`; the running step is left alone. Returns how many were removed."""
        return self._drop_queued(lambda planned: planned.program_id == program_id)

    def stop(self, now: datetime, now_monotonic: float) -> None:
        self._end_plan(now, RunOutcome.STOPPED)

    def interrupt(self, now: datetime) -> None:
        """The daemon no longer holds the step we track (it restarted): end it as INTERRUPTED, drop the plan
        and send a close, since the daemon may be running something else. Raises like stop."""
        self._end_plan(now, RunOutcome.INTERRUPTED)

    def skip_step(self, now: datetime, now_monotonic: float) -> None:
        if self._current is None:
            return
        if self._index + 1 >= len(self._plan):
            self.stop(now, now_monotonic)
            return
        self._advance(now, now_monotonic, RunOutcome.STOPPED)

    def extend(self, seconds: int, now: datetime, now_monotonic: float) -> None:
        """Lengthen the current step. A step whose time is already up is settled exactly like tick would
        settle it, and nothing is extended: the person asked for more time on a zone that has ended, so
        the next step (if any) runs for its own planned time."""
        _validate_extension(seconds)
        current = self._current
        if current is None:
            return
        if now_monotonic >= current.ends_at:
            self.tick(now, now_monotonic)
            return
        added = min(seconds, MAX_STEP_SECONDS - current.total_seconds)
        if added < 1:
            return
        new_ends_at = current.ends_at + added
        remaining = max(1, math.ceil(new_ends_at - now_monotonic))
        # On failure the run stays as it was: the daemon still holds the old deadline, so nothing got
        # longer than planned.
        valve_state = self._valves.open_zone(current.zone, remaining, self._new_request_id())
        refused_seconds = remaining - _granted_seconds(current.zone, remaining, valve_state)
        previous_total = current.total_seconds
        current.ends_at = new_ends_at - refused_seconds
        current.total_seconds += added - refused_seconds
        if current.total_seconds > previous_total:
            self._record_extension(current)

    def _record_extension(self, current: _CurrentStep) -> None:
        """Let the history know the step's new length, so an interruption is counted up to its real end."""
        try:
            self._journal.extend_run(current.run_id, current.total_seconds)
        except Exception as error:
            # Not raised: the valve is open for the extension already, and a history that under-counts must never
            # stop or shorten watering. The record keeps its old planned_seconds.
            _LOG.warning('run %s: its extension to %s s could not be recorded: %s',
                         current.run_id, current.total_seconds, error)

    def tick(self, now: datetime, now_monotonic: float) -> None:
        current = self._current
        if current is None or now_monotonic < current.ends_at:
            return
        if self._index + 1 >= len(self._plan):
            run_id = current.run_id
            self._reset()
            # The daemon's deadline can be later than ours (an extend whose acknowledgement was lost,
            # rounding up to whole seconds), so the last step is closed explicitly instead of trusting it.
            self._close_then_record(lambda: self._journal.finish_run(run_id, now, RunOutcome.COMPLETED))
            return
        self._advance(now, now_monotonic, RunOutcome.COMPLETED)

    def snapshot(self, now_monotonic: float) -> ActiveRun | None:
        current = self._current
        if current is None:
            return None
        return ActiveRun(
            zone=current.zone,
            program_id=self._plan[self._index].program_id,
            remaining_seconds=max(0, math.ceil(current.ends_at - now_monotonic)),
            total_seconds=current.total_seconds,
            position=self._index + 1,
            step_count=len(self._plan),
            queued_zones=tuple(planned.step.zone for planned in self._queued()),
            queued_program_ids=tuple(planned.program_id for planned in self._queued()),
        )

    def _queued(self) -> tuple[_PlannedStep, ...]:
        return self._plan[self._index + 1 :]

    def _drop_queued(self, is_dropped: Callable[[_PlannedStep], bool]) -> int:
        # No valve call and no history write: a queued step has neither an open valve nor a record yet.
        queued = self._queued()
        kept = tuple(planned for planned in queued if not is_dropped(planned))
        self._plan = self._plan[: self._index + 1] + kept
        return len(queued) - len(kept)

    def _advance(self, now: datetime, now_monotonic: float, outcome: RunOutcome) -> None:
        """End the current step and open the next directly: the daemon closes the old zone itself."""
        next_index = self._index + 1
        self._finish_current(now, outcome)
        self._open_step(next_index, now, now_monotonic)

    def _open_step(self, index: int, now: datetime, now_monotonic: float) -> None:
        planned = self._plan[index]
        step = planned.step
        self._index = index
        try:
            valve_state = self._valves.open_zone(step.zone, step.seconds, self._new_request_id())
        except Exception as error:
            # Any failure (a refusal or a broken socket) may have left the zone open: close and go idle.
            # No record exists yet (start_run comes after a successful open), so nothing to finish.
            self._abandon_plan(error)
            raise
        seconds = _granted_seconds(step.zone, step.seconds, valve_state)
        try:
            run_id = self._journal.start_run(step.zone, planned.program_id, now, seconds)
        except Exception as error:
            # A run that cannot be recorded must not keep watering.
            self._abandon_plan(error)
            raise
        self._current = _CurrentStep(step.zone, run_id, now_monotonic + seconds, seconds)

    def _finish_current(self, now: datetime, outcome: RunOutcome) -> None:
        current = self._current
        if current is None:
            return
        self._current = None
        try:
            self._journal.finish_run(current.run_id, now, outcome)
        except Exception as error:
            # A history that cannot be written must stop watering, not leave the old valve open untracked.
            self._abandon_plan(error)
            raise

    def _end_plan(self, now: datetime, outcome: RunOutcome) -> None:
        if self._current is None:
            return
        run_id = self._current.run_id
        self._reset()
        # Even if the close fails the run is over for us; the daemon's deadline is the backstop.
        self._close_then_record(lambda: self._journal.finish_run(run_id, now, outcome))

    def _close_then_record(self, record_history: Callable[[], object]) -> None:
        """Close whatever is open, then write the history. Both are always attempted."""
        try:
            self._valves.close_zone(self._new_request_id())
        except Exception as close_error:
            try:
                record_history()
            except Exception as history_error:
                # A damaged history is the condition that must stop automatic watering, so it wins over
                # the valve error, which stays attached as the cause.
                raise history_error from close_error
            raise
        record_history()

    def _abandon_plan(self, error: Exception) -> None:
        """Drop the plan and close the valve; `error` is the failure the caller re-raises."""
        self._reset()
        try:
            self._valves.close_zone(self._new_request_id())
        except Exception as close_error:
            # Not raised: the caller re-raises `error`, which matters more, and the daemon's own deadline
            # remains the backstop. Recorded on `error` so the close failure is not lost.
            error.add_note(f'closing the valve afterwards also failed: {close_error!r}')

    def _reset(self) -> None:
        self._plan = ()
        self._index = 0
        self._current = None
