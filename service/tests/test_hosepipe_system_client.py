import itertools
import os
import shutil
import tempfile
import threading
import unittest

from hosepipe import line_server, system_protocol
from hosepipe.mqtt_link import LinkState, LinkStatus
from hosepipe.system_client import SystemClient, SystemHelperError, SystemHelperUnavailableError
from hosepipe.system_protocol import ClockStatus, ErrorKind, MqttSettings, WifiNetwork, WifiStatus
from hosepipe.system_service import SystemService
from hosepipe.wifi_control import WifiError

WAIT_SECONDS = 5.0


class FakeWifi:
    def __init__(self):
        self.connected_with, self.error = [], None

    def status(self):
        return WifiStatus(True, 'Home', -58, '10.0.0.5')

    def scan(self):
        return [WifiNetwork('Home', -40, True, True), WifiNetwork('Open', -70, False, False)]

    def connect(self, ssid, passphrase):
        if self.error:
            raise self.error
        self.connected_with.append((ssid, passphrase))

    def forget(self):
        pass


class FakeClock:
    def __init__(self):
        self.set_to = []

    def status(self):
        return ClockStatus('2026-12-11T14:30:05+00:00', True)

    def set(self, epoch_seconds):
        self.set_to.append(epoch_seconds)


class ServedHelperTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp(prefix='hp')
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.socket_path = os.path.join(self.directory, 's.sock')
        self.wifi, self.clock = FakeWifi(), FakeClock()
        self.stop_event, ready = threading.Event(), threading.Event()
        thread = threading.Thread(target=line_server.serve, daemon=True, args=(
            SystemService(self.wifi, self.clock, itertools.count(0.0, 10.0).__next__), self.socket_path, self.stop_event, system_protocol.MAX_LINE_BYTES),
            kwargs={'on_ready': ready.set, 'tick_interval_seconds': 0.02})
        thread.start()
        self.addCleanup(thread.join, WAIT_SECONDS)
        self.addCleanup(self.stop_event.set)
        self.assertTrue(ready.wait(WAIT_SECONDS))
        self.client = SystemClient(self.socket_path)
        self.addCleanup(self.client.close)

    def test_the_six_operations(self):
        self.assertEqual(self.client.wifi_status(), WifiStatus(True, 'Home', -58, '10.0.0.5'))
        self.assertEqual(self.client.wifi_scan(), [WifiNetwork('Home', -40, True, True), WifiNetwork('Open', -70, False, False)])
        self.client.wifi_connect('Home', 'passphrase1')
        self.client.wifi_connect('Open', None)
        self.client.wifi_forget()
        self.assertEqual(self.client.clock_status(), ClockStatus('2026-12-11T14:30:05+00:00', True))
        self.client.set_clock(1800000000)
        self.assertEqual(self.wifi.connected_with, [('Home', 'passphrase1'), ('Open', None)])
        self.assertEqual(self.clock.set_to, [1800000000])

    def test_a_failure_carries_its_kind_and_message(self):
        self.wifi.error = WifiError(ErrorKind.WRONG_PASSPHRASE, 'could not connect: probably the passphrase is wrong')
        with self.assertRaises(SystemHelperError) as caught:
            self.client.wifi_connect('Home', 'passphrase1')
        self.assertEqual(caught.exception.kind, ErrorKind.WRONG_PASSPHRASE)
        self.assertIn('probably', str(caught.exception))
        self.assertNotIsInstance(caught.exception, SystemHelperUnavailableError)
        self.assertEqual(self.client.wifi_status().ssid, 'Home')  # the connection is still good

    def test_invalid_arguments_are_refused_before_anything_is_sent(self):
        for call in (lambda: self.client.wifi_connect('Home', 'short'), lambda: self.client.wifi_connect('', None),
                     lambda: self.client.set_clock(5), lambda: self.client.set_clock(True)):
            with self.assertRaises(SystemHelperError) as caught:
                call()
            self.assertEqual(caught.exception.kind, ErrorKind.INVALID)
        self.assertEqual((self.wifi.connected_with, self.clock.set_to), ([], []))

    def test_the_calls_have_their_own_timeouts(self):
        self.assertEqual(self.client._slow._timeout_seconds, 30.0)
        self.assertEqual(self.client._fast._timeout_seconds, 5.0)


class UnreachableHelperTest(unittest.TestCase):
    def test_no_socket_is_unavailable_with_the_unavailable_kind(self):
        client = SystemClient('/nonexistent/system.sock')
        with self.assertRaises(SystemHelperUnavailableError) as caught:
            client.wifi_status()
        self.assertEqual(caught.exception.kind, ErrorKind.UNAVAILABLE)
        self.assertIsInstance(caught.exception, SystemHelperError)


