import os
import sqlite3
import stat
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from hosepipe import history
from hosepipe.contract import (
    MAX_PROGRAMS, MAX_ZONE_MINUTES, MINUTES_PER_DAY, ZONE_COUNT,
    Occurrence, Program, RunOutcome, StoreBusyError, StoreError, ValidationError, WeatherRules, Zone,
)
from hosepipe.store import SCHEMA_VERSION, open_store

# Short, so a test that waits for a held lock stays fast; far below the production timeout.
TEST_BUSY_TIMEOUT_SECONDS = 0.05
QUICK_FAILURE_SECONDS = 1.0

UTC = timezone.utc
PLUS_TWO = timezone(timedelta(hours=2))
NOON = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


def sample_program(**changes) -> Program:
    fields = dict(
        id=0, name='Lawn', enabled=True, start_minute=6 * 60, weekdays=frozenset({0, 2, 6}),
        zone_minutes=((3, 10), (1, 5)), rules=WeatherRules(4.0, 2.5, -1.5, False),
    )
    fields.update(changes)
    return Program(**fields)


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = os.path.join(self.directory.name, 'hosepipe.db')
        self.store = self.reopen()

    def reopen(self):
        store = open_store(self.path)
        self.addCleanup(store.close)
        return store

    def occurrence(self, program_id=1, day=date(2026, 12, 9)):
        return Occurrence(program_id, day, NOON)


class OpenTest(StoreTestCase):
    def test_fresh_database_is_seeded_and_versioned(self):
        zones = self.store.zones()
        self.assertEqual([zone.id for zone in zones], list(range(1, ZONE_COUNT + 1)))
        self.assertTrue(all(zone == Zone(zone.id) for zone in zones))
        self.assertEqual(self.store.programs(), [])
        self.assertEqual(self.store._connection.execute('PRAGMA user_version').fetchone()[0], SCHEMA_VERSION)

    def test_reopen_keeps_data(self):
        self.store.save_zone(Zone(4, True, 'Roses', 'roses.jpg'))
        self.store.save_program(sample_program())
        self.store.close()
        reopened = open_store(self.path)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.zones()[3], Zone(4, True, 'Roses', 'roses.jpg'))
        self.assertEqual(len(reopened.programs()), 1)

    def test_pragmas_are_set(self):
        connection = self.store._connection
        self.assertEqual(connection.execute('PRAGMA journal_mode').fetchone()[0], 'wal')
        self.assertEqual(connection.execute('PRAGMA synchronous').fetchone()[0], 2)  # FULL
        self.assertEqual(connection.execute('PRAGMA foreign_keys').fetchone()[0], 1)

    def test_garbage_file_raises_store_error_naming_path(self):
        self.store.close()
        with open(self.path, 'wb') as garbage:
            garbage.write(os.urandom(4096))
        with self.assertRaises(StoreError) as caught:
            open_store(self.path)
        self.assertIn(self.path, str(caught.exception))

    def test_newer_schema_version_is_refused(self):
        self.store.close()
        connection = sqlite3.connect(self.path)
        connection.execute(f'PRAGMA user_version = {SCHEMA_VERSION + 1}')
        connection.close()
        with self.assertRaises(StoreError) as caught:
            open_store(self.path)
        self.assertIn(self.path, str(caught.exception))

    def test_a_new_database_file_is_private_whatever_the_umask(self):
        path = os.path.join(self.directory.name, 'new.db')
        previous_umask = os.umask(0)
        try:
            store = open_store(path)
        finally:
            os.umask(previous_umask)
        self.addCleanup(store.close)
        store.save_zone(Zone(1, True))  # a write creates the -wal and -shm files too
        for name in (path, path + '-wal', path + '-shm'):
            self.assertEqual(stat.S_IMODE(os.stat(name).st_mode), 0o600, name)

    def test_an_existing_database_file_keeps_its_mode(self):
        self.store.close()
        os.chmod(self.path, 0o640)
        self.reopen()
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o640)

    def test_special_sqlite_names_create_no_file(self):
        working_directory = os.getcwd()
        self.addCleanup(os.chdir, working_directory)
        os.chdir(self.directory.name)
        before = sorted(os.listdir('.'))
        for name in (':memory:', '', 'file:hosepipe-test?mode=memory'):
            with self.subTest(name=name):
                store = open_store(name)
                self.addCleanup(store.close)
                store.save_zone(Zone(1, True))
                self.assertTrue(store.zones()[0].used)
                self.assertEqual(sorted(os.listdir('.')), before)

    def test_missing_directory_raises_store_error_and_creates_nothing(self):
        missing = os.path.join(self.directory.name, 'absent', 'hosepipe.db')
        with self.assertRaises(StoreError) as caught:
            open_store(missing)
        self.assertIn(missing, str(caught.exception))
        self.assertFalse(os.path.exists(os.path.dirname(missing)))


