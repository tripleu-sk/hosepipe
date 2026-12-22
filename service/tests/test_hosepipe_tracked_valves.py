import itertools
import logging
import unittest

from hosepipe.contract import ValveError, ValveState
from hosepipe.tracked_valves import CLOSE_RETRY_INTERVAL_SECONDS, TrackedValves

FAILURE_COUNT = 3  # enough failed retries to show one log line per outage


def setUpModule():
    # Retry failures are logged; keep the test output readable. assertLogs still sees them.
    logging.getLogger('hosepipe.core').addHandler(logging.NullHandler())


class ScriptedValves:
    """A valve port whose next calls raise the queued errors, then succeed."""

    def __init__(self):
        self.errors = []
        self.calls = []

    def open_zone(self, zone, seconds, request_id):
        self._call(('open', zone, seconds, request_id))

    def close_zone(self, request_id):
        self._call(('close', request_id))

    def state(self):
        self._call(('state',))
        return ValveState(3, 42)

    def _call(self, call):
        self.calls.append(call)
        if self.errors:
            raise self.errors.pop(0)


class ReachabilityTest(unittest.TestCase):
    def setUp(self):
        self.port = ScriptedValves()
        self.valves = TrackedValves(self.port, lambda: 'req-retry')

    def test_calls_reach_the_port_unchanged(self):
        self.valves.open_zone(2, 60, 'req-1')
        self.valves.close_zone('req-2')
        self.assertEqual(self.valves.state(), ValveState(3, 42))
        self.assertEqual(self.port.calls, [('open', 2, 60, 'req-1'), ('close', 'req-2'), ('state',)])

    def test_open_and_close_pass_the_daemon_state_on_and_none_means_unknown(self):
        self.port.open_zone = lambda zone, seconds, request_id: ValveState(zone, seconds - 5)
        self.port.close_zone = lambda request_id: ValveState(0, 0)
        self.assertEqual(self.valves.open_zone(2, 60, 'req-1'), ValveState(2, 55))
        self.assertEqual(self.valves.close_zone('req-2'), ValveState(0, 0))
        self.port.open_zone = lambda zone, seconds, request_id: None
        self.port.close_zone = lambda request_id: 'not a state'
        self.assertIsNone(self.valves.open_zone(2, 60, 'req-3'))
        self.assertIsNone(self.valves.close_zone('req-4'))

    def test_reachable_until_a_call_fails_and_again_after_one_succeeds(self):
        self.assertTrue(self.valves.reachable)
        self.port.errors.append(ValveError('refused'))
        with self.assertRaises(ValveError):
            self.valves.state()
        self.assertFalse(self.valves.reachable)
        self.valves.state()
        self.assertTrue(self.valves.reachable)

    def test_a_valve_error_leaves_unchanged(self):
        refusal = ValveError('refused')
        self.port.errors.append(refusal)
        with self.assertRaises(ValveError) as raised:
            self.valves.open_zone(1, 60, 'req-1')
        self.assertIs(raised.exception, refusal)

    def test_any_other_failure_leaves_as_a_valve_error_caused_by_it(self):
        broken = OSError('broken pipe')
        self.port.errors.append(broken)
        with self.assertRaises(ValveError) as raised:
            self.valves.close_zone('req-1')
        self.assertIs(raised.exception.__cause__, broken)
        self.assertFalse(self.valves.reachable)


