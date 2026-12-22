import shutil
import socket
import tempfile
import threading
import time
import unittest

from hosepipe import valve_protocol
from hosepipe.contract import ValidationError, ValveError, ValveState
from hosepipe.valve_client import SocketValves
from hosepipe.valve_protocol import MAX_LINE_BYTES, ValveReply

CLIENT_TIMEOUT_SECONDS = 0.2
SAFETY_TIMEOUT_SECONDS = 5.0
CLOSE = 'close'


def answer(state=ValveState(0, 0)):
    return lambda connection, request: connection.sendall(
        valve_protocol.encode_reply(ValveReply(request.request_id, True, '', state)))


def refuse(text):
    return lambda connection, request: connection.sendall(
        valve_protocol.encode_reply(ValveReply(request.request_id, False, text)))


def send_raw(*chunks):
    def action(connection, request):
        for index, chunk in enumerate(chunks):
            if index:
                time.sleep(0.05)  # lets the client see two separate reads
            connection.sendall(chunk)
    return action


def silent(connection, request):
    pass


def close_after_reading(connection, request):
    return CLOSE


def answer_then_close(connection, request):
    answer()(connection, request)
    return CLOSE


def wrong_id(connection, request):
    connection.sendall(valve_protocol.encode_reply(ValveReply('someone-else', True)))


class ScriptedValveDaemon:
    """Serves one connection at a time; `script` holds one action per request, then it answers normally."""

    def __init__(self, directory, script=()):
        self.path = f'{directory}/v.sock'
        self.script = list(script)
        self.request_ids = []
        self.connection_count = 0
        self._stopping = threading.Event()
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._listener.bind(self.path)
        self._listener.listen()
        self._thread = threading.Thread(target=self._serve)
        self._thread.start()

    def stop(self):
        self._stopping.set()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as waker:  # wakes accept()
            waker.connect(self.path)
        self._thread.join()
        self._listener.close()

    def _serve(self):
        while not self._stopping.is_set():
            connection, _ = self._listener.accept()
            with connection:
                connection.settimeout(SAFETY_TIMEOUT_SECONDS)
                if not self._stopping.is_set():
                    self.connection_count += 1
                    self._serve_connection(connection)

    def _serve_connection(self, connection):
        buffer = b''
        while True:
            try:
                chunk = connection.recv(MAX_LINE_BYTES)
            except OSError:
                return
            if not chunk:
                return
            buffer += chunk
            if b'\n' not in buffer:
                continue
            line, _, buffer = buffer.partition(b'\n')
            request = valve_protocol.decode_request(line)
            self.request_ids.append(request.request_id)
            action = self.script.pop(0) if self.script else answer()
            try:
                if action(connection, request) == CLOSE:
                    return
            except OSError:
                return


class SocketValvesTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp(prefix='hp')  # short: Unix socket paths are limited to ~100 characters
        self.addCleanup(shutil.rmtree, self.directory)
        self.daemon = None

    def start(self, *script):
        self.daemon = ScriptedValveDaemon(self.directory, script)
        self.addCleanup(self.daemon.stop)
        return self.client()

    def client(self, **options):
        valves = SocketValves(f'{self.directory}/v.sock', CLIENT_TIMEOUT_SECONDS, **options)
        self.addCleanup(valves.close)  # runs before daemon.stop (cleanups are LIFO)
        return valves

    def test_open_and_close_are_acknowledged(self):
        valves = self.start()
        valves.open_zone(3, 60, 'a')
        valves.close_zone('b')
        self.assertEqual(['a', 'b'], self.daemon.request_ids)
        self.assertEqual(1, self.daemon.connection_count)

    def test_open_and_close_return_the_state_their_reply_carries(self):
        valves = self.start(answer(ValveState(3, 45)), answer(ValveState(0, 0)))
        self.assertEqual(ValveState(3, 45), valves.open_zone(3, 60, 'a'))  # the daemon clamped 60 to 45
        self.assertEqual(ValveState(0, 0), valves.close_zone('b'))

    def test_state_parses_zone_and_remaining_with_its_own_request_id(self):
        valves = self.start(answer(ValveState(5, 42)))
        valves = self.client(new_request_id=lambda: 'generated')
        self.assertEqual(ValveState(5, 42), valves.state())
        self.assertEqual(['generated'], self.daemon.request_ids)

    def test_refusal_carries_the_daemon_text_and_keeps_the_connection(self):
        valves = self.start(refuse('another zone is open'))
        with self.assertRaisesRegex(ValveError, 'another zone is open'):
            valves.open_zone(1, 10, 'a')
        valves.close_zone('b')
        self.assertEqual(1, self.daemon.connection_count)

    def test_reply_in_two_chunks(self):
        valves = self.start(send_raw(b'{"id":"a","ok":true,"error":"",', b'"zone":2,"remaining":7}\n'))
        self.assertEqual(ValveState(2, 7), valves.open_zone(2, 7, 'a'))

    def test_daemon_not_running(self):
        valves = self.client()
        with self.assertRaises(ValveError) as caught:
            valves.close_zone('a')
        self.assertIsInstance(caught.exception.__cause__, FileNotFoundError)

    def test_socket_file_without_listener(self):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stale:
            stale.bind(f'{self.directory}/v.sock')
        with self.assertRaises(ValveError) as caught:
            self.client().close_zone('a')
        self.assertIsInstance(caught.exception.__cause__, ConnectionRefusedError)

    def test_timeout_is_not_retried_and_next_call_uses_a_fresh_connection(self):
        valves = self.start(silent)
        with self.assertRaises(ValveError) as caught:
            valves.open_zone(1, 10, 'a')
        self.assertIsInstance(caught.exception.__cause__, TimeoutError)
        valves.close_zone('b')
        self.assertEqual(['a', 'b'], self.daemon.request_ids)
        self.assertEqual(2, self.daemon.connection_count)

    def test_connection_closed_by_daemon_resends_the_same_id_once(self):
        valves = self.start(close_after_reading)
        valves.open_zone(4, 30, 'same')
        self.assertEqual(['same', 'same'], self.daemon.request_ids)

    def test_second_failure_raises_after_exactly_one_resend(self):
        valves = self.start(close_after_reading, close_after_reading)
        with self.assertRaises(ValveError):
            valves.open_zone(4, 30, 'same')
        self.assertEqual(['same', 'same'], self.daemon.request_ids)

    def test_daemon_dying_between_requests_is_survived(self):
        valves = self.start(answer_then_close)
        valves.open_zone(4, 30, 'first')
        valves.close_zone('second')
        self.assertEqual('second', self.daemon.request_ids[-1])
        self.assertEqual(2, self.daemon.connection_count)

    def test_wrong_id_is_rejected_and_connection_dropped(self):
        valves = self.start(wrong_id)
        with self.assertRaisesRegex(ValveError, 'does not match'):
            valves.close_zone('a')
        valves.close_zone('b')
        self.assertEqual(2, self.daemon.connection_count)

    def test_garbage_reply(self):
        valves = self.start(send_raw(b'not json\n'))
        with self.assertRaisesRegex(ValveError, 'unreadable'):
            valves.close_zone('a')
        valves.close_zone('b')
        self.assertEqual(2, self.daemon.connection_count)

    def test_oversized_reply_with_newline(self):
        valves = self.start(send_raw(b'x' * (MAX_LINE_BYTES + 50) + b'\n'))
        with self.assertRaisesRegex(ValveError, 'longer|allowed length'):
            valves.close_zone('a')

    def test_oversized_reply_without_newline(self):
        valves = self.start(send_raw(b'x' * (MAX_LINE_BYTES + 50)))
        with self.assertRaisesRegex(ValveError, 'longer'):
            valves.close_zone('a')

    def test_reply_cut_off_midway_is_an_error_not_a_resend(self):
        def half_then_close(connection, request):
            connection.sendall(b'{"id":"a","ok":')
            return CLOSE
        valves = self.start(half_then_close)
        with self.assertRaisesRegex(ValveError, 'middle of a reply'):
            valves.close_zone('a')
        self.assertEqual(['a'], self.daemon.request_ids)

    def test_arguments_are_validated_before_any_connection(self):
        valves = self.client()  # no daemon: a connection attempt would raise ValveError
        bad_calls = [
            lambda: valves.open_zone(0, 10, 'a'), lambda: valves.open_zone(13, 10, 'a'),
            lambda: valves.open_zone(True, 10, 'a'), lambda: valves.open_zone(1.0, 10, 'a'),
            lambda: valves.open_zone(1, 0, 'a'), lambda: valves.open_zone(1, True, 'a'),
            lambda: valves.open_zone(1, 2.5, 'a'), lambda: valves.open_zone(1, 10, ''),
            lambda: valves.open_zone(1, 10, 'x' * 65), lambda: valves.open_zone(1, 10, 5),
            lambda: valves.close_zone(''), lambda: valves.close_zone(None),
        ]
        for call in bad_calls:
            with self.assertRaises(ValidationError):
                call()

    def test_close_is_idempotent(self):
        valves = self.start()
        valves.close()  # before any connection
        valves.close_zone('a')
        valves.close()
        valves.close()
        valves.close_zone('b')  # the next call simply connects again
        self.assertEqual(['a', 'b'], self.daemon.request_ids)
        self.assertEqual(2, self.daemon.connection_count)


class SocketValvesConfigurationTest(unittest.TestCase):
    def test_a_timeout_that_cannot_work_is_rejected_at_construction(self):
        for label, timeout in (('zero', 0), ('negative', -1), ('not a number', float('nan')), ('none', None), ('bool', True)):
            with self.subTest(label):
                with self.assertRaises(ValidationError):
                    SocketValves('/nonexistent/valved.sock', timeout_seconds=timeout)


if __name__ == '__main__':
    unittest.main()
