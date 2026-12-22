import json
import unittest

from hosepipe import system_protocol
from hosepipe.system_protocol import (ErrorKind, InvalidRequestError, Operation, Reply, Request, decode_reply,
                                      decode_request, encode_reply, encode_request, failure)

PASSPHRASE = 'correct horse'


def line(**body):
    return json.dumps(body).encode() + b'\n'


def connect_line(**overrides):
    body = {'id': 'r1', 'operation': 'wifi_connect', 'ssid': 'Home', 'passphrase': PASSPHRASE}
    body.update(overrides)
    return line(**body)


class DecodeRequestTest(unittest.TestCase):
    def assert_invalid(self, raw, expected_id):
        with self.assertRaises(InvalidRequestError) as caught:
            decode_request(raw)
        self.assertEqual(caught.exception.request_id, expected_id)
        self.assertNotIn(PASSPHRASE, str(caught.exception))

    def test_unreadable_lines_get_the_placeholder_id(self):
        for raw in (b'not json\n', b'[]\n', b'\xff\n', line(operation='wifi_status'), line(id='', operation='x'),
                    line(id='x' * 65, operation='wifi_status'), b'{"id":"a"' + b' ' * 20000 + b'}\n'):
            with self.subTest(raw=raw[:30]):
                self.assert_invalid(raw, system_protocol.UNREADABLE_REQUEST_ID)

    def test_a_readable_id_is_kept_in_the_error(self):
        self.assert_invalid(line(id='r9', operation='reboot'), 'r9')
        self.assert_invalid(line(id='r9'), 'r9')
        self.assert_invalid(line(id='r9', operation=7), 'r9')

    def test_unknown_keys_are_refused_for_every_operation(self):
        self.assert_invalid(line(id='r9', operation='wifi_status', extra=1), 'r9')
        self.assert_invalid(connect_line(extra=1), 'r1')
        self.assert_invalid(line(id='r9', operation='wifi_status', ssid='Home'), 'r9')
        self.assert_invalid(line(id='r9', operation='set_clock', epoch_seconds=1800000000, passphrase=None), 'r9')

    def test_missing_arguments_are_refused(self):
        self.assert_invalid(line(id='r1', operation='wifi_connect', ssid='Home'), 'r1')
        self.assert_invalid(line(id='r1', operation='wifi_connect', passphrase=PASSPHRASE), 'r1')
        self.assert_invalid(line(id='r1', operation='set_clock'), 'r1')

    def test_ssid_is_counted_in_bytes_and_has_no_control_characters(self):
        for bad in ('', 'a' * 33, 'é' * 17, '\U0001F4F6' * 9, 'a\nb', 'a\x00b', 'a\x7fb', 5, None, ['a'], 'a\ud800'):
            with self.subTest(ssid=bad):
                self.assert_invalid(connect_line(ssid=bad), 'r1')
        for good in ('a', 'a' * 32, 'é' * 16, '\U0001F4F6' * 8, 'say "hi"', 'sp ace'):
            with self.subTest(ssid=good):
                self.assertEqual(decode_request(connect_line(ssid=good)).ssid, good)

    def test_passphrase_must_be_8_to_63_printable_ascii_or_null(self):
        for bad in ('short', 'x' * 64, 'tab\there!', 'new\nline!!', 'café café', 'del\x7f_char', 12345678, True, ['x'] * 8):
            with self.subTest(passphrase=bad):
                self.assert_invalid(connect_line(passphrase=bad), 'r1')
        for good in ('x' * 8, 'x' * 63, 'with "quotes" and \\ slash', ' ' * 7 + '~', None):
            with self.subTest(passphrase=good):
                self.assertEqual(decode_request(connect_line(passphrase=good)).passphrase, good)

    def test_epoch_seconds_bounds_and_types(self):
        low, high = system_protocol.MIN_EPOCH_SECONDS, system_protocol.MAX_EPOCH_SECONDS
        self.assertEqual((low, high), (1767225600, 4102444800))
        for bad in (low - 1, high + 1, 0, -1, True, False, 1.5e9 + 0.5, '1800000000', None):
            with self.subTest(epoch=bad):
                self.assert_invalid(line(id='r1', operation='set_clock', epoch_seconds=bad), 'r1')
        for good in (low, high, 1800000000):
            self.assertEqual(decode_request(line(id='r1', operation='set_clock', epoch_seconds=good)).epoch_seconds, good)

    def test_every_operation_decodes(self):
        for operation in ('wifi_status', 'wifi_scan', 'wifi_forget', 'clock_status'):
            self.assertEqual(decode_request(line(id='r1', operation=operation)),
                             Request('r1', Operation(operation)))

    def test_the_passphrase_is_not_in_the_repr(self):
        self.assertNotIn(PASSPHRASE, repr(decode_request(connect_line())))


class EncodeRequestTest(unittest.TestCase):
    def test_round_trip(self):
        for request in (Request('a', Operation.WIFI_CONNECT, 'Home', PASSPHRASE), Request('a', Operation.WIFI_CONNECT, 'Home', None),
                        Request('a', Operation.SET_CLOCK, epoch_seconds=1800000000), Request('a', Operation.WIFI_SCAN)):
            self.assertEqual(decode_request(encode_request(request)), request)

    def test_an_invalid_request_is_not_encoded(self):
        with self.assertRaises(InvalidRequestError):
            encode_request(Request('a', Operation.WIFI_CONNECT, 'Home', 'short'))


class ReplyTest(unittest.TestCase):
    def test_round_trip_ok_and_failure(self):
        ok = Reply('r1', True, {'networks': []})
        self.assertEqual(decode_reply(encode_reply(ok)), ok)
        bad = failure('r1', ErrorKind.NOT_FOUND, 'gone')
        self.assertEqual(decode_reply(encode_reply(bad)), bad)

    def test_malformed_replies_are_refused(self):
        for body in ({'id': 'r', 'ok': 1, 'result': {}}, {'id': 'r', 'ok': True}, {'id': 'r', 'ok': True, 'result': []},
                     {'id': 'r', 'ok': False}, {'id': 'r', 'ok': False, 'error': {'kind': 'bogus', 'message': 'x'}},
                     {'id': 'r', 'ok': False, 'error': {'kind': 'failed'}}, {'ok': True, 'result': {}}):
            with self.subTest(body=body):
                with self.assertRaises(system_protocol.ProtocolError):
                    decode_reply(line(**body))

    def test_result_decoders(self):
        status = system_protocol.wifi_status_from({'connected': True, 'ssid': 'a', 'signal_dbm': -50, 'address': '1.2.3.4'})
        self.assertEqual((status.ssid, status.signal_dbm), ('a', -50))
        for bad in ({'connected': 1}, {'connected': True, 'ssid': 5}, {'connected': True, 'signal_dbm': True}):
            with self.assertRaises(system_protocol.ProtocolError):
                system_protocol.wifi_status_from(bad)
        with self.assertRaises(system_protocol.ProtocolError):
            system_protocol.wifi_networks_from({'networks': [{'ssid': 'a'}]})
        many = {'networks': [{'ssid': f'n{number}', 'signal_dbm': -40, 'secured': True, 'known': False}
                             for number in range(45)]}
        self.assertEqual(len(system_protocol.wifi_networks_from(many)), system_protocol.MAX_SCAN_NETWORKS)
        with self.assertRaises(system_protocol.ProtocolError):
            system_protocol.clock_status_from({'now': 5, 'synchronised': True})


if __name__ == '__main__':
    unittest.main()
