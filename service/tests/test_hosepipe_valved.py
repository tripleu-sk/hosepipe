import os
import socket
import tempfile
import threading
import time
import unittest
from unittest import mock

from hosepipe import valve_protocol, valved
from hosepipe.contract import MAX_ZONE_MINUTES, SECONDS_PER_MINUTE
from hosepipe.valve_protocol import Operation, ValveRequest
from hosepipe.valve_service import ValveService
from hosepipe.valved import serve
from hosepipe.hardware.contract import Settings
from hosepipe.hardware.key_light import KeyLight
from hosepipe.hardware.simulator import SimulatedRegisterLines
from hosepipe.hardware.valve_bank import ValveBank
from hosepipe.hardware.zone_controller import ZoneController

WAIT_SECONDS = 5.0


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def request_line(request_id, operation, zone=0, seconds=0):
    return valve_protocol.encode_request(ValveRequest(request_id, operation, zone, seconds))


def wait_until(condition):
    deadline = time.monotonic() + WAIT_SECONDS
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError('condition not reached in time')
        time.sleep(0.01)


class ServedSocketCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.socket_path = os.path.join(self.directory.name, 'run', 'valved.sock')  # parent does not exist yet
        self.bank = ValveBank(SimulatedRegisterLines())
        self.bank.start()
        self.clock = FakeClock()
        self.controller = ZoneController(self.bank, Settings(max_zone_seconds=600), self.clock)
        self.service = ValveService(self.controller)
        self.stop_event = threading.Event()
        self.ready = threading.Event()
        self.failure = []
        self.readers = {}
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.assertTrue(self.ready.wait(WAIT_SECONDS), 'server did not become ready')

    def _run(self):
        try:
            serve(self.service, self.socket_path, self.stop_event, self.ready.set)
        except Exception as error:  # surfaced by stop_server
            self.failure.append(error)
            self.ready.set()

    def stop_server(self):
        self.stop_event.set()
        self.thread.join(WAIT_SECONDS)
        self.assertFalse(self.thread.is_alive(), 'server thread did not stop')
        self.assertEqual(self.failure, [])

    def connect(self):
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(WAIT_SECONDS)
        client.connect(self.socket_path)
        self.addCleanup(client.close)
        self.readers[client] = client.makefile('rb')
        self.addCleanup(self.readers[client].close)
        return client

    def read_reply(self, client):
        line = self.readers[client].readline()  # keeps a second reply that arrived in the same segment
        self.assertTrue(line.endswith(b'\n'), 'connection closed before a full reply')
        return valve_protocol.decode_reply(line)

    def ask(self, client, line):
        client.sendall(line)
        return self.read_reply(client)


class ServeTest(ServedSocketCase):
    def test_request_and_reply(self):
        client = self.connect()
        reply = self.ask(client, request_line('a', Operation.OPEN, 2, 60))
        self.assertEqual((reply.request_id, reply.ok, reply.state.zone, reply.state.remaining_seconds),
                         ('a', True, 2, 60))
        self.assertEqual(self.ask(client, request_line('b', Operation.STATE)).state.zone, 2)

    def test_two_clients_are_served(self):
        first, second = self.connect(), self.connect()
        self.ask(first, request_line('a', Operation.OPEN, 4, 60))
        self.assertEqual(self.ask(second, request_line('b', Operation.STATE)).state.zone, 4)
        self.assertEqual(self.ask(first, request_line('c', Operation.STATE)).state.zone, 4)

    def test_garbage_gets_an_error_reply_and_the_connection_stays(self):
        client = self.connect()
        reply = self.ask(client, b'garbage\n')
        self.assertEqual((reply.ok, reply.request_id), (False, '?'))
        self.assertTrue(self.ask(client, request_line('a', Operation.STATE)).ok)


