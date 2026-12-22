import itertools
import random
import unittest
from datetime import datetime, timedelta, timezone

from hosepipe import weather_rules
from hosepipe.contract import (
    MAX_PERCENT,
    MAX_QUEUED_SECONDS,
    MAX_QUEUED_STEPS,
    MAX_ZONE_MINUTES,
    SECONDS_PER_HOUR,
    ZONE_COUNT,
    Program,
    QueueFullError,
    RunOutcome,
    RunStep,
    StoreError,
    ValidationError,
    ValveError,
    ValveState,
)
from hosepipe.runner import Runner

START = datetime(2026, 12, 9, 6, 0, tzinfo=timezone.utc)
MAX_SECONDS = MAX_ZONE_MINUTES * 60


class FakeValves:
    def __init__(self):
        self.calls = []  # ('open', zone, seconds, request_id) or ('close', request_id)
        self.fail_open_times = 0
        self.open_error = ValveError('open refused')
        self.fail_close_times = 0

    def open_zone(self, zone, seconds, request_id):
        self.calls.append(('open', zone, seconds, request_id))
        if self.fail_open_times:
            self.fail_open_times -= 1
            raise self.open_error

    def close_zone(self, request_id):
        self.calls.append(('close', request_id))
        if self.fail_close_times:
            self.fail_close_times -= 1
            raise ValveError('close refused')

    def kinds(self):
        return [call[0] for call in self.calls]

    def request_ids(self):
        return [call[-1] for call in self.calls]


class FakeJournal:
    def __init__(self):
        self.runs = {}  # id -> dict
        self.interrupt_calls = []
        self.fail_start = False
        self.fail_finish = False
        self.fail_extend = False

    def start_run(self, zone, program_id, started_at, planned_seconds):
        if self.fail_start:
            raise StoreError('disk full')
        run_id = len(self.runs) + 1
        self.runs[run_id] = dict(
            zone=zone, program_id=program_id, started_at=started_at,
            planned_seconds=planned_seconds, ended_at=None, outcome=None,
        )
        return run_id

    def finish_run(self, run_id, ended_at, outcome):
        if self.fail_finish:
            raise StoreError('disk full')
        self.runs[run_id].update(ended_at=ended_at, outcome=outcome)

    def extend_run(self, run_id, planned_seconds):
        if self.fail_extend:
            raise StoreError('disk full')
        self.runs[run_id].update(planned_seconds=planned_seconds)

    def interrupt_open_runs(self, ended_at):
        self.interrupt_calls.append(ended_at)
        return 0

    def outcomes(self):
        return [run['outcome'] for run in self.runs.values()]


def at(seconds):
    return START + timedelta(seconds=seconds)


