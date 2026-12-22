import collections
import itertools
import logging
import os
import random
import sqlite3
import tempfile
import time as wall_time
import unittest
from datetime import date, datetime, time, timedelta, timezone
from unittest import mock
from zoneinfo import ZoneInfo

from hosepipe.contract import (
    FULL_PERCENT, HOT_DAY_CELSIUS, MAX_QUEUED_SECONDS, MAX_ZONE_MINUTES, ZONE_COUNT, Program, RunOutcome, SkipReason, StoreBusyError, StoreError, ValidationError, ValveError,
    ValveState, Weather, WeatherRules, Zone,
)
from hosepipe import history
from hosepipe.core import IrrigationCore, StartOutcome
from hosepipe.store import open_store
from hosepipe.tracked_valves import CLOSE_RETRY_INTERVAL_SECONDS

ZONE = ZoneInfo('Europe/Bratislava')
WEST_ZONE = ZoneInfo('Europe/London')  # one hour behind Bratislava: the same wall time comes again
EAST_ZONE = ZoneInfo('Asia/Tokyo')  # eight hours ahead of Bratislava in winter
UTC_ZONE = ZoneInfo('UTC')  # what a device runs in before anyone sets its zone
TODAY = date(2026, 12, 9)
MONOTONIC_ORIGIN = datetime(2026, 1, 1, tzinfo=timezone.utc)
HISTORY_START = datetime(1990, 1, 1, tzinfo=timezone.utc)
EVERY_DAY = frozenset(range(7))
SIX_AM = 6 * 60
TICK_SECONDS = 10
USED_ZONES = (1, 2, 3)
TEN_MINUTES = 600
# Short, so the ticks that wait for a held lock stay fast; far below the production timeout.
TEST_BUSY_TIMEOUT_SECONDS = 0.05
QUICK_FAILURE_SECONDS = 1.0


def setUpModule():
    # The core logs every failure it does not raise; keep the test output readable. assertLogs still sees them.
    logging.getLogger('hosepipe.core').addHandler(logging.NullHandler())


def local(hour, minute=0, second=0, day_offset=0, local_date=TODAY):
    return datetime.combine(local_date + timedelta(days=day_offset), time(hour, minute, second), tzinfo=ZONE)


def monotonic(now):
    # Elapsed real seconds, so a daylight-saving change does not make the monotonic clock jump.
    return (now - MONOTONIC_ORIGIN).total_seconds()


def weather_at(now, celsius=15.0, rain=0.0, forecast=0.0, age=timedelta(minutes=10)):
    return Weather(celsius, rain, forecast, now - age)


class FakeValves:
    """The valve daemon: open sets the zone and its deadline, close clears it; it can fail on demand."""

    def __init__(self):
        self.clock = 0.0
        self.zone = None
        self.deadline = 0.0
        self.calls = []
        self.failing_opens = 0
        self.unreachable = False

    def open_zone(self, zone, seconds, request_id):
        self.calls.append(('open', zone, seconds))
        if self.unreachable or self.failing_opens:
            self.failing_opens = max(0, self.failing_opens - 1)
            raise ValveError('open refused')
        self.zone, self.deadline = zone, self.clock + seconds

    def close_zone(self, request_id):
        self.calls.append(('close',))
        if self.unreachable:
            raise ValveError('daemon unreachable')
        self.zone = None

    def state(self):
        return ValveState(self.open_zone_now() or 0, max(0, int(self.deadline - self.clock)))

    def open_zone_now(self):
        if self.zone is None or self.clock >= self.deadline:
            return None
        return self.zone

    def opens(self):
        return [call[1:] for call in self.calls if call[0] == 'open']


class FailingJournal:
    """The real store as journal, with a switch that makes every write fail like a damaged database."""

    def __init__(self, store):
        self.store = store
        self.failing = False

    def _check(self):
        if self.failing:
            raise StoreError('disk I/O error')

    def claim(self, occurrence):
        self._check()
        return self.store.claim(occurrence)

    def start_run(self, zone, program_id, started_at, planned_seconds):
        self._check()
        return self.store.start_run(zone, program_id, started_at, planned_seconds)

    def finish_run(self, run_id, ended_at, outcome):
        self._check()
        return self.store.finish_run(run_id, ended_at, outcome)

    def extend_run(self, run_id, planned_seconds):
        self._check()
        return self.store.extend_run(run_id, planned_seconds)

    def interrupt_open_runs(self, ended_at):
        self._check()
        return self.store.interrupt_open_runs(ended_at)

    def runs_since(self, instant):
        return self.store.runs_since(instant)


class SocketFailingValves(FakeValves):
    """Requests fail with OSError, as when the daemon's socket breaks, instead of with ValveError."""

    def __init__(self):
        super().__init__()
        self.broken_opens = 0
        self.broken_closes = 0

    def open_zone(self, zone, seconds, request_id):
        if self.broken_opens:
            self.broken_opens -= 1
            self.calls.append(('open', zone, seconds))
            raise OSError('broken pipe')
        super().open_zone(zone, seconds, request_id)

    def close_zone(self, request_id):
        if self.broken_closes:
            self.broken_closes -= 1
            self.calls.append(('close',))
            raise OSError('broken pipe')
        super().close_zone(request_id)


class LostAnswerValves(FakeValves):
    """Opens are applied but their answer can be lost (the call fails anyway); closes can fail on demand."""

    def __init__(self):
        super().__init__()
        self.lost_open_answers = 0
        self.failing_closes = 0

    def open_zone(self, zone, seconds, request_id):
        super().open_zone(zone, seconds, request_id)
        if self.lost_open_answers:
            self.lost_open_answers -= 1
            raise ValveError('the answer to the open was lost')

    def close_zone(self, request_id):
        if self.failing_closes:
            self.failing_closes -= 1
            self.calls.append(('close',))
            raise ValveError('close refused')
        super().close_zone(request_id)


class CountingJournal(FailingJournal):
    """Counts claims per occurrence; can make the claims of one program fail with an unexpected error."""

    def __init__(self, store):
        super().__init__(store)
        self.claims = collections.Counter()
        self.broken_program_id = None

    def claim(self, occurrence):
        self.claims[(occurrence.program_id, occurrence.local_date)] += 1
        if occurrence.program_id == self.broken_program_id:
            raise RuntimeError('unexpected journal failure')
        return super().claim(occurrence)


class DamagedCatalog:
    """The real store as catalog, plus program rows the store itself would refuse (a damaged database)."""

    def __init__(self, store, damaged_programs):
        self.store = store
        self.damaged_programs = damaged_programs

    def programs(self):
        return self.store.programs() + list(self.damaged_programs)

    def __getattr__(self, name):
        return getattr(self.store, name)


class CoreTestCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database_path = os.path.join(directory.name, 'hosepipe.db')
        self.store = open_store(self.database_path)
        self.addCleanup(self.close_store_quietly)
        for zone_id in USED_ZONES:
            self.store.save_zone(Zone(zone_id, used=True))
        self.valves = FakeValves()
        self.request_ids = itertools.count(1)
        self.core = self.new_core()

    def close_store_quietly(self):
        try:
            self.store.close()
        except StoreError:
            pass  # a test may have closed it already on purpose

    def new_core(self, journal=None, now=None, catalog=None, zone=ZONE, now_monotonic=None, **guard_arguments):
        core = IrrigationCore(
            catalog or self.store, journal or self.store, self.valves, zone, lambda: f'req-{next(self.request_ids)}',
            **guard_arguments,
        )
        now = now or local(0)
        core.start(now, monotonic(now) if now_monotonic is None else now_monotonic)
        return core

    def add_program(self, start_minute=SIX_AM, zone_minutes=((1, 10),), enabled=True, rules=WeatherRules()):
        return self.store.save_program(Program(0, None, enabled, start_minute, EVERY_DAY, zone_minutes, rules))

    def tick(self, now):
        self.valves.clock = monotonic(now)
        self.core.tick(now, monotonic(now))

    def tick_every(self, start, end, step_seconds=TICK_SECONDS):
        now = start
        while now <= end:
            self.tick(now)
            now += timedelta(seconds=step_seconds)

    def history(self):
        return [(run.zone, run.program_id, run.outcome) for run in self.store.runs_since(HISTORY_START)]

    def status(self, now):
        return self.core.status(now, monotonic(now))

    def last_outcome(self, program, now):
        return self.status(now).last_decisions[program.id].outcome


class ScheduledStartTest(CoreTestCase):
    def test_starts_once_inside_the_grace_window_and_never_again_after_a_restart(self):
        program = self.add_program()
        self.tick(local(5, 59, 50))
        self.assertEqual(self.valves.opens(), [])
        self.tick_every(local(6, 0, 30), local(6, 4, 50))
        self.assertEqual(self.valves.opens(), [(1, TEN_MINUTES)])
        self.assertEqual(self.last_outcome(program, local(6, 5)), StartOutcome.STARTED)

        self.core = self.new_core(now=local(6, 2))  # the service restarts inside the window
        self.tick_every(local(6, 2), local(6, 4, 50))
        self.assertEqual(self.valves.opens(), [(1, TEN_MINUTES)])
        self.assertEqual(self.history(), [(1, program.id, RunOutcome.INTERRUPTED)])

    def test_a_start_noticed_after_the_grace_window_is_missed(self):
        self.add_program()
        self.tick_every(local(6, 5), local(7, 0), step_seconds=60)
        self.assertEqual(self.valves.opens(), [])

    def test_two_programs_due_at_once_run_one_after_the_other(self):
        first = self.add_program(zone_minutes=((1, 10),))
        second = self.add_program(zone_minutes=((2, 5),))
        self.tick_every(local(6), local(6, 16))
        self.assertEqual(self.valves.opens(), [(1, TEN_MINUTES), (2, 300)])
        self.assertIsNone(self.valves.open_zone_now())
        self.assertEqual(
            self.history(), [(1, first.id, RunOutcome.COMPLETED), (2, second.id, RunOutcome.COMPLETED)]
        )
        decisions = self.status(local(6, 16)).last_decisions
        self.assertEqual({program_id: result.outcome for program_id, result in decisions.items()},
                         {first.id: StartOutcome.STARTED, second.id: StartOutcome.STARTED})

    def test_a_scheduled_program_queues_behind_a_manual_zone(self):
        program = self.add_program(zone_minutes=((1, 10),))
        self.core.start_zone(3, 600, local(5, 58), monotonic(local(5, 58)))
        self.tick(local(6))
        active = self.status(local(6)).active
        self.assertEqual((active.zone, active.program_id, active.queued_zones), (3, None, (1,)))
        self.tick_every(local(6, 8), local(6, 18))
        self.assertEqual(self.valves.opens(), [(3, TEN_MINUTES), (1, TEN_MINUTES)])
        self.assertEqual(self.history(), [(3, None, RunOutcome.COMPLETED), (1, program.id, RunOutcome.COMPLETED)])

    def test_daylight_saving_day_with_a_repeated_hour_starts_once(self):
        autumn_change = date(2026, 10, 25)  # 03:00 CEST -> 02:00 CET: 02:30 happens twice
        self.add_program(start_minute=2 * 60 + 30)
        start = datetime(2026, 10, 25, 0, 0, tzinfo=timezone.utc)
        self.tick_every(start, start + timedelta(hours=3), step_seconds=60)
        self.assertEqual(self.valves.opens(), [(1, TEN_MINUTES)])
        self.assertEqual(self.store.runs_since(HISTORY_START)[0].started_at.astimezone(ZONE).date(), autumn_change)


