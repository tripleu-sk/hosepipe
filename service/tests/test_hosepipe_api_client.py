"""ApiClient against the real irrigation daemon (over simulated hardware) and a scripted fake server."""
import os
import shutil
import socket
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

from hosepipe import api_protocol, api_service, irrigationd, line_client, line_server
from hosepipe.api_client import ApiClient, ApiError, ApiUnavailableError
from hosepipe.api_protocol import ApiReply, ErrorKind, MAX_LINE_BYTES
from hosepipe.contract import (Program, StoreBusyError, StoreError, ValidationError, ValveError, Weather,
                               WeatherRules, Zone)
from hosepipe.hardware.contract import Settings
from hosepipe.hardware.simulator import SimulatedRegisterLines
from hosepipe.hardware.valve_bank import ValveBank
from hosepipe.hardware.zone_controller import ZoneController
from hosepipe.irrigationd import (API_SOCKET_ENVIRONMENT_VARIABLE, DATABASE_ENVIRONMENT_VARIABLE,
                                  VALVE_SOCKET_ENVIRONMENT_VARIABLE)
from hosepipe.valve_service import ValveService
from hosepipe.valved import serve as serve_valves

WAIT_SECONDS = 5.0
FAST_TICK_SECONDS = 0.01
CLIENT_TIMEOUT_SECONDS = 2.0
SHORT_TIMEOUT_SECONDS = 0.2
IDLE_TIMEOUT_SECONDS = 0.1
MAX_ZONE_SECONDS = 600
MONDAY, WEDNESDAY = 0, 2

MORNING = Program(id=0, name='Morning', enabled=True, start_minute=360, weekdays=frozenset({MONDAY, WEDNESDAY}),
                  zone_minutes=((1, 10), (2, 5)), rules=WeatherRules(skip_rain_mm=7.5))


def make_directory(test):
    directory = tempfile.mkdtemp(prefix='hp')  # short: Unix socket paths are limited to ~100 bytes
    test.addCleanup(shutil.rmtree, directory, True)
    return directory


def wait_until(condition):
    deadline = time.monotonic() + WAIT_SECONDS
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError('condition not reached in time')
        time.sleep(0.005)


def stop_thread(test, thread, stop_event):
    stop_event.set()
    thread.join(WAIT_SECONDS)
    test.assertFalse(thread.is_alive(), 'a daemon thread did not stop')


class DaemonCase(unittest.TestCase):
    def setUp(self):
        self.directory = make_directory(self)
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
        self.addCleanup(stop_thread, self, self.valve_thread, self.valve_stop)
        self.assertTrue(valve_ready.wait(WAIT_SECONDS), 'the valve daemon did not become ready')
        self.exit_codes = []

    def start_irrigationd(self):
        stop_event, ready = threading.Event(), threading.Event()

        def run():
            # Saving coordinates starts a weather fetch; this one keeps the worker off the network.
            self.exit_codes.append(irrigationd.run(
                self.environment, stop_event, ready.set,
                fetch=lambda latitude, longitude, now: Weather(10.0, 0.0, 0.0, now),
                tick_interval_seconds=FAST_TICK_SECONDS))
            ready.set()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.addCleanup(stop_thread, self, thread, stop_event)
        self.assertTrue(ready.wait(WAIT_SECONDS), 'irrigationd did not become ready')
        self.assertEqual(self.exit_codes, [])

    def make_client(self, **options):
        options.setdefault('timeout_seconds', CLIENT_TIMEOUT_SECONDS)
        client = ApiClient(self.environment[API_SOCKET_ENVIRONMENT_VARIABLE], **options)
        self.addCleanup(client.close)
        return client


