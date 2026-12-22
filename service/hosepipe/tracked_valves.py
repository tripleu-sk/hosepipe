"""TrackedValves: the valve port as the core and its runner use it; every valve call passes here.

Because every call passes here, this is where a close that is still owed is remembered: a failed close
leaves a zone open that nobody tracks, and only the daemon's own deadline (up to an hour) would end it.
It is also where an unreachable daemon is noticed to be back while nobody sends a command.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TypeVar

from hosepipe.contract import ValveError, ValvePort, ValveState

Result = TypeVar('Result')

# The retry is part of the core's tick, so its failures belong in the core's log.
_LOG = logging.getLogger('hosepipe.core')

# While a close is owed and nothing runs, it is sent again this often until the daemon accepts it; while
# nothing is owed but the daemon is unreachable, its state is asked for this often until it answers.
CLOSE_RETRY_INTERVAL_SECONDS = 5


class TrackedValves:
    """Remembers whether the last valve call succeeded, including the calls the runner makes itself.

    Every failure of the port leaves as a ValveError (the original as its cause), so a broken socket is
    handled exactly like a refusal by the runner and the core.

    A close is owed after a close failed, and after an open failed: the daemon may have applied the open
    before the failure reached us. A later successful close pays it, and so does a successful open: the
    daemon closes every other zone on an open, and the runner tracks the zone it opened.
    """

    def __init__(self, valves: ValvePort, new_request_id: Callable[[], str]) -> None:
        self._valves = valves
        self._new_request_id = new_request_id
        self.reachable = True  # nothing has failed yet; start() replaces this with a real answer
        self.close_owed = False
        self._last_attempt_at: float | None = None  # monotonic seconds of the last follow-up of this outage
        self._follow_up_failure_logged = False

    def open_zone(self, zone: int, seconds: int, request_id: str) -> ValveState | None:
        """The daemon's state after the open, or None when the port did not report it."""
        return self._settling_the_close(lambda: self._valves.open_zone(zone, seconds, request_id))

    def close_zone(self, request_id: str) -> ValveState | None:
        """The daemon's state after the close, or None when the port did not report it."""
        return self._settling_the_close(lambda: self._valves.close_zone(request_id))

    def state(self) -> ValveState:
        valve_state = self._tracked(self._valves.state)
        self._forget_the_outage_once_settled()
        return valve_state

    def follow_up_when_idle(self, now_monotonic: float) -> None:
        """Settle what a failed call left behind, one call per CLOSE_RETRY_INTERVAL_SECONDS. Never raises.

        An owed close is sent again; with nothing owed but the daemon unreachable, its state is asked for, so
        `reachable` turns true once it is back. Call it only while nothing runs: a running step owns the valve,
        and its own close or next open settles the debt.
        """
        if self.reachable and not self.close_owed:
            return
        if not self._follow_up_is_due(now_monotonic):
            return
        try:
            if self.close_owed:
                self.close_zone(self._new_request_id())
            else:
                self.state()
        except Exception as error:
            # Not raised: the tick must survive. What is owed stays (close_pending and valves_reachable show
            # it) and is followed up after the interval; one log line per outage, so the log is not flooded.
            self._log_first_follow_up_failure(error)
            return
        _LOG.info('the valve daemon answers again')

    def _follow_up_is_due(self, now_monotonic: float) -> bool:
        if self._last_attempt_at is None:
            # The failed call that started the outage has no clock; it counts as an attempt made now, so a
            # daemon that just failed is not asked again within the same tick.
            self._last_attempt_at = now_monotonic
            return False
        if now_monotonic - self._last_attempt_at < CLOSE_RETRY_INTERVAL_SECONDS:
            return False
        self._last_attempt_at = now_monotonic
        return True

    def _log_first_follow_up_failure(self, error: Exception) -> None:
        if self._follow_up_failure_logged:
            return
        self._follow_up_failure_logged = True
        what = 'closing the valve' if self.close_owed else 'reaching the valve daemon'
        _LOG.warning('%s failed; retrying every %s s until the daemon answers: %s',
                     what, CLOSE_RETRY_INTERVAL_SECONDS, error)

    def _forget_the_outage_once_settled(self) -> None:
        if self.close_owed or not self.reachable:
            return
        self._last_attempt_at = None
        self._follow_up_failure_logged = False

    def _settling_the_close(self, call: Callable[[], object]) -> ValveState | None:
        try:
            reply = self._tracked(call)
        except ValveError:
            self.close_owed = True
            raise
        self.close_owed = False
        self._forget_the_outage_once_settled()
        # A port that answers nothing (older fakes, None) leaves the state unknown rather than wrong.
        return reply if isinstance(reply, ValveState) else None

    def _tracked(self, call: Callable[[], Result]) -> Result:
        try:
            result = call()
        except ValveError:
            self.reachable = False
            raise
        except Exception as error:
            self.reachable = False
            raise ValveError(f'valve daemon call failed: {error!r}') from error
        self.reachable = True
        return result