class RunnerTest(unittest.TestCase):
    def setUp(self):
        self.valves = FakeValves()
        self.journal = FakeJournal()
        counter = itertools.count(1)
        self.runner = Runner(self.valves, self.journal, lambda: f'req-{next(counter)}')

    def start(self, *steps, program_id=7, seconds=0):
        self.runner.start_steps(tuple(RunStep(*step) for step in steps), program_id, at(seconds), float(seconds))

    def test_three_step_plan_runs_to_the_end_by_ticks(self):
        self.start((1, 60), (2, 30), (3, 10))
        self.runner.tick(at(59), 59.0)
        self.assertEqual(self.valves.calls[-1][1:3], (1, 60))
        self.assertEqual(len(self.valves.calls), 1)
        self.runner.tick(at(60), 60.0)
        self.runner.tick(at(90), 90.0)
        self.runner.tick(at(100), 100.0)
        self.assertEqual([call[:3] for call in self.valves.calls[:3]], [('open', 1, 60), ('open', 2, 30), ('open', 3, 10)])
        self.assertEqual(self.valves.kinds(), ['open', 'open', 'open', 'close'])  # no gap between steps, one close at the end
        self.assertEqual(self.journal.outcomes(), [RunOutcome.COMPLETED] * 3)
        self.assertEqual(self.journal.runs[2]['started_at'], at(60))
        self.assertEqual(self.journal.runs[3]['ended_at'], at(100))
        self.assertEqual(self.journal.runs[1]['program_id'], 7)
        self.assertIsNone(self.runner.snapshot(100.0))

    def test_snapshot_reports_position_remaining_and_queue(self):
        self.start((1, 60), (2, 30), (3, 10))
        active = self.runner.snapshot(20.5)
        self.assertEqual((active.zone, active.program_id, active.remaining_seconds, active.total_seconds), (1, 7, 40, 60))
        self.assertEqual((active.position, active.step_count, active.queued_zones), (1, 3, (2, 3)))

    def test_stop_in_the_middle_closes_and_records_stopped(self):
        self.start((1, 60), (2, 30))
        self.runner.stop(at(10), 10.0)
        self.assertEqual(self.valves.kinds(), ['open', 'close'])
        self.assertEqual(self.journal.runs[1]['outcome'], RunOutcome.STOPPED)
        self.assertEqual(self.journal.runs[1]['ended_at'], at(10))
        self.assertIsNone(self.runner.snapshot(10.0))
        self.runner.tick(at(500), 500.0)
        self.assertEqual(len(self.valves.calls), 2)

    def test_stop_and_skip_are_noops_when_idle(self):
        self.runner.stop(at(0), 0.0)
        self.runner.skip_step(at(0), 0.0)
        self.runner.extend(10, at(0), 0.0)
        self.runner.tick(at(0), 0.0)
        self.assertEqual(self.valves.calls, [])
        self.assertEqual(self.journal.runs, {})

    def test_skip_starts_next_step_without_close(self):
        self.start((1, 60), (2, 30))
        self.runner.skip_step(at(5), 5.0)
        self.assertEqual(self.valves.kinds(), ['open', 'open'])
        self.assertEqual(self.journal.runs[1]['outcome'], RunOutcome.STOPPED)
        self.assertEqual(self.runner.snapshot(5.0).zone, 2)
        self.assertEqual(self.runner.snapshot(5.0).remaining_seconds, 30)

    def test_skip_on_last_step_behaves_like_stop(self):
        self.start((1, 60))
        self.runner.skip_step(at(5), 5.0)
        self.assertEqual(self.valves.kinds(), ['open', 'close'])
        self.assertEqual(self.journal.outcomes(), [RunOutcome.STOPPED])
        self.assertIsNone(self.runner.snapshot(5.0))

    def test_new_plan_replaces_running_one(self):
        self.start((1, 60), (2, 30))
        self.start((5, 20), seconds=10, program_id=None)
        self.assertEqual(self.valves.kinds(), ['open', 'open'])
        self.assertEqual(self.journal.runs[1]['outcome'], RunOutcome.STOPPED)
        active = self.runner.snapshot(10.0)
        self.assertEqual((active.zone, active.program_id, active.queued_zones, active.step_count), (5, None, (), 1))
        self.runner.tick(at(30), 30.0)
        self.assertEqual(self.journal.outcomes(), [RunOutcome.STOPPED, RunOutcome.COMPLETED])
        self.assertEqual(self.valves.kinds(), ['open', 'open', 'close'])  # old queue was dropped, plan end closes

    def test_extend_sends_new_open_with_fresh_id_and_records_the_new_planned_seconds(self):
        self.start((1, 60))
        self.runner.extend(30, at(20), 20.0)
        kind, zone, seconds, request_id = self.valves.calls[-1]
        self.assertEqual((kind, zone, seconds), ('open', 1, 70))
        self.assertNotEqual(request_id, self.valves.calls[0][3])
        self.assertEqual(self.journal.runs[1]['planned_seconds'], 90)
        self.runner.tick(at(89), 89.0)
        self.assertIsNotNone(self.runner.snapshot(89.0))
        self.runner.tick(at(90), 90.0)
        self.assertIsNone(self.runner.snapshot(90.0))
        self.assertEqual(self.journal.outcomes(), [RunOutcome.COMPLETED])

    def test_extend_is_capped_at_the_zone_maximum(self):
        self.start((1, MAX_SECONDS - 10))
        self.runner.extend(500, at(0), 0.0)
        self.assertEqual(self.valves.calls[-1][2], MAX_SECONDS)
        self.assertEqual(self.runner.snapshot(0.0).total_seconds, MAX_SECONDS)
        calls_before = len(self.valves.calls)
        self.runner.extend(5, at(1), 1.0)  # already at the cap
        self.assertEqual(len(self.valves.calls), calls_before)

    def test_extend_rejects_less_than_one_second(self):
        self.start((1, 60))
        with self.assertRaises(ValidationError):
            self.runner.extend(0, at(1), 1.0)
        with self.assertRaises(ValidationError):
            Runner(self.valves, self.journal, lambda: 'x').extend(-1, at(0), 0.0)

    def test_an_extension_the_history_cannot_record_still_waters_and_is_logged(self):
        self.start((1, 60))
        self.journal.fail_extend = True
        with self.assertLogs('hosepipe.core', 'WARNING') as logs:
            self.runner.extend(30, at(10), 10.0)
        self.assertEqual(len(logs.records), 1)
        self.assertEqual((self.runner.snapshot(10.0).remaining_seconds, self.journal.runs[1]['planned_seconds']),
                         (80, 60))
        self.runner.tick(at(89), 89.0)
        self.assertEqual(self.valves.kinds(), ['open', 'open'])  # still watering, nothing closed

    def test_failed_extend_leaves_run_unchanged(self):
        self.start((1, 60))
        self.valves.fail_open_times = 1
        with self.assertRaises(ValveError):
            self.runner.extend(30, at(10), 10.0)
        self.assertEqual(self.runner.snapshot(10.0).total_seconds, 60)
        self.assertEqual(self.runner.snapshot(10.0).remaining_seconds, 50)

    def test_wall_clock_jumps_do_not_change_when_a_step_ends(self):
        self.start((1, 60), (2, 30))
        self.runner.tick(at(-3600), 30.0)  # wall clock jumped back an hour
        self.assertEqual(self.runner.snapshot(30.0).zone, 1)
        self.runner.tick(at(+86400), 59.0)  # and forward a day
        self.assertEqual(self.runner.snapshot(59.0).zone, 1)
        self.runner.tick(at(-5), 60.0)
        self.assertEqual(self.runner.snapshot(60.0).zone, 2)

    def test_recover_closes_valve_and_interrupts_open_runs(self):
        self.runner.recover(at(3))
        self.assertEqual(self.valves.kinds(), ['close'])
        self.assertEqual(self.journal.interrupt_calls, [at(3)])
        self.assertIsNone(self.runner.snapshot(0.0))

    def test_every_request_id_is_unique(self):
        self.runner.recover(at(0))
        self.start((1, 60), (2, 30))
        self.runner.extend(10, at(1), 1.0)
        self.runner.skip_step(at(2), 2.0)
        self.runner.stop(at(3), 3.0)
        ids = self.valves.request_ids()
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(ids), 5)

    def test_validation_happens_before_any_side_effect(self):
        self.start((1, 60))
        calls_before = list(self.valves.calls)
        bad_plans = [(), ((0, 10),), ((ZONE_COUNT + 1, 10),), ((1, 0),), ((1, MAX_SECONDS + 1),), ((1, 10), (2, 0))]
        for plan in bad_plans:
            with self.assertRaises(ValidationError):
                self.start(*plan, seconds=5)
        self.assertEqual(self.valves.calls, calls_before)
        self.assertIsNone(self.journal.runs[1]['outcome'])
        self.assertEqual(self.runner.snapshot(5.0).zone, 1)

    def test_open_failure_drops_queue_closes_and_reraises(self):
        self.valves.fail_open_times = 1
        with self.assertRaises(ValveError):
            self.start((1, 60), (2, 30))
        self.assertEqual(self.valves.kinds(), ['open', 'close'])
        self.assertEqual(self.journal.runs, {})
        self.assertIsNone(self.runner.snapshot(0.0))

    def test_open_failure_on_next_step_keeps_previous_record_finished(self):
        self.start((1, 10), (2, 30), (3, 30))
        self.valves.fail_open_times = 1
        with self.assertRaises(ValveError):
            self.runner.tick(at(10), 10.0)
        self.assertEqual(self.journal.outcomes(), [RunOutcome.COMPLETED])
        self.assertEqual(self.valves.kinds(), ['open', 'open', 'close'])
        self.assertIsNone(self.runner.snapshot(10.0))
        self.runner.tick(at(100), 100.0)
        self.assertEqual(len(self.valves.calls), 3)  # queue dropped

    def test_second_valve_error_does_not_hide_the_first(self):
        self.valves.fail_open_times = 1
        self.valves.fail_close_times = 1
        with self.assertRaisesRegex(ValveError, 'open refused'):
            self.start((1, 60))
        self.assertIsNone(self.runner.snapshot(0.0))

    def test_close_failure_on_stop_still_finishes_record_and_reraises(self):
        self.start((1, 60))
        self.valves.fail_close_times = 1
        with self.assertRaises(ValveError):
            self.runner.stop(at(4), 4.0)
        self.assertEqual(self.journal.runs[1]['outcome'], RunOutcome.STOPPED)
        self.assertIsNone(self.runner.snapshot(4.0))

    def test_close_failure_on_skip_of_last_step_still_finishes_record(self):
        self.start((1, 60))
        self.valves.fail_close_times = 1
        with self.assertRaises(ValveError):
            self.runner.skip_step(at(4), 4.0)
        self.assertEqual(self.journal.outcomes(), [RunOutcome.STOPPED])
        self.assertIsNone(self.runner.snapshot(4.0))

    def test_start_run_failure_closes_valve_before_reraising(self):
        self.journal.fail_start = True
        with self.assertRaises(StoreError):
            self.start((1, 60), (2, 30))
        self.assertEqual(self.valves.kinds(), ['open', 'close'])
        self.assertIsNone(self.runner.snapshot(0.0))

    def test_journal_failure_on_finish_propagates(self):
        self.start((1, 60))
        self.journal.fail_finish = True
        with self.assertRaises(StoreError):
            self.runner.stop(at(1), 1.0)
        self.assertEqual(self.valves.kinds(), ['open', 'close'])


    # Regression tests for defects found by the verifier.

    def test_journal_failure_while_finishing_closes_valve_and_goes_idle(self):
        cases = {
            'new plan replaces a run': lambda: self.start((2, 60), seconds=5),
            'skip with a queued step': lambda: self.runner.skip_step(at(5), 5.0),
            'tick advances to the next step': lambda: self.runner.tick(at(60), 60.0),
        }
        for name, finishing_call in cases.items():
            with self.subTest(name):
                self.setUp()
                self.start((1, 60), (3, 30))
                self.journal.fail_finish = True
                with self.assertRaises(StoreError):
                    finishing_call()
                self.assertEqual(self.valves.kinds(), ['open', 'close'])
                self.assertIsNone(self.runner.snapshot(60.0))
                self.runner.tick(at(500), 500.0)
                self.assertEqual(len(self.valves.calls), 2)  # plan abandoned, nothing reopens

    def test_journal_failure_while_finishing_is_not_hidden_by_a_failing_close(self):
        self.start((1, 60))
        self.journal.fail_finish = True
        self.valves.fail_close_times = 1
        with self.assertRaises(StoreError):
            self.start((2, 60), seconds=5)
        self.assertEqual(self.valves.kinds(), ['open', 'close'])
        self.assertIsNone(self.runner.snapshot(5.0))

    def test_runner_is_usable_after_a_journal_failure_while_finishing(self):
        self.start((1, 60))
        self.journal.fail_finish = True
        with self.assertRaises(StoreError):
            self.start((2, 60), seconds=5)
        self.journal.fail_finish = False
        self.start((3, 60), seconds=6)
        self.assertEqual(self.runner.snapshot(6.0).zone, 3)

    def test_last_step_is_closed_even_if_the_daemon_kept_a_later_deadline(self):
        # An extend whose acknowledgement is lost: the daemon applied +600 s, the runner did not.
        self.start((1, 10))
        self.valves.calls.append(('open', 1, 605, 'lost-acknowledgement'))
        self.runner.tick(at(10), 10.0)
        self.assertEqual(self.valves.kinds()[-1], 'close')
        self.assertEqual(self.journal.outcomes(), [RunOutcome.COMPLETED])
        self.assertIsNone(self.runner.snapshot(10.0))

    def test_extend_after_the_last_step_ended_completes_it_and_opens_nothing(self):
        self.start((1, 60))
        self.runner.extend(5, at(100), 100.0)
        self.assertEqual(self.valves.kinds(), ['open', 'close'])
        self.assertIsNone(self.runner.snapshot(100.0))
        self.assertEqual(self.journal.outcomes(), [RunOutcome.COMPLETED])
        self.assertEqual(self.journal.runs[1]['ended_at'], at(100))

    def test_extend_after_a_step_ended_moves_on_without_extending_the_next_step(self):
        self.start((1, 60), (2, 30))
        self.runner.extend(5, at(60), 60.0)
        self.assertEqual([call[:3] for call in self.valves.calls], [('open', 1, 60), ('open', 2, 30)])
        active = self.runner.snapshot(60.0)
        self.assertEqual((active.zone, active.total_seconds, active.remaining_seconds), (2, 30, 30))
        self.assertEqual(self.journal.outcomes(), [RunOutcome.COMPLETED, None])

    def test_recover_interrupts_open_runs_even_when_close_fails(self):
        self.valves.fail_close_times = 1
        with self.assertRaises(ValveError):
            self.runner.recover(at(3))
        self.assertEqual(self.journal.interrupt_calls, [at(3)])

    def test_recover_drops_a_tracked_run(self):
        self.start((1, 60), (2, 30))
        self.runner.recover(at(3))
        self.assertIsNone(self.runner.snapshot(3.0))
        self.runner.tick(at(500), 500.0)
        self.assertEqual(self.valves.kinds(), ['open', 'close'])

    def test_stop_with_failing_close_and_finish_raises_store_error_caused_by_valve_error(self):
        self.start((1, 60))
        self.valves.fail_close_times = 1
        self.journal.fail_finish = True
        with self.assertRaises(StoreError) as raised:
            self.runner.stop(at(4), 4.0)
        self.assertIsInstance(raised.exception.__cause__, ValveError)
        self.assertEqual(self.valves.kinds(), ['open', 'close'])
        self.assertIsNone(self.runner.snapshot(4.0))

    def test_non_valve_error_from_open_cleans_up_and_is_reraised_unchanged(self):
        broken_socket = OSError('broken pipe')
        self.valves.open_error = broken_socket
        self.valves.fail_open_times = 1
        with self.assertRaises(OSError) as raised:
            self.start((1, 60), (2, 30))
        self.assertIs(raised.exception, broken_socket)
        self.assertEqual(self.valves.kinds(), ['open', 'close'])
        self.assertIsNone(self.runner.snapshot(0.0))
        self.runner.tick(at(500), 500.0)
        self.assertEqual(len(self.valves.calls), 2)
        self.start((3, 10), seconds=501)
        self.assertEqual(self.runner.snapshot(501.0).zone, 3)

    def test_late_tick_delays_the_plan_but_never_shortens_or_drops_a_step(self):
        self.start((1, 60), (2, 30), (3, 10))
        self.runner.tick(at(1000), 1000.0)  # several steps' worth of time late
        self.assertEqual(self.journal.runs[1]['ended_at'], at(1000))
        self.assertEqual(self.valves.calls[-1][:3], ('open', 2, 30))
        self.assertEqual(self.runner.snapshot(1000.0).remaining_seconds, 30)
        self.runner.tick(at(1030), 1030.0)
        self.assertEqual(self.valves.calls[-1][:3], ('open', 3, 10))

    def test_step_values_must_be_whole_numbers(self):
        bad_plans = [((1, 1.5),), ((1.0, 10),), ((True, 10),), ((1, True),), (('1', 10),), ((1, None),)]
        for plan in bad_plans:
            with self.subTest(plan), self.assertRaises(ValidationError):
                self.start(*plan)
        self.assertEqual(self.valves.calls, [])
        self.assertEqual(self.journal.runs, {})

    def test_extension_must_be_a_whole_number(self):
        self.start((1, 60))
        for seconds in (1.5, True, '5', None):
            with self.subTest(seconds), self.assertRaises(ValidationError):
                self.runner.extend(seconds, at(1), 1.0)
        self.assertEqual(self.valves.kinds(), ['open'])
        self.assertEqual(self.runner.snapshot(1.0).total_seconds, 60)

    # append_steps: a scheduled program queues behind whatever runs.

    def append(self, *steps, program_id=8, seconds=0):
        self.runner.append_steps(tuple(RunStep(*step) for step in steps), program_id, at(seconds), float(seconds))

    def test_append_when_idle_starts_at_once_like_start_steps(self):
        self.append((1, 60), (2, 30))
        self.assertEqual(self.valves.calls[-1][:3], ('open', 1, 60))
        active = self.runner.snapshot(0.0)
        self.assertEqual((active.zone, active.program_id, active.step_count, active.queued_zones), (1, 8, 2, (2,)))

    def test_append_while_running_queues_behind_without_touching_the_valve(self):
        self.start((1, 60))
        self.append((4, 20), (5, 10), seconds=10)
        self.assertEqual(self.valves.kinds(), ['open'])
        active = self.runner.snapshot(10.0)
        self.assertEqual((active.zone, active.program_id, active.remaining_seconds), (1, 7, 50))
        self.assertEqual((active.position, active.step_count, active.queued_zones), (1, 3, (4, 5)))

    def test_appended_steps_run_after_the_plan_with_their_own_program(self):
        self.start((1, 60), (2, 30))
        self.append((4, 20), program_id=None, seconds=5)
        self.append((5, 10), program_id=9, seconds=6)
        for seconds in (60, 90, 110, 120):
            self.runner.tick(at(seconds), float(seconds))
        self.assertEqual([call[1:3] for call in self.valves.calls[:4]], [(1, 60), (2, 30), (4, 20), (5, 10)])
        self.assertEqual(self.valves.kinds()[-1], 'close')
        self.assertEqual([run['program_id'] for run in self.journal.runs.values()], [7, 7, None, 9])
        self.assertEqual(self.journal.outcomes(), [RunOutcome.COMPLETED] * 4)

    def test_snapshot_reports_the_program_of_the_current_step(self):
        self.start((1, 60))
        self.append((4, 20), program_id=9, seconds=1)
        self.runner.tick(at(60), 60.0)
        active = self.runner.snapshot(60.0)
        self.assertEqual((active.zone, active.program_id, active.position, active.step_count), (4, 9, 2, 2))

    def test_append_validates_before_any_side_effect(self):
        bad_plans = [(), ((0, 10),), ((1, MAX_SECONDS + 1),), ((1, 10), (2, 1.5))]
        for plan in bad_plans:
            with self.subTest(plan), self.assertRaises(ValidationError):
                self.append(*plan)
        self.assertEqual(self.valves.calls, [])
        self.start((1, 60))
        for plan in bad_plans:
            with self.subTest(plan), self.assertRaises(ValidationError):
                self.append(*plan, seconds=5)
        self.assertEqual(self.valves.kinds(), ['open'])
        self.assertEqual(self.runner.snapshot(5.0).step_count, 1)

    def test_new_plan_drops_appended_steps(self):
        self.start((1, 60))
        self.append((4, 20), seconds=1)
        self.start((6, 10), program_id=None, seconds=2)
        active = self.runner.snapshot(2.0)
        self.assertEqual((active.zone, active.step_count, active.queued_zones), (6, 1, ()))

    # Dropping queued steps: the plan follows the catalog without touching the running step.

    def test_drop_queued_zone_removes_only_queued_steps_of_that_zone(self):
        self.start((1, 60), (2, 30), (1, 20))
        self.append((2, 10), (3, 10), program_id=8, seconds=1)
        self.assertEqual(self.runner.drop_queued_zone(2), 2)
        self.assertEqual(self.runner.drop_queued_zone(1), 1)  # the running step of zone 1 stays
        active = self.runner.snapshot(1.0)
        self.assertEqual((active.zone, active.position, active.step_count), (1, 1, 2))
        self.assertEqual((active.queued_zones, active.queued_program_ids), ((3,), (8,)))
        self.assertEqual(self.valves.kinds(), ['open'])
        self.runner.tick(at(60), 60.0)
        self.runner.tick(at(70), 70.0)
        self.assertEqual([call[1:3] for call in self.valves.calls[:2]], [(1, 60), (3, 10)])
        self.assertEqual(self.valves.kinds()[-1], 'close')

    def test_drop_queued_program_keeps_its_running_step_and_other_programs(self):
        self.start((1, 60), (2, 30), program_id=7)
        self.append((3, 10), program_id=8, seconds=1)
        self.append((4, 10), program_id=7, seconds=1)
        self.assertEqual(self.runner.drop_queued_program(7), 2)
        active = self.runner.snapshot(1.0)
        self.assertEqual((active.zone, active.program_id, active.queued_zones, active.queued_program_ids),
                         (1, 7, (3,), (8,)))
        self.assertEqual(self.journal.outcomes(), [None])

    def test_drop_queued_returns_zero_when_idle_or_nothing_matches(self):
        self.assertEqual((self.runner.drop_queued_zone(1), self.runner.drop_queued_program(7)), (0, 0))
        self.start((1, 60))
        self.assertEqual((self.runner.drop_queued_zone(1), self.runner.drop_queued_program(7)), (0, 0))
        self.assertEqual(self.runner.snapshot(0.0).zone, 1)
        self.assertEqual(self.valves.kinds(), ['open'])

    def test_dropping_every_queued_step_makes_the_running_step_the_last(self):
        self.start((1, 60), (2, 30))
        self.runner.drop_queued_zone(2)
        self.runner.tick(at(60), 60.0)
        self.assertEqual(self.valves.kinds(), ['open', 'close'])
        self.assertIsNone(self.runner.snapshot(60.0))

    def test_snapshot_lists_the_program_of_every_queued_step(self):
        self.start((1, 60), program_id=None)
        self.append((2, 10), (3, 10), program_id=8, seconds=1)
        self.append((4, 10), program_id=9, seconds=1)
        self.assertEqual(self.runner.snapshot(1.0).queued_program_ids, (8, 8, 9))


