import os
import socket
import tempfile
import unittest

from hosepipe.systemd_notify import notify_systemd


class NotifySystemdTest(unittest.TestCase):
    def test_does_nothing_without_socket_variable(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'notify')
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as receiver:
                receiver.bind(path)
                receiver.setblocking(False)
                notify_systemd('READY=1', {})
                with self.assertRaises(BlockingIOError):
                    receiver.recv(64)

    def test_sends_datagram_to_notify_socket(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'notify')
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as receiver:
                receiver.bind(path)
                notify_systemd('WATCHDOG=1', {'NOTIFY_SOCKET': path})
                self.assertEqual(receiver.recv(64), b'WATCHDOG=1')

    def test_an_unreachable_socket_raises(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(OSError):
                notify_systemd('READY=1', {'NOTIFY_SOCKET': os.path.join(directory, 'missing')})


if __name__ == '__main__':
    unittest.main()
