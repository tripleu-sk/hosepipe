import os
import tempfile
import unittest

from hosepipe.simulator.device_control import DeviceControl, DeviceControlError, run_subprocess


class RecordingRunner:
    def __init__(self, outputs=None, failure=None):
        self.commands = []
        self._outputs = outputs or {}
        self._failure = failure

    def __call__(self, argv):
        self.commands.append(argv)
        if self._failure is not None:
            raise self._failure
        return self._outputs.get(argv[0], '')


class DeviceControlTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.operstate = os.path.join(self.directory.name, 'operstate')
        self.sysrq = os.path.join(self.directory.name, 'sysrq')
        self.synchronised = os.path.join(self.directory.name, 'synchronized')

    def control(self, runner, now=lambda: 1_000_000.9):
        return DeviceControl(runner, self.operstate, self.sysrq, now, self.synchronised)

    def test_commands_have_exact_argv(self):
        runner = RecordingRunner()
        control = self.control(runner)
        control.restart_unit('hosepipe-valved')
        control.kill_unit('hosepipe-irrigationd')
        control.start_network_time()
        control.stop_network_time()
        control.bring_network_up()
        control.bring_network_down()
        self.assertEqual(runner.commands, [
            ['systemctl', 'restart', 'hosepipe-valved'],
            ['systemctl', 'kill', '--signal=SIGKILL', 'hosepipe-irrigationd'],
            ['systemctl', 'start', 'systemd-timesyncd'],
            ['systemctl', 'stop', 'systemd-timesyncd'],
            ['ip', 'link', 'set', 'eth0', 'up'],
            ['ip', 'link', 'set', 'eth0', 'down'],
        ])

    def test_stopping_network_time_removes_the_marker_timesyncd_leaves_behind(self):
        with open(self.synchronised, 'w') as file:
            file.write('')
        self.control(RecordingRunner()).stop_network_time()
        self.assertFalse(os.path.exists(self.synchronised))

    def test_stopping_network_time_without_the_marker_is_fine(self):
        self.control(RecordingRunner()).stop_network_time()

    def test_a_marker_that_cannot_be_removed_is_a_device_error(self):
        os.mkdir(self.synchronised)  # unlink of a directory fails
        with self.assertRaises(DeviceControlError):
            self.control(RecordingRunner()).stop_network_time()

    def test_shifting_the_clock_also_removes_the_marker(self):
        with open(self.synchronised, 'w') as file:
            file.write('')
        self.control(RecordingRunner()).shift_clock(60)
        self.assertFalse(os.path.exists(self.synchronised))

    def test_the_system_helper_and_the_pretend_wifi_are_units_the_page_may_restart(self):
        runner = RecordingRunner()
        control = self.control(runner)
        control.restart_unit('hosepipe-system')
        control.kill_unit('hosepipe-fake-wifi')
        self.assertEqual(runner.commands, [['systemctl', 'restart', 'hosepipe-system'],
                                           ['systemctl', 'kill', '--signal=SIGKILL', 'hosepipe-fake-wifi']])

    def test_journal_asks_for_the_last_200_lines_of_the_units(self):
        runner = RecordingRunner({'journalctl': 'line\n'})
        self.assertEqual(self.control(runner).journal(), 'line\n')
        self.assertEqual(runner.commands, [[
            'journalctl', '-u', 'hosepipe-valved', '-u', 'hosepipe-irrigationd', '-u', 'hosepipe-display',
            '-u', 'hosepipe-system', '-u', 'hosepipe-fake-wifi', '-u', 'hosepipe-mqtt',
            '-n', '200', '--no-pager', '-o', 'short-iso']])

    def test_foreign_unit_is_refused_before_any_command(self):
        runner = RecordingRunner()
        control = self.control(runner)
        for call in (control.unit_state, control.restart_unit, control.kill_unit):
            with self.assertRaises(ValueError):
                call('sshd')
        self.assertEqual(runner.commands, [])

    def test_unit_state_is_the_printed_word(self):
        self.assertEqual(self.control(RecordingRunner({'systemctl': 'active\n'})).unit_state('hosepipe-valved'),
                         'active')

    def test_unit_state_of_a_failed_unit_is_not_a_failure(self):
        runner = RecordingRunner(failure=DeviceControlError('exit 3', output='inactive\n'))
        self.assertEqual(self.control(runner).unit_state('hosepipe-valved'), 'inactive')

    def test_unit_state_without_output_is_a_failure(self):
        runner = RecordingRunner(failure=DeviceControlError('systemctl missing'))
        with self.assertRaises(DeviceControlError):
            self.control(runner).unit_state('hosepipe-valved')

    def test_network_time_active_follows_timesyncd(self):
        self.assertTrue(self.control(RecordingRunner({'systemctl': 'active\n'})).network_time_active())
        failing = RecordingRunner(failure=DeviceControlError('exit 3', output='inactive\n'))
        self.assertFalse(self.control(failing).network_time_active())

    def test_clock_shift_stops_time_sync_first_then_sets_the_date(self):
        runner = RecordingRunner()
        self.control(runner).shift_clock(-3600)
        self.assertEqual(runner.commands, [['systemctl', 'stop', 'systemd-timesyncd'],
                                           ['date', '-u', '-s', '@996400']])

    def test_failed_time_sync_stop_leaves_the_clock_alone(self):
        runner = RecordingRunner(failure=DeviceControlError('no'))
        with self.assertRaises(DeviceControlError):
            self.control(runner).shift_clock(60)
        self.assertEqual(len(runner.commands), 1)

    def test_network_up_reads_operstate(self):
        control = self.control(RecordingRunner())
        for text, expected in (('up\n', True), ('down\n', False)):
            with open(self.operstate, 'w') as file:
                file.write(text)
            self.assertEqual(control.network_up(), expected)

    def test_missing_operstate_is_a_device_error(self):
        with self.assertRaises(DeviceControlError):
            self.control(RecordingRunner()).network_up()

    def test_power_cut_writes_b_to_sysrq(self):
        self.control(RecordingRunner()).power_cut()
        with open(self.sysrq) as file:
            self.assertEqual(file.read(), 'b')

    def test_power_cut_failure_is_a_device_error(self):
        control = DeviceControl(RecordingRunner(), self.operstate, os.path.join(self.directory.name, 'no', 'sysrq'))
        with self.assertRaises(DeviceControlError):
            control.power_cut()


class RunSubprocessTest(unittest.TestCase):
    def test_returns_output(self):
        self.assertEqual(run_subprocess(['echo', 'hi']), 'hi\n')

    def test_failure_carries_the_output(self):
        with self.assertRaises(DeviceControlError) as raised:
            run_subprocess(['sh', '-c', 'echo inactive; exit 3'])
        self.assertEqual(raised.exception.output.strip(), 'inactive')
        self.assertNotIn('\n', str(raised.exception))

    def test_missing_program_is_a_device_error(self):
        with self.assertRaises(DeviceControlError):
            run_subprocess(['/nonexistent/program'])


if __name__ == '__main__':
    unittest.main()