class UnreadableReplyTest(unittest.TestCase):
    def serve_once(self, reply_for):
        directory = tempfile.mkdtemp(prefix='hp')
        self.addCleanup(shutil.rmtree, directory, True)
        path = os.path.join(directory, 's.sock')
        stop_event, ready = threading.Event(), threading.Event()

        class Handler:
            def handle_line(self, line):
                return reply_for(line)

        thread = threading.Thread(target=line_server.serve, daemon=True, args=(Handler(), path, stop_event, 4096),
                                  kwargs={'on_ready': ready.set, 'tick_interval_seconds': 0.02})
        thread.start()
        self.addCleanup(thread.join, WAIT_SECONDS)
        self.addCleanup(stop_event.set)
        self.assertTrue(ready.wait(WAIT_SECONDS))
        client = SystemClient(path)
        self.addCleanup(client.close)
        return client

    def test_garbage_and_wrong_shapes_are_unavailable(self):
        import json
        for reply in (b'nonsense\n', b'{"id":"x","ok":true,"result":{"connected":"yes"}}\n'):
            with self.subTest(reply=reply):
                def reply_for(line, reply=reply):
                    request_id = json.loads(line)['id']
                    return reply.replace(b'"x"', json.dumps(request_id).encode())
                with self.assertRaises(SystemHelperUnavailableError):
                    self.serve_once(reply_for).wifi_status()

    def test_a_reply_for_another_request_is_refused(self):
        client = self.serve_once(lambda line: system_protocol.encode_reply(system_protocol.Reply('other', True)))
        with self.assertRaises(SystemHelperUnavailableError):
            client.wifi_forget()


FINGERPRINT = 'ab' * 32
SETTINGS = MqttSettings(True, True, 'mqtts://homeassistant.local:8883', 'garden', True, True, FINGERPRINT)


class MqttHelper:
    """Answers the three Home Assistant operations and keeps what it was asked."""

    def __init__(self):
        self.requests = []
        self.error = None

    def handle_line(self, line):
        request = system_protocol.decode_request(line)
        self.requests.append(request)
        if self.error is not None:
            return system_protocol.encode_reply(system_protocol.Reply(
                request.request_id, False, error_kind=self.error[0], message=self.error[1]))
        if request.operation is system_protocol.Operation.MQTT_STATUS:
            result = system_protocol.mqtt_status_result(LinkStatus(LinkState.CERTIFICATE_UNCONFIRMED, None, FINGERPRINT))
        elif request.operation is system_protocol.Operation.MQTT_SETTINGS:
            result = system_protocol.mqtt_settings_result(SETTINGS)
        else:
            result = {}
        return system_protocol.encode_reply(system_protocol.Reply(request.request_id, True, result))


class HomeAssistantOperationsTest(unittest.TestCase):
    serve_once = UnreadableReplyTest.serve_once

    def setUp(self):
        self.helper = MqttHelper()
        self.client = self.serve_once(self.helper.handle_line)

    def test_status_and_settings_are_decoded(self):
        self.assertEqual(self.client.mqtt_status(), LinkStatus(LinkState.CERTIFICATE_UNCONFIRMED, None, FINGERPRINT))
        self.assertEqual(self.client.mqtt_settings(), SETTINGS)

    def test_save_sends_every_argument_and_a_kept_password_as_null(self):
        self.client.save_mqtt(True, 'mqtts://broker:8883', 'garden', 's3cret', True, FINGERPRINT)
        self.client.save_mqtt(False, 'mqtt://broker:1883', 'garden', None, False, None)
        first, second = self.helper.requests
        self.assertEqual((first.enabled, first.broker_url, first.username, first.password, first.pin_certificate,
                          first.certificate_fingerprint), (True, 'mqtts://broker:8883', 'garden', 's3cret', True,
                                                           FINGERPRINT))
        self.assertEqual((second.enabled, second.password, second.pin_certificate, second.certificate_fingerprint),
                         (False, None, False, None))

    def test_save_is_refused_before_sending_when_an_argument_is_invalid_and_the_password_is_not_in_the_message(self):
        with self.assertRaises(SystemHelperError) as caught:
            self.client.save_mqtt(True, 'not a url', 'garden', 'topsecret', False, None)
        self.assertEqual(caught.exception.kind, ErrorKind.INVALID)
        self.assertNotIn('topsecret', str(caught.exception))
        self.assertEqual(self.helper.requests, [])

    def test_a_refusal_carries_its_kind_and_no_password(self):
        self.helper.error = (ErrorKind.FAILED, 'could not write the settings')
        with self.assertRaises(SystemHelperError) as caught:
            self.client.save_mqtt(True, 'mqtts://broker:8883', 'garden', 'topsecret', False, None)
        self.assertEqual(caught.exception.kind, ErrorKind.FAILED)
        self.assertNotIn('topsecret', str(caught.exception))
        self.assertNotIn('topsecret', repr(self.helper.requests[0]))

    def test_the_helper_that_is_not_there_is_unavailable(self):
        client = SystemClient('/nonexistent/system.sock')
        for call in (client.mqtt_status, client.mqtt_settings,
                     lambda: client.save_mqtt(True, 'mqtts://broker:8883', '', None, False, None)):
            with self.assertRaises(SystemHelperUnavailableError):
                call()

    def test_a_malformed_status_is_unavailable(self):
        self.helper.handle_line = lambda line: system_protocol.encode_reply(system_protocol.Reply(
            system_protocol.decode_request(line).request_id, True, {'state': 'nonsense'}))
        client = self.serve_once(self.helper.handle_line)
        with self.assertRaises(SystemHelperUnavailableError):
            client.mqtt_status()


if __name__ == '__main__':
    unittest.main()
