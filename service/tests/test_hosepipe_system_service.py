import json
import logging
import unittest

from hosepipe import mqtt_link
from hosepipe.clock_control import ClockError
from hosepipe.mqtt_settings_store import MqttSettingsError
from hosepipe.system_protocol import ClockStatus, ErrorKind, MqttSettings, WifiNetwork, WifiStatus
from hosepipe.system_service import SystemService
from hosepipe.wifi_control import WifiError
from hosepipe.wpa_socket import WpaError, WpaUnavailableError

PASSPHRASE = 'S3cret passphrase'


class FakeWifi:
    def __init__(self):
        self.calls, self.error = [], None

    def _do(self, name, *arguments):
        self.calls.append((name, *arguments))
        if self.error:
            raise self.error

    def status(self):
        self._do('status')
        return WifiStatus(True, 'Home', -58, '10.0.0.5')

    def scan(self):
        self._do('scan')
        return [WifiNetwork('Home', -40, True, False)]

    def connect(self, ssid, passphrase):
        self._do('connect', ssid, passphrase)

    def forget(self):
        self._do('forget')


class FakeClock:
    def __init__(self):
        self.calls, self.error = [], None

    def status(self):
        return ClockStatus('2026-12-11T14:30:05+00:00', False)

    def set(self, epoch_seconds):
        self.calls.append(epoch_seconds)
        if self.error:
            raise self.error


class FakeMqtt:
    def __init__(self):
        self.calls, self.error = [], None
        self.settings = MqttSettings(True, True, 'mqtts://ha.local:8883', 'bridge', True, False, None)

    def read_settings(self):
        self.calls.append('read_settings')
        return self.settings

    def read_status(self, settings):
        self.calls.append(('read_status', settings))
        return mqtt_link.LinkStatus(mqtt_link.LinkState.CONNECTED, settings.broker_url)

    def read_status_safely(self):
        return self.read_status(self.read_settings())

    def save_settings(self, *arguments):
        self.calls.append(('save_settings', *arguments))
        if self.error:
            raise self.error

    def restart_bridge(self):
        self.calls.append('restart_bridge')


def line(**body):
    return json.dumps(body).encode() + b'\n'


