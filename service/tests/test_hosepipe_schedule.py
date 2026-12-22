import unittest
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from hosepipe.contract import MONDAY, START_GRACE_SECONDS, SUNDAY, Occurrence, Program, ValidationError
from hosepipe.schedule import (
    clock_is_valid,
    due_occurrences,
    local_day_bounds,
    next_occurrence,
    occurrence_on,
)

# A missing tzdata makes these raise at import time: the tests fail loudly instead of being skipped.
BRATISLAVA = ZoneInfo('Europe/Bratislava')
NEW_YORK = ZoneInfo('America/New_York')
UTC_ZONE = ZoneInfo('UTC')

EVERY_DAY = frozenset(range(MONDAY, SUNDAY + 1))
GRACE = timedelta(seconds=START_GRACE_SECONDS)
ONE_SECOND = timedelta(seconds=1)

SPRING_FORWARD_2027 = date(2027, 3, 28)  # Europe: 02:00 -> 03:00
FALL_BACK_2027 = date(2027, 10, 31)  # Europe: 03:00 -> 02:00
NEW_YORK_SPRING_FORWARD_2027 = date(2027, 3, 14)
NEW_YORK_FALL_BACK_2027 = date(2027, 11, 7)
ORDINARY_MONDAY = date(2027, 3, 1)


def make_program(start_minute, program_id=1, weekdays=EVERY_DAY, enabled=True):
    return Program(program_id, None, enabled, start_minute, frozenset(weekdays), ())


def minute_of(hour, minute):
    return hour * 60 + minute


def utc(year, month, day, hour=0, minute=0, second=0):
    return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)


def distinct_due_over_day(programs, local_date, zone):
    """Every occurrence due at any 30-second step of a local day plus one hour after it."""
    start, end = local_day_bounds(local_date, zone)
    seen = set()
    instant = start
    while instant < end + timedelta(hours=1):
        for occurrence in due_occurrences(programs, instant, zone):
            seen.add(occurrence)
        instant += timedelta(seconds=30)
    return seen


class ClockValidityTest(unittest.TestCase):
    def test_unset_clock_is_invalid(self):
        self.assertFalse(clock_is_valid(utc(1970, 1, 1)))
        self.assertFalse(clock_is_valid(utc(2025, 12, 31, 23, 59)))

    def test_validity_depends_on_the_instant_not_on_the_zone_it_is_written_in(self):
        last_invalid_instant = utc(2025, 12, 31, 23, 30)
        first_valid_instant = utc(2026, 1, 1)
        for zone in (BRATISLAVA, ZoneInfo('America/New_York'), UTC_ZONE):
            with self.subTest(zone=str(zone)):
                self.assertFalse(clock_is_valid(last_invalid_instant.astimezone(zone)))
                self.assertTrue(clock_is_valid(first_valid_instant.astimezone(zone)))

    def test_set_clock_is_valid(self):
        self.assertTrue(clock_is_valid(utc(2026, 1, 1)))
        self.assertTrue(clock_is_valid(datetime(2027, 6, 1, 6, 0, tzinfo=BRATISLAVA)))

    def test_naive_datetimes_raise(self):
        naive = datetime(2027, 6, 1, 6, 0)
        program = make_program(minute_of(6, 0))
        with self.assertRaises(ValidationError):
            clock_is_valid(naive)
        with self.assertRaises(ValidationError):
            next_occurrence(program, naive, BRATISLAVA)
        with self.assertRaises(ValidationError):
            due_occurrences([program], naive, BRATISLAVA)

    def test_invalid_clock_schedules_nothing(self):
        program = make_program(minute_of(0, 0))
        midnight_1970 = utc(1970, 1, 1)
        self.assertIsNone(next_occurrence(program, midnight_1970, UTC_ZONE))
        self.assertEqual(due_occurrences([program], midnight_1970, UTC_ZONE), [])