SEQUENCE_COUNT = 300
CALLS_PER_SEQUENCE = 40
FAILURE_RATE = 0.15
RANDOM_SEED = 20261209
TIME_STEPS = (0, 0, 1, 1, 5, 30, 90, 400)  # mostly short gaps, sometimes a late tick
MAX_PLAN_STEPS = 3
MAX_RANDOM_STEP_SECONDS = 120
INJECTED_ERRORS = (ValveError, OSError, StoreError)


class ModelValves:
    """Valve daemon model: open sets the zone and a deadline, close clears it, the deadline closes it.
    A failing request is refused before it has any effect."""

    def __init__(self, random_source):
        self.random_source = random_source
        self.failure_rate = FAILURE_RATE
        self.clock = 0
        self.zone = None
        self.deadline = 0
        self.calls = []  # (kind, request_id)

    def open_zone(self, zone, seconds, request_id):
        self.calls.append(('open', request_id))
        self._maybe_fail()
        self.zone, self.deadline = zone, self.clock + seconds

    def close_zone(self, request_id):
        self.calls.append(('close', request_id))
        self._maybe_fail()
        self.zone = None

    def zone_open_now(self):
        if self.zone is None or self.clock >= self.deadline:
            return None
        return self.zone

    def _maybe_fail(self):
        if self.random_source.random() < self.failure_rate:
            raise self.random_source.choice((ValveError('refused'), OSError('broken socket')))


