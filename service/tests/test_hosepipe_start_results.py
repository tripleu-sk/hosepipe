import unittest
from datetime import date, datetime, timezone

from hosepipe.contract import Decision, Occurrence
from hosepipe.runner import ActiveRun
from hosepipe.start_results import NO_DOSE, StartOutcome, StartResult, StartResults

PROGRAM_ID = 7
OTHER_PROGRAM_ID = 8
MANUAL = None  # a manual zone belongs to no program
STARTS_AT = datetime(2026, 12, 9, 5, 0, tzinfo=timezone.utc)
FULL_DOSE = Decision(percent=100)


def result(outcome, program_id=PROGRAM_ID):
    return StartResult(Occurrence(program_id, date(2026, 12, 9), STARTS_AT), outcome, FULL_DOSE)


def snapshot(running_program_id, position, step_count, queued_program_ids=()):
    """The runner's view: the program of the running step at `position` and the programs queued behind it."""
    return ActiveRun(
        zone=1,
        program_id=running_program_id,
        remaining_seconds=60,
        total_seconds=60,
        position=position,
        step_count=step_count,
        queued_zones=tuple(2 for _ in queued_program_ids),
        queued_program_ids=tuple(queued_program_ids),
    )


class StartResultsTest(unittest.TestCase):
    def setUp(self):
        self.results = StartResults()

    def outcome(self, program_id=PROGRAM_ID):
        return self.results.latest()[program_id].outcome

    def test_latest_is_empty_at_first_and_a_read_only_copy(self):
        self.assertEqual(dict(self.results.latest()), {})
        view = self.results.latest()
        self.results.record(result(StartOutcome.SKIPPED))
        self.assertEqual(dict(view), {})
        with self.assertRaises(TypeError):
            self.results.latest()[PROGRAM_ID] = result(StartOutcome.FAILED)

    def test_record_keeps_the_newest_result_per_program(self):
        self.results.record(result(StartOutcome.SKIPPED))
        self.results.record(result(StartOutcome.NOTHING_TO_WATER))
        self.results.record(result(StartOutcome.VALVE_FAILED, OTHER_PROGRAM_ID))
        self.assertEqual(self.outcome(), StartOutcome.NOTHING_TO_WATER)
        self.assertEqual(self.outcome(OTHER_PROGRAM_ID), StartOutcome.VALVE_FAILED)

    def test_a_refused_start_replaces_a_waiting_earlier_start_of_the_program(self):
        for refusal in (StartOutcome.CLOCK_JUMP, StartOutcome.QUEUE_FULL):
            with self.subTest(refusal):
                self.results.record_started(result(StartOutcome.STARTED), step_count=1)
                self.results.observe(snapshot(MANUAL, 1, 2, (PROGRAM_ID,)))
                self.results.record(result(refusal))
                self.results.observe(None)  # the earlier start's step is removed before it ran
                self.assertEqual(self.outcome(), refusal)

    def test_a_plan_that_runs_every_step_stays_started(self):
        self.results.record_started(result(StartOutcome.STARTED), step_count=2)
        self.results.observe(snapshot(PROGRAM_ID, 1, 2, (PROGRAM_ID,)))
        self.results.observe(snapshot(PROGRAM_ID, 2, 2))
        self.results.observe(None)
        self.assertEqual(self.outcome(), StartOutcome.STARTED)

    def test_a_person_stopping_the_running_step_is_not_a_removal(self):
        self.results.record_started(result(StartOutcome.STARTED), step_count=1)
        self.results.observe(snapshot(PROGRAM_ID, 1, 1))
        self.results.observe(None)
        self.assertEqual(self.outcome(), StartOutcome.STARTED)

    def test_steps_removed_before_any_watered_cancel_the_start(self):
        self.results.record_started(result(StartOutcome.STARTED), step_count=2)
        self.results.observe(snapshot(MANUAL, 1, 3, (PROGRAM_ID, PROGRAM_ID)))
        self.results.observe(snapshot(MANUAL, 1, 1))
        self.assertEqual(self.outcome(), StartOutcome.CANCELLED)

    def test_a_replaced_plan_cancels_a_start_still_waiting(self):
        self.results.record_started(result(StartOutcome.STARTED), step_count=1)
        self.results.observe(snapshot(MANUAL, 1, 2, (PROGRAM_ID,)))
        self.results.plan_replaced()
        self.assertEqual(self.outcome(), StartOutcome.CANCELLED)

    def test_a_queued_step_removed_after_one_watered_cuts_the_start_short(self):
        self.results.record_started(result(StartOutcome.STARTED), step_count=2)
        self.results.observe(snapshot(PROGRAM_ID, 1, 2, (PROGRAM_ID,)))
        self.results.observe(snapshot(PROGRAM_ID, 1, 1))
        self.assertEqual(self.outcome(), StartOutcome.CUT_SHORT)

    def test_a_removed_step_while_others_still_wait_cuts_the_start_short(self):
        self.results.record_started(result(StartOutcome.STARTED), step_count=2)
        self.results.observe(snapshot(MANUAL, 1, 3, (PROGRAM_ID, PROGRAM_ID)))
        self.results.observe(snapshot(MANUAL, 1, 2, (PROGRAM_ID,)))
        self.assertEqual(self.outcome(), StartOutcome.CUT_SHORT)

    def test_a_manual_step_of_the_same_program_ahead_is_not_mistaken_for_the_scheduled_one(self):
        self.results.record_started(result(StartOutcome.STARTED), step_count=1)
        self.results.observe(snapshot(PROGRAM_ID, 1, 2, (PROGRAM_ID,)))  # the manual run of it waters first
        self.results.observe(None)  # stopped before the scheduled step watered
        self.assertEqual(self.outcome(), StartOutcome.CANCELLED)

    def test_the_scheduled_step_behind_a_manual_one_of_the_same_program_counts_as_watered(self):
        self.results.record_started(result(StartOutcome.STARTED), step_count=1)
        self.results.observe(snapshot(PROGRAM_ID, 1, 2, (PROGRAM_ID,)))
        self.results.observe(snapshot(PROGRAM_ID, 2, 2))
        self.results.observe(None)
        self.assertEqual(self.outcome(), StartOutcome.STARTED)

    def test_a_finished_start_is_no_longer_followed(self):
        self.results.record_started(result(StartOutcome.STARTED), step_count=1)
        self.results.observe(snapshot(PROGRAM_ID, 1, 1))
        self.results.observe(None)
        self.results.observe(snapshot(MANUAL, 1, 1))
        self.assertEqual(self.outcome(), StartOutcome.STARTED)

    def test_a_new_result_stops_following_the_started_one(self):
        self.results.record_started(result(StartOutcome.STARTED), step_count=1)
        self.results.observe(snapshot(MANUAL, 1, 2, (PROGRAM_ID,)))
        self.results.record(StartResult(result(StartOutcome.FAILED).occurrence, StartOutcome.FAILED, NO_DOSE))
        self.results.observe(None)
        self.assertEqual(self.outcome(), StartOutcome.FAILED)

    def test_other_programs_are_followed_independently(self):
        self.results.record_started(result(StartOutcome.STARTED), step_count=1)
        self.results.record_started(result(StartOutcome.STARTED, OTHER_PROGRAM_ID), step_count=1)
        self.results.observe(snapshot(PROGRAM_ID, 1, 2, (OTHER_PROGRAM_ID,)))
        self.results.observe(snapshot(PROGRAM_ID, 1, 1))  # the other program's queued step was removed
        self.assertEqual(self.outcome(), StartOutcome.STARTED)
        self.assertEqual(self.outcome(OTHER_PROGRAM_ID), StartOutcome.CANCELLED)


if __name__ == '__main__':
    unittest.main()