class OccurrenceOnTest(unittest.TestCase):
    def test_only_selected_weekdays_have_a_start(self):
        program = make_program(minute_of(6, 0), weekdays={MONDAY, 2})
        monday = occurrence_on(program, ORDINARY_MONDAY, BRATISLAVA)
        self.assertEqual(monday, Occurrence(1, ORDINARY_MONDAY, utc(2027, 3, 1, 5, 0)))
        self.assertIsNone(occurrence_on(program, ORDINARY_MONDAY + timedelta(days=1), BRATISLAVA))
        self.assertIsNotNone(occurrence_on(program, ORDINARY_MONDAY + timedelta(days=2), BRATISLAVA))

    def test_utc_zone(self):
        occurrence = occurrence_on(make_program(minute_of(23, 59)), ORDINARY_MONDAY, UTC_ZONE)
        self.assertEqual(occurrence.starts_at, utc(2027, 3, 1, 23, 59))

    def test_start_minute_out_of_range_raises(self):
        for start_minute in (-1, 24 * 60):
            with self.subTest(start_minute=start_minute):
                with self.assertRaises(ValidationError):
                    occurrence_on(make_program(start_minute), ORDINARY_MONDAY, UTC_ZONE)

    def test_six_oclock_stays_six_oclock_around_each_change(self):
        cases = [
            (BRATISLAVA, date(2027, 3, 27), utc(2027, 3, 27, 5)),
            (BRATISLAVA, SPRING_FORWARD_2027, utc(2027, 3, 28, 4)),
            (BRATISLAVA, date(2027, 3, 29), utc(2027, 3, 29, 4)),
            (BRATISLAVA, date(2027, 10, 30), utc(2027, 10, 30, 4)),
            (BRATISLAVA, FALL_BACK_2027, utc(2027, 10, 31, 5)),
            (BRATISLAVA, date(2027, 11, 1), utc(2027, 11, 1, 5)),
            (NEW_YORK, date(2027, 3, 13), utc(2027, 3, 13, 11)),
            (NEW_YORK, date(2027, 3, 15), utc(2027, 3, 15, 10)),
            (NEW_YORK, date(2027, 11, 6), utc(2027, 11, 6, 10)),
            (NEW_YORK, date(2027, 11, 8), utc(2027, 11, 8, 11)),
        ]
        program = make_program(minute_of(6, 0))
        for zone, local_date, expected in cases:
            with self.subTest(zone=zone.key, local_date=local_date):
                occurrence = occurrence_on(program, local_date, zone)
                self.assertEqual(occurrence.starts_at, expected)
                local = occurrence.starts_at.astimezone(zone)
                self.assertEqual((local.hour, local.minute), (6, 0))

    def test_skipped_wall_time_starts_when_the_gap_ends(self):
        program = make_program(minute_of(2, 30))
        cases = [
            (BRATISLAVA, SPRING_FORWARD_2027, utc(2027, 3, 28, 1, 0)),
            (NEW_YORK, NEW_YORK_SPRING_FORWARD_2027, utc(2027, 3, 14, 7, 0)),
        ]
        for zone, local_date, expected in cases:
            with self.subTest(zone=zone.key):
                occurrence = occurrence_on(program, local_date, zone)
                self.assertEqual(occurrence.local_date, local_date)
                self.assertEqual(occurrence.starts_at, expected)
                local = occurrence.starts_at.astimezone(zone)
                self.assertEqual((local.hour, local.minute), (3, 0))

    def test_repeated_wall_time_starts_at_its_first_instant(self):
        program = make_program(minute_of(2, 30))
        bratislava = occurrence_on(program, FALL_BACK_2027, BRATISLAVA)
        self.assertEqual(bratislava.starts_at, utc(2027, 10, 31, 0, 30))  # 02:30 CEST, not 02:30 CET
        new_york = occurrence_on(make_program(minute_of(1, 30)), NEW_YORK_FALL_BACK_2027, NEW_YORK)
        self.assertEqual(new_york.starts_at, utc(2027, 11, 7, 5, 30))  # 01:30 EDT, not 01:30 EST

    def test_empty_plan_is_still_scheduled(self):
        program = make_program(minute_of(6, 0))
        self.assertEqual(program.zone_minutes, ())
        self.assertIsNotNone(occurrence_on(program, ORDINARY_MONDAY, BRATISLAVA))


