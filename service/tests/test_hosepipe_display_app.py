import inspect
import os
import unittest

from hosepipe import api_protocol, system_protocol
from hosepipe.api_client import ApiError
from hosepipe.contract import Program, Zone
from hosepipe.display.app import (
    API_SOCKET_ENVIRONMENT_VARIABLE, FRAME_STATISTICS_SECONDS, LOOP_SECONDS, SYSTEM_SOCKET_ENVIRONMENT_VARIABLE,
    TOUCH_RESCAN_SECONDS,
    FrameStatisticsReporter, TouchDevice, api_socket_path, run_loop, send_command, system_socket_path,
)
from hosepipe.display import app
from hosepipe.display.session import FrameStatistics
from hosepipe.display.ui import Command, CommandKind, MqttSave
from hosepipe.system_protocol import WifiNetwork

DEVICE_PATH = '/dev/input/event1'
FILE_DESCRIPTOR = 7


class Fixture(unittest.TestCase):
    def setUp(self):
        self.clock = 0.0
        self.device_present = False
        self.find_calls = 0
        self.opened = []
        self.closed = []
        self.read_error = None
        self.touch = TouchDevice(
            find_path=self.find_path, open_device=self.open_device, read_device=self.read_device,
            close_device=self.closed.append, monotonic=lambda: self.clock,
        )

    def find_path(self):
        self.find_calls += 1
        if not self.device_present:
            raise LookupError('no touch device among: none')
        return DEVICE_PATH

    def open_device(self, path):
        self.opened.append(path)
        return FILE_DESCRIPTOR

    def read_device(self, file_descriptor):
        if self.read_error is not None:
            raise self.read_error
        return b'bytes'


class TouchDeviceTest(Fixture):
    def test_missing_device_is_searched_again_only_after_the_rescan_period(self):
        with self.assertLogs('hosepipe.display', level='WARNING'):
            self.touch.open_if_due()
        self.clock += TOUCH_RESCAN_SECONDS / 2
        self.touch.open_if_due()
        self.assertEqual(self.find_calls, 1)
        self.clock += TOUCH_RESCAN_SECONDS
        self.touch.open_if_due()
        self.assertEqual(self.find_calls, 2)
        self.assertIsNone(self.touch.file_descriptor)

    def test_absence_is_logged_once_not_at_every_attempt(self):
        with self.assertLogs('hosepipe.display', level='WARNING') as logs:
            for _ in range(3):
                self.touch.open_if_due()
                self.clock += TOUCH_RESCAN_SECONDS
        self.assertEqual(len(logs.records), 1)

    def test_found_device_is_opened_once_and_logged_once(self):
        self.device_present = True
        with self.assertLogs('hosepipe.display', level='INFO') as logs:
            self.touch.open_if_due()
            self.clock += TOUCH_RESCAN_SECONDS
            self.touch.open_if_due()
        self.assertEqual(self.opened, [DEVICE_PATH])
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(self.touch.file_descriptor, FILE_DESCRIPTOR)
        self.assertEqual(self.touch.read(), b'bytes')

    def test_open_failure_counts_as_not_found(self):
        self.device_present = True
        touch = TouchDevice(find_path=self.find_path, open_device=_refusing_open, read_device=self.read_device,
                            close_device=self.closed.append, monotonic=lambda: self.clock)
        with self.assertLogs('hosepipe.display', level='WARNING'):
            touch.open_if_due()
        self.assertIsNone(touch.file_descriptor)

    def test_read_error_closes_the_device_and_searches_again(self):
        self.device_present = True
        self.touch.open_if_due()
        self.read_error = OSError(19, 'No such device')
        with self.assertLogs('hosepipe.display', level='WARNING') as logs:
            self.assertEqual(self.touch.read(), b'')
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(self.closed, [FILE_DESCRIPTOR])
        self.assertIsNone(self.touch.file_descriptor)
        self.read_error = None
        self.clock += TOUCH_RESCAN_SECONDS
        self.touch.open_if_due()
        self.assertEqual(self.opened, [DEVICE_PATH, DEVICE_PATH])

    def test_close_releases_the_device_once(self):
        self.device_present = True
        self.touch.open_if_due()
        self.touch.close()
        self.touch.close()
        self.assertEqual(self.closed, [FILE_DESCRIPTOR])

    def test_read_without_a_device_returns_nothing(self):
        self.assertEqual(self.touch.read(), b'')