class RealDaemonTest(DaemonCase):
    def setUp(self):
        super().setUp()
        self.start_irrigationd()
        self.client = self.make_client()

    def test_status_is_the_status_json(self):
        status = self.client.status()
        self.assertEqual((status['valves_reachable'], status['store_failed'], status['active']), (True, False, None))

    def test_zones_come_back_as_zone_objects(self):
        self.client.save_zone(Zone(id=4, used=True, name='Lawn'))
        zones = self.client.zones()
        self.assertTrue(all(isinstance(zone, Zone) for zone in zones))
        self.assertIn(Zone(id=4, used=True, name='Lawn'), zones)

    def test_a_saved_program_gets_an_id_and_is_listed_and_deleted(self):
        saved = self.client.save_program(MORNING)
        self.assertIsInstance(saved, Program)
        self.assertGreater(saved.id, 0)
        self.assertEqual(saved.zone_minutes, MORNING.zone_minutes)
        self.assertEqual(saved.rules, MORNING.rules)
        self.assertEqual(self.client.programs(), [saved])
        self.client.delete_program(saved.id)
        self.assertEqual(self.client.programs(), [])

    def test_start_zone_extend_skip_and_stop_drive_the_valve(self):
        self.client.save_zone(Zone(id=4, used=True))
        self.client.start_zone(4, 120)
        self.assertEqual(self.bank.open_zone_number, 4)
        self.assertEqual(self.client.status()['active']['zone'], 4)
        self.client.extend(30)
        self.client.stop()
        self.assertIsNone(self.bank.open_zone_number)
        self.assertIsNone(self.client.status()['active'])

    def test_start_zone_runs_for_the_seconds_asked(self):
        self.client.save_zone(Zone(id=4, used=True))
        self.client.start_zone(4, 25)
        self.assertEqual(self.client.status()['active']['remaining_seconds'], 25)

    def test_start_zone_refuses_seconds_out_of_range(self):
        self.client.save_zone(Zone(id=4, used=True))
        for seconds in (9, 3601):
            with self.subTest(seconds=seconds), self.assertRaises(ValidationError):
                self.client.start_zone(4, seconds)

    def test_run_program_and_skip_step(self):
        self.client.save_zone(Zone(id=1, used=True))
        self.client.save_zone(Zone(id=2, used=True))
        saved = self.client.save_program(MORNING)
        self.client.run_program(saved.id)
        self.assertEqual(self.bank.open_zone_number, 1)
        # A skip that opens the next zone counts as a start; the 2-second limit is tested in the API service.
        with mock.patch.object(api_service, 'MIN_SECONDS_BETWEEN_STARTS', 0.0):
            self.client.skip_step()
        self.assertEqual(self.bank.open_zone_number, 2)
        self.client.stop()

    def test_weather_can_be_set_and_forgotten(self):
        weather = Weather(18.5, 1.0, 2.0, datetime.now(timezone.utc))
        self.client.set_weather(weather)
        status = self.client.status()
        self.assertEqual((status['weather']['outdoor_celsius'], status['weather_source']), (18.5, 'station'))
        self.client.set_weather(None)
        self.assertIsNone(self.client.status()['weather'])
        self.client.set_weather(weather, source='balcony')
        self.assertEqual(self.client.status()['weather_source'], 'balcony')

    def test_settings_are_saved_and_returned(self):
        changed = self.client.save_settings(language='sk', time_zone='Europe/Bratislava',
                                            latitude=48.15, longitude=17.11)
        self.assertEqual(changed, {'time_zone': 'Europe/Bratislava', 'language': 'sk',
                                   'latitude': 48.15, 'longitude': 17.11, 'setup_done': False})
        self.assertEqual(self.client.settings(), changed)

    def test_setup_done_is_saved_and_returned(self):
        self.assertFalse(self.client.settings()['setup_done'])
        self.assertTrue(self.client.save_settings(setup_done=True)['setup_done'])
        self.assertTrue(self.client.settings()['setup_done'])
        with self.assertRaises(ValidationError):
            self.client.save_settings(setup_done='true')

    def test_history_has_one_entry_per_requested_day(self):
        history = self.client.history(3)
        self.assertEqual(len(history['days']), 3)
        self.assertEqual(history['last_runs'], {})

    def test_a_validation_error_is_a_validation_error(self):
        with self.assertRaisesRegex(ValidationError, 'zone') as raised:
            self.client.start_zone(5, 60)  # zone 5 is not in use
        self.assertNotIsInstance(raised.exception, ApiError)
        self.assertIsNone(self.client.status()['active'])  # the connection is still good

    def test_an_invalid_argument_is_refused_by_the_daemon(self):
        with self.assertRaises(ValidationError):
            self.client.history(0)
        with self.assertRaises(ValidationError):
            self.client.save_settings(colour='red')

    def test_a_stopped_valve_daemon_is_a_valve_error(self):
        self.client.save_zone(Zone(id=4, used=True))
        stop_thread(self, self.valve_thread, self.valve_stop)
        with self.assertRaises(ValveError):
            self.client.start_zone(4, 60)


