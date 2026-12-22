import unittest

from hosepipe.api_protocol import (
    MAX_LINE_BYTES, ApiReply, ApiRequest, ErrorKind, LineTooLongError, Operation, ProtocolError,
    decode_reply, decode_request, encode_reply, encode_request,
)


class ApiProtocolTest(unittest.TestCase):
    def test_requests_round_trip_as_single_lines(self):
        for request in (ApiRequest('a', Operation.STATUS), ApiRequest('b', Operation.START_ZONE, {'zone': 7, 'seconds': 600}),
                        ApiRequest('c', Operation.SAVE_ZONE, {'zone': {'id': 3, 'name': 'Záhon\npri terase'}})):
            with self.subTest(request.operation):
                line = encode_request(request)
                self.assertEqual(line.count(b'\n'), 1)
                self.assertEqual(decode_request(line), request)

    def test_missing_args_mean_no_arguments(self):
        self.assertEqual(decode_request(b'{"id":"a","op":"stop"}\n'), ApiRequest('a', Operation.STOP, {}))

    def test_replies_round_trip(self):
        for reply in (ApiReply('a', True, {'zones': [1, 2]}), ApiReply('b', True, None),
                      ApiReply('c', False, None, ErrorKind.VALIDATION, 'minutes must be 1..60')):
            with self.subTest(reply.ok):
                self.assertEqual(decode_reply(encode_reply(reply)), reply)

    def test_every_error_kind_round_trips(self):
        for kind in ErrorKind:
            with self.subTest(kind):
                self.assertIs(decode_reply(encode_reply(ApiReply('a', False, None, kind, 'x'))).error_kind, kind)

    def test_a_failure_without_a_kind_is_reported_as_internal(self):
        self.assertIs(decode_reply(encode_reply(ApiReply('a', False, error_message='boom'))).error_kind, ErrorKind.INTERNAL)

    def test_invalid_requests_are_rejected(self):
        cases = {'not json': b'status\n', 'not an object': b'[]\n', 'not utf-8': b'\xff\n', 'missing id': b'{"op":"status"}\n',
                 'long id': b'{"id":"' + b'x' * 65 + b'","op":"status"}\n', 'unknown op': b'{"id":"a","op":"flood"}\n',
                 'args not an object': b'{"id":"a","op":"stop","args":[1]}\n',
                 'too long': b'{"id":"a","op":"status","args":{"pad":"' + b'x' * MAX_LINE_BYTES + b'"}}\n'}
        for label, line in cases.items():
            with self.subTest(label):
                with self.assertRaises(ProtocolError):
                    decode_request(line)

    def test_invalid_replies_are_rejected(self):
        cases = {'ok not boolean': b'{"id":"a","ok":1}\n', 'error missing': b'{"id":"a","ok":false}\n',
                 'unknown kind': b'{"id":"a","ok":false,"error":{"kind":"weird","message":"x"}}\n',
                 'message not text': b'{"id":"a","ok":false,"error":{"kind":"valve","message":null}}\n'}
        for label, line in cases.items():
            with self.subTest(label):
                with self.assertRaises(ProtocolError):
                    decode_reply(line)

    def test_a_line_too_long_is_its_own_protocol_error(self):
        with self.assertRaises(LineTooLongError):
            encode_reply(ApiReply('a', True, 'x' * MAX_LINE_BYTES))
        with self.assertRaises(LineTooLongError):
            decode_request(b'{"id":"a","op":"status","args":{"pad":"' + b'x' * MAX_LINE_BYTES + b'"}}\n')

    def test_values_that_are_not_json_cannot_be_sent(self):
        for label, result in (('not a number', float('nan')), ('an object', object()), ('too large', 'x' * MAX_LINE_BYTES)):
            with self.subTest(label):
                with self.assertRaises(ProtocolError):
                    encode_reply(ApiReply('a', True, result))


if __name__ == '__main__':
    unittest.main()