class ModelJournal:
    """History model that remembers which records the runner tried to close, even when the write failed."""

    def __init__(self, random_source):
        self.random_source = random_source
        self.failure_rate = FAILURE_RATE
        self.open_records = set()
        self.close_attempted = set()
        self.next_id = 1

    def start_run(self, zone, program_id, started_at, planned_seconds):
        self._maybe_fail()
        run_id, self.next_id = self.next_id, self.next_id + 1
        self.open_records.add(run_id)
        return run_id

    def finish_run(self, run_id, ended_at, outcome):
        self.close_attempted.add(run_id)
        self._maybe_fail()
        self.open_records.discard(run_id)

    def extend_run(self, run_id, planned_seconds):
        pass  # never fails: a failed extension write only logs, it cannot change what the invariant checks

    def interrupt_open_runs(self, ended_at):
        self.close_attempted |= self.open_records
        self._maybe_fail()
        count = len(self.open_records)
        self.open_records.clear()
        return count

    def forgotten_open_records(self):
        return self.open_records - self.close_attempted

    def _maybe_fail(self):
        if self.random_source.random() < self.failure_rate:
            raise StoreError('disk full')


class RunnerPropertyTest(unittest.TestCase):
    """Random call sequences with injected failures must never leave a valve open behind the runner's back."""

    def test_random_sequences_keep_the_invariant(self):
        random_source = random.Random(RANDOM_SEED)
        for sequence in range(SEQUENCE_COUNT):
            with self.subTest(sequence=sequence):
                self.run_sequence(random_source)

    def run_sequence(self, random_source):
        valves, journal = ModelValves(random_source), ModelJournal(random_source)
        counter = itertools.count(1)
        runner = Runner(valves, journal, lambda: f'req-{next(counter)}')
        for _ in range(CALLS_PER_SEQUENCE):
            valves.clock += random_source.choice(TIME_STEPS)
            call = self.random_call(random_source, runner, valves.clock)
            try:
                call()
            except INJECTED_ERRORS:
                pass  # injected on purpose; the invariant below is what this test checks
            self.assert_invariant(runner, valves, journal)
        self.assert_still_usable(runner, valves, journal)

    def random_call(self, random_source, runner, clock):
        now, now_monotonic = at(clock), float(clock)
        steps = tuple(
            RunStep(random_source.randint(1, ZONE_COUNT), random_source.randint(1, MAX_RANDOM_STEP_SECONDS))
            for _ in range(random_source.randint(1, MAX_PLAN_STEPS))
        )
        extension = random_source.randint(1, MAX_RANDOM_STEP_SECONDS)
        calls = [
            lambda: runner.start_steps(steps, None, now, now_monotonic),
            lambda: runner.append_steps(steps, random_source.choice((None, 1, 2)), now, now_monotonic),
            lambda: runner.stop(now, now_monotonic),
            lambda: runner.skip_step(now, now_monotonic),
            lambda: runner.extend(extension, now, now_monotonic),
            lambda: runner.tick(now, now_monotonic),
            lambda: runner.tick(now, now_monotonic),
            lambda: runner.recover(now),
            lambda: runner.drop_queued_zone(random_source.randint(1, ZONE_COUNT)),
            lambda: runner.drop_queued_program(random_source.choice((None, 1, 2))),
        ]
        return random_source.choice(calls)

    def assert_invariant(self, runner, valves, journal):
        active = runner.snapshot(float(valves.clock))
        if active is not None:
            self.assertEqual(len(active.queued_zones), active.step_count - active.position)
            self.assertEqual(len(active.queued_program_ids), len(active.queued_zones))
        open_zone = valves.zone_open_now()
        if open_zone is not None:
            is_tracked = active is not None and active.zone == open_zone
            self.assertTrue(is_tracked or valves.calls[-1][0] == 'close', f'zone {open_zone} open behind the runner')
        # Records whose finish write failed stay open in a damaged store; every other open record is the active run.
        self.assertEqual(len(journal.forgotten_open_records()), 0 if active is None else 1)
        request_ids = [request_id for _, request_id in valves.calls]
        self.assertEqual(len(request_ids), len(set(request_ids)))

    def assert_still_usable(self, runner, valves, journal):
        valves.failure_rate = journal.failure_rate = 0
        runner.start_steps((RunStep(1, 10),), None, at(valves.clock), float(valves.clock))
        self.assertEqual(valves.zone_open_now(), 1)
        self.assertEqual(runner.snapshot(float(valves.clock)).zone, 1)


