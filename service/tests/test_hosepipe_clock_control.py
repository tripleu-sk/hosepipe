import os
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime, timedelta, timezone

from hosepipe import clock_control
from hosepipe.clock_control import ClockControl, ClockError, CommandResult
from hosepipe.system_protocol import MAX_EPOCH_SECONDS, MIN_EPOCH_SECONDS, ErrorKind

NOW = datetime(2026, 12, 11, 14, 30, 5, 123456, tzinfo=UTC)
EPOCH = 1800000000


class ClockControlTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.synchronised_path = os.path.join(directory.name, 'synchronized')
        self.commands = []
        self.result = CommandResult(0, '')

    def run_command(self, argv):
        self.commands.append(argv)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    def clock(self, now=NOW):
        return ClockControl(self.run_command, lambda: now, self.synchronised_path)

    def mark_synchronised(self):
        open(self.synchronised_path, 'w').close()

    def test_status_is_iso_utc_with_offset_and_the_marker(self):
        status = self.clock().status()
        self.assertEqual((status.now, status.synchronised), ('2026-12-11T14:30:05+00:00', False))
        self.mark_synchronised()
        self.assertTrue(self.clock().status().synchronised)

    def test_status_reports_utc_whatever_zone_the_source_has(self):
        local = NOW.astimezone(timezone(timedelta(hours=9)))
        self.assertEqual(self.clock(local).status().now, '2026-12-11T23:30:05+09:00')  # same instant, offset kept

    def test_set_runs_date_as_an_argument_list(self):
        self.clock().set(EPOCH)
        self.assertEqual(self.commands, [['/usr/bin/date', '-u', '-s', f'@{EPOCH}']])

    def test_set_is_refused_while_the_network_keeps_the_clock(self):
        self.mark_synchronised()
        with self.assertRaises(ClockError) as caught:
            self.clock().set(EPOCH)
        self.assertEqual(caught.exception.kind, ErrorKind.SYNCHRONISED)
        self.assertEqual(self.commands, [])

    def test_out_of_range_and_wrong_types_never_reach_date(self):
        for bad in (MIN_EPOCH_SECONDS - 1, MAX_EPOCH_SECONDS + 1, True, 1.5, '1800000000', None, '1; reboot'):
            with self.subTest(value=bad):
                with self.assertRaises(ClockError) as caught:
                    self.clock().set(bad)
                self.assertEqual(caught.exception.kind, ErrorKind.INVALID)
        self.assertEqual(self.commands, [])

    def test_the_limits_themselves_are_allowed(self):
        self.clock().set(MIN_EPOCH_SECONDS)
        self.clock().set(MAX_EPOCH_SECONDS)
        self.assertEqual(len(self.commands), 2)

    def test_a_failing_date_is_reported_in_one_line(self):
        self.result = CommandResult(1, 'date: cannot set date:\nOperation not permitted\n')
        with self.assertRaises(ClockError) as caught:
            self.clock().set(EPOCH)
        self.assertEqual(caught.exception.kind, ErrorKind.FAILED)
        self.assertNotIn('\n', str(caught.exception))
        self.assertIn('Operation not permitted', str(caught.exception))

    def test_a_date_that_cannot_run_or_hangs_is_reported(self):
        for failure in (FileNotFoundError('date'), subprocess.TimeoutExpired('date', 5)):
            with self.subTest(failure=type(failure).__name__):
                self.result = failure
                with self.assertRaises(ClockError) as caught:
                    self.clock().set(EPOCH)
                self.assertEqual(caught.exception.kind, ErrorKind.FAILED)

    def test_the_real_runner_reports_a_return_code_and_stderr(self):
        result = clock_control.run_without_shell(['/bin/sh', '-c', 'echo oops >&2; exit 3'])
        self.assertEqual((result.return_code, result.error_text.strip()), (3, 'oops'))


if __name__ == '__main__':
    unittest.main()