class CloseDebtTest(unittest.TestCase):
    def setUp(self):
        self.port = ScriptedValves()
        self.request_ids = itertools.count(1)
        self.valves = TrackedValves(self.port, lambda: f'retry-{next(self.request_ids)}')

    def fail_close(self, error=None):
        self.port.errors.append(error or ValveError('close refused'))
        with self.assertRaises(ValveError):
            self.valves.close_zone('req-close')

    def closes_sent(self):
        return [call for call in self.port.calls if call[0] == 'close']

    def test_nothing_is_owed_at_first_or_after_a_failed_state_query(self):
        self.assertFalse(self.valves.close_owed)
        self.port.errors.append(ValveError('refused'))
        with self.assertRaises(ValveError):
            self.valves.state()
        self.assertFalse(self.valves.close_owed)

    def test_a_failed_close_is_owed_until_a_close_succeeds(self):
        self.fail_close()
        self.assertTrue(self.valves.close_owed)
        self.valves.close_zone('req-again')
        self.assertFalse(self.valves.close_owed)

    def test_a_failed_open_is_owed_because_the_daemon_may_have_applied_it(self):
        for error in (ValveError('refused'), OSError('broken pipe')):
            with self.subTest(error=error):
                self.port.errors.append(error)
                with self.assertRaises(ValveError):
                    self.valves.open_zone(1, 60, 'req-open')
                self.assertTrue(self.valves.close_owed)
                self.valves.open_zone(2, 60, 'req-next')  # the daemon closes every other zone on an open
                self.assertFalse(self.valves.close_owed)

    def test_retry_sends_nothing_when_nothing_is_owed(self):
        self.valves.follow_up_when_idle(0.0)
        self.valves.follow_up_when_idle(100.0)
        self.assertEqual(self.port.calls, [])

    def test_retry_waits_an_interval_after_each_attempt_and_uses_a_fresh_request_id(self):
        self.fail_close()
        self.port.errors.append(ValveError('still down'))
        for now_monotonic in (10.0, 11.0, 14.9):  # the first look starts the interval
            self.valves.follow_up_when_idle(now_monotonic)
        self.assertEqual(len(self.closes_sent()), 1)
        self.valves.follow_up_when_idle(10.0 + CLOSE_RETRY_INTERVAL_SECONDS)
        self.valves.follow_up_when_idle(10.0 + 2 * CLOSE_RETRY_INTERVAL_SECONDS - 0.1)
        self.valves.follow_up_when_idle(10.0 + 2 * CLOSE_RETRY_INTERVAL_SECONDS)
        self.assertEqual(self.closes_sent(), [('close', 'req-close'), ('close', 'retry-1'), ('close', 'retry-2')])
        self.assertFalse(self.valves.close_owed)

    def test_a_paid_debt_sends_nothing_more(self):
        self.fail_close()
        self.valves.follow_up_when_idle(0.0)
        self.valves.follow_up_when_idle(CLOSE_RETRY_INTERVAL_SECONDS)
        for seconds in range(1, 10):
            self.valves.follow_up_when_idle(CLOSE_RETRY_INTERVAL_SECONDS * (1 + seconds))
        self.assertEqual(len(self.closes_sent()), 2)

    def test_retry_never_raises_and_keeps_the_debt(self):
        self.fail_close()
        self.port.errors += [OSError('broken pipe'), ValveError('refused')]
        for attempt in range(3):
            self.valves.follow_up_when_idle(attempt * CLOSE_RETRY_INTERVAL_SECONDS)
        self.assertTrue(self.valves.close_owed)
        self.assertFalse(self.valves.reachable)

    def test_a_failing_request_id_source_does_not_escape_the_retry(self):
        def broken_request_id():
            raise RuntimeError('no randomness')

        valves = TrackedValves(self.port, broken_request_id)
        self.port.errors.append(ValveError('close refused'))
        with self.assertRaises(ValveError):
            valves.close_zone('req-close')
        valves.follow_up_when_idle(0.0)
        with self.assertLogs('hosepipe.core', level='WARNING'):
            valves.follow_up_when_idle(CLOSE_RETRY_INTERVAL_SECONDS)
        self.assertTrue(valves.close_owed)

    def test_failed_retries_are_logged_once_per_outage(self):
        for outage in range(2):
            with self.subTest(outage=outage):
                start = outage * 100.0
                self.fail_close()
                self.port.errors += [ValveError('still down')] * FAILURE_COUNT
                with self.assertLogs('hosepipe.core', level='WARNING') as logs:
                    for attempt in range(FAILURE_COUNT + 2):
                        self.valves.follow_up_when_idle(start + attempt * CLOSE_RETRY_INTERVAL_SECONDS)
                self.assertEqual(len(logs.records), 1)
                self.assertFalse(self.valves.close_owed)


class ReachabilityProbeTest(unittest.TestCase):
    """With nothing owed but the daemon unreachable, the idle follow-up asks for its state once per interval."""

    def setUp(self):
        self.port = ScriptedValves()
        self.valves = TrackedValves(self.port, lambda: 'req-retry')

    def fail_state(self):
        self.port.errors.append(ValveError('daemon absent'))
        with self.assertRaises(ValveError):
            self.valves.state()

    def state_queries(self):
        return self.port.calls.count(('state',))

    def test_an_unreachable_daemon_is_asked_once_per_interval_until_it_answers(self):
        self.fail_state()
        self.port.errors.append(ValveError('still absent'))
        for now_monotonic in (10.0, 11.0, 10.0 + CLOSE_RETRY_INTERVAL_SECONDS - 0.1):  # the first look starts it
            self.valves.follow_up_when_idle(now_monotonic)
        self.assertEqual(self.state_queries(), 1)
        self.valves.follow_up_when_idle(10.0 + CLOSE_RETRY_INTERVAL_SECONDS)
        self.assertFalse(self.valves.reachable)
        self.valves.follow_up_when_idle(10.0 + 2 * CLOSE_RETRY_INTERVAL_SECONDS)
        self.assertTrue(self.valves.reachable)
        for attempt in range(3, 10):
            self.valves.follow_up_when_idle(10.0 + attempt * CLOSE_RETRY_INTERVAL_SECONDS)
        self.assertEqual(self.state_queries(), 3)
        self.assertNotIn('close', [call[0] for call in self.port.calls])

    def test_one_call_per_interval_covers_an_owed_close_and_reachability(self):
        self.port.errors.append(ValveError('close refused'))
        with self.assertRaises(ValveError):
            self.valves.close_zone('req-close')
        self.valves.follow_up_when_idle(0.0)
        self.valves.follow_up_when_idle(CLOSE_RETRY_INTERVAL_SECONDS)
        self.assertEqual(self.port.calls, [('close', 'req-close'), ('close', 'req-retry')])
        self.assertEqual((self.valves.reachable, self.valves.close_owed), (True, False))

    def test_failing_probes_never_raise_and_are_logged_once(self):
        self.fail_state()
        self.port.errors += [OSError('broken pipe')] * FAILURE_COUNT
        with self.assertLogs('hosepipe.core', level='WARNING') as logs:
            for attempt in range(FAILURE_COUNT + 1):
                self.valves.follow_up_when_idle(attempt * CLOSE_RETRY_INTERVAL_SECONDS)
        self.assertEqual(len(logs.records), 1)
        self.assertFalse(self.valves.reachable)


if __name__ == '__main__':
    unittest.main()
