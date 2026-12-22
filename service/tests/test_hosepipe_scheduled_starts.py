"""ScheduledStarts on its own, with fakes for the catalog, the journal and the runner."""
import logging
import unittest
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from hosepipe.contract import (
    MIN_SECONDS_BETWEEN_SCHEDULED_STARTS, Program, QueueFullError, RunStep, StoreBusyError, StoreError,
    ValveError, Weather, WeatherRules, Zone,
)
from hosepipe.scheduled_starts import REMEMBERED_LOCAL_DAYS, ScheduledStarts
from hosepipe.start_guard import MemorySettings, StartGuard
from hosepipe.start_results import StartOutcome, StartResults

ZONE = ZoneInfo('Europe/Bratislava')
WEST_ZONE = ZoneInfo('Europe/London')
TODAY = date(2026, 12, 9)
EVERY_DAY = frozenset(range(7))
SIX_AM = 6 * 60
SEVEN_AM = 7 * 60
UTC = ZoneInfo('UTC')
MONOTONIC_ORIGIN = datetime(2026, 1, 1, tzinfo=UTC)
TWELVE_HOURS = timedelta(hours=12)


def setUpModule():
    # Failures are logged on purpose; keep the test output readable. assertLogs still sees them.
    logging.getLogger('hosepipe.core').addHandler(logging.NullHandler())


def monotonic(now):
    # Elapsed real seconds: the monotonic clock follows real time unless a test steps the wall clock.
    return (now - MONOTONIC_ORIGIN).total_seconds()


def local(hour, minute=0, day_offset=0):
    return datetime.combine(TODAY + timedelta(days=day_offset), time(hour, minute), tzinfo=ZONE)


def program(program_id, start_minute=SIX_AM, zone_minutes=((1, 10),), enabled=True):
    return Program(program_id, None, enabled, start_minute, EVERY_DAY, zone_minutes, WeatherRules())


class FakeCatalog:
    def __init__(self, programs, used_zone_ids=(1, 2)):
        self.programs_list = list(programs)
        self.used_zone_ids = used_zone_ids
        self.programs_error = None

    def programs(self):
        if self.programs_error is not None:
            raise self.programs_error
        return list(self.programs_list)

    def zones(self):
        return [Zone(zone_id, zone_id in self.used_zone_ids) for zone_id in range(1, 13)]


class FakeJournal:
    """Remembers claims like the store; the next claims can fail with queued errors."""

    def __init__(self):
        self.claimed = set()
        self.attempts = []
        self.errors = []

    def claim(self, occurrence):
        identity = (occurrence.program_id, occurrence.local_date)
        self.attempts.append(identity)
        if self.errors:
            raise self.errors.pop(0)
        if identity in self.claimed:
            return False
        self.claimed.add(identity)
        return True


class FakeRunner:
    def __init__(self):
        self.appended = []
        self.errors = []

    def append_steps(self, steps, program_id, now, now_monotonic):
        if self.errors:
            raise self.errors.pop(0)
        self.appended.append((program_id, steps))


class FailingSettings(MemorySettings):
    """Settings in memory whose next writes fail with queued errors."""

    def __init__(self):
        super().__init__()
        self.save_errors = []

    def save_setting(self, key, value):
        if self.save_errors:
            raise self.save_errors.pop(0)
        super().save_setting(key, value)


class ScheduledStartsCase(unittest.TestCase):
    def setUp(self):
        self.catalog = FakeCatalog([program(1)])
        self.journal = FakeJournal()
        self.runner = FakeRunner()
        self.results = StartResults()
        self.starts = ScheduledStarts(self.catalog, self.journal, self.runner, self.results)

    def start_due(self, now, weather=None, zone=ZONE, now_monotonic=None):
        self.starts.start_due(now, monotonic(now) if now_monotonic is None else now_monotonic, zone, weather)

    def outcome(self, program_id):
        return self.results.latest()[program_id].outcome