class ZoneTest(StoreTestCase):
    def test_save_zone_updates_row_and_strips_text(self):
        self.store.save_zone(Zone(2, True, '  Beds  ', None))
        self.assertEqual(self.store.zones()[1], Zone(2, True, 'Beds', None))

    def test_invalid_zone_values_are_rejected(self):
        invalid = [
            (Zone(0), 'zone id'), (Zone(ZONE_COUNT + 1), 'zone id'), (Zone(True), 'zone id'),
            (Zone(1, name='   '), 'name'), (Zone(1, name='x' * 65), 'name'), (Zone(1, photo=''), 'photo'),
            (Zone(1, used=1), 'used'),
        ]
        for zone, field in invalid:
            with self.subTest(zone=zone), self.assertRaises(ValidationError) as caught:
                self.store.save_zone(zone)
            self.assertIn(field, str(caught.exception))

    def test_name_of_exactly_the_limit_is_accepted(self):
        self.store.save_zone(Zone(1, False, 'x' * 64))
        self.assertEqual(len(self.store.zones()[0].name), 64)


class ProgramTest(StoreTestCase):
    def test_round_trip_with_rules_weekdays_and_zone_order(self):
        saved = self.store.save_program(sample_program())
        self.assertEqual(saved.id, 1)
        self.assertEqual(saved.zone_minutes, ((1, 5), (3, 10)))
        self.assertEqual(self.store.programs(), [saved])
        self.assertEqual(saved.weekdays, frozenset({0, 2, 6}))
        self.assertEqual(saved.rules, WeatherRules(4.0, 2.5, -1.5, False))

    def test_update_replaces_program_and_zones(self):
        saved = self.store.save_program(sample_program())
        changed = self.store.save_program(
            sample_program(id=saved.id, name=None, enabled=False, zone_minutes=((2, 7),), weekdays=frozenset())
        )
        self.assertEqual(self.store.programs(), [changed])
        self.assertEqual(changed.zone_minutes, ((2, 7),))

    def test_unknown_id_is_rejected(self):
        with self.assertRaises(ValidationError):
            self.store.save_program(sample_program(id=42))
        with self.assertRaises(ValidationError):
            self.store.save_program(sample_program(id=-1))

    def test_failed_update_changes_nothing(self):
        saved = self.store.save_program(sample_program())
        with self.assertRaises(ValidationError):
            self.store.save_program(sample_program(id=saved.id, zone_minutes=((1, 0),)))
        self.assertEqual(self.store.programs(), [saved])

    def test_delete_cascades_zones_but_keeps_claims_and_runs(self):
        saved = self.store.save_program(sample_program())
        self.store.claim(self.occurrence(saved.id))
        self.store.start_run(1, saved.id, NOON, 60)
        self.store.delete_program(saved.id)
        connection = self.store._connection
        self.assertEqual(self.store.programs(), [])
        self.assertEqual(connection.execute('SELECT COUNT(*) FROM program_zone').fetchone()[0], 0)
        self.assertEqual(connection.execute('SELECT COUNT(*) FROM occurrence_claim').fetchone()[0], 1)
        self.assertEqual(len(self.store.runs_since(NOON)), 1)
        self.assertFalse(self.store.claim(self.occurrence(saved.id)))

    def test_at_most_max_programs_but_an_existing_one_can_still_be_updated(self):
        saved = [self.store.save_program(sample_program()) for _ in range(MAX_PROGRAMS)]
        with self.assertRaises(ValidationError) as caught:
            self.store.save_program(sample_program())
        self.assertIn(f'at most {MAX_PROGRAMS} programs', str(caught.exception))
        self.assertEqual(len(self.store.programs()), MAX_PROGRAMS)
        self.assertEqual(self.store.save_program(sample_program(id=saved[-1].id, name='Renamed')).name, 'Renamed')
        self.store.delete_program(saved[0].id)
        self.assertGreater(self.store.save_program(sample_program()).id, saved[-1].id)

    def test_delete_unknown_program_is_a_no_op(self):
        self.store.delete_program(99)

    def test_invalid_program_values_are_rejected(self):
        invalid = [
            (dict(start_minute=-1), 'start_minute'), (dict(start_minute=MINUTES_PER_DAY), 'start_minute'),
            (dict(start_minute=True), 'start_minute'), (dict(weekdays=frozenset({7})), 'weekdays'),
            (dict(weekdays=frozenset({-1})), 'weekdays'), (dict(zone_minutes=((0, 5),)), 'zone'),
            (dict(zone_minutes=((ZONE_COUNT + 1, 5),)), 'zone'), (dict(zone_minutes=((1, 0),)), 'minutes'),
            (dict(zone_minutes=((1, MAX_ZONE_MINUTES + 1),)), 'minutes'),
            (dict(zone_minutes=((1, 5), (1, 6))), 'repeat'), (dict(name=' '), 'name'),
            (dict(name='x' * 65), 'name'), (dict(enabled=1), 'enabled'),
            (dict(rules=WeatherRules(skip_rain_mm=-0.1)), 'skip_rain_mm'),
            (dict(rules=WeatherRules(skip_forecast_mm=-1)), 'skip_forecast_mm'),
            (dict(rules=WeatherRules(skip_rain_mm=float('nan'))), 'skip_rain_mm'),
            (dict(rules=WeatherRules(skip_below_celsius=float('inf'))), 'skip_below_celsius'),
            (dict(rules=WeatherRules(skip_below_celsius=True)), 'skip_below_celsius'),
            (dict(rules=WeatherRules(scale_dose=1)), 'scale_dose'),
        ]
        for changes, field in invalid:
            with self.subTest(changes=changes), self.assertRaises(ValidationError) as caught:
                self.store.save_program(sample_program(**changes))
            self.assertIn(field, str(caught.exception))
        self.assertEqual(self.store.programs(), [])

    def test_bounds_are_accepted(self):
        saved = self.store.save_program(sample_program(
            start_minute=MINUTES_PER_DAY - 1, zone_minutes=((ZONE_COUNT, MAX_ZONE_MINUTES), (1, 1)),
            rules=WeatherRules(0, 0, -40),
        ))
        self.assertEqual(self.store.programs(), [saved])


