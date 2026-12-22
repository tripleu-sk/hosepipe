import os
import shutil
import socket
import stat
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from hosepipe import line_server

WAIT_SECONDS = 5.0
MAX_LINE_BYTES = 256
SHORT_IDLE_TIMEOUT_SECONDS = 0.2
FAST_TICK_SECONDS = 0.02
IDLE_TIMEOUT_SECONDS = 100.0  # on the test's own clock, which only moves when a test moves it


class MovableClock:
    def __init__(self):
        self.seconds = 1000.0

    def __call__(self):
        return self.seconds


class EchoHandler:
    """Answers every line with 'echo:' and the line."""

    def handle_line(self, line):
        return b'echo:' + line


class ServedCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp(prefix='hp')  # short: Unix socket paths are limited to ~100 bytes
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.socket_path = os.path.join(self.directory, 'run', 's.sock')  # parent does not exist yet
        self.readers = {}

    def start(self, **options):
        self.stop_event, self.ready = threading.Event(), threading.Event()
        self.failure = []

        def run():
            try:
                line_server.serve(options.pop('handler', EchoHandler()), self.socket_path, self.stop_event,
                                  MAX_LINE_BYTES, on_ready=self.ready.set, **options)
            except Exception as error:  # surfaced by stop
                self.failure.append(error)
                self.ready.set()

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)
        self.assertTrue(self.ready.wait(WAIT_SECONDS), 'server did not become ready')
        self.assertEqual(self.failure, [])

    def stop(self):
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

    def read_line(self, client):
        return self.readers[client].readline()

    def ask(self, client, line):
        client.sendall(line)
        return self.read_line(client)

    def count_reads(self):
        """A semaphore released each time the server has read from a client."""
        reads = threading.Semaphore(0)
        original = line_server._ClientConnections.on_readable

        def counting(clients, connection):
            original(clients, connection)
            reads.release()

        patcher = mock.patch.object(line_server._ClientConnections, 'on_readable', counting)
        patcher.start()
        self.addCleanup(patcher.stop)
        return reads

    def assert_dropped(self, client):
        try:
            self.assertEqual(client.recv(4096), b'')
        except ConnectionResetError:
            pass  # the server closed with unread input pending: equally a drop

    def assert_refused_without_reply(self, client, line):
        """Sends one line to a peer the server refuses. Closing races with the send: it may hit the closed socket
        (a drop as well), or succeed and then see end-of-stream or a reset. Only a reply would be wrong."""
        try:
            client.sendall(line)
        except (BrokenPipeError, ConnectionResetError):
            pass
        self.assert_dropped(client)


class ServeTest(ServedCase):
    def test_request_and_reply_and_two_clients(self):
        self.start()
        first, second = self.connect(), self.connect()
        self.assertEqual(self.ask(first, b'a\n'), b'echo:a\n')
        self.assertEqual(self.ask(second, b'b\n'), b'echo:b\n')
        self.assertEqual(self.ask(first, b'c\n'), b'echo:c\n')

    def test_a_request_split_across_two_sends(self):
        reads = self.count_reads()
        self.start()
        client = self.connect()
        client.sendall(b'hel')
        self.assertTrue(reads.acquire(timeout=WAIT_SECONDS), 'the server did not read the partial line')
        client.sendall(b'lo\n')
        self.assertEqual(self.read_line(client), b'echo:hello\n')

    def test_two_requests_in_one_send(self):
        self.start()
        client = self.connect()
        client.sendall(b'a\nb\n')
        self.assertEqual((self.read_line(client), self.read_line(client)), (b'echo:a\n', b'echo:b\n'))

    def test_an_oversized_line_drops_only_that_client(self):
        self.start()
        bystander, offender = self.connect(), self.connect()
        offender.sendall(b'x' * (MAX_LINE_BYTES + 100) + b'\n')
        self.assert_dropped(offender)
        self.assertEqual(self.ask(bystander, b'a\n'), b'echo:a\n')

    def test_a_flood_without_line_end_drops_the_client(self):
        self.start()
        offender = self.connect()
        offender.sendall(b'x' * (MAX_LINE_BYTES + 1))
        self.assert_dropped(offender)

    def test_the_limit_counts_the_line_end(self):
        self.start()
        client = self.connect()
        self.assertEqual(self.ask(client, b'x' * (MAX_LINE_BYTES - 1) + b'\n')[:5], b'echo:')
        client.sendall(b'x' * MAX_LINE_BYTES + b'\n')
        self.assert_dropped(client)

    def test_a_new_client_at_the_limit_replaces_the_longest_idle_one(self):
        self.start(max_clients=2)
        first, second = self.connect(), self.connect()
        self.assertEqual(self.ask(first, b'a\n'), b'echo:a\n')
        self.assertEqual(self.ask(second, b'a\n'), b'echo:a\n')
        newcomer = self.connect()
        self.assertEqual(self.ask(newcomer, b'a\n'), b'echo:a\n')
        self.assert_dropped(first)
        self.assertEqual(self.ask(second, b'b\n'), b'echo:b\n')