class SystemServiceTest(unittest.TestCase):
    def setUp(self):
        self.wifi, self.clock = FakeWifi(), FakeClock()
        self.now = 1000.0
        self.mqtt = FakeMqtt()
        self.service = SystemService(self.wifi, self.clock, lambda: self.now, self.mqtt)

    def ask(self, **body):
        self.now += 10.0  # long after any cooldown; the cooldown tests use ask_now
        return self.ask_now(**body)

    def ask_now(self, **body):
        raw = self.service.handle_line(line(**body))
        self.assertTrue(raw.endswith(b'\n'))
        return json.loads(raw)

    def test_each_operation_answers_its_result(self):
        self.assertEqual(self.ask(id='1', operation='wifi_status'), {'id': '1', 'ok': True, 'result': {
            'connected': True, 'ssid': 'Home', 'signal_dbm': -58, 'address': '10.0.0.5'}})
        self.assertEqual(self.ask(id='2', operation='wifi_scan')['result'],
                         {'networks': [{'ssid': 'Home', 'signal_dbm': -40, 'secured': True, 'known': False}]})
        self.assertEqual(self.ask(id='3', operation='wifi_connect', ssid='Home', passphrase=PASSPHRASE)['result'],
                         {'connected': True, 'ssid': 'Home'})
        self.assertEqual(self.ask(id='4', operation='wifi_forget')['result'], {})
        self.assertEqual(self.ask(id='5', operation='clock_status')['result'],
                         {'now': '2026-12-11T14:30:05+00:00', 'synchronised': False})
        self.assertEqual(self.ask(id='6', operation='set_clock', epoch_seconds=1800000000)['result'], {})
        self.assertEqual(self.wifi.calls[2], ('connect', 'Home', PASSPHRASE))
        self.assertEqual(self.clock.calls, [1800000000])

    def test_invalid_requests_are_answered_with_their_id_and_never_acted_on(self):
        reply = self.ask(id='9', operation='wifi_connect', ssid='Home', passphrase='short')
        self.assertEqual((reply['id'], reply['ok'], reply['error']['kind']), ('9', False, 'invalid'))
        self.assertEqual(self.ask(id='9', operation='set_clock', epoch_seconds=5)['error']['kind'], 'invalid')
        reply = json.loads(self.service.handle_line(b'garbage\n'))
        self.assertEqual((reply['id'], reply['error']['kind']), ('?', 'invalid'))
        self.assertEqual((self.wifi.calls, self.clock.calls), ([], []))

    def test_an_id_that_cannot_be_encoded_is_refused_and_nothing_is_executed(self):
        raw = self.service.handle_line(b'{"id":"\\ud800","operation":"set_clock","epoch_seconds":1800000000}\n')
        reply = json.loads(raw)
        self.assertEqual((reply['id'], reply['ok'], reply['error']['kind']), ('?', False, 'invalid'))
        self.assertEqual((self.wifi.calls, self.clock.calls), ([], []))

    def test_errors_map_to_their_kinds(self):
        cases = [(WifiError(ErrorKind.WRONG_PASSPHRASE, 'probably wrong'), 'wrong_passphrase'),
                 (WifiError(ErrorKind.NOT_FOUND, 'gone'), 'not_found'),
                 (WifiError(ErrorKind.TIMEOUT, 'slow'), 'timeout'),
                 (WpaUnavailableError('no socket'), 'unavailable'),
                 (WpaError('SCAN: broken'), 'failed'),
                 (RuntimeError('boom'), 'internal')]
        for error, kind in cases:
            with self.subTest(kind=kind):
                self.wifi.error = error
                with self.assertLogs(level=logging.ERROR) if kind == 'internal' else _NoLogs():
                    reply = self.ask(id='1', operation='wifi_scan')
                self.assertEqual((reply['ok'], reply['error']['kind']), (False, kind))
                self.assertNotIn('\n', reply['error']['message'])

    def test_clock_errors_map_to_their_kinds(self):
        self.clock.error = ClockError(ErrorKind.SYNCHRONISED, 'the network keeps the clock')
        reply = self.ask(id='1', operation='set_clock', epoch_seconds=1800000000)
        self.assertEqual(reply['error'], {'kind': 'synchronised', 'message': 'the network keeps the clock'})

    def test_the_clock_works_while_wifi_is_unavailable(self):
        self.wifi.error = WpaUnavailableError('no socket')
        self.assertEqual(self.ask(id='1', operation='wifi_status')['error']['kind'], 'unavailable')
        self.assertTrue(self.ask(id='2', operation='clock_status')['ok'])

    def test_no_reply_and_no_log_holds_the_passphrase(self):
        records = []
        handler = logging.Handler()
        handler.emit = records.append
        root = logging.getLogger()
        root.addHandler(handler)
        self.addCleanup(root.removeHandler, handler)
        self.addCleanup(setattr, root, 'level', root.level)
        root.setLevel(logging.DEBUG)
        for error in (None, RuntimeError('boom'), WifiError(ErrorKind.TIMEOUT, 'slow'), WpaError('SET_NETWORK: x')):
            self.wifi.error = error
            raw = self.service.handle_line(line(id='1', operation='wifi_connect', ssid='Home', passphrase=PASSPHRASE))
            self.assertNotIn(PASSPHRASE.encode(), raw)
        text = ' '.join(record.getMessage() + repr(record.exc_info) for record in records)
        self.assertNotIn(PASSPHRASE, text)

    def test_a_repeated_request_is_executed_again(self):
        self.ask(id='1', operation='set_clock', epoch_seconds=1800000000)
        self.ask(id='1', operation='set_clock', epoch_seconds=1800000000)
        self.assertEqual(self.clock.calls, [1800000000, 1800000000])

    def test_requests_are_serialised(self):
        import threading
        inside, overlaps = [], []

        class SlowWifi(FakeWifi):
            def status(inner):
                inside.append(1)
                overlaps.append(len(inside))
                threading.Event().wait(0.05)
                inside.pop()
                return WifiStatus(False, None, None, None)

        service = SystemService(SlowWifi(), self.clock, lambda: self.now)
        threads = [threading.Thread(target=service.handle_line, args=(line(id=str(n), operation='wifi_status'),))
                   for n in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(max(overlaps), 1)


    MQTT_SAVE = dict(operation='mqtt_save', enabled=True, broker_url='mqtts://ha.local', username='bridge',
                     password='pw-secret', pin_certificate=False, certificate_fingerprint=None)

    def test_mqtt_status_and_settings_are_answered_from_the_store(self):
        self.assertEqual(self.ask(id='1', operation='mqtt_status')['result'], {
            'state': 'connected', 'broker_url': 'mqtts://ha.local:8883', 'offered_fingerprint': None})
        self.assertEqual(self.ask(id='2', operation='mqtt_settings')['result'], {
            'configured': True, 'enabled': True, 'broker_url': 'mqtts://ha.local:8883', 'username': 'bridge',
            'has_password': True, 'pin_certificate': False, 'certificate_fingerprint': None})

    def test_mqtt_save_saves_then_restarts_the_bridge(self):
        reply = self.ask(id='1', **self.MQTT_SAVE)
        self.assertEqual((reply['ok'], reply['result']), (True, {}))
        self.assertEqual(self.mqtt.calls, [('save_settings', True, 'mqtts://ha.local', 'bridge', 'pw-secret', False, None),
                                           'restart_bridge'])

    def test_a_failed_save_does_not_restart_the_bridge_and_does_not_leak_the_password(self):
        self.mqtt.error = MqttSettingsError('cannot write the file')
        reply = self.ask(id='1', **self.MQTT_SAVE)
        self.assertEqual((reply['ok'], reply['error']['kind'], reply['error']['message']),
                         (False, 'failed', 'cannot write the file'))
        self.assertNotIn('restart_bridge', self.mqtt.calls)
        self.assertNotIn('pw-secret', json.dumps(reply))

    def test_an_invalid_mqtt_save_never_reaches_the_store(self):
        reply = self.ask(id='1', **{**self.MQTT_SAVE, 'broker_url': 'ha.local'})
        self.assertEqual(reply['error']['kind'], 'invalid')
        self.assertEqual(self.mqtt.calls, [])

    def test_mqtt_save_has_a_cooldown_but_reads_have_none(self):
        self.ask(id='1', **self.MQTT_SAVE)
        self.assertEqual(self.ask_now(id='2', **self.MQTT_SAVE)['error']['kind'], 'busy')
        self.assertTrue(self.ask_now(id='3', operation='mqtt_status')['ok'])


class CooldownTest(unittest.TestCase):
    def setUp(self):
        self.wifi, self.clock = FakeWifi(), FakeClock()
        self.now = 1000.0
        self.service = SystemService(self.wifi, self.clock, lambda: self.now)

    def perform(self, operation, **arguments):
        return json.loads(self.service.handle_line(line(id='1', operation=operation, **arguments)))

    def limited_operations(self):
        return [('wifi_connect', {'ssid': 'Home', 'passphrase': PASSPHRASE}, 3.0, self.wifi, 'connect'),
                ('wifi_forget', {}, 3.0, self.wifi, 'forget'),
                ('wifi_scan', {}, 2.0, self.wifi, 'scan')]

    def test_a_request_inside_the_cooldown_is_busy_and_does_nothing(self):
        for operation, arguments, cooldown, control, call in self.limited_operations():
            with self.subTest(operation):
                self.assertTrue(self.perform(operation, **arguments)['ok'])
                served = len(control.calls)
                self.now += cooldown - 0.01
                reply = self.perform(operation, **arguments)
                self.assertEqual((reply['ok'], reply['error']['kind']), (False, 'busy'))
                self.assertEqual(len(control.calls), served)
                self.now += 0.01
                self.assertTrue(self.perform(operation, **arguments)['ok'])
                self.assertEqual(len(control.calls), served + 1)
                self.now += 10.0

    def test_the_clock_has_a_short_cooldown(self):
        self.assertTrue(self.perform('set_clock', epoch_seconds=1800000000)['ok'])
        self.now += 0.19
        self.assertEqual(self.perform('set_clock', epoch_seconds=1800000001)['error']['kind'], 'busy')
        self.now += 0.01
        self.assertTrue(self.perform('set_clock', epoch_seconds=1800000002)['ok'])
        self.assertEqual(self.clock.calls, [1800000000, 1800000002])

    def test_the_cooldown_counts_from_the_end_of_the_request(self):
        def slow_scan():
            self.now += 5.0  # longer than the cooldown itself
            return []

        self.wifi.scan = slow_scan
        self.assertTrue(self.perform('wifi_scan')['ok'])
        self.now += 1.0
        self.assertEqual(self.perform('wifi_scan')['error']['kind'], 'busy')

    def test_a_failed_request_starts_the_cooldown_too(self):
        self.wifi.error = WifiError(ErrorKind.TIMEOUT, 'slow')
        self.assertEqual(self.perform('wifi_connect', ssid='Home', passphrase=PASSPHRASE)['error']['kind'], 'timeout')
        self.assertEqual(self.perform('wifi_connect', ssid='Home', passphrase=PASSPHRASE)['error']['kind'], 'busy')

    def test_each_operation_has_its_own_cooldown(self):
        self.assertTrue(self.perform('wifi_scan')['ok'])
        self.assertTrue(self.perform('wifi_forget')['ok'])
        self.assertTrue(self.perform('set_clock', epoch_seconds=1800000000)['ok'])

    def test_status_operations_are_never_limited(self):
        for _ in range(3):
            self.assertTrue(self.perform('wifi_status')['ok'])
            self.assertTrue(self.perform('clock_status')['ok'])

    def test_an_invalid_request_does_not_start_a_cooldown(self):
        self.assertEqual(self.perform('wifi_connect', ssid='Home', passphrase='short')['error']['kind'], 'invalid')
        self.assertTrue(self.perform('wifi_connect', ssid='Home', passphrase=PASSPHRASE)['ok'])


class _NoLogs:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


if __name__ == '__main__':
    unittest.main()
