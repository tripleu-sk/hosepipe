import contextlib
import json
import os
import socket
import ssl
import tempfile
import threading
import unittest
from unittest import mock

from hosepipe import mqtt_link, mqtt_tls
from hosepipe.mqtt_config import MqttConfig
from hosepipe.mqtt_link import LinkState, LinkStatus
from hosepipe.mqtt_tls import LinkReporter, LinkTracker, ProbeOutcome

FIXTURES = os.path.join(os.path.dirname(__file__), 'fixtures', 'mqtt_tls')
BROKER_CERTIFICATE = os.path.join(FIXTURES, 'broker.crt')
BROKER_KEY = os.path.join(FIXTURES, 'broker.privkey')
OTHER_CERTIFICATE = os.path.join(FIXTURES, 'other.crt')
LOCALHOST = '127.0.0.1'
TIMEOUT = 5.0


def _read(path: str) -> str:
    with open(path, encoding='ascii') as file:
        return file.read()


def _read_bytes(path: str) -> bytes:
    with open(path, 'rb') as file:
        return file.read()


@contextlib.contextmanager
def tls_server(certificate=BROKER_CERTIFICATE, key=BROKER_KEY):
    """A local TLS server that only completes handshakes; yields its port."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)
    listener = socket.socket()
    listener.bind((LOCALHOST, 0))
    listener.listen()
    listener.settimeout(0.2)
    stopping = threading.Event()

    def serve():
        while not stopping.is_set():
            try:
                connection, _ = listener.accept()
            except OSError:
                continue
            with connection:
                connection.settimeout(TIMEOUT)
                with contextlib.suppress(OSError):  # a client that rejects us ends the handshake with an error
                    context.wrap_socket(connection, server_side=True).close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield listener.getsockname()[1]
    finally:
        stopping.set()
        thread.join()
        listener.close()


def closed_port() -> int:
    with socket.socket() as probe_socket:
        probe_socket.bind((LOCALHOST, 0))
        return probe_socket.getsockname()[1]


class ContextTest(unittest.TestCase):
    def test_minimum_version_is_tls_1_2(self):
        self.assertEqual(ssl.TLSVersion.TLSv1_2, mqtt_tls.system_context().minimum_version)
        self.assertEqual(ssl.TLSVersion.TLSv1_2, mqtt_tls.pinned_context(BROKER_CERTIFICATE).minimum_version)

    def test_system_context_verifies_name_and_certificate(self):
        context = mqtt_tls.system_context()
        self.assertTrue(context.check_hostname)
        self.assertEqual(ssl.CERT_REQUIRED, context.verify_mode)
        with tls_server() as port:  # self-signed and not in the system store
            self.assertIs(ProbeOutcome.CERTIFICATE_REJECTED, mqtt_tls.probe(LOCALHOST, port, context, TIMEOUT))
            context.load_verify_locations(cafile=BROKER_CERTIFICATE)
            self.assertIs(ProbeOutcome.REACHABLE, mqtt_tls.probe(LOCALHOST, port, context, TIMEOUT))

    def test_pinned_context_accepts_only_the_pinned_certificate(self):
        context = mqtt_tls.pinned_context(BROKER_CERTIFICATE)
        self.assertFalse(context.check_hostname)
        self.assertEqual(ssl.CERT_REQUIRED, context.verify_mode)
        with tls_server() as port:
            self.assertIs(ProbeOutcome.REACHABLE, mqtt_tls.probe(LOCALHOST, port, context, TIMEOUT))
        with tls_server(OTHER_CERTIFICATE, os.path.join(FIXTURES, 'other.privkey')) as port:
            self.assertIs(ProbeOutcome.CERTIFICATE_REJECTED, mqtt_tls.probe(LOCALHOST, port, context, TIMEOUT))


class NetworkTest(unittest.TestCase):
    def test_fetch_returns_the_servers_certificate(self):
        with tls_server() as port:
            pem = mqtt_tls.fetch_offered_certificate(LOCALHOST, port, TIMEOUT)
        self.assertEqual(mqtt_link.pem_fingerprint(_read(BROKER_CERTIFICATE)), mqtt_link.pem_fingerprint(pem))

    def test_fetch_fails_for_a_closed_port(self):
        with self.assertRaises(OSError):
            mqtt_tls.fetch_offered_certificate(LOCALHOST, closed_port(), TIMEOUT)

    def test_probe_closed_port_is_unreachable(self):
        self.assertIs(ProbeOutcome.UNREACHABLE,
                      mqtt_tls.probe(LOCALHOST, closed_port(), mqtt_tls.system_context(), TIMEOUT))

    def test_probe_non_tls_server_is_unreachable(self):
        with socket.socket() as plain:
            plain.bind((LOCALHOST, 0))
            plain.listen()
            plain.settimeout(TIMEOUT)
            thread = threading.Thread(target=lambda: plain.accept()[0].close())
            thread.start()
            outcome = mqtt_tls.probe(LOCALHOST, plain.getsockname()[1], mqtt_tls.system_context(), TIMEOUT)
            thread.join()
        self.assertIs(ProbeOutcome.UNREACHABLE, outcome)


class PinConfirmedTest(unittest.TestCase):
    def test_matches_only_the_same_certificate(self):
        right = mqtt_link.pem_fingerprint(_read(BROKER_CERTIFICATE))
        wrong = mqtt_link.pem_fingerprint(_read(OTHER_CERTIFICATE))
        self.assertTrue(mqtt_tls.pin_confirmed(right, BROKER_CERTIFICATE))
        self.assertFalse(mqtt_tls.pin_confirmed(wrong, BROKER_CERTIFICATE))
        self.assertFalse(mqtt_tls.pin_confirmed(None, BROKER_CERTIFICATE))

    def test_missing_or_broken_file_is_not_confirmed(self):
        right = mqtt_link.pem_fingerprint(_read(BROKER_CERTIFICATE))
        with tempfile.TemporaryDirectory() as directory:
            self.assertFalse(mqtt_tls.pin_confirmed(right, os.path.join(directory, 'missing.pem')))
            broken = os.path.join(directory, 'broken.pem')
            with open(broken, 'w') as file:
                file.write('not a certificate')
            self.assertFalse(mqtt_tls.pin_confirmed(right, broken))


class FileWriteTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name

    def test_status_is_written_world_readable_without_leftovers(self):
        path = os.path.join(self.directory, 'status.json')
        status = LinkStatus(LinkState.CERTIFICATE_UNCONFIRMED, 'mqtts://b:8883', 'ab' * 32)
        self.assertTrue(mqtt_tls.write_status(status, path))
        self.assertEqual(mqtt_link.encode_status(status), _read_bytes(path))
        self.assertEqual(0o644, os.stat(path).st_mode & 0o777)
        self.assertEqual(['status.json'], os.listdir(self.directory))

    def test_status_replace_is_atomic(self):
        path = os.path.join(self.directory, 'status.json')
        mqtt_tls.write_status(LinkStatus(LinkState.CONNECTING), path)
        with mock.patch('os.replace', side_effect=OSError('boom')):
            with self.assertLogs('hosepipe.mqtt_tls', 'WARNING'):
                self.assertFalse(mqtt_tls.write_status(LinkStatus(LinkState.CONNECTED), path))
        self.assertEqual('connecting', json.loads(_read(path))['state'])  # the old file is intact
        self.assertEqual(['status.json'], os.listdir(self.directory))  # and the temporary file is gone

    def test_unwritable_directory_is_logged_not_raised(self):
        with self.assertLogs('hosepipe.mqtt_tls', 'WARNING'):
            self.assertFalse(mqtt_tls.write_status(LinkStatus(LinkState.CONNECTING),
                                                   os.path.join(self.directory, 'missing', 'status.json')))

    def test_offered_certificate_is_written(self):
        path = os.path.join(self.directory, 'offered.pem')
        pem = _read(BROKER_CERTIFICATE)
        self.assertTrue(mqtt_tls.write_offered_certificate(pem, path))
        self.assertEqual(pem, _read(path))
        self.assertEqual(0o644, os.stat(path).st_mode & 0o777)


class ReporterAndTrackerTest(unittest.TestCase):
    def setUp(self):
        self.written = []
        self.reporter = LinkReporter('mqtts://b:8883', lambda status: self.written.append(status) or True)

    def states(self):
        return [status.state for status in self.written]

    def test_reporter_writes_only_changes(self):
        for state in (LinkState.CONNECTING, LinkState.CONNECTING, LinkState.CONNECTED, LinkState.CONNECTING):
            self.reporter.report(state)
        self.assertEqual([LinkState.CONNECTING, LinkState.CONNECTED, LinkState.CONNECTING], self.states())
        self.assertEqual('mqtts://b:8883', self.written[0].broker_url)

    def test_reporter_retries_after_a_failed_write(self):
        attempts = []

        def write(status):
            attempts.append(status)
            return len(attempts) > 1  # the first write fails

        reporter = LinkReporter(None, write)
        reporter.report(LinkState.CONNECTING)
        reporter.report(LinkState.CONNECTING)
        reporter.report(LinkState.CONNECTING)
        self.assertEqual(2, len(attempts))

    def tracker(self, **config_values):
        config = MqttConfig(host=LOCALHOST, **config_values)
        context = mqtt_tls.system_context() if config.tls else None
        return LinkTracker(config, self.reporter, context)

    def test_login_refusal_and_other_refusals(self):
        tracker = self.tracker()
        for reason, expected in ((4, LinkState.LOGIN_REFUSED), (135, LinkState.LOGIN_REFUSED),
                                 (3, LinkState.UNREACHABLE), (None, LinkState.UNREACHABLE)):
            with self.subTest(reason=reason):
                self.written.clear()
                self.reporter._last = None
                tracker.refused(reason)
                self.assertEqual([expected], self.states())

    def test_disconnect_after_refusal_keeps_the_refusal(self):
        tracker = self.tracker()
        tracker.refused(4)
        tracker.disconnected()
        self.assertEqual([LinkState.LOGIN_REFUSED], self.states())
        tracker.connected()
        tracker.disconnected()
        self.assertEqual([LinkState.LOGIN_REFUSED, LinkState.CONNECTED, LinkState.CONNECTING], self.states())

    def test_connect_failure_with_rejected_certificate_without_pinning(self):
        with tls_server() as port:
            config = MqttConfig(host=LOCALHOST, port=port)
            LinkTracker(config, self.reporter, mqtt_tls.system_context()).connect_failed()
        self.assertEqual([LinkState.CERTIFICATE_INVALID], self.states())

    def test_connect_failure_with_closed_port_and_plain(self):
        self.tracker(port=closed_port()).connect_failed()
        self.tracker(port=1883, tls=False).connect_failed()
        self.assertEqual([LinkState.UNREACHABLE], self.states())  # the second report is no change

    def test_connect_failure_with_pinned_certificate_changed_offers_the_new_one(self):
        other_fingerprint = mqtt_link.pem_fingerprint(_read(OTHER_CERTIFICATE))
        configured = mqtt_link.pem_fingerprint(_read(BROKER_CERTIFICATE))
        with tls_server(OTHER_CERTIFICATE, os.path.join(FIXTURES, 'other.privkey')) as port, \
                mock.patch.object(mqtt_tls, 'write_offered_certificate') as write_offered:
            config = MqttConfig(host=LOCALHOST, port=port, pin_certificate=True, certificate_fingerprint=configured)
            LinkTracker(config, self.reporter, mqtt_tls.pinned_context(BROKER_CERTIFICATE)).connect_failed()
        self.assertEqual(other_fingerprint, mqtt_link.pem_fingerprint(write_offered.call_args.args[0]))
        self.assertEqual([LinkStatus(LinkState.CERTIFICATE_CHANGED, 'mqtts://b:8883', other_fingerprint)],
                         self.written)


if __name__ == '__main__':
    unittest.main()