class IdleDropTest(DaemonCase):
    def setUp(self):
        serve = line_server.serve

        def serve_with_a_short_idle_timeout_for_the_api(handler, socket_path, *arguments, **options):
            # Only the API socket: then the one idle drop the log can show is the drop of this test's client.
            if socket_path == self.environment[API_SOCKET_ENVIRONMENT_VARIABLE]:
                options['idle_timeout_seconds'] = IDLE_TIMEOUT_SECONDS
            serve(handler, socket_path, *arguments, **options)

        patcher = mock.patch.object(line_server, 'serve', serve_with_a_short_idle_timeout_for_the_api)
        patcher.start()
        self.addCleanup(patcher.stop)
        super().setUp()
        self.start_irrigationd()
        self.client = self.make_client()

    def wait_for_idle_drop(self, logged):
        wait_until(lambda: any('no complete line' in line for line in logged.output))

    def test_a_read_after_the_idle_drop_just_works(self):
        with self.assertLogs('hosepipe.line_server', 'DEBUG') as logged:
            self.client.status()
            self.wait_for_idle_drop(logged)
        self.assertIsNone(self.client.status()['active'])

    def test_a_command_after_the_idle_drop_just_works(self):
        with self.assertLogs('hosepipe.line_server', 'DEBUG') as logged:
            self.client.save_zone(Zone(id=3, used=True))
            self.wait_for_idle_drop(logged)
        self.client.start_zone(3, 60)
        self.assertEqual(self.bank.open_zone_number, 3)

    def test_a_dead_connection_found_only_while_reading_is_retried_for_reads(self):
        with self.assertLogs('hosepipe.line_server', 'DEBUG') as logged:
            self.client.status()
            self.wait_for_idle_drop(logged)
        with mock.patch.object(line_client, '_is_stale', return_value=False):  # as if the close came just after the check
            self.assertIsNone(self.client.status()['active'])

    def test_a_command_on_a_dead_connection_fails_once_and_is_not_resent(self):
        with self.assertLogs('hosepipe.line_server', 'DEBUG') as logged:
            self.client.save_zone(Zone(id=3, used=True))
            self.wait_for_idle_drop(logged)
        with mock.patch.object(line_client, '_is_stale', return_value=False):
            with self.assertRaises(ApiUnavailableError):
                self.client.start_zone(3, 60)
        self.assertIsNone(self.bank.open_zone_number)
        self.client.start_zone(3, 60)  # the next call reconnects
        self.assertEqual(self.bank.open_zone_number, 3)


class NoDaemonTest(unittest.TestCase):
    def test_a_missing_daemon_is_unavailable_and_every_call_tries_again(self):
        client = ApiClient(os.path.join(make_directory(self), 'none.sock'), timeout_seconds=CLIENT_TIMEOUT_SECONDS)
        self.addCleanup(client.close)
        for call in (client.status, client.stop):
            with self.assertRaises(ApiUnavailableError) as raised:
                call()
            self.assertIsInstance(raised.exception.__cause__, OSError)

    def test_a_bad_timeout_is_refused(self):
        for timeout in (0, -1, float('nan'), True, '5'):
            with self.subTest(timeout=timeout), self.assertRaises(ValidationError):
                ApiClient('unused', timeout_seconds=timeout)


class FakeServer:
    """Accepts connections one at a time and calls handler(connection, request_line) per request line.

    The handler returns False to close the connection. `requests` records every line received.
    """

    def __init__(self, test, handler):
        self.handler = handler
        self.requests = []
        self.connection_count = 0
        self.path = os.path.join(make_directory(test), 'fake.sock')
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(self.path)
        self.listener.listen()
        self.listener.settimeout(0.05)
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()
        test.addCleanup(self.stop)

    def stop(self):
        self.stopped.set()
        self.thread.join(WAIT_SECONDS)
        self.listener.close()

    def serve(self):
        while not self.stopped.is_set():
            try:
                connection, _ = self.listener.accept()
            except TimeoutError:
                continue
            self.connection_count += 1
            with connection:
                self.serve_connection(connection)

    def serve_connection(self, connection):
        connection.settimeout(0.05)
        buffer = b''
        while not self.stopped.is_set():
            try:
                chunk = connection.recv(MAX_LINE_BYTES)
            except TimeoutError:
                continue
            except OSError:
                return
            if not chunk:
                return
            buffer += chunk
            while b'\n' in buffer:
                line, _, buffer = buffer.partition(b'\n')
                self.requests.append(line)
                if self.handler(connection, line) is False:
                    return


def request_id_of(line):
    return api_protocol.decode_request(line).request_id


def answer(connection, line, result=None):
    connection.sendall(api_protocol.encode_reply(ApiReply(request_id_of(line), True, result)))


