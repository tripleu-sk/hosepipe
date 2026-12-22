"""irrigationd.run end to end: the real valve daemon loop over simulated hardware, real client sockets."""
import os
import shutil
import socket
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from hosepipe import api_protocol, irrigationd, line_server, valve_protocol
from hosepipe.api_protocol import ApiRequest, ErrorKind, Operation
from hosepipe.api_service import MIN_SECONDS_BETWEEN_STARTS
from hosepipe.contract import SETTING_LATITUDE, SETTING_LONGITUDE, Weather
from hosepipe.hardware.contract import Settings
from hosepipe.hardware.simulator import SimulatedRegisterLines
from hosepipe.hardware.valve_bank import ValveBank
from hosepipe.hardware.zone_controller import ZoneController
from hosepipe.irrigationd import (
    API_SOCKET_ENVIRONMENT_VARIABLE, DATABASE_ENVIRONMENT_VARIABLE, START_FAILURE_EXIT_CODE,
    VALVE_SOCKET_ENVIRONMENT_VARIABLE, SystemClock,
)
from hosepipe.valve_service import ValveService
from hosepipe.valved import serve as serve_valves
from hosepipe.weather_source import RETRY_BACKOFF_MINUTES, WeatherPoller, WeatherSourceError
from tests.test_hosepipe_api_service import PROGRAM
from tests.test_hosepipe_valved import CallCounter

WAIT_SECONDS = 5.0
FAST_TICK_SECONDS = 0.01
MAX_ZONE_SECONDS = 600


def wait_until(condition):
    deadline = time.monotonic() + WAIT_SECONDS
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError('condition not reached in time')
        time.sleep(0.005)


class SkewedClock(SystemClock):
    """Lets a test move the monotonic time forward instead of waiting out the weather retry delays."""

    def __init__(self):
        self.skew_seconds = 0.0

    def monotonic(self):
        return super().monotonic() + self.skew_seconds


def fresh_weather():
    return Weather(18.0, 0.0, 0.0, datetime.now(timezone.utc))


class DaemonCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp(prefix='hp')  # short: Unix socket paths are limited to ~100 bytes
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.environment = {
            DATABASE_ENVIRONMENT_VARIABLE: os.path.join(self.directory, 'db'),
            API_SOCKET_ENVIRONMENT_VARIABLE: os.path.join(self.directory, 'api.sock'),
            VALVE_SOCKET_ENVIRONMENT_VARIABLE: os.path.join(self.directory, 'valve.sock'),
        }
        self.bank = ValveBank(SimulatedRegisterLines())
        self.bank.start()
        self.valve_stop = threading.Event()
        valve_ready = threading.Event()
        controller = ZoneController(self.bank, Settings(max_zone_seconds=MAX_ZONE_SECONDS), time.monotonic)
        self.valve_thread = threading.Thread(
            target=serve_valves, daemon=True,
            args=(ValveService(controller), self.environment[VALVE_SOCKET_ENVIRONMENT_VARIABLE], self.valve_stop,
                  valve_ready.set))
        self.valve_thread.start()
        self.addCleanup(self.stop_thread, self.valve_thread, self.valve_stop)
        self.assertTrue(valve_ready.wait(WAIT_SECONDS), 'the valve daemon did not become ready')
        self.exit_codes = []
        self.request_number = 0

    def stop_thread(self, thread, stop_event):
        stop_event.set()
        thread.join(WAIT_SECONDS)
        self.assertFalse(thread.is_alive(), 'a daemon thread did not stop')

    def start_irrigationd(self, **options):
        self.stop_event, ready = threading.Event(), threading.Event()
        options.setdefault('tick_interval_seconds', FAST_TICK_SECONDS)

        def run():
            self.exit_codes.append(irrigationd.run(self.environment, self.stop_event, ready.set, **options))
            ready.set()

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_thread, self.thread, self.stop_event)
        self.assertTrue(ready.wait(WAIT_SECONDS), 'irrigationd did not become ready')
        self.assertEqual(self.exit_codes, [])

    def connect(self):
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(WAIT_SECONDS)
        client.connect(self.environment[API_SOCKET_ENVIRONMENT_VARIABLE])
        reader = client.makefile('rb')
        self.addCleanup(client.close)
        self.addCleanup(reader.close)
        return client, reader

    def result(self, operation, **arguments):
        client, reader = self.connect()
        self.request_number += 1
        client.sendall(api_protocol.encode_request(ApiRequest(f'r{self.request_number}', operation, arguments)))
        reply = api_protocol.decode_reply(reader.readline())
        reader.close()
        client.close()  # polling loops would otherwise reach the daemon's client limit
        self.assertTrue(reply.ok, (reply.error_kind, reply.error_message))
        return reply.result

    def use_zone(self, zone_id):
        self.result(Operation.SAVE_ZONE, zone={'id': zone_id, 'used': True, 'name': f'Zone {zone_id}'})


