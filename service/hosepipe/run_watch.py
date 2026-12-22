"""RunWatch: notices that the valve daemon no longer holds the step the runner believes is watering.

The daemon closes every valve when it starts, and its unit restarts it on a watchdog. A daemon restart in the
middle of a run would otherwise go unnoticed: the core would show a zone watering that is closed, journal it
COMPLETED and go on with the plan as if nothing happened.

So while a step runs, the daemon's state is asked for at most once per CLOSE_RETRY_INTERVAL_SECONDS (the
first look comes one interval after the run is first seen). An answer that shows another zone, no zone, or
less time left than the runner's by more than RUN_REMAINING_TOLERANCE_SECONDS means the run is not what we
think: the step is finished as INTERRUPTED, the plan is dropped (queued scheduled programs become CANCELLED or
CUT_SHORT through the usual bookkeeping) and one close is sent. A state call that fails is no mismatch: the
run goes on, valves_reachable shows the failure, and the daemon's own deadline remains the backstop.
"""
from __future__ import annotations

import logging
from datetime import datetime

from hosepipe.contract import ValveError, ValveState
from hosepipe.runner import ActiveRun, Runner
from hosepipe.tracked_valves import CLOSE_RETRY_INTERVAL_SECONDS, TrackedValves

# Part of the core's tick, so its notes belong in the core's log.
_LOG = logging.getLogger('hosepipe.core')

# Rounding to whole seconds on both sides and the time between our clock reading and the daemon's account for
# a second or two; a restarted daemon or a different deadline differs by far more.
RUN_REMAINING_TOLERANCE_SECONDS = 5


def _daemon_holds(active: ActiveRun, valve_state: ValveState) -> bool:
    if valve_state.zone not in (0, active.zone):
        return False
    # No zone open at all is still fine in the last seconds of a step: the daemon's deadline may come first.
    daemon_remaining = valve_state.remaining_seconds if valve_state.zone == active.zone else 0
    return daemon_remaining >= active.remaining_seconds - RUN_REMAINING_TOLERANCE_SECONDS


class RunWatch:
    def __init__(self, runner: Runner, valves: TrackedValves) -> None:
        self._runner = runner
        self._valves = valves
        self._last_look_at: float | None = None  # monotonic seconds; None while nothing runs

    def check(self, now: datetime, now_monotonic: float) -> None:
        """Call from the tick after the runner's own tick. Raises what Runner.interrupt raises."""
        active = self._runner.snapshot(now_monotonic)
        if active is None:
            self._last_look_at = None
            return
        if not self._look_is_due(now_monotonic):
            return
        try:
            valve_state = self._valves.state()
        except ValveError as error:
            # Not raised and not a mismatch: an unreachable daemon is not a restarted one. valves_reachable
            # shows it, and the daemon's own deadline ends the step if we never hear from it again.
            _LOG.debug('valve state unknown while zone %s waters: %s', active.zone, error)
            return
        if _daemon_holds(active, valve_state):
            return
        _LOG.warning(
            'the valve daemon reports zone %s with %s s left while zone %s should water %s s more; it has '
            'probably restarted, so the run is ended as interrupted',
            valve_state.zone, valve_state.remaining_seconds, active.zone, active.remaining_seconds,
        )
        self._runner.interrupt(now)

    def _look_is_due(self, now_monotonic: float) -> bool:
        if self._last_look_at is None:
            # The open that started the run answered with the daemon's state; the first look is an interval later.
            self._last_look_at = now_monotonic
            return False
        if now_monotonic - self._last_look_at < CLOSE_RETRY_INTERVAL_SECONDS:
            return False
        self._last_look_at = now_monotonic
        return True