class NextOccurrenceTest(unittest.TestCase):
    def test_crosses_the_week_boundary(self):
        program = make_program(minute_of(6, 0), weekdays={MONDAY})
        monday_after_start = utc(2027, 3, 1, 5, 1)
        occurrence = next_occurrence(program, monday_after_start, BRATISLAVA)
        self.assertEqual(occurrence, Occurrence(1, date(2027, 3, 8), utc(2027, 3, 8, 5, 0)))
        sunday_evening = utc(2027, 3, 7, 22, 0)
        self.assertEqual(next_occurrence(program, sunday_evening, BRATISLAVA).local_date, date(2027, 3, 8))

    def test_start_that_just_passed_moves_to_the_next_day(self):
        program = make_program(minute_of(6, 0))
        start = utc(2027, 3, 1, 5, 0)
        self.assertEqual(next_occurrence(program, start - ONE_SECOND, BRATISLAVA).local_date, ORDINARY_MONDAY)
        for now in (start, start + ONE_SECOND):
            with self.subTest(now=now):
                self.assertEqual(next_occurrence(program, now, BRATISLAVA).local_date, date(2027, 3, 2))

    def test_disabled_or_without_weekdays_is_none(self):
        now = utc(2027, 3, 1)
        self.assertIsNone(next_occurrence(make_program(minute_of(6, 0), enabled=False), now, BRATISLAVA))
        self.assertIsNone(next_occurrence(make_program(minute_of(6, 0), weekdays=()), now, BRATISLAVA))

    def test_now_in_another_zone_is_compared_as_an_instant(self):
        program = make_program(minute_of(6, 0))
        now_in_new_york = datetime(2027, 2, 28, 23, 30, tzinfo=NEW_YORK)  # 05:30 in Bratislava on 1 March
        occurrence = next_occurrence(program, now_in_new_york, BRATISLAVA)
        self.assertEqual(occurrence.starts_at, utc(2027, 3, 1, 5, 0))


