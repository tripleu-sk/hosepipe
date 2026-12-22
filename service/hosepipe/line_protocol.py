"""The framing both local protocols share: one JSON object per line, each request with an id of its own.

valve_protocol (core to valve daemon) and api_protocol (clients to irrigation daemon) differ in their
operations and their line limits, not in how a line is read or written; that part lives here, once.
"""
from __future__ import annotations

import json

LINE_END = b'\n'
MAX_REQUEST_ID_LENGTH = 64
# The id of an error reply to a line whose own id could not be read.
UNREADABLE_REQUEST_ID = '?'
# Client text quoted back in an error message is cut to this many characters: a long one would make the reply
# longer than the line limit.
MAX_ECHOED_CHARACTERS = 64
ELLIPSIS = '…'


class ProtocolError(ValueError):
    """A line is not a valid request or reply."""


class LineTooLongError(ProtocolError):
    """A line is longer than the protocol allows."""


def echoed(text: str) -> str:
    """Client text for an error message: at most MAX_ECHOED_CHARACTERS, the cut marked with an ellipsis."""
    if len(text) <= MAX_ECHOED_CHARACTERS:
        return text
    return text[:MAX_ECHOED_CHARACTERS - len(ELLIPSIS)] + ELLIPSIS


def is_whole_number(value: object) -> bool:
    # bool is an int subclass, but true/false is not a zone or a duration.
    return isinstance(value, int) and not isinstance(value, bool)


def parse_object(line: bytes, max_line_bytes: int) -> dict:
    if len(line) > max_line_bytes:
        raise LineTooLongError(f'line longer than {max_line_bytes} bytes')
    try:
        body = json.loads(line.decode('utf-8'))
    except (ValueError, RecursionError) as error:
        # RecursionError: a line of deeply nested brackets, which older Python parsers cannot unwind.
        raise ProtocolError('line is not UTF-8 JSON') from error
    if not isinstance(body, dict):
        raise ProtocolError('line is not a JSON object')
    return body


def is_valid_request_id(value: object) -> bool:
    if not isinstance(value, str) or not 0 < len(value) <= MAX_REQUEST_ID_LENGTH:
        return False
    try:
        value.encode('utf-8')
    except UnicodeEncodeError:
        # A lone surrogate parses from JSON but cannot be written back: the reply would fail after the request
        # was already carried out.
        return False
    return True


def request_id(body: dict) -> str:
    value = body.get('id')
    if not is_valid_request_id(value):
        raise ProtocolError(f'"id" must be a non-empty string of at most {MAX_REQUEST_ID_LENGTH} characters')
    return value


def serialize(body: dict, max_line_bytes: int) -> bytes:
    try:
        # allow_nan=False: NaN and Infinity are not JSON and other parsers reject them.
        text = json.dumps(body, separators=(',', ':'), ensure_ascii=False, allow_nan=False)
        # Inside the try: a lone surrogate passes json.dumps with ensure_ascii=False and fails only here.
        line = text.encode('utf-8') + LINE_END
    except (TypeError, ValueError) as error:  # UnicodeEncodeError is a ValueError
        raise ProtocolError(f'value cannot be written as JSON: {error}') from error
    if len(line) > max_line_bytes:
        raise LineTooLongError(f'line longer than {max_line_bytes} bytes')
    return line