class FrameStatisticsReporterTest(unittest.TestCase):
    def setUp(self):
        self.clock = 0.0
        self.statistics = FrameStatistics()
        self.reporter = FrameStatisticsReporter(lambda: self.statistics, lambda: self.clock)

    def test_nothing_is_logged_before_the_period_has_passed(self):
        self.statistics = FrameStatistics(3, 0.1, 0.2, 0.01, 0.02)
        self.clock = FRAME_STATISTICS_SECONDS - 1
        with self.assertNoLogs('hosepipe.display', 'INFO'):
            self.reporter.report_if_due()

    def test_a_period_without_frames_logs_nothing(self):
        self.clock = FRAME_STATISTICS_SECONDS
        with self.assertNoLogs('hosepipe.display', 'INFO'):
            self.reporter.report_if_due()

    def test_a_period_with_frames_logs_one_line_in_milliseconds(self):
        self.statistics = FrameStatistics(14, 0.18, 0.31, 0.012, 0.02, 6, 0.016, 0.025)
        self.clock = FRAME_STATISTICS_SECONDS
        with self.assertLogs('hosepipe.display', 'INFO') as logged:
            self.reporter.report_if_due()
            self.reporter.report_if_due()  # the next period has not passed yet
        self.assertEqual(logged.output, ['INFO:hosepipe.display:frames: 14, draw mean 180 ms max 310 ms, '
                                         'show mean 12 ms max 20 ms; press feedback frames: 6, mean 16 ms max 25 ms'])

    def test_a_period_with_only_press_feedback_still_logs(self):
        self.statistics = FrameStatistics(feedback_frames=2, mean_feedback_seconds=0.01, max_feedback_seconds=0.012)
        self.clock = FRAME_STATISTICS_SECONDS
        with self.assertLogs('hosepipe.display', 'INFO') as logged:
            self.reporter.report_if_due()
        self.assertEqual(logged.output, ['INFO:hosepipe.display:frames: 0, draw mean 0 ms max 0 ms, '
                                         'show mean 0 ms max 0 ms; press feedback frames: 2, mean 10 ms max 12 ms'])


def _refusing_open(path):
    raise PermissionError(13, 'Permission denied')


class ApiSocketPathTest(unittest.TestCase):
    def test_environment_overrides_the_default(self):
        self.assertEqual(api_socket_path({API_SOCKET_ENVIRONMENT_VARIABLE: '/tmp/x.sock'}), '/tmp/x.sock')

    def test_default_is_the_daemons_socket(self):
        self.assertEqual(api_socket_path({}), api_protocol.SOCKET_PATH)


class SystemSocketPathTest(unittest.TestCase):
    def test_environment_overrides_the_default(self):
        self.assertEqual(system_socket_path({SYSTEM_SOCKET_ENVIRONMENT_VARIABLE: '/tmp/h.sock'}), '/tmp/h.sock')

    def test_default_is_the_helpers_socket(self):
        self.assertEqual(system_socket_path({}), system_protocol.SOCKET_PATH)


class FakeApi:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        return lambda *arguments: self.calls.append((name, *arguments))


class FakeSystem:
    def __init__(self):
        self.calls = []
        self.networks = [WifiNetwork('Home', -50, True, False)]

    def wifi_scan(self):
        self.calls.append(('wifi_scan',))
        return self.networks

    def wifi_connect(self, ssid, passphrase):
        self.calls.append(('wifi_connect', ssid, passphrase))

    def wifi_forget(self):
        self.calls.append(('wifi_forget',))

    def set_clock(self, epoch_seconds):
        self.calls.append(('set_clock', epoch_seconds))

    def mqtt_settings(self):
        self.calls.append(('mqtt_settings',))
        return 'the stored settings'

    def save_mqtt(self, *arguments):
        self.calls.append(('save_mqtt', *arguments))