class StartDueTest(ScheduledStartsCase):
    def test_a_due_start_is_claimed_and_appended_once(self):
        for minute in range(5):
            self.start_due(local(6, minute))
        self.assertEqual(self.journal.attempts, [(1, TODAY)])
        self.assertEqual(self.runner.appended, [(1, (RunStep(1, 600),))])
        self.assertEqual(self.outcome(1), StartOutcome.STARTED)

    def test_nothing_is_due_before_the_start_or_after_the_grace_window(self):
        self.start_due(local(5, 59))
        self.start_due(local(6, 6))
        self.assertEqual((self.journal.attempts, self.runner.appended), ([], []))

    def test_a_busy_claim_stays_unhandled_and_runs_on_a_later_call(self):
        self.journal.errors.append(StoreBusyError('database is locked'))
        with self.assertRaises(StoreBusyError):
            self.start_due(local(6))
        self.assertEqual(self.runner.appended, [])
        self.start_due(local(6, 1))
        self.start_due(local(6, 2))
        self.assertEqual(self.journal.attempts, [(1, TODAY), (1, TODAY)])
        self.assertEqual(len(self.runner.appended), 1)

    def test_any_other_store_error_of_a_claim_is_raised(self):
        self.journal.errors.append(StoreError('disk I/O error'))
        with self.assertRaises(StoreError):
            self.start_due(local(6))
        self.start_due(local(6, 1))
        self.assertEqual(self.journal.attempts, [(1, TODAY)])  # handled: the core has latched the failure

    def test_an_unexpected_claim_failure_fails_that_program_alone_and_is_logged_once(self):
        self.catalog.programs_list.append(program(2, zone_minutes=((2, 5),)))
        self.journal.errors.append(RuntimeError('unexpected'))
        with self.assertLogs('hosepipe.core', level='ERROR') as logs:
            self.start_due(local(6))
            self.start_due(local(6, 1))
        self.assertEqual(len(logs.records), 1)
        self.assertEqual((self.outcome(1), self.outcome(2)), (StartOutcome.FAILED, StartOutcome.STARTED))

    def test_a_busy_history_write_fails_the_claimed_start_without_raising(self):
        self.runner.errors.append(StoreBusyError('database is locked'))
        with self.assertLogs('hosepipe.core', level='ERROR'):
            self.start_due(local(6))
        self.assertEqual(self.outcome(1), StartOutcome.FAILED)
        self.start_due(local(6, 1))
        self.assertEqual((self.journal.attempts, self.runner.appended), ([(1, TODAY)], []))

    def test_a_valve_failure_is_the_programs_result(self):
        self.runner.errors.append(ValveError('refused'))
        with self.assertLogs('hosepipe.core', level='WARNING'):
            self.start_due(local(6))
        self.assertEqual(self.outcome(1), StartOutcome.VALVE_FAILED)

    def test_the_weather_can_skip_a_start(self):
        rain = Weather(15.0, 20.0, 0.0, local(5, 50))
        self.start_due(local(6), weather=rain)
        self.assertEqual((self.outcome(1), self.runner.appended), (StartOutcome.SKIPPED, []))

    def test_a_program_without_used_zones_waters_nothing(self):
        self.catalog.used_zone_ids = ()
        self.start_due(local(6))
        self.assertEqual(self.outcome(1), StartOutcome.NOTHING_TO_WATER)

    def test_the_handled_occurrences_are_forgotten_after_the_remembered_days(self):
        for day_offset in range(10):
            self.start_due(local(6, day_offset=day_offset))
        self.assertLessEqual(len(self.starts._handled_occurrences), REMEMBERED_LOCAL_DAYS.days + 1)
        self.assertEqual(len(self.runner.appended), 10)

    def test_a_tick_failure_is_first_once_per_local_date(self):
        self.assertTrue(self.starts.is_first_tick_failure(TODAY))
        self.assertFalse(self.starts.is_first_tick_failure(TODAY))
        self.assertTrue(self.starts.is_first_tick_failure(TODAY + timedelta(days=1)))