class IdleClientTest(ServedCase):
    def start_with_a_short_idle_timeout(self, **options):
        self.start(idle_timeout_seconds=SHORT_IDLE_TIMEOUT_SECONDS, tick_interval_seconds=FAST_TICK_SECONDS, **options)

    def test_a_client_that_sends_nothing_is_dropped(self):
        self.start_with_a_short_idle_timeout()
        self.assert_dropped(self.connect())

    def start_with_a_movable_clock(self):
        clock = MovableClock()
        self.start(idle_timeout_seconds=IDLE_TIMEOUT_SECONDS, tick_interval_seconds=FAST_TICK_SECONDS, monotonic=clock)
        return clock

    def test_a_client_that_keeps_polling_is_kept(self):
        clock = self.start_with_a_movable_clock()
        client = self.connect()
        for _ in range(6):  # three idle timeouts in all, but never one between two lines
            self.assertEqual(self.ask(client, b'poll\n'), b'echo:poll\n')
            clock.seconds += IDLE_TIMEOUT_SECONDS / 2
        self.assertEqual(self.ask(client, b'poll\n'), b'echo:poll\n')

    def test_a_line_trickled_without_its_end_is_dropped(self):
        reads = self.count_reads()
        clock = self.start_with_a_movable_clock()
        client = self.connect()
        client.sendall(b'x')
        self.assertTrue(reads.acquire(timeout=WAIT_SECONDS), 'the server did not read the first byte')
        clock.seconds += IDLE_TIMEOUT_SECONDS * 0.6
        client.sendall(b'x')
        self.assertTrue(reads.acquire(timeout=WAIT_SECONDS), 'the server did not read the second byte')
        clock.seconds += IDLE_TIMEOUT_SECONDS * 0.6  # idle since the connect, though bytes kept coming
        self.assert_dropped(client)

    def test_the_client_after_a_full_house_of_idle_clients_gets_in(self):
        self.start()
        idle_clients = []
        for _ in range(line_server.MAX_CLIENTS):
            # One at a time, each confirmed by an answer: a burst of connects can overflow the listen backlog.
            client = self.connect()
            self.assertEqual(self.ask(client, b'hello\n'), b'echo:hello\n')
            client.sendall(b'half a li')  # then half a line: connected and counted, but idle
            idle_clients.append(client)
        newcomer = self.connect()
        self.assertEqual(self.ask(newcomer, b'status\n'), b'echo:status\n')
        self.assert_dropped(idle_clients[0])


