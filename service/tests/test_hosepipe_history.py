import unittest
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from hosepipe.contract import RunOutcome, RunRecord, ValidationError
from hosepipe.history import daily_minutes, last_run_by_zone

BRATISLAVA = ZoneInfo('Europe/Bratislava')
UTC = timezone.utc
DAY = date(2026, 12, 9)


def local(year, month, day, hour=0, minute=0, second=0):
    return datetime(year, month, day, hour, minute, second, tzinfo=BRATISLAVA)


def record(started_at, ended_at, run_id=1, zone=1):
    outcome = None if ended_at is None else RunOutcome.COMPLETED
    return RunRecord(run_id, zone, None, started_at, ended_at, 600, outcome)


class DailyMinutesTest(unittest.TestCase):
    def minutes(self, records, first=DAY, last=DAY, now=None):
        return daily_minutes(records, first, last, BRATISLAVA, now or local(2027, 1, 1))

    def test_run_inside_one_day(self):
        run = record(local(2026, 12, 9, 6), local(2026, 12, 9, 6, 20))
        self.assertEqual(self.minutes([run]), {DAY: 20})

    def test_run_across_midnight_is_split_by_minutes(self):
        run = record(local(2026, 12, 9, 23, 50), local(2026, 12, 10, 0, 15))
        self.assertEqual(self.minutes([run], DAY, date(2026, 12, 10)), {DAY: 10, date(2026, 12, 10): 15})

    def test_run_across_the_spring_change_night(self):
        # 2027-03-28 has 23 hours; 01:50 local is 00:50 UTC, the clock jumps 02:00 -> 03:00.
        start = datetime(2027, 3, 27, 22, 50, tzinfo=UTC)  # 23:50 on the 27th
        run = record(start, start + timedelta(minutes=90))  # ends 01:20 UTC = 03:20 local on the 28th
        days = self.minutes([run], date(2027, 3, 27), date(2027, 3, 28))
        self.assertEqual(days, {date(2027, 3, 27): 10, date(2027, 3, 28): 80})

    def test_day_lengths_on_change_days_are_respected(self):
        # A run that covers the whole 25-hour autumn day counts 1500 minutes there.
        autumn = date(2026, 10, 25)
        run = record(local(2026, 10, 25), local(2026, 10, 26))
        self.assertEqual(self.minutes([run], autumn, autumn), {autumn: 25 * 60})
        spring = date(2027, 3, 28)
        run = record(local(2027, 3, 28), local(2027, 3, 29))
        self.assertEqual(self.minutes([run], spring, spring), {spring: 23 * 60})

    def test_running_record_counts_up_to_now(self):
        run = record(local(2026, 12, 9, 6), None)
        self.assertEqual(self.minutes([run], now=local(2026, 12, 9, 6, 7)), {DAY: 7})

    def test_running_record_spans_days_up_to_now(self):
        run = record(local(2026, 12, 9, 23, 55), None)
        days = self.minutes([run], DAY, date(2026, 12, 10), now=local(2026, 12, 10, 0, 5))
        self.assertEqual(days, {DAY: 5, date(2026, 12, 10): 5})

    def test_a_record_left_open_counts_at_most_its_planned_seconds(self):
        run = record(local(2026, 12, 9, 6), None)  # planned 600 s, never closed by a failed recovery
        days = self.minutes([run], DAY, date(2026, 12, 12), now=local(2026, 12, 12, 6))
        self.assertEqual(days, {DAY: 10, date(2026, 12, 10): 0, date(2026, 12, 11): 0, date(2026, 12, 12): 0})

    def test_empty_input_gives_zero_for_every_day(self):
        days = self.minutes([], DAY, date(2026, 12, 11))
        self.assertEqual(days, {DAY: 0, date(2026, 12, 10): 0, date(2026, 12, 11): 0})

    def test_rounding_to_nearest_minute_per_day(self):
        self.assertEqual(self.minutes([record(local(2026, 12, 9, 6), local(2026, 12, 9, 6, 1, 29))]), {DAY: 1})
        self.assertEqual(self.minutes([record(local(2026, 12, 9, 6), local(2026, 12, 9, 6, 1, 30))]), {DAY: 2})
        # Four 20-second runs are 80 s = 1 minute, not four rounded zeros.
        runs = [record(local(2026, 12, 9, 6 + index), local(2026, 12, 9, 6 + index, 0, 20), index) for index in range(4)]
        self.assertEqual(self.minutes(runs), {DAY: 1})

    def test_parts_outside_the_range_are_ignored(self):
        before = record(local(2026, 12, 8, 23, 40), local(2026, 12, 9, 0, 10), 1)
        after = record(local(2026, 12, 9, 23, 50), local(2026, 12, 10, 0, 30), 2)
        self.assertEqual(self.minutes([before, after]), {DAY: 10 + 10})
        far = record(local(2026, 11, 1, 6), local(2026, 11, 1, 7), 3)
        self.assertEqual(self.minutes([far]), {DAY: 0})

    def test_order_of_records_does_not_matter(self):
        runs = [record(local(2026, 12, 9, 6 + index), local(2026, 12, 9, 6 + index, 10 + index), index) for index in range(3)]
        self.assertEqual(self.minutes(runs), self.minutes(list(reversed(runs))))
        self.assertEqual(self.minutes(runs), {DAY: 10 + 11 + 12})

    def test_ended_before_started_counts_as_zero(self):
        run = record(local(2026, 12, 9, 6, 10), local(2026, 12, 9, 6))
        self.assertEqual(self.minutes([run]), {DAY: 0})

    def test_naive_datetimes_and_reversed_range_are_rejected(self):
        naive = datetime(2026, 12, 9, 6)
        with self.assertRaises(ValidationError):
            self.minutes([record(naive, local(2026, 12, 9, 7))])
        with self.assertRaises(ValidationError):
            self.minutes([record(local(2026, 12, 9, 6), naive)])
        with self.assertRaises(ValidationError):
            self.minutes([], now=naive)
        with self.assertRaises(ValidationError):
            self.minutes([], DAY, DAY - timedelta(days=1))


class LastRunByZoneTest(unittest.TestCase):
    def test_latest_start_wins_per_zone(self):
        early = record(local(2026, 12, 9, 6), local(2026, 12, 9, 7), 5, zone=1)
        late = record(local(2026, 12, 9, 8), local(2026, 12, 9, 9), 2, zone=1)
        other = record(local(2026, 12, 9, 5), None, 3, zone=4)
        self.assertEqual(last_run_by_zone([late, other, early]), {1: late, 4: other})

    def test_same_start_is_decided_by_the_higher_id(self):
        first = record(local(2026, 12, 9, 6), local(2026, 12, 9, 7), 1)
        second = record(local(2026, 12, 9, 6), local(2026, 12, 9, 7), 2)
        self.assertEqual(last_run_by_zone([second, first]), {1: second})
        self.assertEqual(last_run_by_zone([first, second]), {1: second})

    def test_empty_input(self):
        self.assertEqual(last_run_by_zone([]), {})


if __name__ == '__main__':
    unittest.main()
