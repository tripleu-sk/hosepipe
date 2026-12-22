"""StartGuard on its own: verdicts, durability through the real store, forgetting entries."""
import os
import tempfile
import unittest
from datetime import datetime, timezone

from hosepipe.contract import MIN_SECONDS_BETWEEN_SCHEDULED_STARTS, ValidationError
from hosepipe.start_guard import GUARD_KEY_PREFIX, MemorySettings, StartGuard
from hosepipe.store import open_store

BOOT = '3f1c2a9e-0d4b-4c8e-9a51-6b7d2e8f0c13'
OTHER_BOOT = '8a2b4c6d-1e3f-4a5b-8c7d-9e0f1a2b3c4d'
STARTS_AT = datetime(2026, 12, 9, 5, 0, tzinfo=timezone.utc)
MINIMUM = MIN_SECONDS_BETWEEN_SCHEDULED_STARTS
PROGRAM = 7


class StartGuardTest(unittest.TestCase):
    def setUp(self):
        self.settings = MemorySettings()
        self.guard = StartGuard(self.settings, BOOT)

    def test_a_program_never_started_may_start(self):
        self.assertIsNone(self.guard.refusal(PROGRAM, 0.0))

    def test_the_same_boot_refuses_until_the_minimum_has_passed(self):
        self.guard.record(PROGRAM, 1000.0, STARTS_AT)
        refusal = self.guard.refusal(PROGRAM, 1000.0 + MINIMUM - 1)
        self.assertIn('stepped forward', refusal)
        self.assertIn(STARTS_AT.isoformat(), refusal)
        self.assertIsNone(self.guard.refusal(PROGRAM, 1000.0 + MINIMUM))

    def test_the_guard_is_per_program(self):
        self.guard.record(PROGRAM, 1000.0, STARTS_AT)
        self.assertIsNone(self.guard.refusal(PROGRAM + 1, 1001.0))

    def test_another_boot_allows_the_start(self):
        self.guard.record(PROGRAM, 1000.0, STARTS_AT)
        self.assertIsNone(StartGuard(self.settings, OTHER_BOOT).refusal(PROGRAM, 5.0))

    def test_a_monotonic_clock_behind_the_entry_in_the_same_boot_refuses(self):
        self.guard.record(PROGRAM, 1000.0, STARTS_AT)
        refusal = StartGuard(self.settings, BOOT).refusal(PROGRAM, 5.0)
        self.assertIn('behind', refusal)

    def test_a_damaged_entry_counts_as_absent_and_is_logged_once(self):
        damaged_values = ('', 'nonsense', 'nan 1 boot', '1.0 x boot', 'inf 1 boot', f'1.0 {10 ** 30} {BOOT}')
        for value in damaged_values:
            with self.subTest(value=value):
                guard = StartGuard(self.settings, BOOT)
                self.settings.save_setting(f'{GUARD_KEY_PREFIX}{PROGRAM}', value)
                with self.assertLogs('hosepipe.core', 'WARNING') as logs:
                    self.assertIsNone(guard.refusal(PROGRAM, 0.0))
                    self.assertIsNone(guard.refusal(PROGRAM, 1.0))
                self.assertEqual(len(logs.records), 1)

    def test_the_next_record_overwrites_a_damaged_entry(self):
        self.settings.save_setting(f'{GUARD_KEY_PREFIX}{PROGRAM}', 'nonsense')
        with self.assertLogs('hosepipe.core', 'WARNING'):
            self.guard.refusal(PROGRAM, 0.0)
        self.guard.record(PROGRAM, 1000.0, STARTS_AT)
        self.assertIsNotNone(self.guard.refusal(PROGRAM, 1001.0))

    def test_forget_forget_all_and_forget_all_except(self):
        for program_id in (1, 2, 3):
            self.guard.record(program_id, 0.0, STARTS_AT)
        self.settings.save_setting('time_zone', 'UTC')
        self.guard.forget(1)
        self.assertIsNone(self.guard.refusal(1, 1.0))
        self.guard.forget_all_except({3})
        self.assertEqual(self.settings.setting_keys(GUARD_KEY_PREFIX), [f'{GUARD_KEY_PREFIX}3'])
        self.guard.forget_all()
        self.assertEqual(self.settings.setting_keys(''), ['time_zone'])

    def test_the_boot_id_is_validated(self):
        for boot_id in (None, 5, 'with space', 'x' * 65, 'line\n'):
            with self.subTest(boot_id=boot_id), self.assertRaises(ValidationError):
                StartGuard(self.settings, boot_id)


class DurableStartGuardTest(unittest.TestCase):
    def test_the_entry_survives_reopening_the_store(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = os.path.join(directory.name, 'hosepipe.db')
        store = open_store(path)
        StartGuard(store, BOOT).record(PROGRAM, 1000.25, STARTS_AT)
        store.close()
        reopened = open_store(path)
        self.addCleanup(reopened.close)
        guard = StartGuard(reopened, BOOT)
        self.assertIsNotNone(guard.refusal(PROGRAM, 1000.25 + MINIMUM - 0.5))
        self.assertIsNone(guard.refusal(PROGRAM, 1000.25 + MINIMUM))


if __name__ == '__main__':
    unittest.main()