class TickTest(ServedCase):
    def test_on_tick_runs_every_interval(self):
        ticks = threading.Semaphore(0)
        self.start(on_tick=ticks.release, tick_interval_seconds=0.01)
        for _ in range(3):
            self.assertTrue(ticks.acquire(timeout=WAIT_SECONDS))

    def test_buffered_lines_of_one_client_are_answered_one_per_round_with_the_tick_between(self):
        events = []

        class RecordingHandler:
            def handle_line(self, line):
                events.append(line)
                return b'echo:' + line

        line_count = 20
        self.start(handler=RecordingHandler(), on_tick=lambda: events.append('tick'), tick_interval_seconds=0.01)
        client = self.connect()
        lines = [f'line-{number}\n'.encode() for number in range(line_count)]
        client.sendall(b''.join(lines))  # one send: every line is buffered at once
        self.assertEqual([self.read_line(client) for _ in lines], [b'echo:' + line for line in lines])
        answered = [index for index, event in enumerate(events) if event != 'tick']
        self.assertEqual([events[index] for index in answered], lines)  # in the client's order
        for earlier, later in zip(answered, answered[1:]):
            self.assertIn('tick', events[earlier:later], 'two lines of one client were answered in one round')

    def test_on_ready_runs_after_the_socket_listens(self):
        self.start()
        self.assertTrue(os.path.exists(self.socket_path))


class AcceptPeerTest(ServedCase):
    def test_a_refused_peer_is_closed_without_a_reply_and_the_next_one_is_served(self):
        decisions = iter([False, True])
        self.start(accept_peer=lambda _connection: next(decisions))
        refused = self.connect()
        self.assert_refused_without_reply(refused, b'a\n')
        self.assertEqual(self.ask(self.connect(), b'b\n'), b'echo:b\n')

    def test_a_failing_check_refuses_the_peer_and_the_loop_goes_on(self):
        outcomes = iter([RuntimeError('no credentials'), True])

        def check(_connection):
            outcome = next(outcomes)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        self.start(accept_peer=check)
        with self.assertLogs('hosepipe.line_server', 'ERROR'):
            refused = self.connect()
            self.assert_refused_without_reply(refused, b'a\n')
        self.assertEqual(self.ask(self.connect(), b'b\n'), b'echo:b\n')

    def test_refused_peers_do_not_push_a_good_client_out_of_a_full_house(self):
        refuse = threading.Event()
        self.start(accept_peer=lambda _connection: not refuse.is_set(), max_clients=2)
        good = [self.connect(), self.connect()]
        for client in good:
            self.assertEqual(self.ask(client, b'a\n'), b'echo:a\n')
        refuse.set()
        self.assert_dropped(self.connect())
        self.assertEqual(self.ask(good[0], b'b\n'), b'echo:b\n')
        self.assertEqual(self.ask(good[1], b'b\n'), b'echo:b\n')

    def test_the_check_sees_the_connection(self):
        seen = []
        self.start(accept_peer=lambda connection: seen.append(connection.family) or True)
        self.assertEqual(self.ask(self.connect(), b'a\n'), b'echo:a\n')
        self.assertEqual(seen, [socket.AF_UNIX])


class SocketFileTest(ServedCase):
    def test_stale_socket_file_is_replaced_and_mode_defaults_to_660(self):
        Path(self.socket_path).parent.mkdir(parents=True)
        Path(self.socket_path).write_text('left by a crash')
        self.start()
        self.assertEqual(stat.S_IMODE(os.stat(self.socket_path).st_mode), 0o660)
        self.assertEqual(self.ask(self.connect(), b'a\n'), b'echo:a\n')

    def test_the_mode_is_configurable(self):
        self.start(socket_mode=0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.socket_path).st_mode), 0o600)

    def test_stop_event_ends_the_loop_and_removes_the_socket_file(self):
        self.start()
        self.assertTrue(os.path.exists(self.socket_path))
        self.stop()
        self.assertFalse(os.path.exists(self.socket_path))

    def test_a_failing_bind_closes_the_listener_and_raises(self):
        Path(self.socket_path).parent.mkdir(parents=True)
        with mock.patch.object(line_server.os, 'chmod', side_effect=PermissionError('no')):
            with self.assertRaises(PermissionError):
                line_server.serve(EchoHandler(), self.socket_path, threading.Event(), MAX_LINE_BYTES)


if __name__ == '__main__':
    unittest.main()