class FakeServerTest(unittest.TestCase):
    def client_for(self, handler, timeout_seconds=SHORT_TIMEOUT_SECONDS):
        self.server = FakeServer(self, handler)
        client = ApiClient(self.server.path, timeout_seconds=timeout_seconds)
        self.addCleanup(client.close)
        return client

    def test_a_reply_that_never_comes_times_out_and_the_next_call_reconnects(self):
        silent = [True]

        def handler(connection, line):
            if not silent[0]:
                answer(connection, line, {'zone': 0})

        client = self.client_for(handler)
        with self.assertRaisesRegex(ApiUnavailableError, 'timed out') as raised:
            client.status()
        self.assertIsInstance(raised.exception.__cause__, TimeoutError)
        self.assertEqual(len(self.server.requests), 1)  # a timeout is never retried
        silent[0] = False
        self.assertEqual(client.status(), {'zone': 0})
        self.assertEqual(self.server.connection_count, 2)

    def test_a_reply_with_another_id_is_refused_and_never_read_later(self):
        answers = []

        def handler(connection, line):
            answers.append(request_id_of(line))
            wrong = ApiReply('someone-else', True, {'zone': 9})
            connection.sendall(api_protocol.encode_reply(wrong))

        client = self.client_for(handler)
        with self.assertRaisesRegex(ApiUnavailableError, 'does not match'):
            client.status()
        self.assertEqual(len(answers), 1)

    def test_garbage_is_unavailable_with_the_cause_chained(self):
        client = self.client_for(lambda connection, line: connection.sendall(b'garbage\n'))
        with self.assertRaises(ApiUnavailableError) as raised:
            client.status()
        self.assertIsInstance(raised.exception.__cause__, api_protocol.ProtocolError)

    def test_an_oversized_reply_is_unavailable(self):
        client = self.client_for(lambda connection, line: connection.sendall(b'x' * (MAX_LINE_BYTES + 10) + b'\n'))
        with self.assertRaisesRegex(ApiUnavailableError, 'longer|allowed length'):
            client.status()

    def test_a_connection_closed_in_the_middle_of_a_reply_is_not_retried(self):
        def handler(connection, line):
            connection.sendall(b'{"id":"')
            return False

        client = self.client_for(handler)
        with self.assertRaisesRegex(ApiUnavailableError, 'middle of a reply'):
            client.status()
        self.assertEqual(len(self.server.requests), 1)

    def test_a_read_is_resent_once_when_the_connection_dies_before_any_reply_byte(self):
        def handler(connection, line):
            if len(self.server.requests) == 1:
                return False  # closes without a byte
            answer(connection, line, [])

        client = self.client_for(handler)
        self.assertEqual(client.zones(), [])
        self.assertEqual(len(self.server.requests), 2)
        self.assertEqual(self.server.requests[0], self.server.requests[1])

    def test_a_read_is_not_resent_a_second_time(self):
        client = self.client_for(lambda connection, line: False)
        with self.assertRaisesRegex(ApiUnavailableError, 'was lost') as raised:
            client.status()
        self.assertIsInstance(raised.exception.__cause__, Exception)
        self.assertEqual(len(self.server.requests), 2)

    def test_a_command_is_never_resent(self):
        client = self.client_for(lambda connection, line: False)
        with self.assertRaisesRegex(ApiUnavailableError, 'may or may not'):
            client.start_zone(1, 300)
        self.assertEqual(len(self.server.requests), 1)

    def test_every_error_kind_has_its_exception(self):
        expected = {ErrorKind.VALIDATION: ValidationError, ErrorKind.VALVE: ValveError, ErrorKind.STORE: StoreError,
                    ErrorKind.BUSY: StoreBusyError}
        current = [ErrorKind.PROTOCOL]

        def handler(connection, line):
            reply = ApiReply(request_id_of(line), False, None, current[0], 'because')
            connection.sendall(api_protocol.encode_reply(reply))

        client = self.client_for(handler)
        for kind in ErrorKind:
            current[0] = kind
            with self.subTest(kind=kind), self.assertRaises(Exception) as raised:
                client.stop()
            if kind in expected:
                self.assertIs(type(raised.exception), expected[kind])
            else:
                self.assertIs(type(raised.exception), ApiError)
                self.assertIs(raised.exception.kind, kind)
            self.assertEqual(str(raised.exception), 'because')
        self.assertEqual(self.server.connection_count, 1)  # error replies keep the connection

    def test_a_result_of_the_wrong_shape_is_an_api_error(self):
        client = self.client_for(lambda connection, line: answer(connection, line, {'not': 'a list'}))
        with self.assertRaises(ApiError) as raised:
            client.zones()
        self.assertIs(raised.exception.kind, ErrorKind.PROTOCOL)
        self.assertNotIsInstance(raised.exception, ApiUnavailableError)

    def test_a_zone_the_codec_refuses_is_an_api_error(self):
        client = self.client_for(lambda connection, line: answer(connection, line, [{'id': 99, 'used': True}]))
        with self.assertRaises(ApiError):
            client.zones()

    def test_a_request_too_long_to_send_is_a_validation_error_and_sends_nothing(self):
        client = self.client_for(lambda connection, line: answer(connection, line))
        with self.assertRaises(ValidationError):
            client.save_zone(Zone(id=1, used=True, name='x' * MAX_LINE_BYTES))
        self.assertEqual(self.server.requests, [])


if __name__ == '__main__':
    unittest.main()