class SendHelperCommandTest(unittest.TestCase):
    def test_a_scan_returns_the_networks_as_a_tuple(self):
        system = FakeSystem()
        result = send_command(FakeApi(), system, Command(CommandKind.SCAN_WIFI))
        self.assertEqual(result, tuple(system.networks))
        self.assertEqual(system.calls, [('wifi_scan',)])

    def test_the_other_helper_commands_reach_the_helper_and_return_nothing(self):
        cases = [
            (Command(CommandKind.CONNECT_WIFI, ssid='Home', passphrase='secret'), ('wifi_connect', 'Home', 'secret')),
            (Command(CommandKind.CONNECT_WIFI, ssid='Cafe'), ('wifi_connect', 'Cafe', None)),
            (Command(CommandKind.FORGET_WIFI), ('wifi_forget',)),
            (Command(CommandKind.SET_CLOCK, epoch_seconds=1800000000), ('set_clock', 1800000000)),
        ]
        for command, expected in cases:
            with self.subTest(command.kind):
                api, system = FakeApi(), FakeSystem()
                self.assertIsNone(send_command(api, system, command))
                self.assertEqual(system.calls, [expected])
                self.assertEqual(api.calls, [])

    def test_loading_the_home_assistant_settings_returns_what_the_helper_holds(self):
        system = FakeSystem()
        self.assertEqual(send_command(FakeApi(), system, Command(CommandKind.LOAD_HOME_ASSISTANT)),
                         'the stored settings')
        self.assertEqual(system.calls, [('mqtt_settings',)])

    def test_saving_passes_every_field_to_the_helper(self):
        system = FakeSystem()
        save = MqttSave(True, 'mqtts://b:8883', 'u', None, True, 'ab' * 32)
        self.assertIsNone(send_command(FakeApi(), system, Command(CommandKind.SAVE_HOME_ASSISTANT, mqtt=save)))
        self.assertEqual(system.calls, [('save_mqtt', True, 'mqtts://b:8883', 'u', None, True, 'ab' * 32)])

    def test_an_irrigation_command_goes_to_the_api_only(self):
        api, system = FakeApi(), FakeSystem()
        self.assertIsNone(send_command(api, system, Command(CommandKind.STOP)))
        self.assertEqual((api.calls, system.calls), ([('stop',)], []))


class SendCommandTest(unittest.TestCase):
    def test_each_kind_reaches_its_api_call(self):
        zone = Zone(3, used=True, name='Lawn', photo='3.jpg')
        program = Program(0, 'Morning', True, 360, frozenset({0}), ((1, 10),))
        cases = [
            (Command(CommandKind.START_ZONE, zone_id=2, seconds=30), ('start_zone', 2, 30)),
            (Command(CommandKind.STOP), ('stop',)),
            (Command(CommandKind.SKIP_STEP), ('skip_step',)),
            (Command(CommandKind.EXTEND, seconds=300), ('extend', 300)),
            (Command(CommandKind.SAVE_ZONE, zone_id=3, zone=zone), ('save_zone', zone)),
            (Command(CommandKind.SAVE_PROGRAM, program=program), ('save_program', program)),
            (Command(CommandKind.DELETE_PROGRAM, program_id=4), ('delete_program', 4)),
            (Command(CommandKind.RUN_PROGRAM, program_id=4), ('run_program', 4)),
        ]
        for command, expected in cases:
            with self.subTest(command.kind):
                api = FakeApi()
                send_command(api, FakeSystem(), command)
                self.assertEqual(api.calls, [expected])

    def test_settings_are_sent_as_keyword_changes(self):
        class Recording:
            def save_settings(self, **changes):
                self.changes = changes

        api = Recording()
        send_command(api, FakeSystem(), Command(CommandKind.SAVE_SETTINGS, settings=(('time_zone', 'Europe/Prague'),)))
        self.assertEqual(api.changes, {'time_zone': 'Europe/Prague'})

    def test_unknown_kind_is_refused_not_dropped(self):
        api = FakeApi()
        with self.assertRaisesRegex(ValueError, 'unknown command kind'):
            send_command(api, FakeSystem(), Command('not a kind'))
        self.assertEqual(api.calls, [])

    def test_api_error_propagates(self):
        class Refusing:
            def stop(self):
                raise ApiError('refused')

        with self.assertRaises(ApiError):
            send_command(Refusing(), FakeSystem(), Command(CommandKind.STOP))