class WateringTest(DaemonCase):
    def test_status_over_the_socket(self):
        self.start_irrigationd()
        status = self.result(Operation.STATUS)
        self.assertEqual((status['active'], status['valves_reachable'], status['store_failed']), (None, True, False))

    def test_start_zone_opens_the_simulated_valve_and_stop_closes_it(self):
        self.start_irrigationd()
        self.use_zone(4)
        self.result(Operation.START_ZONE, zone=4, seconds=120)
        self.assertEqual(self.bank.open_zone_number, 4)
        self.assertEqual(self.result(Operation.STATUS)['active']['zone'], 4)
        self.result(Operation.STOP)
        self.assertIsNone(self.bank.open_zone_number)

    def test_a_saved_program_is_listed(self):
        self.start_irrigationd()
        saved = self.result(Operation.SAVE_PROGRAM, program=PROGRAM)
        self.assertEqual(self.result(Operation.PROGRAMS), [saved])

    def test_an_error_reaches_the_client_as_an_error_reply(self):
        self.start_irrigationd()
        client, reader = self.connect()
        client.sendall(b'garbage\n')
        reply = api_protocol.decode_reply(reader.readline())
        self.assertEqual((reply.ok, reply.error_kind, reply.request_id), (False, ErrorKind.PROTOCOL, '?'))

    def test_settings_survive_a_restart_of_the_daemon(self):
        self.start_irrigationd()
        self.result(Operation.SAVE_SETTINGS, settings={'language': 'sk'})
        self.stop_thread(self.thread, self.stop_event)
        self.exit_codes.clear()
        self.start_irrigationd()
        self.assertEqual(self.result(Operation.SETTINGS)['language'], 'sk')

    def test_an_unknown_time_zone_in_the_database_falls_back_to_utc(self):
        from hosepipe.store import open_store
        store = open_store(self.environment[DATABASE_ENVIRONMENT_VARIABLE])
        store.save_setting('time_zone', 'Mars/Base')
        store.close()
        with self.assertLogs('hosepipe.irrigationd', 'WARNING') as logged:
            self.start_irrigationd()
        self.assertIn('Mars/Base', logged.output[0])
        self.assertIsNone(self.result(Operation.STATUS)['active'])


class IdleConnectionTest(DaemonCase):
    """Both daemons drop idle clients; irrigationd's valve connection reconnects on its next call."""

    IDLE_TIMEOUT_SECONDS = 0.1

    def setUp(self):
        serve = line_server.serve
        patcher = mock.patch.object(
            line_server, 'serve',
            lambda *arguments, **options: serve(*arguments, idle_timeout_seconds=self.IDLE_TIMEOUT_SECONDS, **options))
        patcher.start()
        self.addCleanup(patcher.stop)
        super().setUp()

    def test_watering_still_works_after_the_valve_daemon_dropped_the_idle_connection(self):
        clock = SkewedClock()
        self.start_irrigationd(clock=clock)
        self.use_zone(3)
        self.result(Operation.START_ZONE, zone=3, seconds=60)
        with self.assertLogs('hosepipe.line_server', 'DEBUG') as logged:
            self.result(Operation.STOP)
            # The only idle client is irrigationd's valve connection: the test's API clients close themselves.
            wait_until(lambda: any('no complete line' in line for line in logged.output))
        clock.skew_seconds += MIN_SECONDS_BETWEEN_STARTS  # the API refuses a second start sooner
        self.result(Operation.START_ZONE, zone=3, seconds=60)
        self.assertEqual(self.bank.open_zone_number, 3)
        self.assertTrue(self.result(Operation.STATUS)['valves_reachable'])


class ShutdownTest(DaemonCase):
    def test_shutdown_closes_the_valve_and_removes_the_socket(self):
        self.start_irrigationd()
        self.use_zone(2)
        self.result(Operation.START_ZONE, zone=2, seconds=300)
        self.assertEqual(self.bank.open_zone_number, 2)
        self.stop_thread(self.thread, self.stop_event)
        self.assertEqual(self.exit_codes, [0])
        self.assertIsNone(self.bank.open_zone_number)
        self.assertFalse(os.path.exists(self.environment[API_SOCKET_ENVIRONMENT_VARIABLE]))

    def test_shutdown_survives_an_unreachable_valve_daemon(self):
        self.start_irrigationd()
        self.use_zone(2)
        self.result(Operation.START_ZONE, zone=2, seconds=300)
        self.stop_thread(self.valve_thread, self.valve_stop)
        with self.assertLogs('hosepipe.irrigationd', 'ERROR'):
            self.stop_thread(self.thread, self.stop_event)
        self.assertEqual(self.exit_codes, [0])