class ClampingValves(FakeValves):
    """Answers every open with the daemon's state; it keeps a zone open for at most `limit_seconds`."""

    def __init__(self, limit_seconds):
        super().__init__()
        self.limit_seconds = limit_seconds

    def open_zone(self, zone, seconds, request_id):
        super().open_zone(zone, seconds, request_id)
        return ValveState(zone, min(seconds, self.limit_seconds))


class DaemonStateTest(unittest.TestCase):
    setUp = RunnerTest.setUp
    start = RunnerTest.start

    def use_clamping_valves(self, limit_seconds):
        self.valves = ClampingValves(limit_seconds)
        self.runner = Runner(self.valves, self.journal, lambda: 'req')

    def test_a_clamped_open_shortens_the_step_and_its_planned_seconds(self):
        self.use_clamping_valves(45)
        with self.assertLogs('hosepipe.core', 'WARNING'):
            self.start((1, 60), (2, 30))
        self.assertEqual((self.runner.snapshot(0.0).remaining_seconds, self.journal.runs[1]['planned_seconds']), (45, 45))
        self.runner.tick(at(45), 45.0)
        self.assertEqual(self.runner.snapshot(45.0).zone, 2)
        self.assertEqual(self.journal.runs[1]['outcome'], RunOutcome.COMPLETED)

    def test_a_clamped_extension_adds_only_what_the_daemon_grants(self):
        self.use_clamping_valves(50)
        with self.assertLogs('hosepipe.core', 'WARNING'):
            self.start((1, 40))
            self.runner.extend(30, at(10), 10.0)  # asks for 60 s from now, the daemon keeps it 50 s
        active = self.runner.snapshot(10.0)
        self.assertEqual((active.remaining_seconds, active.total_seconds), (50, 60))
        self.assertEqual(self.journal.runs[1]['planned_seconds'], 60)  # the daemon's figure, not the 70 s asked

    def test_a_reply_without_a_state_or_for_another_zone_is_not_a_clamp(self):
        self.start((1, 60))  # FakeValves answers None
        self.assertEqual(self.runner.snapshot(0.0).remaining_seconds, 60)
        self.valves.open_zone = lambda zone, seconds, request_id: ValveState(zone + 1, 1)
        self.start((1, 60), seconds=1)
        self.assertEqual(self.runner.snapshot(1.0).remaining_seconds, 60)

    def test_interrupt_records_interrupted_drops_the_plan_and_closes(self):
        self.start((1, 60), (2, 30))
        self.runner.interrupt(at(20))
        self.assertEqual(self.valves.kinds(), ['open', 'close'])
        self.assertEqual((self.journal.runs[1]['outcome'], self.journal.runs[1]['ended_at']),
                         (RunOutcome.INTERRUPTED, at(20)))
        self.assertIsNone(self.runner.snapshot(20.0))
        self.runner.interrupt(at(21))  # idle: nothing to do
        self.assertEqual(self.valves.kinds(), ['open', 'close'])