class CallCounter:
    """Wraps a function that another thread calls, so a test can wait for calls instead of sleeping."""

    def __init__(self, function):
        self._function = function
        self._count = 0
        self._changed = threading.Condition()

    def __call__(self, *arguments):
        result = self._function(*arguments)
        with self._changed:
            self._count += 1
            self._changed.notify_all()
        return result

    @property
    def count(self):
        with self._changed:
            return self._count

    def wait_until_called(self, times):
        with self._changed:
            if not self._changed.wait_for(lambda: self._count >= times, WAIT_SECONDS):
                raise AssertionError(f'called {self._count} times, not {times}, in time')

    def wait_for_more_calls(self, calls):
        self.wait_until_called(self.count + calls)


class ClientDeathTest(ServedSocketCase):
    def test_a_client_that_opens_and_dies_leaves_the_zone_to_the_daemon_deadline(self):
        # The daemon loop calls the service's tick once per round.
        ticks = self.service.tick = CallCounter(self.service.tick)
        client = self.connect()
        self.ask(client, request_line('a', Operation.OPEN, 6, 30))
        client.close()
        ticks.wait_for_more_calls(2)  # a whole round after the one that may have been running at the close
        self.assertEqual(self.bank.open_zone_number, 6)
        self.clock.now += 31
        wait_until(lambda: self.bank.open_zone_number is None)


class KeyLightTest(ServedSocketCase):
    def _run(self):
        self.light_path = os.path.join(self.directory.name, 'brightness')
        self.ticks = CallCounter(valved.follow_valves(self.controller, KeyLight(self.light_path)))
        try:
            serve(self.service, self.socket_path, self.stop_event, self.ready.set, self.ticks)
        except Exception as error:  # surfaced by stop_server
            self.failure.append(error)
            self.ready.set()

    def light(self):
        self.ticks.wait_for_more_calls(2)  # a whole round after the request
        with open(self.light_path) as brightness:
            return brightness.read()

    def test_the_light_is_dark_at_start_lit_while_open_and_dark_after_a_close(self):
        client = self.connect()
        self.assertEqual(self.light(), '0')
        self.ask(client, request_line('a', Operation.OPEN, 3, 60))
        self.assertEqual(self.light(), '1')
        self.ask(client, request_line('b', Operation.CLOSE))
        self.assertEqual(self.light(), '0')

    def test_the_light_goes_dark_when_the_time_limit_closes_the_zone(self):
        client = self.connect()
        self.ask(client, request_line('a', Operation.OPEN, 3, 30))
        self.assertEqual(self.light(), '1')
        self.clock.now += 31
        wait_until(lambda: self.bank.open_zone_number is None)
        self.assertEqual(self.light(), '0')


class MainTest(unittest.TestCase):
    def test_the_limit_comes_from_the_contract_and_the_valves_close_on_the_way_out(self):
        built_with = []
        bank, controller = mock.Mock(), mock.Mock()

        def build_hardware(settings, new_line_driver):
            built_with.append(settings)
            return bank, controller

        with mock.patch.object(valved, '_build_hardware', build_hardware), mock.patch.object(valved, 'serve'), \
                mock.patch.object(valved.signal, 'signal'), mock.patch.object(valved.logging, 'basicConfig'):
            valved.main()
        self.assertEqual(built_with, [Settings(max_zone_seconds=MAX_ZONE_MINUTES * SECONDS_PER_MINUTE)])
        controller.close_zone.assert_called_once_with()
        bank.shutdown.assert_called_once_with()

    def test_shutdown_darkens_the_key_light(self):
        key_light = mock.Mock()
        with mock.patch.object(valved, '_build_hardware', return_value=(mock.Mock(), mock.Mock())), \
                mock.patch.object(valved, 'KeyLight', return_value=key_light), mock.patch.object(valved, 'serve'), \
                mock.patch.object(valved.signal, 'signal'), mock.patch.object(valved.logging, 'basicConfig'):
            valved.main()
        key_light.show.assert_called_once_with(False)

    def test_a_given_line_driver_factory_replaces_the_libgpiod_driver(self):
        driver = mock.Mock()
        new_line_driver = mock.Mock(return_value=driver)
        with mock.patch.object(valved, 'serve'), mock.patch.object(valved.signal, 'signal'), \
                mock.patch.object(valved.logging, 'basicConfig'):
            valved.main(new_line_driver)  # gpiod is not importable here: the real driver would fail
        new_line_driver.assert_called_once_with()
        driver.close.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()