class WeatherTest(CoreTestCase):
    def test_each_skip_reason_skips_and_is_remembered(self):
        program = self.add_program()
        cases = [
            (SkipReason.FROST, dict(celsius=0.0)),
            (SkipReason.RAIN, dict(rain=10.0)),
            (SkipReason.FORECAST, dict(forecast=10.0)),
        ]
        for day_offset, (reason, readings) in enumerate(cases):
            with self.subTest(reason):
                now = local(6, day_offset=day_offset)
                self.core.set_weather(weather_at(now, **readings))
                self.tick(now)
                result = self.status(now).last_decisions[program.id]
                self.assertEqual((result.outcome, result.decision.skip_reason), (StartOutcome.SKIPPED, reason))
                self.assertEqual(result.occurrence.local_date, now.date())
        self.assertEqual(self.valves.opens(), [])
        self.assertEqual(self.history(), [])

    def test_stale_or_missing_weather_gives_the_full_dose(self):
        program = self.add_program()
        stale = weather_at(local(6), rain=50.0, age=timedelta(hours=4))
        for day_offset, weather in enumerate((stale, None)):
            with self.subTest(weather):
                now = local(6, day_offset=day_offset)
                self.core.set_weather(weather)
                self.tick(now)
                decision = self.status(now).last_decisions[program.id].decision
                self.assertEqual((decision.percent, decision.weather_used), (FULL_PERCENT, False))
                self.tick(now + timedelta(minutes=10))
        self.assertEqual(self.valves.opens(), [(1, TEN_MINUTES), (1, TEN_MINUTES)])

    def test_a_scaled_dose_shortens_the_steps(self):
        program = self.add_program(zone_minutes=((1, 10), (2, 5)))
        self.core.set_weather(weather_at(local(6), rain=2.5))  # 100 - 60 * 2.5 / 5 = 70 %
        self.tick(local(6))
        self.assertEqual(self.status(local(6)).last_decisions[program.id].decision.percent, 70)
        self.assertEqual(self.valves.opens(), [(1, 420)])
        self.assertEqual(self.status(local(6)).active.queued_zones, (2,))

    def test_set_weather_keeps_the_latest_submitted_reading_of_a_source(self):
        # Within one source the last submission wins even when it was measured earlier: the source knows best.
        now = local(6)
        newer = weather_at(now, celsius=20.0, age=timedelta(minutes=5))
        older = weather_at(now, celsius=10.0, age=timedelta(minutes=30))
        self.core.set_weather(newer)
        self.core.set_weather(older)
        self.assertEqual(self.status(now).weather, older)
        self.core.set_weather(None)
        self.assertIsNone(self.status(now).weather)
        self.core.set_weather(older)
        self.assertEqual(self.status(now).weather, older)

    def test_set_weather_rejects_a_reading_without_a_time_zone(self):
        with self.assertRaises(ValidationError):
            self.core.set_weather(Weather(15.0, 0.0, 0.0, datetime(2026, 12, 9, 6, 0)))


ONE_HOUR = 3600
# The reviewer's scenario: the wall clock is stepped one day ahead every 40 real seconds, 30 times. Each step
# lands in the next day's start window (the worst case), so every step makes the program due again.
CLOCK_STEP_REAL_SECONDS = 40
CLOCK_STEP_COUNT = 30
SPRING_CHANGE = date(2026, 3, 29)  # 02:00 CET -> 03:00 CEST: 02:30 does not exist
AUTUMN_CHANGE = date(2026, 10, 25)  # 03:00 CEST -> 02:00 CET: 02:30 happens twice


class ClockStepTest(CoreTestCase):
    def tick_at(self, now, now_monotonic):
        self.valves.clock = now_monotonic
        self.core.tick(now, now_monotonic)

    def requested_seconds(self):
        return sum(seconds for _, seconds in self.valves.opens())

    def test_a_clock_stepped_a_day_ahead_every_40_seconds_waters_only_the_first_run(self):
        program = self.add_program(zone_minutes=((1, MAX_ZONE_MINUTES),))
        start_monotonic = monotonic(local(6))
        with self.assertLogs('hosepipe.core', 'WARNING') as logs:
            for elapsed in range(CLOCK_STEP_REAL_SECONDS * (CLOCK_STEP_COUNT + 1)):
                day_steps, seconds_into_window = divmod(elapsed, CLOCK_STEP_REAL_SECONDS)
                now = local(6, day_offset=day_steps) + timedelta(seconds=seconds_into_window)
                self.tick_at(now, start_monotonic + elapsed)
        refused = [record for record in logs.records if 'stepped forward' in record.getMessage()]
        self.assertEqual(len(refused), CLOCK_STEP_COUNT)
        self.assertEqual(self.last_outcome(program, now), StartOutcome.CLOCK_JUMP)
        for later in range(0, 2 * ONE_HOUR, TICK_SECONDS):  # no more steps: let everything queued run out
            self.tick_at(now + timedelta(seconds=later), start_monotonic + elapsed + later)
        # Bound: one run of the program. Without the guard it was 30 runs, 30 hours of watering.
        self.assertEqual(self.requested_seconds(), MAX_ZONE_MINUTES * 60)
        self.assertLessEqual(self.requested_seconds(), MAX_QUEUED_SECONDS)
        self.assertEqual(self.history(), [(1, program.id, RunOutcome.COMPLETED)])

    def test_after_thirty_day_steps_the_corrected_clock_waters_on_every_real_day(self):
        program = self.add_program()
        start_monotonic = monotonic(local(6))
        with self.assertLogs('hosepipe.core', 'WARNING'):
            for elapsed in range(CLOCK_STEP_REAL_SECONDS * (CLOCK_STEP_COUNT + 1)):
                day_steps, seconds_into_window = divmod(elapsed, CLOCK_STEP_REAL_SECONDS)
                now = local(6, day_offset=day_steps) + timedelta(seconds=seconds_into_window)
                self.tick_at(now, start_monotonic + elapsed)
        # The clock is set right again: wall and monotonic clocks follow real time from the first start on.
        for real_day in range(1, CLOCK_STEP_COUNT + 1):
            for minute in range(0, 12, 1):
                now = local(6, minute, day_offset=real_day)
                self.tick_at(now, start_monotonic + (now - local(6)).total_seconds())
            self.assertEqual(self.last_outcome(program, now), StartOutcome.STARTED, f'real day {real_day}')
        self.assertEqual(self.valves.opens(), [(1, TEN_MINUTES)] * (CLOCK_STEP_COUNT + 1))

    def test_a_normal_week_runs_every_day(self):
        program = self.add_program()
        with self.assertNoLogs('hosepipe.core', 'WARNING'):
            for day_offset in range(7):
                self.tick(local(6, day_offset=day_offset))
                self.assertEqual(self.last_outcome(program, local(6, day_offset=day_offset)), StartOutcome.STARTED)
                self.tick(local(6, 10, day_offset=day_offset))
        self.assertEqual(self.valves.opens(), [(1, TEN_MINUTES)] * 7)

    def test_both_daylight_saving_days_run_every_program_every_day(self):
        night = self.add_program(start_minute=2 * 60 + 30, zone_minutes=((1, 10),))
        morning = self.add_program(start_minute=SIX_AM, zone_minutes=((2, 10),))
        for change_day in (SPRING_CHANGE, AUTUMN_CHANGE):
            with self.subTest(change_day), self.assertNoLogs('hosepipe.core', 'WARNING'):
                self.valves.calls.clear()
                for local_date in (change_day - timedelta(days=1), change_day, change_day + timedelta(days=1)):
                    midnight = datetime.combine(local_date, time(), tzinfo=timezone.utc)
                    self.tick_every(midnight, midnight + timedelta(hours=5, minutes=30), step_seconds=60)
                    later = midnight + timedelta(hours=5, minutes=30)
                    self.assertEqual(self.last_outcome(night, later), StartOutcome.STARTED)
                    self.assertEqual(self.last_outcome(morning, later), StartOutcome.STARTED)
                self.assertEqual(self.valves.opens(), [(1, TEN_MINUTES), (2, TEN_MINUTES)] * 3)

    def test_a_program_moved_to_an_earlier_time_the_next_day_still_runs(self):
        program = self.add_program(start_minute=SIX_AM)
        self.tick(local(6))
        self.tick(local(6, 10))
        self.store.save_program(Program(program.id, None, True, 5 * 60, EVERY_DAY, ((1, 10),)))
        self.tick(local(5, day_offset=1))
        self.assertEqual(self.last_outcome(program, local(5, day_offset=1)), StartOutcome.STARTED)
        self.assertEqual(self.valves.opens(), [(1, TEN_MINUTES)] * 2)


BOOT = '3f1c2a9e-0d4b-4c8e-9a51-6b7d2e8f0c13'
OTHER_BOOT = '8a2b4c6d-1e3f-4a5b-8c7d-9e0f1a2b3c4d'
RESTART_ATTACK_STEPS = 10
KIRITIMATI = ZoneInfo('Pacific/Kiritimati')  # UTC+14: thirteen hours east of Bratislava in winter
EVENING = 20 * 60


class BusyGuardSettings:
    """The real store as settings; the next guard writes or deletes fail busy."""

    def __init__(self, store):
        self.store = store
        self.busy_writes = 0
        self.busy_deletes = 0

    def delete_setting(self, key):
        if self.busy_deletes:
            self.busy_deletes -= 1
            raise StoreBusyError('database is locked')
        self.store.delete_setting(key)

    def save_setting(self, key, value):
        if self.busy_writes:
            self.busy_writes -= 1
            raise StoreBusyError('database is locked')
        self.store.save_setting(key, value)

    def __getattr__(self, name):
        return getattr(self.store, name)