class ClaimTest(StoreTestCase):
    def test_claim_twice_is_true_then_false(self):
        self.assertTrue(self.store.claim(self.occurrence()))
        self.assertFalse(self.store.claim(self.occurrence()))
        self.assertFalse(self.store.claim(self.occurrence()))

    def test_other_day_or_program_is_a_new_claim(self):
        self.assertTrue(self.store.claim(self.occurrence()))
        self.assertTrue(self.store.claim(self.occurrence(day=date(2026, 12, 10))))
        self.assertTrue(self.store.claim(self.occurrence(program_id=2)))

    def test_claim_survives_reopen(self):
        self.assertTrue(self.store.claim(self.occurrence()))
        self.store.close()
        self.assertFalse(self.reopen().claim(self.occurrence()))

    def test_naive_start_is_rejected(self):
        with self.assertRaises(ValidationError):
            self.store.claim(Occurrence(1, date(2026, 12, 9), datetime(2026, 12, 9, 6, 0)))


class RunTest(StoreTestCase):
    def test_lifecycle(self):
        run_id = self.store.start_run(3, 7, NOON, 600)
        [open_run] = self.store.runs_since(NOON)
        self.assertEqual((open_run.id, open_run.zone, open_run.program_id), (run_id, 3, 7))
        self.assertEqual((open_run.ended_at, open_run.outcome, open_run.planned_seconds), (None, None, 600))
        end = NOON + timedelta(seconds=590)
        self.store.finish_run(run_id, end, RunOutcome.STOPPED)
        [finished] = self.store.runs_since(NOON)
        self.assertEqual((finished.ended_at, finished.outcome), (end, RunOutcome.STOPPED))

    def test_manual_run_has_no_program(self):
        self.store.start_run(1, None, NOON, 60)
        self.assertIsNone(self.store.runs_since(NOON)[0].program_id)

    def test_finish_unknown_or_finished_run_is_rejected(self):
        with self.assertRaises(ValidationError):
            self.store.finish_run(99, NOON, RunOutcome.COMPLETED)
        run_id = self.store.start_run(1, None, NOON, 60)
        self.store.finish_run(run_id, NOON, RunOutcome.COMPLETED)
        with self.assertRaises(ValidationError):
            self.store.finish_run(run_id, NOON, RunOutcome.STOPPED)
        self.assertEqual(self.store.runs_since(NOON)[0].outcome, RunOutcome.COMPLETED)

    def test_interrupt_open_runs_closes_only_open_ones(self):
        done = self.store.start_run(1, None, NOON, 60)
        self.store.finish_run(done, NOON, RunOutcome.COMPLETED)
        self.store.start_run(2, None, NOON, 60)
        self.store.start_run(3, None, NOON, 60)
        later = NOON + timedelta(minutes=5)
        self.assertEqual(self.store.interrupt_open_runs(later), 2)
        self.assertEqual(self.store.interrupt_open_runs(later), 0)
        outcomes = [run.outcome for run in self.store.runs_since(NOON)]
        self.assertEqual(outcomes, [RunOutcome.COMPLETED, RunOutcome.INTERRUPTED, RunOutcome.INTERRUPTED])
        # Interrupted after their planned end: they end there, not at the restart.
        self.assertEqual(self.store.runs_since(NOON)[1].ended_at, NOON + timedelta(seconds=60))

    def test_an_interrupted_run_never_ends_after_its_planned_end(self):
        self.store.start_run(1, None, NOON, 600)
        restarted = NOON + timedelta(days=2)  # power came back two days later
        self.store.interrupt_open_runs(restarted)
        self.assertEqual(self.store.runs_since(NOON)[0].ended_at, NOON + timedelta(seconds=600))
        minutes = history.daily_minutes(self.store.runs_since(NOON), NOON.date(), restarted.date(), ZoneInfo('UTC'),
                                        restarted)
        self.assertEqual(sum(minutes.values()), 10)

    def test_an_extended_run_interrupted_by_a_restart_counts_its_real_time(self):
        # The verifier's case: a 3 min step extended by 30 min, the service gone at 33 min, back an hour later.
        run_id = self.store.start_run(1, None, NOON, 180)
        self.store.extend_run(run_id, 180 + 1800)
        self.reopen().interrupt_open_runs(NOON + timedelta(hours=1))
        minutes = history.daily_minutes(self.store.runs_since(NOON), NOON.date(), NOON.date(), ZoneInfo('UTC'),
                                        NOON + timedelta(hours=1))
        self.assertEqual(sum(minutes.values()), 33)

    def test_extend_run_only_raises_an_open_run(self):
        run_id = self.store.start_run(1, None, NOON, 180)
        self.store.extend_run(run_id, 180)  # unchanged is allowed
        for bad_run_id, seconds in [(run_id, 179), (99, 600), (run_id, 0), ('1', 600), (run_id, 1.5)]:
            with self.subTest(run_id=bad_run_id, seconds=seconds), self.assertRaises(ValidationError):
                self.store.extend_run(bad_run_id, seconds)
        self.store.finish_run(run_id, NOON, RunOutcome.STOPPED)
        with self.assertRaises(ValidationError):
            self.store.extend_run(run_id, 600)
        self.assertEqual(self.store.runs_since(NOON)[0].planned_seconds, 180)

    def test_a_run_interrupted_before_its_planned_end_ends_at_the_restart(self):
        self.store.start_run(1, None, NOON, 600)
        self.store.interrupt_open_runs(NOON + timedelta(seconds=200))
        self.assertEqual(self.store.runs_since(NOON)[0].ended_at, NOON + timedelta(seconds=200))

    def test_runs_since_filters_and_orders_by_start_then_id(self):
        late = self.store.start_run(1, None, NOON + timedelta(hours=1), 60)
        tie_a = self.store.start_run(2, None, NOON, 60)
        tie_b = self.store.start_run(3, None, NOON, 60)
        before = self.store.start_run(4, None, NOON - timedelta(seconds=1), 60)
        self.assertEqual([run.id for run in self.store.runs_since(NOON)], [tie_a, tie_b, late])
        self.assertEqual(self.store.runs_since(NOON - timedelta(days=1))[0].id, before)
        self.assertEqual(self.store.runs_since(NOON + timedelta(days=1)), [])

    def test_invalid_run_values_are_rejected(self):
        for zone, seconds, field in [(0, 60, 'zone'), (ZONE_COUNT + 1, 60, 'zone'), (1, 0, 'planned_seconds'),
                                     (1, True, 'planned_seconds'), (True, 60, 'zone')]:
            with self.subTest(zone=zone, seconds=seconds), self.assertRaises(ValidationError) as caught:
                self.store.start_run(zone, None, NOON, seconds)
            self.assertIn(field, str(caught.exception))
        self.assertEqual(self.store.runs_since(NOON - timedelta(days=1)), [])


