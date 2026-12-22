"""Start results: what happened to the most recent scheduled start of every program (last_decisions).

A started program's steps can wait in the runner behind other work, and queued work follows the catalog,
so its result is kept true while its steps wait: steps removed before they ran turn STARTED into CANCELLED
or CUT_SHORT. Pure bookkeeping: it only looks at the runner's snapshots and never touches a valve.
"""
from __future__ import annotations

import enum
from collections.abc import Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType

from hosepipe.contract import Decision, Occurrence
from hosepipe.runner import ActiveRun

# A failed start gave no water and its weather decision is unknown.
NO_DOSE = Decision(percent=0, weather_used=False)


class StartOutcome(enum.Enum):
    STARTED = 'started'  # handed to the runner; it may be queued behind a run in progress
    SKIPPED = 'skipped'  # the weather rules said skip
    NOTHING_TO_WATER = 'nothing_to_water'  # none of the program's zones is marked used
    VALVE_FAILED = 'valve_failed'  # the valve daemon refused or could not be reached
    CANCELLED = 'cancelled'  # all its steps were removed before any of them watered
    CUT_SHORT = 'cut_short'  # some of its steps watered (or still will), others were removed before they ran
    FAILED = 'failed'  # an unexpected error or a damaged program row; logged, nothing watered
    # Claimed but refused: its last scheduled start was less than MIN_SECONDS_BETWEEN_SCHEDULED_STARTS ago on
    # the monotonic clock, so the wall clock has been stepped forward. Nothing watered.
    CLOCK_JUMP = 'clock_jump'
    QUEUE_FULL = 'queue_full'  # claimed but refused: the runner's plan is full (MAX_QUEUED_*); nothing watered


@dataclass(frozen=True)
class StartResult:
    """What happened to the most recent scheduled start of one program.

    For FAILED the decision is NO_DOSE. When the program row is too damaged to compute its start, the
    occurrence carries the local date and the instant at which the failure was noticed.
    """

    occurrence: Occurrence
    outcome: StartOutcome
    decision: Decision


@dataclass
class _ScheduledPlan:
    """A STARTED program whose steps the runner still holds."""

    result: StartResult
    pending_steps: int  # its steps still in the runner, the running one included
    running_position: int = 0  # plan position of its step that ran at the last look; 0 = none ran
    has_watered: bool = False  # one of its steps has been opened
    lost_steps: bool = False  # steps of it were removed before they ran


def _steps_held(program_id: int, active: ActiveRun | None) -> int:
    if active is None:
        return 0
    running = 1 if active.program_id == program_id else 0
    return running + active.queued_program_ids.count(program_id)


def _running_position(program_id: int, active: ActiveRun | None, held: int, pending: int) -> int:
    """Plan position of the scheduled program's step that runs now; 0 when none of its scheduled steps runs.

    The running step is one of the scheduled ones only when no manual step of the same program is held
    besides them (held == pending), because the scheduled steps are the last ones of that program.
    """
    if pending == 0 or active.program_id != program_id or held != pending:
        return 0
    return active.position


class StartResults:
    """last_decisions: the latest scheduled start of every program, kept true while its steps wait.

    It looks at the runner after every change (observe). Between two looks a program can lose at most its
    running step the normal way (the step ended, or a person stopped or skipped it); any further missing
    step was removed before it ran. A person stopping or skipping a step that waters is not a removal.
    Scheduled steps are always the last of their program's steps in the runner (they are appended), so a
    manual run of the same program ahead of them is not mistaken for them.
    """

    def __init__(self) -> None:
        self._latest: dict[int, StartResult] = {}
        self._in_runner: dict[int, _ScheduledPlan] = {}

    def latest(self) -> Mapping[int, StartResult]:
        return MappingProxyType(dict(self._latest))

    def record(self, result: StartResult) -> None:
        program_id = result.occurrence.program_id
        self._latest[program_id] = result
        self._in_runner.pop(program_id, None)

    def record_started(self, result: StartResult, step_count: int) -> None:
        program_id = result.occurrence.program_id
        self._latest[program_id] = result
        # shortcut: a second start of a program whose first start still waits replaces the first's
        # bookkeeping; that needs more than a day of queued watering. Key by occurrence if it ever happens.
        self._in_runner[program_id] = _ScheduledPlan(result, step_count)

    def plan_replaced(self) -> None:
        """The runner's whole plan is about to be replaced by a manual one: nothing of it stays."""
        self.observe(None)

    def observe(self, active: ActiveRun | None) -> None:
        for program_id, plan in list(self._in_runner.items()):
            self._follow(program_id, plan, active)

    def _follow(self, program_id: int, plan: _ScheduledPlan, active: ActiveRun | None) -> None:
        held = _steps_held(program_id, active)
        pending = min(plan.pending_steps, held)
        running_position = _running_position(program_id, active, held, pending)
        # Its step that ran at the last look has ended since (finished, stopped or skipped): not a removal.
        normally_ended = 1 if plan.running_position not in (0, running_position) else 0
        if pending < plan.pending_steps - normally_ended:
            plan.lost_steps = True
        plan.pending_steps = pending
        plan.running_position = running_position
        plan.has_watered = plan.has_watered or running_position > 0
        if plan.lost_steps:
            some_water = plan.has_watered or pending > 0
            outcome = StartOutcome.CUT_SHORT if some_water else StartOutcome.CANCELLED
            self._latest[program_id] = replace(plan.result, outcome=outcome)
        if pending == 0:
            del self._in_runner[program_id]