class ClockJumpTest(ScheduledStartsCase):
    def test_a_start_reached_by_a_forward_clock_step_is_refused_unclaimed_and_logged_once(self):
        self.start_due(local(6), now_monotonic=0.0)
        with self.assertLogs('hosepipe.core', level='WARNING') as logs:
            for second in range(0, 120, 10):  # every tick of the stepped window asks the guard again
                self.start_due(local(6, 1, day_offset=1) + timedelta(seconds=second), now_monotonic=40.0 + second)
        self.assertEqual(len(self.runner.appended), 1)
        self.assertEqual(self.outcome(1), StartOutcome.CLOCK_JUMP)
        self.assertEqual(self.journal.attempts, [(1, TODAY)])  # the refused date stays free for its real day
        self.assertEqual(len(logs.records), 1)
        self.assertIn(local(6).astimezone(UTC).isoformat(), logs.output[0])
        self.assertIn(local(6, day_offset=1).astimezone(UTC).isoformat(), logs.output[0])

    def test_a_date_refused_under_a_stepped_clock_waters_on_its_real_day(self):
        self.start_due(local(6), now_monotonic=0.0)
        with self.assertLogs('hosepipe.core', level='WARNING'):
            self.start_due(local(6, day_offset=1), now_monotonic=40.0)
        self.start_due(local(6, day_offset=1), now_monotonic=TWELVE_HOURS.total_seconds() * 2)
        self.assertEqual(len(self.runner.appended), 2)
        self.assertEqual(self.outcome(1), StartOutcome.STARTED)

    def test_a_refused_start_does_not_move_the_guard(self):
        self.start_due(local(6), now_monotonic=0.0)
        with self.assertLogs('hosepipe.core', level='WARNING'):
            self.start_due(local(6, day_offset=1), now_monotonic=TWELVE_HOURS.total_seconds() - 1)
        self.start_due(local(6, day_offset=2), now_monotonic=TWELVE_HOURS.total_seconds())
        self.assertEqual(len(self.runner.appended), 2)
        self.assertEqual(self.outcome(1), StartOutcome.STARTED)

    def test_a_start_skipped_by_the_weather_counts_as_the_last_start(self):
        rain = Weather(15.0, 20.0, 0.0, local(5, 50))
        self.start_due(local(6), weather=rain, now_monotonic=0.0)
        with self.assertLogs('hosepipe.core', level='WARNING'):
            self.start_due(local(6, day_offset=1), now_monotonic=60.0)
        self.assertEqual((self.outcome(1), self.runner.appended), (StartOutcome.CLOCK_JUMP, []))

    def test_the_guard_is_per_program(self):
        self.catalog.programs_list.append(program(2, start_minute=SEVEN_AM, zone_minutes=((2, 5),)))
        self.start_due(local(6), now_monotonic=0.0)
        self.start_due(local(7), now_monotonic=60.0)  # the wall clock stepped an hour ahead, but program 2 never ran
        self.assertEqual([program_id for program_id, _ in self.runner.appended], [1, 2])

    def test_a_busy_guard_write_leaves_the_start_for_the_next_tick_without_claiming_again(self):
        settings = FailingSettings()
        self.starts = ScheduledStarts(self.catalog, self.journal, self.runner, self.results, StartGuard(settings))
        settings.save_errors.append(StoreBusyError('database is locked'))
        with self.assertRaises(StoreBusyError):
            self.start_due(local(6))
        self.assertEqual((self.runner.appended, self.journal.claimed), ([], {(1, TODAY)}))
        self.start_due(local(6, 1))
        self.start_due(local(6, 2))
        self.assertEqual(self.journal.attempts, [(1, TODAY)])  # its own claim is not mistaken for another's
        self.assertEqual(len(self.runner.appended), 1)
        self.assertEqual(self.outcome(1), StartOutcome.STARTED)
        self.assertIsNotNone(settings.setting('guard_program_1'))

    def test_a_damaged_guard_counts_as_absent_is_logged_once_and_overwritten(self):
        settings = MemorySettings()
        settings.save_setting('guard_program_1', 'damaged')
        self.starts = ScheduledStarts(self.catalog, self.journal, self.runner, self.results, StartGuard(settings))
        with self.assertLogs('hosepipe.core', level='WARNING') as logs:
            self.start_due(local(6), now_monotonic=0.0)
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(self.outcome(1), StartOutcome.STARTED)
        self.assertNotEqual(settings.setting('guard_program_1'), 'damaged')
        with self.assertLogs('hosepipe.core', level='WARNING'):
            self.start_due(local(6, day_offset=1), now_monotonic=40.0)  # the new entry guards again
        self.assertEqual(self.outcome(1), StartOutcome.CLOCK_JUMP)

    def test_forgetting_guards(self):
        settings = MemorySettings()
        self.starts = ScheduledStarts(self.catalog, self.journal, self.runner, self.results, StartGuard(settings))
        self.start_due(local(6), now_monotonic=0.0)
        settings.save_setting('guard_program_9', '0.0 0 ')  # program 9 no longer exists
        self.starts.forget_guards_of_deleted_programs()
        self.assertEqual(settings.setting_keys('guard_'), ['guard_program_1'])
        self.starts.forget_guard(1)
        self.start_due(local(6, day_offset=1), now_monotonic=60.0)  # moved by a person: allowed
        self.starts.forget_all_guards()
        self.assertEqual(settings.setting_keys('guard_'), [])
        self.assertEqual(len(self.runner.appended), 2)

    def test_the_guard_is_exactly_the_minimum_interval(self):
        self.assertEqual(MIN_SECONDS_BETWEEN_SCHEDULED_STARTS, TWELVE_HOURS.total_seconds())