class TimeTest(StoreTestCase):
    def test_instant_in_another_zone_round_trips_as_utc(self):
        local = datetime(2026, 12, 9, 14, 30, tzinfo=PLUS_TWO)
        self.store.start_run(1, None, local, 60)
        [run] = self.store.runs_since(local)
        self.assertEqual(run.started_at, local)
        self.assertEqual(run.started_at.utcoffset(), timedelta(0))
        self.assertEqual(run.started_at.hour, 12)
        stored = self.store._connection.execute('SELECT started_at FROM run').fetchone()[0]
        self.assertEqual(stored, int(local.timestamp()))

    def test_naive_datetimes_are_rejected_everywhere(self):
        naive = datetime(2026, 12, 9, 12, 0)
        run_id = self.store.start_run(1, None, NOON, 60)
        calls = [
            lambda: self.store.start_run(1, None, naive, 60),
            lambda: self.store.finish_run(run_id, naive, RunOutcome.COMPLETED),
            lambda: self.store.interrupt_open_runs(naive),
            lambda: self.store.runs_since(naive),
        ]
        for call in calls:
            with self.subTest(call=call), self.assertRaises(ValidationError):
                call()


class SettingsTest(StoreTestCase):
    def test_unset_key_is_none_and_value_round_trips_with_upsert(self):
        self.assertIsNone(self.store.setting('time_zone'))
        self.store.save_setting('time_zone', 'Europe/Bratislava')
        self.store.save_setting('time_zone', 'UTC')
        self.store.save_setting('language', '')
        self.assertEqual(self.store.setting('time_zone'), 'UTC')
        self.assertEqual(self.reopen().setting('language'), '')

    def test_limits_are_accepted(self):
        self.store.save_setting('a' * 64, 'x' * 256)
        self.assertEqual(self.store.setting('a' * 64), 'x' * 256)

    def test_invalid_keys_and_values_are_rejected(self):
        for key, value in [('', 'v'), ('a' * 65, 'v'), ('Upper', 'v'), ('with space', 'v'), ('a-1', 'v'),
                           (None, 'v'), (5, 'v'), ('ok', None), ('ok', 5), ('ok', 'x' * 257)]:
            with self.subTest(key=key, value=value), self.assertRaises(ValidationError):
                self.store.save_setting(key, value)
        with self.assertRaises(ValidationError):
            self.store.setting('Bad Key')

    def test_keys_may_hold_digits_for_one_key_per_program(self):
        self.store.save_setting('guard_program_12', 'x')
        self.assertEqual(self.reopen().setting('guard_program_12'), 'x')

    def test_delete_setting_removes_the_key_durably_and_a_missing_key_is_no_error(self):
        self.store.save_setting('language', 'en')
        self.store.delete_setting('language')
        self.store.delete_setting('never_set')
        self.assertIsNone(self.reopen().setting('language'))
        with self.assertRaises(ValidationError):
            self.store.delete_setting('Bad Key')

    def test_setting_keys_match_the_prefix_literally(self):
        for key in ('guard_program_1', 'guard_program_10', 'guardxprogram_2', 'language'):
            self.store.save_setting(key, 'v')
        # '_' is a wildcard in SQL LIKE; here it must match only itself.
        self.assertEqual(self.store.setting_keys('guard_program_'), ['guard_program_1', 'guard_program_10'])
        self.assertEqual(len(self.store.setting_keys('')), 4)
        for prefix in ('Bad', None, 'a' * 65):
            with self.subTest(prefix=prefix), self.assertRaises(ValidationError):
                self.store.setting_keys(prefix)

    def test_version_1_database_upgrades_in_place_and_keeps_data(self):
        from hosepipe import store as store_module
        self.store.close()
        os.remove(self.path)
        connection = sqlite3.connect(self.path, isolation_level=None)
        store_module._migrate_to_version_1(connection)
        connection.execute('PRAGMA user_version = 1')
        connection.execute("UPDATE zone SET used = 1, name = 'Roses' WHERE id = 2")
        connection.execute(
            'INSERT INTO run (zone, started_at, planned_seconds) VALUES (2, 1000, 60)'
        )
        connection.close()
        upgraded = self.reopen()
        self.assertEqual(upgraded.zones()[1], Zone(2, True, 'Roses'))
        self.assertEqual(len(upgraded.runs_since(datetime(1970, 1, 1, tzinfo=UTC))), 1)
        upgraded.save_setting('language', 'en')
        self.assertEqual(upgraded.setting('language'), 'en')
        self.assertEqual(upgraded._connection.execute('PRAGMA user_version').fetchone()[0], SCHEMA_VERSION)