class FakeStopEvent:
    """Is set after `turns` loop turns; its wait advances the fake clock instead of sleeping."""

    def __init__(self, turns, clock):
        self.turns_left = turns
        self.clock = clock

    def is_set(self):
        return self.turns_left <= 0

    def wait(self, seconds):
        self.turns_left -= 1
        self.clock.now += seconds


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeLoopSession:
    def __init__(self, first_frame_turn):
        self.touch_resets = 0
        self.first_frame_turn = first_frame_turn
        self.turns = 0
        self.has_shown_frame = False
        self.fed = []

    def feed_touch(self, chunk):
        self.fed.append(chunk)

    def reset_touch(self):
        self.touch_resets += 1

    def tick(self):
        self.turns += 1

    def render_if_changed(self):
        self.has_shown_frame = self.turns >= self.first_frame_turn

    def take_frame_statistics(self):
        return FrameStatistics()


class FakeLoopTouch:
    file_descriptor = None  # no device: the loop waits on the stop event, as it does while the panel is missing

    def open_if_due(self):
        pass

    def read(self):
        return b''


class LosingTouch(FakeLoopTouch):
    """Has a device on the first turn; reading it loses it. A real descriptor is needed for select, so it is a pipe."""

    def __init__(self):
        read_end, self._write_end = os.pipe()
        os.write(self._write_end, b'x')
        self._read_end = read_end
        self.file_descriptor = read_end

    def read(self):
        os.close(self._read_end)
        os.close(self._write_end)
        self.file_descriptor = None
        return b''


class RunLoopTest(unittest.TestCase):
    def run_turns(self, turns, first_frame_turn=1):
        clock = FakeClock()
        self.session = FakeLoopSession(first_frame_turn)
        self.messages = []
        self.blanked = 0
        run_loop(self.session, FakeLoopTouch(), FakeStopEvent(turns, clock), self.blank_screen,
                 notify=lambda message: self.messages.append((self.session.turns, message)), monotonic=clock)

    def blank_screen(self):
        self.blanked += 1

    def test_ready_is_sent_once_and_only_after_a_frame_was_shown(self):
        self.run_turns(20, first_frame_turn=5)
        ready = [turn for turn, message in self.messages if message == 'READY=1']
        self.assertEqual(ready, [5])

    def test_no_ready_while_no_frame_was_ever_shown(self):
        self.run_turns(20, first_frame_turn=10 ** 6)
        self.assertNotIn('READY=1', [message for _, message in self.messages])

    def test_the_watchdog_is_pinged_at_most_once_a_second_not_every_turn(self):
        seconds = 10
        self.run_turns(round(seconds / LOOP_SECONDS))
        pings = [message for _, message in self.messages if message == 'WATCHDOG=1']
        self.assertLessEqual(len(pings), seconds)
        self.assertGreaterEqual(len(pings), seconds - 1)  # still well within systemd's 30 s

    def test_the_first_turn_already_pings_the_watchdog(self):
        self.run_turns(3, first_frame_turn=10 ** 6)
        self.assertEqual([message for _, message in self.messages].count('WATCHDOG=1'), 1)
        self.assertEqual(self.messages[0][1], 'WATCHDOG=1')

    def test_a_device_lost_by_a_read_resets_the_touch_state_once(self):
        clock = FakeClock()
        session = FakeLoopSession(1)
        touch = LosingTouch()
        run_loop(session, touch, FakeStopEvent(4, clock), lambda: None, notify=lambda message: None, monotonic=clock)
        self.assertEqual(session.touch_resets, 1)

    def test_a_missing_device_never_resets_the_touch_state(self):
        self.run_turns(5)
        self.assertEqual(self.session.touch_resets, 0)

    def test_the_screen_is_blanked_once_when_the_loop_stops(self):
        self.run_turns(5)
        self.assertEqual(self.blanked, 1)

    def test_the_screen_is_blanked_when_a_turn_raises(self):
        clock = FakeClock()
        session = FakeLoopSession(1)
        session.tick = lambda: 1 / 0
        blanked = []
        with self.assertRaises(ZeroDivisionError):
            run_loop(session, FakeLoopTouch(), FakeStopEvent(5, clock), lambda: blanked.append(True),
                     notify=lambda message: None, monotonic=clock)
        self.assertEqual(blanked, [True])



class SessionWiringTest(unittest.TestCase):
    def test_main_gives_the_session_the_framebuffers_region_writer(self):
        self.assertIn('show_region=framebuffer.show_region', inspect.getsource(app.main))


if __name__ == '__main__':
    unittest.main()