class DurableClockStepGuardTest(CoreTestCase):
    """The guard of the last scheduled start survives a restart of the service within one boot."""

    def restart(self, now, now_monotonic, **guard_arguments):
        self.valves.clock = now_monotonic
        arguments = {'settings': self.store, 'boot_id': BOOT, **guard_arguments}
        self.core = self.new_core(now=now, now_monotonic=now_monotonic, **arguments)

    def tick_at(self, now, now_monotonic):
        self.valves.clock = now_monotonic
        self.core.tick(now, now_monotonic)

    def guard_keys(self):
        return self.store.setting_keys('guard_program_')

    def step_and_restart_every_40_seconds(self, **restart_arguments):
        """The attack: each wall-clock step a day ahead comes with a restart of the service."""
        start_monotonic = monotonic(local(6))
        for day_offset in range(RESTART_ATTACK_STEPS):
            now = local(6, day_offset=day_offset)
            now_monotonic = start_monotonic + day_offset * CLOCK_STEP_REAL_SECONDS
            self.restart(now - timedelta(seconds=1), now_monotonic - 1, **restart_arguments)
            self.tick_at(now, now_monotonic)
        return now

    def test_a_restart_after_every_clock_step_waters_once(self):
        program = self.add_program(zone_minutes=((1, MAX_ZONE_MINUTES),))
        with self.assertLogs('hosepipe.core', 'WARNING') as logs:
            now = self.step_and_restart_every_40_seconds()
        refused = [record for record in logs.records if 'stepped forward' in record.getMessage()]
        self.assertEqual(len(refused), RESTART_ATTACK_STEPS - 1)
        self.assertEqual(self.valves.opens(), [(1, MAX_ZONE_MINUTES * 60)])
        self.assertEqual(self.last_outcome(program, now), StartOutcome.CLOCK_JUMP)

    def test_without_settings_the_guard_lives_in_memory_and_a_restart_forgets_it(self):
        self.add_program(zone_minutes=((1, MAX_ZONE_MINUTES),))
        self.step_and_restart_every_40_seconds(boot_id='', settings=None)
        self.assertEqual(len(self.valves.opens()), RESTART_ATTACK_STEPS)

    def test_a_new_boot_allows_the_start(self):
        program = self.add_program()
        self.restart(local(5, 59), monotonic(local(5, 59)))
        self.tick(local(6))
        self.restart(local(6, day_offset=1), 30.0, boot_id=OTHER_BOOT)  # rebooted: the monotonic clock restarted
        self.tick_at(local(6, 0, 10, day_offset=1), 40.0)
        self.assertEqual(self.last_outcome(program, local(6, 1, day_offset=1)), StartOutcome.STARTED)
        self.assertEqual(len(self.valves.opens()), 2)

    def test_a_monotonic_clock_that_went_backwards_in_the_same_boot_refuses(self):
        program = self.add_program()
        self.restart(local(5, 59), monotonic(local(5, 59)))
        self.tick(local(6))
        with self.assertLogs('hosepipe.core', 'WARNING') as logs:
            self.restart(local(6, day_offset=1), 30.0)
            self.tick_at(local(6, 0, 10, day_offset=1), 40.0)
        self.assertTrue(any('behind' in record.getMessage() for record in logs.records))
        self.assertEqual(self.last_outcome(program, local(6, 1, day_offset=1)), StartOutcome.CLOCK_JUMP)
        self.assertEqual(len(self.valves.opens()), 1)

    def test_a_busy_guard_write_starts_the_program_on_a_later_tick_once(self):
        journal = CountingJournal(self.store)
        settings = BusyGuardSettings(self.store)
        self.core = self.new_core(journal=journal, settings=settings, boot_id=BOOT)
        program = self.add_program()
        settings.busy_writes = 1
        self.tick(local(6))
        self.assertEqual((self.valves.opens(), self.status(local(6)).store_failed), ([], False))
        self.tick_every(local(6, 1), local(6, 3))
        self.assertEqual(self.valves.opens(), [(1, TEN_MINUTES)])
        self.assertEqual(journal.claims[(program.id, TODAY)], 1)
        self.assertEqual(self.last_outcome(program, local(6, 3)), StartOutcome.STARTED)

    def test_the_daemon_must_pass_the_boot_id_with_settings(self):
        with self.assertRaises(ValidationError):
            IrrigationCore(self.store, self.store, self.valves, ZONE, lambda: 'id', settings=self.store)

    def test_moving_a_program_clears_its_guard(self):
        program = self.add_program(start_minute=EVENING)
        self.restart(local(19, 59), monotonic(local(19, 59)))
        self.tick(local(20))
        for moved in (Program(program.id, None, True, SIX_AM, EVERY_DAY, program.zone_minutes),
                      Program(program.id, None, True, EVENING, frozenset({0}), program.zone_minutes)):
            with self.subTest(moved=moved):
                self.store.save_setting(f'guard_program_{program.id}', f'{monotonic(local(20))!r} 0 {BOOT}')
                self.core.save_program(moved)
                self.assertEqual(self.guard_keys(), [])
        self.core.save_program(Program(program.id, None, True, SIX_AM, EVERY_DAY, program.zone_minutes))
        self.tick(local(6, day_offset=1))  # ten hours after the last start: a person moved it, so it runs
        self.assertEqual(self.last_outcome(program, local(6, day_offset=1)), StartOutcome.STARTED)

    def test_a_refused_edit_that_moves_the_program_keeps_its_guard(self):
        program = self.add_program()
        self.restart(local(5, 59), monotonic(local(5, 59)))
        self.tick(local(6))
        duplicate_zones = Program(program.id, None, True, EVENING, EVERY_DAY, ((1, 10), (1, 20)))
        with self.assertRaises(ValidationError):
            self.core.save_program(duplicate_zones)
        self.assertEqual(self.guard_keys(), [f'guard_program_{program.id}'])

    def test_a_busy_guard_clear_after_a_saved_move_is_logged_and_the_save_stands(self):
        settings = BusyGuardSettings(self.store)
        self.core = self.new_core(settings=settings, boot_id=BOOT, now=local(5, 59))
        program = self.add_program()
        self.tick(local(6))
        settings.busy_deletes = 1
        moved = Program(program.id, None, True, EVENING, EVERY_DAY, program.zone_minutes)
        with self.assertLogs('hosepipe.core', 'WARNING') as logs:
            saved = self.core.save_program(moved)
        self.assertEqual(saved.start_minute, EVENING)
        self.assertIn('keeps its clock-step guard', logs.output[0])
        self.assertEqual(self.guard_keys(), [f'guard_program_{program.id}'])

    def test_an_unchanged_save_keeps_the_guard(self):
        program = self.add_program()
        self.restart(local(5, 59), monotonic(local(5, 59)))
        self.tick(local(6))
        renamed = Program(program.id, 'Lawn', True, SIX_AM, EVERY_DAY, ((1, 20),))
        self.core.save_program(renamed)
        self.assertEqual(self.guard_keys(), [f'guard_program_{program.id}'])
        with self.assertLogs('hosepipe.core', 'WARNING'):
            self.tick_at(local(6, day_offset=1), monotonic(local(6)) + CLOCK_STEP_REAL_SECONDS)
        self.assertEqual(self.last_outcome(program, local(6, day_offset=1)), StartOutcome.CLOCK_JUMP)

    def test_changing_the_time_zone_clears_every_guard(self):
        program = self.add_program()
        self.restart(local(5, 59), monotonic(local(5, 59)))
        self.tick(local(6))
        self.tick(local(6, 10))
        self.core.set_time_zone(KIRITIMATI, local(6, 10))
        self.assertEqual(self.guard_keys(), [])
        next_start = datetime.combine(TODAY + timedelta(days=1), time(6), tzinfo=KIRITIMATI)
        self.assertLess(next_start - local(6), timedelta(hours=12))
        self.tick(next_start)
        self.assertEqual(self.last_outcome(program, next_start), StartOutcome.STARTED)

    def test_deleting_a_program_removes_its_guard_and_start_removes_leftovers(self):
        program = self.add_program()
        kept = self.add_program(start_minute=EVENING)
        self.restart(local(5, 59), monotonic(local(5, 59)))
        self.tick(local(6))
        self.core.delete_program(program.id)
        self.assertEqual(self.guard_keys(), [])
        self.store.save_setting('guard_program_999', f'0.0 0 {BOOT}')
        self.store.save_setting(f'guard_program_{kept.id}', f'0.0 0 {BOOT}')
        self.restart(local(7), monotonic(local(7)))
        self.assertEqual(self.guard_keys(), [f'guard_program_{kept.id}'])


# A year and a month of ticks just inside the grace window: long enough to cross both daylight-saving changes.
GUARD_CHECK_DAYS = 400
COARSE_TICK_SECONDS = 4 * 60
GUARD_CHECK_START = date(2026, 1, 5)
ALTERNATE_DAYS = frozenset({0, 2, 4, 6})  # Sunday and Monday follow each other: one 24-hour gap a week


class NoFalseClockJumpTest(CoreTestCase):
    def test_daily_alternate_day_and_twice_a_day_schedules_never_trip_the_guard(self):
        self.core = self.new_core(settings=self.store, boot_id=BOOT)
        schedules = [
            (SIX_AM, EVERY_DAY, 1),
            (2 * 60 + 30, ALTERNATE_DAYS, 2),  # inside the hour skipped in spring and repeated in autumn
            (7 * 60, EVERY_DAY, 3),
            (19 * 60, EVERY_DAY, 3),
        ]
        programs = [self.store.save_program(Program(0, None, True, start_minute, weekdays, ((zone_id, 1),)))
                    for start_minute, weekdays, zone_id in schedules]
        first = datetime.combine(GUARD_CHECK_START, time(), tzinfo=ZONE)
        last = first + timedelta(days=GUARD_CHECK_DAYS)
        self.assertTrue(first.date() < SPRING_CHANGE and AUTUMN_CHANGE < last.date())
        with self.assertNoLogs('hosepipe.core', 'WARNING'):
            self.tick_every(first.astimezone(timezone.utc), last.astimezone(timezone.utc),
                            step_seconds=COARSE_TICK_SECONDS)
        days = [GUARD_CHECK_START + timedelta(days=offset) for offset in range(GUARD_CHECK_DAYS)]
        runs = collections.Counter(run.program_id for run in self.store.runs_since(HISTORY_START))
        for program in programs:
            expected = sum(1 for day in days if day.weekday() in program.weekdays)
            self.assertEqual(runs[program.id], expected, program)


