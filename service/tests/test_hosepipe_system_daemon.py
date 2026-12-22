import json
import logging
import os
import shutil
import socket
import stat
import tempfile
import threading
import unittest
from unittest import mock

from hosepipe import system_daemon, system_protocol
from hosepipe.system_daemon import PeerGate, allowed_uids, build_service, peer_uid, sleep_and_ping

WAIT_SECONDS = 5.0
DISPLAY_UID = 1234


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class PeerGateTest(unittest.TestCase):
    def gate(self, uid, clock=None):
        return PeerGate(frozenset({0, DISPLAY_UID}), lambda _connection: uid, clock or FakeClock())

    def test_root_and_the_display_are_served(self):
        for uid in (0, DISPLAY_UID):
            self.assertTrue(self.gate(uid)(mock.sentinel.connection))

    def test_anyone_else_is_refused_with_one_warning_per_uid_per_minute(self):
        clock = FakeClock()
        gate = PeerGate(frozenset({0}), lambda connection: connection, clock)
        with self.assertLogs('hosepipe.system_daemon', 'WARNING') as logged:
            for _ in range(5):
                self.assertFalse(gate(4321))
            self.assertFalse(gate(4322))
            clock.now += system_daemon.REFUSAL_LOG_INTERVAL_SECONDS - 1
            self.assertFalse(gate(4321))
            clock.now += 1
            self.assertFalse(gate(4321))
        self.assertEqual(len(logged.records), 3)
        self.assertIn('4321', logged.output[0])

    def test_a_peer_whose_credentials_cannot_be_read_is_an_error_not_a_pass(self):
        def unreadable(_connection):
            raise OSError('no credentials')

        with self.assertRaises(OSError):
            PeerGate(frozenset({0}), unreadable, FakeClock())(mock.sentinel.connection)


class AllowedUidsTest(unittest.TestCase):
    def test_root_and_the_display_user(self):
        with mock.patch.object(system_daemon.pwd, 'getpwnam', return_value=mock.Mock(pw_uid=DISPLAY_UID)) as lookup:
            self.assertEqual(allowed_uids(), frozenset({0, DISPLAY_UID}))
        lookup.assert_called_once_with('hosepipe-display')

    def test_without_the_display_user_only_root_is_served_with_one_warning(self):
        with mock.patch.object(system_daemon.pwd, 'getpwnam', side_effect=KeyError('x')):
            with self.assertLogs('hosepipe.system_daemon', 'WARNING') as logged:
                self.assertEqual(allowed_uids(), frozenset({0}))
        self.assertEqual(len(logged.records), 1)


@unittest.skipUnless(hasattr(socket, 'SO_PEERCRED'), 'SO_PEERCRED exists only on Linux')
class PeerUidTest(unittest.TestCase):
    def test_reads_the_uid_of_the_other_end(self):
        first, second = socket.socketpair()
        self.addCleanup(first.close)
        self.addCleanup(second.close)
        self.assertEqual(peer_uid(first), os.getuid())


class WatchdogTest(unittest.TestCase):
    def test_every_pause_of_the_wifi_work_pings_the_watchdog(self):
        with mock.patch.object(system_daemon.time, 'sleep') as sleep, \
                mock.patch.object(system_daemon, 'notify_systemd') as notify:
            sleep_and_ping(0.5)
        sleep.assert_called_once_with(0.5)
        notify.assert_called_once_with('WATCHDOG=1')

    def test_a_failing_ping_is_logged_and_does_not_stop_the_work(self):
        with mock.patch.object(system_daemon.time, 'sleep'), \
                mock.patch.object(system_daemon, 'notify_systemd', side_effect=OSError('gone')):
            with self.assertLogs('hosepipe.system_daemon', 'WARNING'):
                sleep_and_ping(0.5)


class RunningDaemonTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp(prefix='hp')
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.run_directory = os.path.join(self.directory, 'run')
        self.socket_path = os.path.join(self.run_directory, 'system.sock')
        self.stop_event, self.ready = threading.Event(), threading.Event()

    def start(self, accept_peer, environment=None):
        environment = {'HOSEPIPE_WPA_CONTROL_DIRECTORY': os.path.join(self.directory, 'no-wpa')} \
            if environment is None else environment
        service = build_service(self.socket_path, environment)
        with mock.patch.object(system_daemon, 'LOOP_INTERVAL_SECONDS', 0.02):
            self.thread = threading.Thread(target=system_daemon.serve, daemon=True, args=(
                service, self.socket_path, self.stop_event, accept_peer, self.ready.set))
            self.thread.start()
        self.addCleanup(self.thread.join, WAIT_SECONDS)
        self.addCleanup(self.stop_event.set)
        self.assertTrue(self.ready.wait(WAIT_SECONDS))

    def ask(self, **body):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(WAIT_SECONDS)
            client.connect(self.socket_path)
            client.sendall(json.dumps(body).encode() + b'\n')
            return json.loads(client.makefile('rb').readline() or b'null')

    def test_starts_without_a_wifi_stick_wifi_is_unavailable_and_the_clock_works(self):
        self.start(lambda _connection: True)
        self.assertEqual(stat.S_IMODE(os.stat(self.socket_path).st_mode), 0o660)
        reply = self.ask(id='1', operation='wifi_status')
        self.assertEqual((reply['ok'], reply['error']['kind']), (False, 'unavailable'))
        reply = self.ask(id='2', operation='wifi_scan')
        self.assertEqual(reply['error']['kind'], 'unavailable')
        reply = self.ask(id='3', operation='clock_status')
        self.assertTrue(reply['ok'])
        self.assertTrue(reply['result']['now'].endswith('+00:00'))
        self.assertEqual(os.listdir(self.run_directory), ['system.sock'])  # no client socket left behind

    def test_a_refused_peer_gets_no_reply(self):
        self.start(lambda _connection: False)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(WAIT_SECONDS)
            client.connect(self.socket_path)
            try:
                client.sendall(json.dumps({'id': '1', 'operation': 'clock_status'}).encode() + b'\n')
            except (BrokenPipeError, ConnectionResetError):
                return  # the refusal closed the socket before the send: no reply, as intended
            try:
                self.assertEqual(client.recv(4096), b'')
            except ConnectionResetError:
                pass

    def test_the_interface_and_control_directory_come_from_the_environment(self):
        service = build_service(self.socket_path, {'HOSEPIPE_WIFI_INTERFACE': 'wlan1',
                                                   'HOSEPIPE_WPA_CONTROL_DIRECTORY': '/somewhere'})
        self.assertEqual(service._wifi._wpa._control_path, '/somewhere/wlan1')
        defaults = build_service(self.socket_path, {})
        self.assertEqual(defaults._wifi._wpa._control_path, '/run/wpa_supplicant/wlan0')
        self.assertEqual(defaults._wifi._wpa._own_directory, self.run_directory)

    def test_the_default_socket_path_is_the_protocols(self):
        self.assertEqual(system_protocol.SOCKET_PATH, '/run/hosepipe-system/system.sock')


if __name__ == '__main__':
    unittest.main()