class QueueLimitTest(unittest.TestCase):
    FULL_HOURS = MAX_QUEUED_SECONDS // MAX_SECONDS  # one-hour steps that fill the plan exactly

    setUp = RunnerTest.setUp
    start = RunnerTest.start

    def hour_steps(self, count):
        return tuple(RunStep(1 + index % ZONE_COUNT, MAX_SECONDS) for index in range(count))

    def test_start_steps_accepts_a_full_plan_and_refuses_one_second_more(self):
        with self.assertRaises(QueueFullError):
            self.runner.start_steps(self.hour_steps(self.FULL_HOURS) + (RunStep(1, 1),), 7, at(0), 0.0)
        self.assertEqual((self.valves.calls, self.journal.runs), ([], {}))
        self.runner.start_steps(self.hour_steps(self.FULL_HOURS), 7, at(0), 0.0)
        self.assertEqual(self.runner.snapshot(0.0).step_count, self.FULL_HOURS)

    def test_start_steps_refuses_too_many_steps_without_touching_the_running_one(self):
        self.start((1, 60))
        too_many = tuple(RunStep(2, 1) for _ in range(MAX_QUEUED_STEPS + 2))
        with self.assertRaises(QueueFullError):
            self.runner.start_steps(too_many, 7, at(10), 10.0)
        self.assertEqual(self.valves.kinds(), ['open'])
        self.assertEqual((self.runner.snapshot(10.0).zone, self.journal.outcomes()), (1, [None]))
        self.runner.start_steps(too_many[:-1], 7, at(10), 10.0)  # MAX_QUEUED_STEPS queued behind the first
        self.assertEqual(len(self.runner.snapshot(10.0).queued_zones), MAX_QUEUED_STEPS)

    def test_append_counts_the_remaining_running_seconds_and_the_queue(self):
        self.runner.start_steps(self.hour_steps(self.FULL_HOURS - 1), 7, at(0), 0.0)
        one_hour_and_a_second = self.hour_steps(1) + (RunStep(1, 1),)
        with self.assertRaises(QueueFullError):
            self.runner.append_steps(one_hour_and_a_second, 8, at(0), 0.0)
        self.runner.append_steps(one_hour_and_a_second, 8, at(1), 1.0)  # one second of the running step is gone
        with self.assertRaises(QueueFullError):
            self.runner.append_steps((RunStep(1, 1),), 8, at(1), 1.0)
        self.assertEqual(self.valves.kinds(), ['open'])
        self.assertEqual(self.runner.snapshot(1.0).queued_program_ids, (7,) * (self.FULL_HOURS - 2) + (8, 8))

    def test_the_limit_is_the_largest_program_at_the_highest_dose_rounded_up_to_an_hour(self):
        self.assertEqual(MAX_QUEUED_SECONDS, 16 * SECONDS_PER_HOUR)

    def test_the_largest_program_at_the_highest_dose_runs_alone_and_a_second_one_is_queue_full(self):
        every_zone = frozenset(range(1, ZONE_COUNT + 1))
        largest = Program(1, None, True, 0, frozenset({0}), tuple((zone, MAX_ZONE_MINUTES) for zone in every_zone))
        steps = weather_rules.plan_steps(largest, every_zone, MAX_PERCENT)
        self.runner.append_steps(steps, 1, at(0), 0.0)
        self.assertEqual(self.runner.snapshot(0.0).step_count, ZONE_COUNT)
        with self.assertRaises(QueueFullError):
            self.runner.append_steps(steps, 2, at(0), 0.0)
        self.assertEqual(self.runner.snapshot(0.0).queued_program_ids, (1,) * (ZONE_COUNT - 1))

    def test_append_refuses_too_many_queued_steps(self):
        self.start((1, 60), *[(2, 1)] * (MAX_QUEUED_STEPS - 1))
        self.runner.append_steps((RunStep(3, 1),), 8, at(0), 0.0)
        with self.assertRaises(QueueFullError):
            self.runner.append_steps((RunStep(3, 1),), 8, at(0), 0.0)
        self.assertEqual(len(self.runner.snapshot(0.0).queued_zones), MAX_QUEUED_STEPS)


if __name__ == '__main__':
    unittest.main()