class QueueLimitTest(CoreTestCase):
    def test_a_scheduled_program_beyond_the_queue_limit_is_claimed_and_not_queued(self):
        programs = [self.add_program(zone_minutes=((USED_ZONES[index % 3], MAX_ZONE_MINUTES),))
                    for index in range(MAX_QUEUED_SECONDS // ONE_HOUR + 1)]
        with self.assertLogs('hosepipe.core', 'WARNING') as logs:
            self.tick(local(6))
            self.tick(local(6, 1))
        self.assertEqual(len(logs.records), 1)
        decisions = self.status(local(6, 1)).last_decisions
        self.assertEqual([decisions[program.id].outcome for program in programs],
                         [StartOutcome.STARTED] * (len(programs) - 1) + [StartOutcome.QUEUE_FULL])
        self.assertEqual(len(self.status(local(6, 1)).active.queued_zones), len(programs) - 2)
        self.core = self.new_core(now=local(6, 2))
        self.tick(local(6, 2))
        self.assertEqual(len(self.valves.opens()), 1)  # claimed: a restart does not start it either

    def test_a_manual_program_beyond_the_queue_limit_is_refused(self):
        # No valid program exceeds the limit any more; a lower limit stands in for a longer program.
        program = self.add_program(zone_minutes=((1, MAX_ZONE_MINUTES), (2, MAX_ZONE_MINUTES)))
        self.core.start_zone(1, 300, local(5), monotonic(local(5)))
        with mock.patch('hosepipe.runner.MAX_QUEUED_SECONDS', ONE_HOUR), self.assertRaises(ValidationError):
            self.core.run_program(program.id, local(5), monotonic(local(5)))
        self.assertEqual((self.valves.opens(), self.status(local(5)).active.zone), ([(1, 300)], 1))

    def test_a_refused_manual_command_leaves_the_running_scheduled_programs_and_their_results_alone(self):
        running = self.add_program(zone_minutes=((1, 10),))
        queued = self.add_program(zone_minutes=((2, 10),))
        manual = self.add_program(start_minute=SIX_AM + 60, zone_minutes=((1, 10), (3, 10)))
        self.tick(local(6))
        refused_commands = [
            lambda: self.core.run_program(manual.id, local(6, 1), monotonic(local(6, 1))),
            lambda: self.core.start_zone(3, 600, local(6, 1), monotonic(local(6, 1))),
        ]
        for command in refused_commands:
            with self.subTest(command=command):
                with mock.patch('hosepipe.runner.MAX_QUEUED_SECONDS', TEN_MINUTES - 1), \
                        self.assertRaises(ValidationError):
                    command()
                status = self.status(local(6, 1))
                self.assertEqual((status.active.zone, status.active.queued_zones), (1, (2,)))
                self.assertEqual((status.last_decisions[running.id].outcome, status.last_decisions[queued.id].outcome),
                                 (StartOutcome.STARTED, StartOutcome.STARTED))
        self.tick_every(local(6, 10), local(6, 21))
        self.assertEqual(self.history(), [(1, running.id, RunOutcome.COMPLETED), (2, queued.id, RunOutcome.COMPLETED)])
        self.assertEqual(self.last_outcome(queued, local(6, 21)), StartOutcome.STARTED)

    def test_the_largest_program_on_a_hot_day_runs_and_a_second_one_behind_it_is_queue_full(self):
        every_zone = tuple(range(1, ZONE_COUNT + 1))
        for zone_id in every_zone:
            self.store.save_zone(Zone(zone_id, used=True))
        largest = tuple((zone_id, MAX_ZONE_MINUTES) for zone_id in every_zone)
        first, second = self.add_program(zone_minutes=largest), self.add_program(zone_minutes=largest)
        self.core.set_weather(weather_at(local(6), celsius=HOT_DAY_CELSIUS + 5))
        with self.assertLogs('hosepipe.core', 'WARNING'):
            self.tick(local(6))
        decisions = self.status(local(6)).last_decisions
        self.assertGreater(decisions[first.id].decision.percent, FULL_PERCENT)
        self.assertEqual((decisions[first.id].outcome, decisions[second.id].outcome),
                         (StartOutcome.STARTED, StartOutcome.QUEUE_FULL))
        self.assertEqual(self.status(local(6)).active.step_count, ZONE_COUNT)


class WeatherSourcesTest(CoreTestCase):
    def test_a_future_dated_reading_is_refused_when_now_is_given(self):
        now = local(6)
        ahead = weather_at(now, age=-timedelta(minutes=5))
        with self.assertRaises(ValidationError):
            self.core.set_weather(ahead, 'internet', now)
        self.assertIsNone(self.status(now).weather)
        slightly_ahead = weather_at(now, age=-timedelta(seconds=30))  # clock drift is tolerated
        self.core.set_weather(slightly_ahead, 'internet', now)
        self.assertEqual(self.status(now).weather, slightly_ahead)

    def test_a_stored_future_reading_never_shadows_a_genuine_one(self):
        now = local(6)
        self.core.set_weather(weather_at(now, age=-timedelta(days=1)))  # the old call form checks nothing
        genuine = weather_at(now, rain=10.0)
        self.core.set_weather(genuine, 'station', now)
        self.assertEqual(self.status(now).weather, genuine)
        self.core.set_weather(None, 'station')
        self.assertIsNone(self.status(now).weather)
        self.core.set_weather(genuine, 'internet', now)  # replaces the future reading although it is older
        self.assertEqual(self.status(now).weather, genuine)

    def test_clearing_one_source_keeps_the_other(self):
        now = local(6)
        internet, station = weather_at(now, celsius=10.0), weather_at(now, celsius=12.0)
        self.core.set_weather(internet, 'internet', now)
        self.core.set_weather(station, 'station', now)
        self.core.set_weather(None, 'station', now)
        status = self.status(now)
        self.assertEqual((status.weather, status.weather_source), (internet, 'internet'))

    def test_a_usable_station_reading_wins_otherwise_the_newest_usable_one(self):
        now = local(6)
        station = weather_at(now, celsius=12.0, age=timedelta(minutes=50))
        internet = weather_at(now, celsius=10.0, age=timedelta(minutes=5))
        other = weather_at(now, celsius=11.0, age=timedelta(minutes=20))
        for source, weather in (('internet', internet), ('station', station), ('roof', other)):
            self.core.set_weather(weather, source, now)
        self.assertEqual(self.status(now).weather_source, 'station')
        hours_later = now + timedelta(hours=2, minutes=20)  # the station reading is stale now, the others not
        self.assertEqual((self.status(hours_later).weather, self.status(hours_later).weather_source),
                         (internet, 'internet'))

    def test_a_stale_station_reading_falls_back_to_the_internet_in_status_and_decisions(self):
        program = self.add_program()
        now = local(6)
        internet = weather_at(now, rain=10.0, age=timedelta(minutes=10))
        self.core.set_weather(weather_at(now, rain=0.0, age=timedelta(minutes=200)), 'station', now)
        self.core.set_weather(internet, 'internet', now)
        before = self.status(now - timedelta(minutes=1))
        self.assertEqual((before.weather_source, before.weather), ('internet', internet))
        self.assertEqual(before.upcoming.decision.skip_reason, SkipReason.RAIN)
        self.tick(now)
        self.assertEqual(self.status(now).last_decisions[program.id].decision.skip_reason, SkipReason.RAIN)

    def test_the_chosen_reading_decides(self):
        program = self.add_program()
        now = local(6)
        self.core.set_weather(weather_at(now, rain=0.0, age=timedelta(minutes=1)), 'internet', now)
        self.core.set_weather(weather_at(now, rain=10.0, age=timedelta(minutes=30)), 'station', now)
        self.tick(now)
        self.assertEqual(self.status(now).last_decisions[program.id].decision.skip_reason, SkipReason.RAIN)

    def test_source_names_are_validated(self):
        weather = weather_at(local(6))
        for source in ('', 'Station', 'a' * 33, 'roof-top', 'roof1', None, 5):
            with self.subTest(source=source), self.assertRaises(ValidationError):
                self.core.set_weather(weather, source)
        self.core.set_weather(weather, 'a' * 32)
        with self.assertRaises(ValidationError):
            self.core.set_weather(weather, 'internet', datetime(2026, 12, 9, 6))  # a naive now

    def test_status_names_no_source_without_weather(self):
        status = self.status(local(6))
        self.assertEqual((status.weather, status.weather_source), (None, ''))


class RestartingDaemon(FakeValves):
    """A daemon that answers with its state, can restart (forgetting its zone), clamp opens and fail states."""

    def __init__(self, limit_seconds=MAX_ZONE_MINUTES * 60):
        super().__init__()
        self.limit_seconds = limit_seconds
        self.state_calls = []  # the daemon's clock at every state request
        self.failing_states = False

    def open_zone(self, zone, seconds, request_id):
        super().open_zone(zone, min(seconds, self.limit_seconds), request_id)
        return self.state()

    def close_zone(self, request_id):
        super().close_zone(request_id)
        return ValveState(0, 0)

    def state(self):
        self.state_calls.append(self.clock)
        if self.failing_states:
            raise ValveError('daemon busy restarting')
        return super().state()

    def restart(self):
        self.zone = None  # the daemon closes every valve when it starts


class ExtendedRunHistoryTest(CoreTestCase):
    def test_an_extended_run_cut_by_a_restart_counts_the_time_the_valve_was_open(self):
        # The verifier's case: a 3 min zone extended by 30 min; the service dies and is back after 40 min.
        self.core.start_zone(1, 180, local(6), monotonic(local(6)))
        self.core.extend(30 * 60, local(6, 1), monotonic(local(6, 1)))
        self.core = self.new_core(now=local(6, 40))
        minutes = history.daily_minutes(self.store.runs_since(HISTORY_START), TODAY, TODAY, ZONE, local(6, 40))
        self.assertEqual(minutes[TODAY], 33)
        self.assertEqual(self.history(), [(1, None, RunOutcome.INTERRUPTED)])


class DaemonRestartTest(CoreTestCase):
    def setUp(self):
        super().setUp()
        self.valves = RestartingDaemon()
        self.valves.clock = monotonic(local(0))
        self.core = self.new_core()

    def outcomes(self):
        return [record.outcome for record in self.store.runs_since(HISTORY_START)]

    def test_a_restart_in_the_middle_of_a_run_ends_it_as_interrupted(self):
        started = local(5)
        self.valves.clock = monotonic(started)
        self.core.start_zone(1, 1800, started, monotonic(started))
        self.tick_every(started, started + timedelta(minutes=2), step_seconds=1)
        restarted = started + timedelta(minutes=2, seconds=1)
        self.valves.restart()
        closes_before = self.valves.calls.count(('close',))
        with self.assertLogs('hosepipe.core', 'WARNING') as logs:
            self.tick_every(restarted, restarted + timedelta(minutes=10), step_seconds=1)
        self.assertEqual(len(logs.records), 1)
        [record] = self.store.runs_since(HISTORY_START)
        self.assertEqual(record.outcome, RunOutcome.INTERRUPTED)
        self.assertLessEqual((record.ended_at - restarted).total_seconds(), CLOSE_RETRY_INTERVAL_SECONDS + 1)
        self.assertEqual(self.valves.calls.count(('close',)), closes_before + 1)
        status = self.status(restarted + timedelta(minutes=10))
        self.assertEqual((status.active, status.valves_reachable), (None, True))

    def test_a_multi_step_program_is_abandoned_not_continued(self):
        program = self.add_program(zone_minutes=((1, 10), (2, 10), (3, 10)))
        queued = self.add_program(zone_minutes=((2, 5),))
        self.tick_every(local(6), local(6, 3), step_seconds=1)
        self.valves.restart()
        with self.assertLogs('hosepipe.core', 'WARNING'):
            self.tick_every(local(6, 3, 1), local(7), step_seconds=1)
        self.assertEqual(self.valves.opens(), [(1, TEN_MINUTES)])
        self.assertEqual(self.outcomes(), [RunOutcome.INTERRUPTED])
        self.assertEqual(self.last_outcome(program, local(7)), StartOutcome.CUT_SHORT)
        self.assertEqual(self.last_outcome(queued, local(7)), StartOutcome.CANCELLED)

    def test_a_clamped_open_shortens_the_step_and_is_recorded_with_the_daemons_figure(self):
        self.valves.limit_seconds = 300
        self.valves.clock = monotonic(local(5))
        with self.assertLogs('hosepipe.core', 'WARNING'):
            self.core.start_zone(1, 600, local(5), monotonic(local(5)))
        self.assertEqual(self.status(local(5)).active.remaining_seconds, 300)
        self.tick_every(local(5), local(5, 6), step_seconds=1)
        [record] = self.store.runs_since(HISTORY_START)
        self.assertEqual((record.planned_seconds, record.outcome), (300, RunOutcome.COMPLETED))
        self.assertEqual(record.ended_at, local(5, 5))

    def test_failing_state_calls_do_not_interrupt_a_run(self):
        self.valves.clock = monotonic(local(5))
        self.core.start_zone(1, 600, local(5), monotonic(local(5)))
        self.valves.failing_states = True
        self.tick_every(local(5), local(5, 5), step_seconds=1)
        self.assertFalse(self.status(local(5, 5)).valves_reachable)
        self.assertEqual(self.status(local(5, 5)).active.zone, 1)
        self.tick_every(local(5, 5), local(5, 11), step_seconds=1)
        self.assertEqual(self.outcomes(), [RunOutcome.COMPLETED])

    def test_state_calls_during_a_run_are_spaced(self):
        self.valves.clock = monotonic(local(5))
        self.core.start_zone(1, 600, local(5), monotonic(local(5)))
        self.valves.state_calls.clear()  # the open's own reply
        self.tick_every(local(5), local(5, 9, 59), step_seconds=1)
        gaps = [later - earlier for earlier, later in zip(self.valves.state_calls, self.valves.state_calls[1:])]
        self.assertTrue(gaps and min(gaps) >= CLOSE_RETRY_INTERVAL_SECONDS, gaps)
        self.assertLessEqual(len(self.valves.state_calls), TEN_MINUTES // CLOSE_RETRY_INTERVAL_SECONDS)
        self.assertEqual(self.outcomes(), [None])  # still running, nothing mistaken for a restart


class ZonesAndManualCommandsTest(CoreTestCase):
    def test_unused_zones_are_left_out_and_a_program_without_any_waters_nothing(self):
        mixed = self.add_program(zone_minutes=((1, 10), (5, 10)))
        unused_only = self.add_program(zone_minutes=((6, 10),))
        self.tick_every(local(6), local(6, 10, 10))
        self.assertEqual(self.valves.opens(), [(1, TEN_MINUTES)])
        decisions = self.status(local(6, 11)).last_decisions
        self.assertEqual(decisions[mixed.id].outcome, StartOutcome.STARTED)
        self.assertEqual(decisions[unused_only.id].outcome, StartOutcome.NOTHING_TO_WATER)

    def test_a_manual_zone_replaces_a_running_program(self):
        program = self.add_program(zone_minutes=((1, 10), (2, 10)))
        self.tick(local(6))
        self.core.start_zone(3, 300, local(6, 2), monotonic(local(6, 2)))
        active = self.status(local(6, 2)).active
        self.assertEqual((active.zone, active.program_id, active.queued_zones), (3, None, ()))
        self.tick_every(local(6, 7), local(6, 30))
        self.assertEqual(self.valves.opens(), [(1, TEN_MINUTES), (3, 300)])
        self.assertEqual(self.history(), [(1, program.id, RunOutcome.STOPPED), (3, None, RunOutcome.COMPLETED)])

    def test_start_zone_validates_its_input(self):
        now = local(5)
        for zone_id, seconds in ((5, 600), (0, 600), (13, 600), (1, 0), (1, 9), (1, 3601), (1, 25.5), (1, True),
                                 (1, '25')):
            with self.subTest(zone=zone_id, seconds=seconds), self.assertRaises(ValidationError):
                self.core.start_zone(zone_id, seconds, now, monotonic(now))
        self.assertEqual(self.valves.opens(), [])

    def test_a_manual_run_lasts_the_seconds_asked_within_the_limits(self):
        now = local(5)
        for seconds in (25, 10, 3600):
            with self.subTest(seconds=seconds):
                self.core.start_zone(1, seconds, now, monotonic(now))
                self.assertEqual(self.valves.opens()[-1], (1, seconds))

    def test_run_program_ignores_weather_and_enabled_and_does_not_claim(self):
        program = self.add_program(enabled=False)
        now = local(5)
        self.core.set_weather(weather_at(now, rain=50.0))
        self.core.run_program(program.id, now, monotonic(now))
        self.assertEqual(self.valves.opens(), [(1, TEN_MINUTES)])
        self.tick_every(local(5, 10), local(5, 11))
        self.store.save_program(Program(program.id, None, True, SIX_AM, EVERY_DAY, ((1, 10),)))
        self.core.set_weather(None)
        self.tick(local(6))
        self.assertEqual(self.valves.opens(), [(1, TEN_MINUTES), (1, TEN_MINUTES)])
        self.assertEqual([run[1] for run in self.history()], [program.id, program.id])

    def test_run_program_rejects_an_unknown_program_or_one_without_used_zones(self):
        unused_only = self.add_program(zone_minutes=((6, 10),))
        now = local(5)
        for program_id in (unused_only.id, 999):
            with self.subTest(program_id), self.assertRaises(ValidationError):
                self.core.run_program(program_id, now, monotonic(now))
        self.assertEqual(self.valves.opens(), [])

    def test_marking_the_running_zone_unused_stops_the_run(self):
        now = local(5)
        self.core.start_zone(1, 600, now, monotonic(now))
        self.core.save_zone(Zone(2, used=False), now, monotonic(now))
        self.assertEqual(self.valves.open_zone_now(), 1)
        self.core.save_zone(Zone(1, used=False, name='Lawn'), now, monotonic(now))
        self.assertIsNone(self.valves.open_zone_now())
        self.assertIsNone(self.status(now).active)
        self.assertEqual(self.history(), [(1, None, RunOutcome.STOPPED)])
        self.assertEqual(self.core.zones()[0], Zone(1, used=False, name='Lawn'))

    def test_stop_skip_and_extend_reach_the_runner(self):
        now = local(5)
        self.core.start_zone(1, 600, now, monotonic(now))
        self.core.extend(60, now, monotonic(now))
        self.assertEqual(self.status(now).active.total_seconds, TEN_MINUTES + 60)
        self.core.skip_step(now, monotonic(now))
        self.assertIsNone(self.status(now).active)
        self.core.start_zone(2, 600, now, monotonic(now))
        self.core.stop(now, monotonic(now))
        self.assertIsNone(self.valves.open_zone_now())


class ClockAndTimeZoneTest(CoreTestCase):
    def test_an_invalid_clock_schedules_nothing_but_manual_start_works(self):
        self.add_program()
        never_set = datetime(2000, 1, 1, 6, 0, tzinfo=ZONE)
        self.tick_every(never_set, never_set + timedelta(minutes=5))
        self.assertEqual(self.valves.opens(), [])
        status = self.status(never_set)
        self.assertEqual((status.clock_valid, status.automatic_allowed, status.upcoming), (False, False, None))
        self.core.start_zone(2, 60, never_set, monotonic(never_set))
        self.assertEqual(self.valves.opens(), [(2, 60)])

    def test_moving_the_zone_west_does_not_rerun_today_but_runs_tomorrow(self):
        self.add_program()
        self.tick(local(6))
        self.tick(local(6, 10))
        self.core.set_time_zone(WEST_ZONE, local(6, 30))
        same_wall_time_again = datetime.combine(TODAY, time(6), tzinfo=WEST_ZONE)
        self.tick_every(same_wall_time_again, same_wall_time_again + timedelta(minutes=5))
        self.assertEqual(len(self.valves.opens()), 1)
        tomorrow = same_wall_time_again + timedelta(days=1)
        self.tick(tomorrow)
        self.assertEqual(len(self.valves.opens()), 2)

    def test_a_start_missed_today_is_not_made_up_after_moving_the_zone_west(self):
        # Nothing was claimed today (the device was off at 06:00), so only the time zone rule stops this.
        self.add_program()
        self.core.set_time_zone(WEST_ZONE, local(6, 30))
        same_wall_time_again = datetime.combine(TODAY, time(6), tzinfo=WEST_ZONE)
        self.tick_every(same_wall_time_again, same_wall_time_again + timedelta(minutes=5))
        self.assertEqual(self.valves.opens(), [])
        self.tick(same_wall_time_again + timedelta(days=1))
        self.assertEqual(self.valves.opens(), [(1, TEN_MINUTES)])

    def test_time_zone_is_the_zone_in_use(self):
        self.assertEqual(self.core.time_zone, ZONE)
        self.core.set_time_zone(EAST_ZONE, local(12))
        self.assertEqual(self.core.time_zone, EAST_ZONE)
        with self.assertRaises(AttributeError):
            self.core.time_zone = WEST_ZONE

    def test_set_time_zone_rejects_a_zone_that_is_not_a_zoneinfo(self):
        with self.assertRaises(ValidationError):
            self.core.set_time_zone('Europe/London', local(6))

    def test_a_changed_start_time_does_not_rerun_today(self):
        program = self.add_program()
        self.tick(local(6))
        self.tick(local(6, 10))
        moved = Program(program.id, None, True, 8 * 60, EVERY_DAY, program.zone_minutes)
        self.core.save_program(moved)
        self.tick_every(local(8), local(8, 5))
        self.assertEqual(len(self.valves.opens()), 1)
        self.tick(local(8, day_offset=1))
        self.assertEqual(len(self.valves.opens()), 2)


class FailureTest(CoreTestCase):
    def test_a_failed_store_stops_watering_and_blocks_every_start(self):
        self.add_program()
        self.core.start_zone(1, 600, local(5, 50), monotonic(local(5, 50)))
        self.store.close()
        self.tick(local(5, 51))
        self.assertTrue(self.status(local(5, 51)).store_failed)
        self.assertFalse(self.status(local(5, 51)).automatic_allowed)
        self.assertIsNone(self.valves.open_zone_now())
        self.tick_every(local(6), local(6, 5))
        self.assertEqual(self.valves.opens(), [(1, TEN_MINUTES)])
        with self.assertRaises(StoreError):
            self.core.start_zone(2, 600, local(6, 6), monotonic(local(6, 6)))
        with self.assertRaises(StoreError):
            self.core.run_program(1, local(6, 6), monotonic(local(6, 6)))

    def test_a_failing_journal_while_claiming_enters_store_failed(self):
        self.add_program()
        journal = FailingJournal(self.store)
        self.core = self.new_core(journal=journal)
        journal.failing = True
        self.tick(local(6))
        self.assertTrue(self.status(local(6)).store_failed)
        self.assertEqual(self.valves.opens(), [])
        journal.failing = False
        self.tick_every(local(6), local(6, 5))
        self.assertEqual(self.valves.opens(), [])  # latched until a new core is created
        with self.assertRaises(StoreError):
            self.core.start_zone(1, 600, local(6, 6), monotonic(local(6, 6)))
        self.assertEqual(self.valves.opens(), [])

    def test_a_manual_start_that_cannot_be_recorded_closes_the_valve_and_raises(self):
        journal = FailingJournal(self.store)
        self.core = self.new_core(journal=journal)
        journal.failing = True
        with self.assertRaises(StoreError):
            self.core.start_zone(1, 600, local(5), monotonic(local(5)))
        self.assertIsNone(self.valves.open_zone_now())
        self.assertTrue(self.status(local(5)).store_failed)

    def test_a_store_failure_in_a_command_without_a_clock_stops_the_run_on_the_next_tick(self):
        self.core.start_zone(1, 600, local(5), monotonic(local(5)))
        self.store.close()
        with self.assertRaises(StoreError):
            self.core.save_program(Program(0, None, True, SIX_AM, EVERY_DAY, ((1, 10),)))
        self.tick(local(5, 0, 1))
        self.assertIsNone(self.valves.open_zone_now())
        self.assertIsNone(self.status(local(5, 0, 1)).active)

    def test_a_valve_failure_on_a_scheduled_start_does_not_stop_the_next_one(self):
        first = self.add_program(zone_minutes=((1, 10),))
        second = self.add_program(zone_minutes=((2, 10),))
        self.valves.failing_opens = 1
        self.tick(local(6))
        decisions = self.status(local(6)).last_decisions
        self.assertEqual(decisions[first.id].outcome, StartOutcome.VALVE_FAILED)
        self.assertEqual(decisions[second.id].outcome, StartOutcome.STARTED)
        self.assertEqual(self.valves.open_zone_now(), 2)
        self.assertTrue(self.status(local(6)).valves_reachable)
        self.assertEqual(self.history(), [(2, second.id, None)])

    def test_an_unreachable_daemon_fails_every_start_without_raising(self):
        program = self.add_program()
        self.valves.unreachable = True
        self.tick_every(local(6), local(6, 5))
        self.assertEqual(self.last_outcome(program, local(6, 5)), StartOutcome.VALVE_FAILED)
        self.assertFalse(self.status(local(6, 5)).valves_reachable)
        self.assertEqual(self.history(), [])

    def test_start_with_an_unreachable_daemon_does_not_raise_and_shows_in_status(self):
        self.valves.unreachable = True
        self.core = self.new_core(now=local(5))
        self.assertFalse(self.status(local(5)).valves_reachable)
        self.valves.unreachable = False
        self.core.start_zone(1, 60, local(5), monotonic(local(5)))
        self.assertTrue(self.status(local(5)).valves_reachable)

    def test_start_with_a_failed_store_enters_store_failed(self):
        self.store.close()
        self.core = self.new_core(now=local(5))
        self.assertTrue(self.status(local(5)).store_failed)


class StatusTest(CoreTestCase):
    def test_status_reports_every_field_and_previews_the_next_decision(self):
        self.add_program(start_minute=5 * 60, zone_minutes=((6, 10),))  # earlier, but waters nothing
        six = self.add_program(start_minute=SIX_AM)
        self.add_program(start_minute=7 * 60)
        self.add_program(start_minute=5 * 60 + 30, enabled=False)
        now = local(4)
        weather = weather_at(now, rain=2.5)
        self.core.set_weather(weather)
        status = self.status(now)
        self.assertIsNone(status.active)
        self.assertEqual(
            (status.clock_valid, status.store_failed, status.valves_reachable, status.automatic_allowed),
            (True, False, True, True),
        )
        self.assertEqual(status.weather, weather)
        self.assertEqual(status.upcoming.program, six)
        self.assertEqual(status.upcoming.occurrence.starts_at, local(6))
        self.assertEqual(status.upcoming.decision.percent, 70)
        self.assertEqual(dict(status.last_decisions), {})

    def test_status_shows_the_active_run(self):
        program = self.add_program(zone_minutes=((1, 10), (2, 5)))
        self.tick(local(6))
        active = self.status(local(6, 1)).active
        self.assertEqual((active.zone, active.program_id, active.remaining_seconds), (1, program.id, 540))
        self.assertEqual(self.status(local(6, 1)).upcoming.occurrence.starts_at, local(6, day_offset=1))

    def test_read_only_views_return_the_catalog(self):
        program = self.core.save_program(Program(0, 'Lawn', True, SIX_AM, EVERY_DAY, ((1, 10),)))
        self.assertEqual(self.core.programs(), [program])
        self.core.delete_program(program.id)
        self.assertEqual(self.core.programs(), [])
        self.assertEqual([zone.id for zone in self.core.zones() if zone.used], list(USED_ZONES))


class TickNeverDiesTest(CoreTestCase):
    def setUp(self):
        super().setUp()
        self.valves = SocketFailingValves()
        self.core = self.new_core()

    def test_a_broken_socket_on_a_scheduled_start_counts_as_a_valve_failure(self):
        first = self.add_program(zone_minutes=((1, 10),))
        second = self.add_program(zone_minutes=((2, 10),))
        self.valves.broken_opens = 1
        self.tick(local(6))
        decisions = self.status(local(6)).last_decisions
        self.assertEqual(decisions[first.id].outcome, StartOutcome.VALVE_FAILED)
        self.assertEqual(decisions[second.id].outcome, StartOutcome.STARTED)
        self.assertEqual(self.valves.open_zone_now(), 2)

    def test_a_broken_socket_shows_as_unreachable_valves(self):
        self.add_program()
        self.valves.broken_opens = self.valves.broken_closes = 1
        self.tick(local(6))
        self.assertFalse(self.status(local(6)).valves_reachable)

    def test_a_broken_socket_between_steps_does_not_stop_the_next_program(self):
        running = self.add_program(zone_minutes=((1, 10), (2, 10)))
        later = self.add_program(start_minute=SIX_AM + 10, zone_minutes=((3, 10),))
        self.tick(local(6))
        self.valves.broken_opens = 1
        self.tick(local(6, 10))
        decisions = self.status(local(6, 10)).last_decisions
        self.assertEqual(decisions[running.id].outcome, StartOutcome.CUT_SHORT)
        self.assertEqual(decisions[later.id].outcome, StartOutcome.STARTED)
        self.assertEqual(self.valves.open_zone_now(), 3)

    def test_a_damaged_program_row_fails_alone_and_is_logged_once(self):
        damaged = Program(99, None, True, 99999, EVERY_DAY, ((2, 10),))
        good = self.add_program()
        self.core = self.new_core(catalog=DamagedCatalog(self.store, [damaged]))
        with self.assertLogs('hosepipe.core', level='ERROR') as logs:
            self.tick_every(local(5, 59), local(6, 2))
            status = self.status(local(6, 2))
        self.assertEqual(len(logs.records), 1)
        self.assertIn('99', logs.output[0])
        self.assertEqual(status.last_decisions[damaged.id].outcome, StartOutcome.FAILED)
        self.assertEqual(status.last_decisions[good.id].outcome, StartOutcome.STARTED)
        self.assertEqual(status.upcoming.program, good)
        self.assertEqual(self.valves.opens(), [(1, TEN_MINUTES)])

    def test_an_unexpected_error_while_starting_one_program_does_not_stop_the_others(self):
        broken = self.add_program(zone_minutes=((1, 10),))
        healthy = self.add_program(zone_minutes=((2, 10),))
        journal = CountingJournal(self.store)
        journal.broken_program_id = broken.id
        self.core = self.new_core(journal=journal)
        with self.assertLogs('hosepipe.core', level='ERROR') as logs:
            self.tick_every(local(6), local(6, 4, 50))
        self.assertEqual(len(logs.records), 1)
        decisions = self.status(local(6, 5)).last_decisions
        self.assertEqual(decisions[broken.id].outcome, StartOutcome.FAILED)
        self.assertEqual(decisions[healthy.id].outcome, StartOutcome.STARTED)
        self.assertEqual(self.valves.opens(), [(2, TEN_MINUTES)])
        self.assertFalse(self.status(local(6, 5)).store_failed)

    def test_a_naive_now_is_still_refused(self):
        naive = datetime(2026, 12, 9, 6, 0)
        for call in (self.core.tick, self.core.start, self.core.status):
            with self.subTest(call.__name__), self.assertRaises(ValidationError):
                call(naive, 0.0)

    def test_a_broken_socket_in_a_manual_command_raises_valve_error_after_closing(self):
        self.valves.broken_opens = self.valves.broken_closes = 1
        with self.assertRaises(ValveError) as raised:
            self.core.start_zone(1, 600, local(5), monotonic(local(5)))
        self.assertIsInstance(raised.exception.__cause__, OSError)
        self.assertEqual(self.valves.calls[-1], ('close',))
        self.assertIsNone(self.status(local(5)).active)
        self.assertFalse(self.status(local(5)).valves_reachable)

    def test_start_survives_a_broken_socket(self):
        self.valves.broken_closes = 1
        self.core = self.new_core(now=local(5))
        self.assertFalse(self.status(local(5)).valves_reachable)


class ClaimOncePerOccurrenceTest(CoreTestCase):
    def test_each_occurrence_is_claimed_once_per_core(self):
        program = self.add_program()
        journal = CountingJournal(self.store)
        self.core = self.new_core(journal=journal)
        self.tick_every(local(6), local(6, 4, 59), step_seconds=1)
        self.assertEqual(journal.claims, {(program.id, TODAY): 1})
        self.core = self.new_core(journal=journal, now=local(6, 2))  # a restart claims again and is refused
        self.tick_every(local(6, 2), local(6, 4, 59), step_seconds=1)
        self.assertEqual(journal.claims, {(program.id, TODAY): 2})
        self.assertEqual(self.valves.opens(), [(1, TEN_MINUTES)])

    def test_remembered_occurrences_are_bounded(self):
        self.add_program()
        for day_offset in range(10):
            self.tick(local(6, day_offset=day_offset))
            self.tick(local(6, 10, day_offset=day_offset))
        # Memory only: looked at directly because the bound has no other visible effect.
        self.assertLessEqual(len(self.core._scheduled_starts._handled_occurrences), 3)
        self.assertEqual(len(self.valves.opens()), 10)


class QueueFollowsCatalogTest(CoreTestCase):
    def queue_program_behind_a_manual_zone(self, zone_minutes):
        program = self.add_program(zone_minutes=zone_minutes)
        self.core.start_zone(3, 600, local(5, 58), monotonic(local(5, 58)))
        self.tick(local(6))
        return program

    def test_marking_a_zone_unused_drops_its_queued_steps(self):
        program = self.queue_program_behind_a_manual_zone(((1, 10), (2, 10)))
        self.core.save_zone(Zone(2, used=False), local(6, 1), monotonic(local(6, 1)))
        active = self.status(local(6, 1)).active
        self.assertEqual((active.zone, active.queued_zones, active.queued_program_ids), (3, (1,), (program.id,)))
        self.assertEqual(self.last_outcome(program, local(6, 1)), StartOutcome.CUT_SHORT)

    def test_marking_the_running_zone_unused_skips_to_the_next_step(self):
        program = self.add_program(zone_minutes=((1, 10), (2, 10)))
        self.tick(local(6))
        self.core.save_zone(Zone(1, used=False), local(6, 1), monotonic(local(6, 1)))
        self.assertEqual(self.valves.open_zone_now(), 2)
        self.assertEqual(self.history(), [(1, program.id, RunOutcome.STOPPED), (2, program.id, None)])

    def test_deleting_a_program_drops_its_queued_steps_and_skips_its_running_step(self):
        deleted = self.add_program(zone_minutes=((1, 10), (2, 10)))
        behind = self.add_program(zone_minutes=((3, 10),))
        self.tick(local(6))
        self.core.delete_program(deleted.id)
        self.assertEqual(self.status(local(6, 1)).active.queued_zones, (3,))
        self.tick(local(6, 1))
        self.assertEqual(self.valves.open_zone_now(), 3)
        self.assertEqual(self.history(), [(1, deleted.id, RunOutcome.STOPPED), (3, behind.id, None)])

    def test_disabling_a_program_drops_its_queued_steps_but_lets_its_running_step_finish(self):
        program = self.add_program(zone_minutes=((1, 10), (2, 10)))
        self.tick(local(6))
        self.core.save_program(Program(program.id, None, False, SIX_AM, EVERY_DAY, program.zone_minutes))
        self.assertEqual(self.status(local(6, 1)).active.queued_zones, ())
        self.assertEqual(self.valves.open_zone_now(), 1)
        self.tick_every(local(6, 1), local(6, 12))
        self.assertEqual(self.history(), [(1, program.id, RunOutcome.COMPLETED)])
        self.assertEqual(self.last_outcome(program, local(6, 12)), StartOutcome.CUT_SHORT)

    def test_saving_an_already_disabled_program_keeps_a_manual_run_of_it(self):
        program = self.add_program(zone_minutes=((1, 10), (2, 10)), enabled=False)
        self.core.run_program(program.id, local(5), monotonic(local(5)))
        self.core.save_program(Program(program.id, 'Lawn', False, SIX_AM, EVERY_DAY, program.zone_minutes))
        self.assertEqual(self.status(local(5)).active.queued_zones, (2,))


class CancelledStartTest(CoreTestCase):
    def test_stop_cancels_a_program_queued_behind_a_manual_run(self):
        program = self.add_program()
        self.core.start_zone(3, 600, local(5, 58), monotonic(local(5, 58)))
        self.tick(local(6))
        self.core.stop(local(6, 1), monotonic(local(6, 1)))
        self.assertEqual(self.last_outcome(program, local(6, 1)), StartOutcome.CANCELLED)

    def test_a_manual_zone_cuts_short_a_running_program(self):
        program = self.add_program(zone_minutes=((1, 10), (2, 10)))
        self.tick(local(6))
        self.core.start_zone(3, 300, local(6, 2), monotonic(local(6, 2)))
        self.assertEqual(self.last_outcome(program, local(6, 2)), StartOutcome.CUT_SHORT)

    def test_running_the_same_program_by_hand_cancels_its_queued_start(self):
        program = self.add_program()
        self.core.start_zone(3, 600, local(5, 58), monotonic(local(5, 58)))
        self.tick(local(6))
        self.valves.clock = monotonic(local(6, 1))  # the daemon's deadline counts from the same instant as ours
        self.core.run_program(program.id, local(6, 1), monotonic(local(6, 1)))
        self.tick_every(local(6, 1), local(6, 12))
        self.assertEqual(self.last_outcome(program, local(6, 12)), StartOutcome.CANCELLED)
        self.assertEqual(self.history(), [(3, None, RunOutcome.STOPPED), (1, program.id, RunOutcome.COMPLETED)])

    def test_a_valve_failure_that_abandons_the_plan_cancels_the_queued_program(self):
        program = self.add_program()
        self.core.start_zone(3, 60, local(5, 59, 30), monotonic(local(5, 59, 30)))
        self.tick(local(6))
        self.valves.failing_opens = 1
        self.tick(local(6, 0, 30))
        self.assertEqual(self.last_outcome(program, local(6, 0, 30)), StartOutcome.CANCELLED)

    def test_a_store_failure_cancels_the_queued_program(self):
        program = self.add_program()
        journal = FailingJournal(self.store)
        self.core = self.new_core(journal=journal)
        self.core.start_zone(3, 600, local(5, 58), monotonic(local(5, 58)))
        self.tick(local(6))
        journal.failing = True
        self.tick(local(6, 8))
        self.assertEqual(self.last_outcome(program, local(6, 8)), StartOutcome.CANCELLED)

    def test_a_program_that_ran_to_its_end_stays_started_even_when_its_steps_were_skipped(self):
        program = self.add_program(zone_minutes=((1, 10), (2, 10)))
        self.tick(local(6))
        self.core.skip_step(local(6, 1), monotonic(local(6, 1)))
        self.core.skip_step(local(6, 2), monotonic(local(6, 2)))
        self.assertIsNone(self.status(local(6, 2)).active)
        self.assertEqual(self.last_outcome(program, local(6, 2)), StartOutcome.STARTED)


class TimeZoneMoveTest(CoreTestCase):
    def test_moving_east_across_midnight_keeps_tomorrows_run(self):
        self.add_program(start_minute=7 * 60)
        self.tick(local(7))
        self.core.set_time_zone(EAST_ZONE, local(22))  # 06:00 tomorrow in Tokyo
        tomorrow_seven = datetime.combine(TODAY + timedelta(days=1), time(7), tzinfo=EAST_ZONE)
        self.tick(tomorrow_seven)
        self.assertEqual(self.valves.opens(), [(1, TEN_MINUTES), (1, TEN_MINUTES)])

    def test_setting_the_zone_after_local_midnight_keeps_todays_run(self):
        self.add_program()
        just_after_local_midnight = local(0, 30)  # still yesterday in UTC
        self.core = self.new_core(zone=UTC_ZONE, now=just_after_local_midnight)
        self.core.set_time_zone(ZONE, just_after_local_midnight)
        self.tick(local(6))
        self.assertEqual(self.valves.opens(), [(1, TEN_MINUTES)])

    def test_a_disabled_program_is_not_claimed(self):
        program = self.add_program(enabled=False)
        self.core.set_time_zone(WEST_ZONE, local(6, 30))
        self.core.save_program(Program(program.id, None, True, SIX_AM, EVERY_DAY, program.zone_minutes))
        self.tick(datetime.combine(TODAY, time(6), tzinfo=WEST_ZONE))
        self.assertEqual(self.valves.opens(), [(1, TEN_MINUTES)])


class StoreErrorTextTest(CoreTestCase):
    def test_status_says_why_watering_stopped(self):
        self.assertEqual(self.status(local(5)).store_error, '')
        journal = FailingJournal(self.store)
        self.core = self.new_core(journal=journal)
        self.core.start_zone(1, 600, local(5), monotonic(local(5)))
        journal.failing = True
        self.tick(local(5, 10))
        self.store.close()  # a later, different failure does not replace the first reason
        self.tick(local(5, 11))
        status = self.status(local(5, 11))
        self.assertEqual((status.store_failed, status.store_error), (True, 'disk I/O error'))


class CloseRetryTest(CoreTestCase):
    def closes(self):
        return self.valves.calls.count(('close',))

    def start_zone(self, zone_id, now):
        self.valves.clock = monotonic(now)
        self.core.start_zone(zone_id, 600, now, monotonic(now))

    def fail_stop(self, now):
        self.valves.clock = monotonic(now)
        self.valves.unreachable = True
        with self.assertRaises(ValveError):
            self.core.stop(now, monotonic(now))

    def test_a_close_that_failed_in_stop_is_retried_until_it_succeeds(self):
        self.start_zone(1, local(5))
        self.fail_stop(local(5, 1))
        self.assertTrue(self.status(local(5, 1)).close_pending)
        self.tick_every(local(5, 1, 1), local(5, 1, 20), step_seconds=1)
        self.assertEqual(self.valves.open_zone_now(), 1)
        self.valves.unreachable = False
        self.tick(local(5, 1, 21))
        self.assertIsNone(self.valves.open_zone_now())
        self.assertFalse(self.status(local(5, 1, 21)).close_pending)
        closes = self.closes()
        self.tick_every(local(5, 1, 22), local(5, 2, 30), step_seconds=1)
        self.assertEqual(self.closes(), closes)

    def test_retries_are_spaced_by_the_interval(self):
        self.start_zone(1, local(5))
        self.fail_stop(local(5, 1))
        closes_before = self.closes()
        # The first tick starts the interval; then one retry every CLOSE_RETRY_INTERVAL_SECONDS.
        self.tick_every(local(5, 1, 1), local(5, 1, 1 + 6 * CLOSE_RETRY_INTERVAL_SECONDS), step_seconds=1)
        self.assertEqual(self.closes() - closes_before, 6)
        # With a tick every 2 s, a retry waits for the first tick at least one interval after the last.
        self.tick_every(local(5, 2), local(5, 2, 4 * CLOSE_RETRY_INTERVAL_SECONDS), step_seconds=2)
        self.assertEqual(self.closes() - closes_before, 6 + 4)

    def test_an_open_applied_without_an_answer_and_a_failed_close_are_retried_until_closed(self):
        self.valves = LostAnswerValves()
        self.core = self.new_core()
        program = self.add_program()
        self.valves.lost_open_answers, self.valves.failing_closes = 1, 2
        self.tick(local(6))
        self.assertEqual(self.last_outcome(program, local(6)), StartOutcome.VALVE_FAILED)
        self.assertEqual(self.valves.open_zone_now(), 1)
        self.assertTrue(self.status(local(6)).close_pending)
        self.tick_every(local(6, 0, 1), local(6, 0, 2 * CLOSE_RETRY_INTERVAL_SECONDS - 1), step_seconds=1)
        self.assertEqual(self.valves.open_zone_now(), 1)
        self.tick(local(6, 0, 2 * CLOSE_RETRY_INTERVAL_SECONDS))
        self.assertIsNone(self.valves.open_zone_now())
        self.assertFalse(self.status(local(6, 0, 10)).close_pending)

    def test_nothing_is_retried_while_a_step_runs(self):
        self.start_zone(1, local(5))
        closes_before = self.closes()
        self.valves.failing_opens = 1
        with self.assertRaises(ValveError):
            self.core.extend(60, local(5, 1), monotonic(local(5, 1)))
        self.assertTrue(self.status(local(5, 1)).close_pending)
        self.tick_every(local(5, 1), local(5, 2), step_seconds=1)
        self.tick_every(local(5, 2), local(5, 9, 50))
        self.assertEqual(self.closes(), closes_before)
        self.assertEqual(self.status(local(5, 9, 50)).active.zone, 1)
        self.tick(local(5, 10))  # the step ends with its own close, which settles the debt
        self.assertEqual(self.closes(), closes_before + 1)
        self.assertFalse(self.status(local(5, 10)).close_pending)

    def test_a_successful_new_start_settles_the_owed_close(self):
        self.start_zone(1, local(5))
        self.fail_stop(local(5, 1))
        self.valves.unreachable = False
        self.start_zone(2, local(5, 1, 1))
        self.assertFalse(self.status(local(5, 1, 1)).close_pending)
        closes = self.closes()
        self.tick_every(local(5, 1, 2), local(5, 2), step_seconds=1)
        self.assertEqual(self.closes(), closes)
        self.assertEqual(self.valves.open_zone_now(), 2)

    def test_a_close_owed_at_start_up_is_retried_once_the_daemon_comes_back(self):
        self.valves.clock = monotonic(local(5))
        self.valves.zone, self.valves.deadline = 3, self.valves.clock + 3600  # left open by a previous life
        self.valves.unreachable = True
        self.core = self.new_core(now=local(5))
        status = self.status(local(5))
        self.assertEqual((status.valves_reachable, status.close_pending), (False, True))
        self.tick_every(local(5), local(5, 0, 30), step_seconds=1)
        self.assertEqual(self.valves.open_zone_now(), 3)
        self.valves.unreachable = False
        self.tick_every(local(5, 0, 31), local(5, 0, 31 + CLOSE_RETRY_INTERVAL_SECONDS), step_seconds=1)
        self.assertIsNone(self.valves.open_zone_now())
        self.assertFalse(self.status(local(5, 0, 40)).close_pending)

    def test_a_close_that_failed_after_the_store_failed_is_retried(self):
        self.start_zone(1, local(5))
        self.valves.unreachable = True
        self.store.close()
        self.tick(local(5, 1))
        status = self.status(local(5, 1))
        self.assertEqual((status.store_failed, status.active, status.close_pending), (True, None, True))
        self.valves.unreachable = False
        self.tick_every(local(5, 1, 1), local(5, 1, 1 + CLOSE_RETRY_INTERVAL_SECONDS), step_seconds=1)
        self.assertIsNone(self.valves.open_zone_now())

    def test_failing_retries_never_raise_out_of_tick_and_are_logged_once(self):
        self.valves = SocketFailingValves()
        self.core = self.new_core()
        self.start_zone(1, local(5))
        self.valves.broken_closes = 1000
        with self.assertRaises(ValveError):
            self.core.stop(local(5, 1), monotonic(local(5, 1)))
        with self.assertLogs('hosepipe.core', level='WARNING') as logs:
            self.tick_every(local(5, 1, 1), local(5, 3), step_seconds=1)
        self.assertEqual(len(logs.records), 1)
        self.assertTrue(self.status(local(5, 3)).close_pending)


class ReachabilityProbeTest(CoreTestCase):
    """While idle, the tick notices that an absent valve daemon is back, without any command."""

    def test_a_daemon_down_at_start_shows_reachable_soon_after_it_returns(self):
        self.valves.unreachable = True
        self.core = self.new_core(now=local(5))
        self.assertFalse(self.status(local(5)).valves_reachable)
        self.tick_every(local(5), local(5, 0, 30), step_seconds=1)
        self.assertFalse(self.status(local(5, 0, 30)).valves_reachable)
        self.valves.unreachable = False
        self.tick_every(local(5, 0, 31), local(5, 0, 31 + CLOSE_RETRY_INTERVAL_SECONDS), step_seconds=1)
        self.assertTrue(self.status(local(5, 0, 31 + CLOSE_RETRY_INTERVAL_SECONDS)).valves_reachable)


class TimeZoneClaimFailureTest(CoreTestCase):
    def test_an_unexpected_claim_failure_skips_only_that_programs_claim(self):
        broken = self.add_program(zone_minutes=((1, 10),))
        healthy = self.add_program(zone_minutes=((2, 10),))
        journal = CountingJournal(self.store)
        self.core = self.new_core(journal=journal)
        journal.broken_program_id = broken.id
        # Nothing was claimed today (the device was off at 06:00), so the zone change claims both starts.
        with self.assertLogs('hosepipe.core', level='ERROR') as logs:
            self.core.set_time_zone(WEST_ZONE, local(6, 30))
        self.assertEqual(len(logs.records), 1)
        self.assertIn(str(broken.id), logs.output[0])
        self.assertEqual(journal.claims, {(broken.id, TODAY): 1, (healthy.id, TODAY): 1})
        self.assertFalse(self.status(local(6, 30)).store_failed)
        journal.broken_program_id = None
        same_wall_time_again = datetime.combine(TODAY, time(6), tzinfo=WEST_ZONE)
        self.tick_every(same_wall_time_again, same_wall_time_again + timedelta(minutes=5))
        self.assertEqual(self.valves.opens(), [])  # remembered as handled: not watered twice today
        self.tick(same_wall_time_again + timedelta(days=1))  # 07:00 in the old zone: too late there
        self.assertEqual(self.valves.opens(), [(1, TEN_MINUTES)])

    def test_a_store_failure_while_claiming_latches_and_still_changes_the_zone(self):
        self.add_program()
        journal = FailingJournal(self.store)
        self.core = self.new_core(journal=journal)
        journal.failing = True
        with self.assertRaises(StoreError):
            self.core.set_time_zone(WEST_ZONE, local(6, 30))
        self.assertTrue(self.status(local(6, 30)).store_failed)
        # Looked at directly: with the store failed nothing is scheduled, so the zone has no visible effect.
        self.assertIs(self.core._zone, WEST_ZONE)

    def test_a_naive_now_leaves_the_zone_unchanged(self):
        with self.assertRaises(ValidationError):
            self.core.set_time_zone(WEST_ZONE, datetime(2026, 12, 9, 6, 30))
        self.assertIs(self.core._zone, ZONE)


class BusyStoreTest(CoreTestCase):
    """Another process holds the database's write lock: calls fail busy, but the core latches nothing."""

    def setUp(self):
        super().setUp()
        self.store.close()
        self.store = open_store(self.database_path, busy_timeout_seconds=TEST_BUSY_TIMEOUT_SECONDS)
        self.core = self.new_core()
        self.locker = sqlite3.connect(self.database_path, isolation_level=None)
        self.addCleanup(self.locker.close)

    def hold_write_lock(self):
        self.locker.execute('BEGIN IMMEDIATE')

    def release_write_lock(self):
        self.locker.rollback()

    def assert_not_failed(self, now):
        status = self.status(now)
        self.assertEqual((status.store_failed, status.automatic_allowed), (False, True))

    def start_zone(self, zone_id, now):
        self.valves.clock = monotonic(now)
        self.core.start_zone(zone_id, 600, now, monotonic(now))

    def test_a_busy_save_is_refused_quickly_and_succeeds_once_released(self):
        program = Program(0, None, True, SIX_AM, EVERY_DAY, ((1, 10),))
        self.hold_write_lock()
        started = wall_time.monotonic()
        with self.assertRaises(StoreBusyError):
            self.core.save_program(program)
        self.assertLess(wall_time.monotonic() - started, QUICK_FAILURE_SECONDS)
        self.assert_not_failed(local(5))
        self.release_write_lock()
        self.assertEqual([saved.id for saved in self.core.programs()], [])
        self.assertGreater(self.core.save_program(program).id, 0)

    def test_a_busy_claim_is_retried_on_a_later_tick_inside_the_grace_window_and_runs_once(self):
        program = self.add_program()
        self.hold_write_lock()
        with self.assertLogs('hosepipe.core', level='WARNING') as logs:
            self.tick_every(local(6), local(6, 1))
        self.assertEqual(len(logs.records), 1)  # one warning for the whole busy episode, not one per tick
        self.assertEqual(self.valves.opens(), [])
        self.assert_not_failed(local(6, 1))
        self.release_write_lock()
        self.tick_every(local(6, 1, 10), local(6, 4, 50))
        self.assertEqual(self.valves.opens(), [(1, TEN_MINUTES)])
        self.assertEqual(self.last_outcome(program, local(6, 5)), StartOutcome.STARTED)
        self.core = self.new_core(now=local(6, 3))  # the claim is durable: a restart does not run it again
        self.tick_every(local(6, 3), local(6, 4, 50))
        self.assertEqual(self.valves.opens(), [(1, TEN_MINUTES)])

    def test_a_busy_save_of_another_zone_does_not_stop_the_running_zone(self):
        self.start_zone(1, local(5))
        self.hold_write_lock()
        with self.assertRaises(StoreBusyError):
            self.core.save_zone(Zone(2, used=False), local(5, 1), monotonic(local(5, 1)))
        self.tick_every(local(5, 1), local(5, 2))
        self.assertEqual(self.valves.open_zone_now(), 1)
        self.assertEqual(self.status(local(5, 2)).active.zone, 1)
        self.assert_not_failed(local(5, 2))

    def test_a_manual_start_that_cannot_be_recorded_closes_the_valve_and_works_after_the_lock(self):
        self.hold_write_lock()
        with self.assertRaises(StoreBusyError):
            self.core.start_zone(1, 600, local(5), monotonic(local(5)))
        self.assertIsNone(self.valves.open_zone_now())
        self.assert_not_failed(local(5))
        self.release_write_lock()
        self.start_zone(1, local(5, 1))
        self.assertEqual(self.valves.open_zone_now(), 1)

    def test_a_busy_history_write_in_the_tick_ends_the_run_without_latching(self):
        self.start_zone(1, local(5))
        self.hold_write_lock()
        with self.assertLogs('hosepipe.core', level='WARNING'):
            self.tick(local(5, 10))
        self.assertIsNone(self.valves.open_zone_now())
        self.assertIsNone(self.status(local(5, 10)).active)
        self.assert_not_failed(local(5, 10))

    def test_a_busy_claim_after_a_time_zone_change_still_changes_the_zone_and_never_waters_twice(self):
        self.add_program()
        self.hold_write_lock()
        # Nothing was claimed today (the device was off at 06:00), so the zone change has a start to claim.
        with self.assertLogs('hosepipe.core', level='WARNING'):
            self.core.set_time_zone(WEST_ZONE, local(6, 30))
        self.release_write_lock()
        self.assert_not_failed(local(6, 30))
        same_wall_time_again = datetime.combine(TODAY, time(6), tzinfo=WEST_ZONE)
        self.tick_every(same_wall_time_again, same_wall_time_again + timedelta(minutes=5))
        self.assertEqual(self.valves.opens(), [])  # remembered as handled in memory

    def test_status_answers_while_the_store_is_busy(self):
        self.add_program()
        # A real lock does not block reads in WAL mode, so the busy read is simulated.
        with mock.patch.object(self.store, 'programs', side_effect=StoreBusyError('database is locked')):
            self.assertIsNone(self.status(local(5)).upcoming)
            self.assert_not_failed(local(5))


FUZZ_SEED = 20261210
FUZZ_SEQUENCE_COUNT = 40
FUZZ_CALLS_PER_SEQUENCE = 30
FUZZ_FAILURE_RATE = 0.3
FUZZ_TIME_STEPS = (0, 1, 1, 2, 5, 30)
FUZZ_MAX_EXTENSION_SECONDS = 60
FUZZ_SETTLING_LIMIT = timedelta(hours=1)  # longer than any plan the fuzz can build


class FlakyDaemon(FakeValves):
    """Fails at random; a failing open has sometimes been applied before the failure (its answer was lost)."""

    def __init__(self, random_source):
        super().__init__()
        self.random_source = random_source
        self.failure_rate = FUZZ_FAILURE_RATE

    def open_zone(self, zone, seconds, request_id):
        self.calls.append(('open', zone, seconds))
        is_applied = self.random_source.random() < 0.5
        error = self._random_failure()
        if error is None or is_applied:
            self.zone, self.deadline = zone, self.clock + seconds
        if error is not None:
            raise error

    def close_zone(self, request_id):
        self.calls.append(('close',))
        error = self._random_failure()
        if error is not None:
            raise error
        self.zone = None

    def _random_failure(self):
        if self.random_source.random() >= self.failure_rate:
            return None
        return self.random_source.choice((ValveError('refused'), OSError('broken socket')))


class OwedClosePropertyTest(CoreTestCase):
    """Random commands against a flaky daemon: once the daemon recovers and the core is idle, no zone stays
    open longer than one retry interval plus one tick."""

    def test_no_zone_stays_open_after_the_daemon_recovers(self):
        random_source = random.Random(FUZZ_SEED)
        program = self.add_program(zone_minutes=((1, 1), (2, 1)))
        for sequence in range(FUZZ_SEQUENCE_COUNT):
            with self.subTest(sequence=sequence):
                self.run_sequence(random_source, program, local(5, 59, local_date=TODAY + timedelta(days=sequence)))

    def run_sequence(self, random_source, program, start):
        self.valves = FlakyDaemon(random_source)
        self.valves.clock = monotonic(start)
        self.core = self.new_core(now=start)
        now = start
        for _ in range(FUZZ_CALLS_PER_SEQUENCE):
            now += timedelta(seconds=random_source.choice(FUZZ_TIME_STEPS))
            self.valves.clock = monotonic(now)
            try:
                self.random_call(random_source, program, now)()
            except ValveError:
                pass  # injected on purpose; what this test checks is how the core settles afterwards
        self.valves.failure_rate = 0
        self.assert_settles(now)

    def random_call(self, random_source, program, now):
        zone, extension = random_source.choice(USED_ZONES), random_source.randint(1, FUZZ_MAX_EXTENSION_SECONDS)
        calls = [
            lambda: self.core.start_zone(zone, 60, now, monotonic(now)),
            lambda: self.core.run_program(program.id, now, monotonic(now)),
            lambda: self.core.stop(now, monotonic(now)),
            lambda: self.core.skip_step(now, monotonic(now)),
            lambda: self.core.extend(extension, now, monotonic(now)),
            lambda: self.tick(now),
            lambda: self.tick(now),
        ]
        return random_source.choice(calls)

    def assert_settles(self, recovered_at):
        idle_since = None
        now = recovered_at
        while now - recovered_at < FUZZ_SETTLING_LIMIT:
            now += timedelta(seconds=1)
            self.tick(now)
            status = self.status(now)
            if status.active is not None:
                idle_since = None
                continue
            idle_since = idle_since or now
            idle_seconds = (now - idle_since).total_seconds()
            if idle_seconds >= CLOSE_RETRY_INTERVAL_SECONDS + 1:
                self.assertIsNone(self.valves.open_zone_now(), f'zone open {idle_seconds} s after going idle')
                self.assertFalse(status.close_pending)
                return
        self.fail('the core never went idle')


if __name__ == '__main__':
    unittest.main()