class QueueFullTest(ScheduledStartsCase):
    def test_a_refused_plan_is_reported_logged_and_stays_claimed(self):
        self.catalog.programs_list.append(program(2, zone_minutes=((2, 5),)))
        self.runner.errors.append(QueueFullError('full'))
        with self.assertLogs('hosepipe.core', level='WARNING') as logs:
            self.start_due(local(6))
            self.start_due(local(6, 1))
        self.assertEqual(len(logs.records), 1)
        self.assertEqual((self.outcome(1), self.outcome(2)), (StartOutcome.QUEUE_FULL, StartOutcome.STARTED))
        self.assertEqual(self.journal.claimed, {(1, TODAY), (2, TODAY)})
        self.assertEqual([program_id for program_id, _ in self.runner.appended], [2])


class UpcomingTest(ScheduledStartsCase):
    def test_the_earliest_start_that_waters_is_previewed(self):
        self.catalog.programs_list = [program(1, SEVEN_AM), program(2, SIX_AM), program(3, 5 * 60, ((9, 5),))]
        upcoming = self.starts.upcoming(local(4), ZONE, None)
        self.assertEqual((upcoming.program.id, upcoming.occurrence.starts_at), (2, local(6)))

    def test_a_busy_catalog_previews_nothing(self):
        self.catalog.programs_error = StoreBusyError('database is locked')
        self.assertIsNone(self.starts.upcoming(local(4), ZONE, None))

    def test_any_other_store_error_is_raised(self):
        self.catalog.programs_error = StoreError('disk I/O error')
        with self.assertRaises(StoreError):
            self.starts.upcoming(local(4), ZONE, None)


class TimeZoneChangeTest(ScheduledStartsCase):
    # The device was off at 06:00, so nothing is handled yet when the zone moves one hour west at 06:30.

    def test_the_same_days_start_in_the_new_zone_is_claimed_and_never_runs(self):
        self.starts.claim_repeated_starts(ZONE, WEST_ZONE, local(6, 30))
        self.assertEqual(self.journal.claimed, {(1, TODAY)})
        same_wall_time_again = datetime.combine(TODAY, time(6), tzinfo=WEST_ZONE)
        self.start_due(same_wall_time_again, zone=WEST_ZONE)
        self.assertEqual(self.runner.appended, [])

    def test_a_busy_claim_keeps_the_starts_handled_in_memory_without_raising(self):
        self.catalog.programs_list.append(program(2, zone_minutes=((2, 5),)))
        self.journal.errors.append(StoreBusyError('database is locked'))
        with self.assertLogs('hosepipe.core', level='WARNING'):
            self.starts.claim_repeated_starts(ZONE, WEST_ZONE, local(6, 30))
        self.assertEqual(self.journal.attempts, [(1, TODAY)])  # it stops claiming once the store is busy
        same_wall_time_again = datetime.combine(TODAY, time(6), tzinfo=WEST_ZONE)
        self.start_due(same_wall_time_again, zone=WEST_ZONE)
        self.assertEqual(self.runner.appended, [])

    def test_any_other_store_error_is_raised(self):
        self.journal.errors.append(StoreError('disk I/O error'))
        with self.assertRaises(StoreError):
            self.starts.claim_repeated_starts(ZONE, WEST_ZONE, local(6, 30))

    def test_a_start_not_yet_due_in_the_old_zone_is_left_alone(self):
        self.starts.claim_repeated_starts(ZONE, WEST_ZONE, local(5, 30))
        self.assertEqual(self.journal.attempts, [])

    def test_a_disabled_program_is_left_alone(self):
        self.catalog.programs_list = [program(1, enabled=False)]
        self.starts.claim_repeated_starts(ZONE, WEST_ZONE, local(6, 30))
        self.assertEqual(self.journal.attempts, [])


if __name__ == '__main__':
    unittest.main()
