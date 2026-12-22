import unittest

from hosepipe.contract import ValveState
from hosepipe.valve_protocol import (
    MAX_LINE_BYTES, Operation, ProtocolError, ValveReply, ValveRequest,
    decode_reply, decode_request, encode_reply, encode_request,
)


class ValveProtocolTest(unittest.TestCase):
    def test_requests_round_trip_as_single_lines(self):
        for request in (ValveRequest('a1', Operation.OPEN, 7, 600), ValveRequest('a2', Operation.CLOSE),
                        ValveRequest('a3', Operation.STATE)):
            with self.subTest(request.operation):
                line = encode_request(request)
                self.assertEqual(line.count(b'\n'), 1)
                self.assertTrue(line.endswith(b'\n'))
                self.assertEqual(decode_request(line), request)

    def test_replies_round_trip(self):
        for reply in (ValveReply('a1', True, '', ValveState(7, 599)), ValveReply('a2', False, 'zone 13 is not allowed')):
            with self.subTest(reply.ok):
                self.assertEqual(decode_reply(encode_reply(reply)), reply)

    def test_invalid_requests_are_rejected(self):
        cases = {
            'not json': b'open 1\n', 'not an object': b'[1]\n', 'not utf-8': b'\xff\n', 'missing id': b'{"op":"state"}\n',
            'empty id': b'{"id":"","op":"state"}\n', 'long id': b'{"id":"' + b'x' * 65 + b'","op":"state"}\n',
            'unknown op': b'{"id":"a","op":"flood"}\n', 'zone 0': b'{"id":"a","op":"open","zone":0,"seconds":5}\n',
            'zone 13': b'{"id":"a","op":"open","zone":13,"seconds":5}\n', 'bool zone': b'{"id":"a","op":"open","zone":true,"seconds":5}\n',
            'zero seconds': b'{"id":"a","op":"open","zone":1,"seconds":0}\n', 'float seconds': b'{"id":"a","op":"open","zone":1,"seconds":1.5}\n',
            'missing seconds': b'{"id":"a","op":"open","zone":1}\n', 'too long': b'{"id":"a","op":"state","pad":"' + b'x' * MAX_LINE_BYTES + b'"}\n',
        }
        for label, line in cases.items():
            with self.subTest(label):
                with self.assertRaises(ProtocolError):
                    decode_request(line)

    def test_invalid_replies_are_rejected(self):
        cases = {
            'ok not bool': b'{"id":"a","ok":1,"error":"","zone":0,"remaining":0}\n',
            'error not text': b'{"id":"a","ok":true,"error":null,"zone":0,"remaining":0}\n',
            'zone 13': b'{"id":"a","ok":true,"error":"","zone":13,"remaining":0}\n',
            'negative remaining': b'{"id":"a","ok":true,"error":"","zone":1,"remaining":-1}\n',
        }
        for label, line in cases.items():
            with self.subTest(label):
                with self.assertRaises(ProtocolError):
                    decode_reply(line)

    def test_an_oversized_reply_cannot_be_encoded(self):
        with self.assertRaises(ProtocolError):
            encode_reply(ValveReply('a', False, 'x' * MAX_LINE_BYTES))


if __name__ == '__main__':
    unittest.main()