class StartFailureTest(DaemonCase):
    def test_a_damaged_database_exits_with_code_1_and_opens_no_socket(self):
        with open(self.environment[DATABASE_ENVIRONMENT_VARIABLE], 'wb') as damaged:
            damaged.write(b'this is not a database' * 100)
        with self.assertLogs('hosepipe.irrigationd', 'ERROR'):
            code = irrigationd.run(self.environment, threading.Event())
        self.assertEqual(code, START_FAILURE_EXIT_CODE)
        self.assertFalse(os.path.exists(self.environment[API_SOCKET_ENVIRONMENT_VARIABLE]))

    def test_a_missing_database_directory_exits_with_code_1(self):
        self.environment[DATABASE_ENVIRONMENT_VARIABLE] = os.path.join(self.directory, 'missing', 'db')
        with self.assertLogs('hosepipe.irrigationd', 'ERROR'):
            self.assertEqual(irrigationd.run(self.environment, threading.Event()),
                             START_FAILURE_EXIT_CODE)

    def test_an_unusable_api_socket_path_exits_with_code_1(self):
        self.environment[API_SOCKET_ENVIRONMENT_VARIABLE] = '/proc/no/such/api.sock'
        with self.assertLogs('hosepipe.irrigationd', 'ERROR'):
            self.assertEqual(irrigationd.run(self.environment, threading.Event()),
                             START_FAILURE_EXIT_CODE)