class BoundaryHardeningTest(StoreTestCase):
    HUGE = 2**70

    def test_out_of_range_integers_are_validation_errors(self):
        with self.assertRaises(ValidationError):
            self.store.save_program(sample_program(id=self.HUGE))
        with self.assertRaises(ValidationError):
            self.store.start_run(1, None, NOON, self.HUGE)
        with self.assertRaises(ValidationError):
            self.store.start_run(1, self.HUGE, NOON, 60)
        with self.assertRaises(ValidationError):
            self.store.finish_run(self.HUGE, NOON, RunOutcome.COMPLETED)
        with self.assertRaises(ValidationError):
            self.store.delete_program(self.HUGE)
        with self.assertRaises(ValidationError):
            self.store.claim(Occurrence(self.HUGE, date(2026, 12, 9), NOON))

    def test_malformed_zone_minutes_are_validation_errors(self):
        for zone_minutes in [None, 5, ((1, 5, 6),), (1,), ((1,),), (None,), ('ab',)]:
            with self.subTest(zone_minutes=zone_minutes), self.assertRaises(ValidationError):
                self.store.save_program(sample_program(zone_minutes=zone_minutes))

    def test_finish_run_requires_a_run_outcome(self):
        run_id = self.store.start_run(1, None, NOON, 60)
        for outcome in ['completed', None, 1]:
            with self.subTest(outcome=outcome), self.assertRaises(ValidationError):
                self.store.finish_run(run_id, NOON, outcome)

    def test_program_id_must_be_none_or_int(self):
        with self.assertRaises(ValidationError):
            self.store.start_run(1, '7', NOON, 60)
        with self.assertRaises(ValidationError):
            self.store.claim(Occurrence('7', date(2026, 12, 9), NOON))
        self.assertEqual(self.store.runs_since(NOON - timedelta(days=1)), [])

    def test_unknown_stored_outcome_is_a_store_error(self):
        run_id = self.store.start_run(1, None, NOON, 60)
        self.store._connection.execute("UPDATE run SET ended_at = 1, outcome = 'exploded' WHERE id = ?", (run_id,))
        with self.assertRaises(StoreError):
            self.store.runs_since(NOON - timedelta(days=1))


