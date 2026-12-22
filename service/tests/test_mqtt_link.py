import tomllib
import unittest

from hosepipe import mqtt_link, system_protocol
from hosepipe.line_protocol import ProtocolError
from hosepipe.mqtt_link import BrokerAddress, BrokerUrlError, LinkState, LinkStatus
from hosepipe.system_protocol import InvalidRequestError, Operation, Request

FINGERPRINT = 'ab' * 32


class BrokerUrlTest(unittest.TestCase):
    def test_a_full_address_keeps_its_parts(self):
        self.assertEqual(mqtt_link.parse_broker_url('mqtts://ha.example.org:8884'),
                         BrokerAddress(tls=True, host='ha.example.org', port=8884))

    def test_a_missing_port_is_the_schemes_standard_one(self):
        self.assertEqual(mqtt_link.parse_broker_url('mqtt://192.168.1.5').port, 1883)
        self.assertEqual(mqtt_link.parse_broker_url('mqtts://192.168.1.5').port, 8883)

    def test_spaces_around_and_the_schemes_case_are_ignored(self):
        self.assertEqual(mqtt_link.parse_broker_url('  MQTTS://Broker/ ').url, 'mqtts://broker:8883')

    def test_an_ipv6_address_is_written_in_brackets(self):
        self.assertEqual(mqtt_link.parse_broker_url('mqtt://[fd00::1]:1884').url, 'mqtt://[fd00::1]:1884')

    def test_anything_else_is_refused(self):
        for text in ('', 'ha.local', 'http://ha.local', 'mqtts://user:secret@ha.local', 'mqtts://ha.local/x',
                     'mqtts://ha.local?x=1', 'mqtts://ha.local:0', 'mqtts://ha.local:70000', 'mqtts://:8883',
                     'mqtts://ha local', 'mqtts://ha.local:port', 'mqtts://' + 'a' * 300, None):
            with self.subTest(text=text), self.assertRaises(BrokerUrlError):
                mqtt_link.parse_broker_url(text)

    def test_a_refusal_does_not_echo_a_login_written_into_the_address(self):
        with self.assertRaises(BrokerUrlError) as caught:
            mqtt_link.parse_broker_url('mqtts://user:secret@ha.local')
        self.assertNotIn('secret', str(caught.exception))


class FingerprintTest(unittest.TestCase):
    def test_colons_spaces_and_case_are_normalised(self):
        written = ':'.join(FINGERPRINT.upper()[index:index + 2] for index in range(0, 64, 2))
        self.assertEqual(mqtt_link.normalise_fingerprint(written), FINGERPRINT)

    def test_a_wrong_length_or_digit_is_refused(self):
        for text in ('ab' * 31, 'zz' * 32, ''):
            with self.subTest(text=text), self.assertRaises(ValueError):
                mqtt_link.normalise_fingerprint(text)

    def test_groups_of_four_for_the_display(self):
        self.assertEqual(mqtt_link.fingerprint_groups(FINGERPRINT)[:14], 'abab abab abab')

    def test_the_fingerprint_of_a_certificate_is_its_sha256(self):
        self.assertEqual(mqtt_link.certificate_fingerprint(b''),
                         'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855')


class StatusTest(unittest.TestCase):
    def test_round_trip(self):
        status = LinkStatus(LinkState.CERTIFICATE_CHANGED, 'mqtts://ha.local:8883', FINGERPRINT)
        self.assertEqual(mqtt_link.decode_status(mqtt_link.encode_status(status)), status)

    def test_garbage_is_refused(self):
        for data in (b'', b'[]', b'{"state": "dancing"}', b'{"state": "connected", "broker_url": 5}',
                     b'{"state": "connected", "offered_fingerprint": "x"}', b'x' * 5000,
                     b'{"state": "connected", "broker_url": "Look here! Call 555-0100"}'):
            with self.subTest(data=data[:40]), self.assertRaises(ValueError):
                mqtt_link.decode_status(data)


class RenderTomlTest(unittest.TestCase):
    def test_tomllib_reads_back_what_was_written(self):
        values = {'enabled': True, 'broker_url': 'mqtts://ha.local:8883', 'username': 'u "x" \\ y',
                  'password': 'päss\nword', 'default_zone_minutes': 10}
        self.assertEqual(tomllib.loads(mqtt_link.render_toml(values)), values)

    def test_other_values_and_odd_keys_are_refused(self):
        for values in ({'a': 1.5}, {'a': None}, {'a b': 'x'}, {'': 'x'}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                mqtt_link.render_toml(values)


def save_request(**changes):
    values = dict(enabled=True, broker_url='mqtts://ha.local:8883', username='hosepipe', password='secret',
                  pin_certificate=False, certificate_fingerprint=None)
    values.update(changes)
    return Request('7', Operation.MQTT_SAVE, **values)


class ProtocolTest(unittest.TestCase):
    def test_save_round_trip(self):
        request = save_request(pin_certificate=True, certificate_fingerprint=FINGERPRINT, password=None)
        self.assertEqual(system_protocol.decode_request(system_protocol.encode_request(request)), request)

    def test_the_password_is_not_in_the_repr(self):
        self.assertNotIn('secret', repr(save_request()))

    def test_invalid_saves_are_refused_without_echoing_the_password(self):
        for changes in (dict(broker_url='ha.local'), dict(username=None), dict(username='', password='secret'),
                        dict(password='a\nb'), dict(enabled='yes'), dict(pin_certificate=True,
                        broker_url='mqtt://ha.local'), dict(certificate_fingerprint=FINGERPRINT),
                        dict(pin_certificate=True, certificate_fingerprint=FINGERPRINT.upper())):
            with self.subTest(changes=changes), self.assertRaises(InvalidRequestError) as caught:
                system_protocol.validate(save_request(**changes))
            self.assertNotIn('secret', str(caught.exception))

    def test_mqtt_arguments_are_refused_on_other_operations(self):
        with self.assertRaises(InvalidRequestError):
            system_protocol.validate(Request('1', Operation.MQTT_STATUS, broker_url='mqtts://ha.local'))

    def test_status_result_round_trip(self):
        status = LinkStatus(LinkState.CERTIFICATE_UNCONFIRMED, 'mqtts://ha.local:8883', FINGERPRINT)
        self.assertEqual(system_protocol.mqtt_status_from(system_protocol.mqtt_status_result(status)), status)

    def test_settings_result_round_trip(self):
        settings = system_protocol.MqttSettings(True, True, 'mqtts://ha.local:8883', 'hosepipe', True, True,
                                                FINGERPRINT)
        self.assertEqual(system_protocol.mqtt_settings_from(system_protocol.mqtt_settings_result(settings)), settings)

    def test_a_bad_status_result_is_a_protocol_error(self):
        with self.assertRaises(ProtocolError):
            system_protocol.mqtt_status_from({'state': 'dancing'})


if __name__ == '__main__':
    unittest.main()