class WeatherTest(DaemonCase):
    def setUp(self):
        super().setUp()
        self.ticks = CallCounter(irrigationd._tick_safely)
        self.pollers = []
        for name, replacement in (('_tick_safely', self.ticks), ('WeatherPoller', self.recording_poller)):
            patcher = mock.patch.object(irrigationd, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def recording_poller(self):
        poller = WeatherPoller()
        poller.record_failure = CallCounter(poller.record_failure)
        self.pollers.append(poller)
        return poller

    def recorded_failures(self):
        [poller] = self.pollers
        return poller.record_failure

    def set_location(self):
        self.result(Operation.SAVE_SETTINGS, settings={SETTING_LATITUDE: 48.15, SETTING_LONGITUDE: 17.11})

    def test_a_fetched_reading_shows_in_the_status(self):
        fetch = mock.Mock(return_value=fresh_weather())
        self.start_irrigationd(fetch=fetch)
        self.set_location()
        wait_until(lambda: self.result(Operation.STATUS)['weather'] is not None)
        self.assertEqual(fetch.call_args.args[:2], (48.15, 17.11))
        self.assertEqual(self.result(Operation.STATUS)['weather_source'], 'internet')

    def test_a_fetched_reading_from_the_future_counts_as_a_failure(self):
        ahead = Weather(18.0, 0.0, 0.0, datetime.now(timezone.utc) + timedelta(hours=1))
        self.start_irrigationd(fetch=mock.Mock(return_value=ahead))
        with self.assertLogs('hosepipe.irrigationd', 'WARNING') as logged:
            self.set_location()
            wait_until(lambda: any('weather unavailable' in line and 'future' in line for line in logged.output))
        self.assertIsNone(self.result(Operation.STATUS)['weather'])

    def test_no_coordinates_means_no_fetch_until_they_are_saved(self):
        fetch = mock.Mock(return_value=fresh_weather())
        self.start_irrigationd(fetch=fetch)
        self.ticks.wait_for_more_calls(20)
        fetch.assert_not_called()
        self.set_location()
        wait_until(lambda: fetch.call_count == 1)

    def test_a_failure_is_logged_once_and_retried_after_the_poller_delay(self):
        clock = SkewedClock()
        answers = [WeatherSourceError('no route'), WeatherSourceError('no route'), fresh_weather()]
        fetch = mock.Mock(side_effect=answers)
        self.start_irrigationd(fetch=fetch, clock=clock)
        with self.assertLogs('hosepipe.irrigationd', 'INFO') as logged:
            self.set_location()
            self.recorded_failures().wait_until_called(1)
            self.ticks.wait_for_more_calls(10)
            self.assertEqual(fetch.call_count, 1, 'retried before the poller delay')
            clock.skew_seconds += RETRY_BACKOFF_MINUTES[0] * 60 + 1
            self.recorded_failures().wait_until_called(2)  # the second failure is recorded at the current skew
            clock.skew_seconds += RETRY_BACKOFF_MINUTES[1] * 60 + 1
            wait_until(lambda: self.result(Operation.STATUS)['weather'] is not None)
        warnings = [line for line in logged.output if line.startswith('WARNING') and 'weather unavailable' in line]
        self.assertEqual(len(warnings), 1)
        self.assertTrue(any('answers again' in line for line in logged.output))

    def test_an_unexpected_fetch_error_is_a_failure_not_a_dead_worker(self):
        fetch = mock.Mock(side_effect=[RuntimeError('bug'), fresh_weather()])
        clock = SkewedClock()
        self.start_irrigationd(fetch=fetch, clock=clock)
        with self.assertLogs('hosepipe.irrigationd', 'ERROR'):
            self.set_location()
            self.recorded_failures().wait_until_called(1)
        clock.skew_seconds += RETRY_BACKOFF_MINUTES[0] * 60 + 1
        wait_until(lambda: self.result(Operation.STATUS)['weather'] is not None)

    def test_the_tick_does_not_wait_for_a_slow_fetch(self):
        started, release, finished = threading.Event(), threading.Event(), threading.Event()

        def slow_fetch(latitude, longitude, now):
            started.set()
            release.wait(WAIT_SECONDS)
            finished.set()
            return fresh_weather()

        self.start_irrigationd(fetch=slow_fetch)
        self.addCleanup(release.set)  # registered last, so it runs first and lets the shutdown join the worker
        self.set_location()
        self.assertTrue(started.wait(WAIT_SECONDS), 'the fetch did not start')
        self.ticks.wait_for_more_calls(3)
        self.assertIsNone(self.result(Operation.STATUS)['weather'])
        self.assertFalse(finished.is_set(), 'the loop ticked and answered only after the fetch ended')

class BootIdTest(unittest.TestCase):
    def test_the_kernel_boot_id_is_read_without_its_line_end(self):
        directory = tempfile.mkdtemp(prefix='hp')
        self.addCleanup(shutil.rmtree, directory, True)
        path = os.path.join(directory, 'boot_id')
        with open(path, 'w', encoding='ascii') as boot_id_file:
            boot_id_file.write('7f0c2c1e-1b7a-4d0e-9d5f-3c1f0e5a9b21\n')
        self.assertEqual(irrigationd.read_boot_id(path), '7f0c2c1e-1b7a-4d0e-9d5f-3c1f0e5a9b21')

    def test_without_a_kernel_boot_id_the_process_has_one_of_its_own(self):
        missing = os.path.join(tempfile.gettempdir(), 'hp-no-such-dir', 'boot_id')
        with self.assertLogs('hosepipe.irrigationd', 'DEBUG') as logged:
            first = irrigationd.read_boot_id(missing)
        self.assertEqual(first, irrigationd.read_boot_id(missing))
        self.assertTrue(first)
        self.assertIn('will not survive a restart', logged.output[0])


class CoreConstructionTest(unittest.TestCase):
    def test_settings_and_boot_id_are_passed_when_the_core_accepts_them(self):
        received = {}

        class CoreWithStartGuard:
            def __init__(self, catalog, journal, valves, zone, new_request_id, settings=None, boot_id=''):
                received.update(settings=settings, boot_id=boot_id)

        store = mock.Mock(setting=mock.Mock(return_value=None))
        with mock.patch.object(irrigationd, 'IrrigationCore', CoreWithStartGuard):
            irrigationd._build_core(store, mock.Mock(), 'boot-1')
        self.assertEqual(received, {'settings': store, 'boot_id': 'boot-1'})

    def test_an_unusable_boot_id_falls_back_instead_of_stopping_the_daemon(self):
        directory = tempfile.mkdtemp(prefix='hp')
        self.addCleanup(shutil.rmtree, directory, True)
        path = os.path.join(directory, 'boot_id')
        for label, content in (('empty', ''), ('blank', '  \n'), ('with a space', 'a b\n'), ('too long', 'x' * 65 + '\n')):
            with self.subTest(label):
                with open(path, 'w', encoding='ascii') as boot_id_file:
                    boot_id_file.write(content)
                with self.assertLogs('hosepipe.irrigationd', 'WARNING'):
                    self.assertEqual(irrigationd.read_boot_id(path), irrigationd._PROCESS_BOOT_ID)
        with open(path, 'w', encoding='ascii') as boot_id_file:
            boot_id_file.write('0f4b3c1e-9d2a-4b6f-8c1d-2e3f4a5b6c7d\n')
        self.assertEqual(irrigationd.read_boot_id(path), '0f4b3c1e-9d2a-4b6f-8c1d-2e3f4a5b6c7d')


if __name__ == '__main__':
    unittest.main()
