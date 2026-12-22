import unittest

from hosepipe import api_client, api_protocol
from hosepipe.contract import ValidationError
from hosepipe.line_protocol import ProtocolError, is_valid_request_id, request_id, serialize

LONE_SURROGATE = '\ud800'


class RequestIdTest(unittest.TestCase):
    def test_an_id_that_cannot_be_encoded_is_refused_before_anything_runs(self):
        for value in (LONE_SURROGATE, 'a' + LONE_SURROGATE + 'b'):
            with self.subTest(value=value):
                self.assertFalse(is_valid_request_id(value))
                with self.assertRaises(ProtocolError):
                    request_id({'id': value})

    def test_ordinary_ids_are_accepted(self):
        for value in ('1', 'a' * 64, 'žltá-🙂'):
            self.assertEqual(request_id({'id': value}), value)
        for value in ('', 'a' * 65, 5, None):
            self.assertFalse(is_valid_request_id(value))


class SerializeTest(unittest.TestCase):
    def test_a_lone_surrogate_is_a_protocol_error_on_one_line(self):
        with self.assertRaises(ProtocolError) as raised:
            serialize({'id': '1', 'name': LONE_SURROGATE}, 1024)
        self.assertNotIn('\n', str(raised.exception))

    def test_a_request_with_a_lone_surrogate_reaches_the_caller_as_a_validation_error(self):
        request = api_protocol.ApiRequest('1', api_protocol.Operation.SAVE_ZONE, {'name': LONE_SURROGATE})
        with self.assertRaises(ValidationError):
            api_client.ApiClient._encode(request)