class BusyTest(StoreTestCase):
    """Another process holds the write lock: the call is refused quickly as busy, and nothing stays open."""

    def setUp(self):
        super().setUp()
        self.store.close()
        self.store = open_store(self.path, busy_timeout_seconds=TEST_BUSY_TIMEOUT_SECONDS)
        self.addCleanup(self.store.close)
        self.locker = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.locker.close)

    def hold_write_lock(self):
        self.locker.execute('BEGIN IMMEDIATE')

    def release_write_lock(self):
        self.locker.rollback()

    def test_a_write_under_a_held_lock_is_busy_quickly_and_succeeds_once_released(self):
        self.hold_write_lock()
        started = time.monotonic()
        with self.assertRaises(StoreBusyError) as caught:
            self.store.save_program(sample_program())
        self.assertLess(time.monotonic() - started, QUICK_FAILURE_SECONDS)
        self.assertIn('try again', str(caught.exception))
        self.assertFalse(self.store._connection.in_transaction)
        self.release_write_lock()
        self.assertEqual(self.store.save_program(sample_program()).id, 1)

    def test_a_busy_claim_writes_nothing(self):
        self.hold_write_lock()
        with self.assertRaises(StoreBusyError):
            self.store.claim(self.occurrence())
        self.release_write_lock()
        self.assertTrue(self.store.claim(self.occurrence()))

    def test_reads_still_work_while_another_process_writes(self):
        self.hold_write_lock()
        self.assertEqual(len(self.store.zones()), ZONE_COUNT)

    def test_a_locked_message_without_a_result_code_is_busy(self):
        # Errors raised by older sqlite3 modules carry no sqlite_errorcode; the message decides then.
        with self.assertRaises(StoreBusyError):
            with self.store._translated_errors():
                raise sqlite3.OperationalError('database is locked')

    def test_other_operational_errors_are_not_busy(self):
        with self.assertRaises(StoreError) as caught:
            self.store._query('SELECT * FROM no_such_table')
        self.assertNotIsInstance(caught.exception, StoreBusyError)


if __name__ == '__main__':
    unittest.main()