class DueOccurrencesTest(unittest.TestCase):
    def test_grace_window_edges(self):
        program = make_program(minute_of(6, 0))
        start = utc(2027, 3, 1, 5, 0)
        expected = [Occurrence(1, ORDINARY_MONDAY, start)]
        self.assertEqual(due_occurrences([program], start - ONE_SECOND, BRATISLAVA), [])
        self.assertEqual(due_occurrences([program], start, BRATISLAVA), expected)
        self.assertEqual(due_occurrences([program], start + GRACE - ONE_SECOND, BRATISLAVA), expected)
        self.assertEqual(due_occurrences([program], start + GRACE, BRATISLAVA), [])

    def test_start_before_midnight_is_due_after_it(self):
        sunday = date(2027, 3, 7)
        program = make_program(minute_of(23, 58), weekdays={SUNDAY})
        for zone in (BRATISLAVA, UTC_ZONE):
            with self.subTest(zone=zone.key):
                after_midnight = datetime(2027, 3, 8, 0, 1, tzinfo=zone)
                due = due_occurrences([program], after_midnight, zone)
                self.assertEqual([(item.program_id, item.local_date) for item in due], [(1, sunday)])

    def test_skipped_wall_time_runs_once_at_the_end_of_the_gap(self):
        program = make_program(minute_of(2, 30))
        seen = distinct_due_over_day([program], SPRING_FORWARD_2027, BRATISLAVA)
        self.assertEqual(seen, {Occurrence(1, SPRING_FORWARD_2027, utc(2027, 3, 28, 1, 0))})

    def test_repeated_wall_time_runs_once_at_the_first_pass(self):
        program = make_program(minute_of(2, 30))
        first_pass = utc(2027, 10, 31, 0, 30)
        seen = distinct_due_over_day([program], FALL_BACK_2027, BRATISLAVA)
        self.assertEqual(seen, {Occurrence(1, FALL_BACK_2027, first_pass)})
        # Same tzinfo on both sides makes Python compare wall times; the second 02:30 (fold=1) must not match.
        second_pass = datetime(2027, 10, 31, 2, 31, fold=1, tzinfo=BRATISLAVA)
        self.assertGreaterEqual(second_pass.astimezone(timezone.utc), first_pass + GRACE)
        self.assertEqual(due_occurrences([program], second_pass, BRATISLAVA), [])

    def test_backward_clock_jump_returns_the_same_identity(self):
        program = make_program(minute_of(6, 0))
        start = utc(2027, 3, 1, 5, 0)
        first = due_occurrences([program], start + timedelta(minutes=1), BRATISLAVA)
        after_jump_back = due_occurrences([program], start + timedelta(seconds=10), BRATISLAVA)
        self.assertEqual(first, after_jump_back)
        # An hour back and forward again reaches the same start: the identity repeats, the claim rejects it.
        self.assertEqual(due_occurrences([program], start - timedelta(minutes=59), BRATISLAVA), [])
        replayed = due_occurrences([program], start + timedelta(minutes=2), BRATISLAVA)
        self.assertEqual([(item.program_id, item.local_date) for item in replayed], [(1, ORDINARY_MONDAY)])

    def test_forward_clock_jump_misses_the_start(self):
        program = make_program(minute_of(6, 0))
        hours_late = utc(2027, 3, 1, 5, 0) + timedelta(hours=3)
        self.assertEqual(due_occurrences([program], hours_late, BRATISLAVA), [])

    def test_disabled_program_is_never_due(self):
        program = make_program(minute_of(6, 0), enabled=False)
        self.assertEqual(due_occurrences([program], utc(2027, 3, 1, 5, 0), BRATISLAVA), [])

    def test_ordered_by_start_then_program_id(self):
        programs = [
            make_program(minute_of(6, 2), program_id=1),
            make_program(minute_of(6, 0), program_id=5),
            make_program(minute_of(6, 0), program_id=3),
        ]
        due = due_occurrences(programs, utc(2027, 3, 1, 5, 3), BRATISLAVA)
        self.assertEqual([item.program_id for item in due], [3, 5, 1])


class LocalDayBoundsTest(unittest.TestCase):
    def test_length_of_ordinary_and_change_days(self):
        cases = [
            (BRATISLAVA, ORDINARY_MONDAY, 24),
            (BRATISLAVA, SPRING_FORWARD_2027, 23),
            (BRATISLAVA, FALL_BACK_2027, 25),
            (NEW_YORK, NEW_YORK_SPRING_FORWARD_2027, 23),
            (NEW_YORK, NEW_YORK_FALL_BACK_2027, 25),
            (UTC_ZONE, SPRING_FORWARD_2027, 24),
        ]
        for zone, local_date, hours in cases:
            with self.subTest(zone=zone.key, local_date=local_date):
                start, end = local_day_bounds(local_date, zone)
                self.assertEqual(end - start, timedelta(hours=hours))
                local_midnight = datetime.combine(local_date, datetime.min.time())
                self.assertEqual(start.astimezone(zone).replace(tzinfo=None), local_midnight)

    def test_consecutive_days_touch(self):
        _, end = local_day_bounds(FALL_BACK_2027, BRATISLAVA)
        next_start, _ = local_day_bounds(date(2027, 11, 1), BRATISLAVA)
        self.assertEqual(end, next_start)
        self.assertEqual(end, utc(2027, 10, 31, 23, 0))


if __name__ == '__main__':
    unittest.main()
