"""Wire format of the irrigation daemon's local API: one JSON object per line over a Unix socket.

Part of the contract: the daemon (irrigationd) and every client (display, web page, MQTT bridge) frame
their lines only through this module. What goes inside "args" and "result" is converted by api_codec.

Request:  {"id": "<request id>", "op": "<operation>", "args": {...}}
Reply:    {"id": "<same id>", "ok": true, "result": <any JSON>}
          {"id": "<same id>", "ok": false, "error": {"kind": "<ErrorKind>", "message": "<text>"}}

Operations, their arguments and results (JSON shapes are defined in api_codec):
  status          {}                               -> status
  zones           {}                               -> [zone]
  save_zone       {"zone": zone}                   -> null
  programs        {}                               -> [program]
  save_program    {"program": program}             -> program (with its id)
  delete_program  {"id": int}                      -> null
  start_zone      {"zone": int, "seconds": int}    -> null
  run_program     {"id": int}                      -> null
  stop            {}                               -> null
  skip_step       {}                               -> null
  extend          {"seconds": int}                 -> null
  set_weather     {"weather": weather | null,      -> null
                   "source": "<name>"}  (optional)
  settings        {}                               -> settings
  save_settings   {"settings": partial settings}   -> settings
  history         {"days": 1..31}                  -> history

Every instant in "args" and "result" is an ISO 8601 text with a UTC offset. Client text quoted back in an
error message (an unknown operation or field name) is cut to 64 characters.

set_weather keeps one reading per source (1 to 32 characters a-z and _); null forgets only that source's
reading. "source" defaults to "station": API clients are stations on site (the MQTT bridge forwards one).
The source "internet" is reserved: the daemon's own internet poller writes it in the core directly, and
set_weather with it is refused with a validation error. A station's usable reading wins over the internet one. A reading measured more than a minute
after the daemon's clock is refused with a validation error. status names the source of the reading it
shows in "weather_source" ("" when there is none).

status also carries "revision", a text that changes whenever a save_zone, save_program, delete_program or
save_settings succeeded, and is new after every start of the daemon: a client may read zones, programs and
settings again only when it changed.
"""
from __future__ import annotations

import enum
from dataclasses import dataclass, field

from hosepipe import line_protocol
# Re-exported: clients frame their lines through this module only.
from hosepipe.line_protocol import (  # noqa: F401
    LINE_END, MAX_REQUEST_ID_LENGTH, UNREADABLE_REQUEST_ID, LineTooLongError, ProtocolError,
)

SOCKET_PATH = '/run/hosepipe/irrigationd.sock'
MAX_LINE_BYTES = 64 * 1024


class Operation(enum.Enum):
    STATUS = 'status'
    ZONES = 'zones'
    SAVE_ZONE = 'save_zone'
    PROGRAMS = 'programs'
    SAVE_PROGRAM = 'save_program'
    DELETE_PROGRAM = 'delete_program'
    START_ZONE = 'start_zone'
    RUN_PROGRAM = 'run_program'
    STOP = 'stop'
    SKIP_STEP = 'skip_step'
    EXTEND = 'extend'
    SET_WEATHER = 'set_weather'
    SETTINGS = 'settings'
    SAVE_SETTINGS = 'save_settings'
    HISTORY = 'history'


class ErrorKind(enum.Enum):
    PROTOCOL = 'protocol'  # the line or its arguments could not be understood
    VALIDATION = 'validation'  # a value is not allowed (the message names it)
    VALVE = 'valve'  # the valve daemon refused or cannot be reached
    STORE = 'store'  # the database failed; status.store_failed says whether automatic watering has stopped
    BUSY = 'busy'  # the database was locked by another process for a moment; nothing is damaged, try again
    INTERNAL = 'internal'  # a bug; the message is for the log, not for a person


@dataclass(frozen=True)
class ApiRequest:
    request_id: str
    operation: Operation
    arguments: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ApiReply:
    request_id: str
    ok: bool
    result: object = None  # any JSON value; only when ok
    error_kind: ErrorKind | None = None  # only when not ok
    error_message: str = ''


def _parse_object(line: bytes) -> dict:
    return line_protocol.parse_object(line, MAX_LINE_BYTES)


def _serialize(body: dict) -> bytes:
    return line_protocol.serialize(body, MAX_LINE_BYTES)


def encode_request(request: ApiRequest) -> bytes:
    return _serialize({'id': request.request_id, 'op': request.operation.value, 'args': request.arguments})


def decode_request(line: bytes) -> ApiRequest:
    body = _parse_object(line)
    request_id = line_protocol.request_id(body)
    try:
        operation = Operation(body.get('op'))
    except ValueError:
        raise ProtocolError(f'unknown "op": {line_protocol.echoed(repr(body.get("op")))}') from None
    arguments = body.get('args', {})
    if not isinstance(arguments, dict):
        raise ProtocolError('"args" must be a JSON object')
    return ApiRequest(request_id, operation, arguments)


def encode_reply(reply: ApiReply) -> bytes:
    if reply.ok:
        return _serialize({'id': reply.request_id, 'ok': True, 'result': reply.result})
    kind = reply.error_kind or ErrorKind.INTERNAL
    return _serialize({'id': reply.request_id, 'ok': False, 'error': {'kind': kind.value, 'message': reply.error_message}})


def decode_reply(line: bytes) -> ApiReply:
    body = _parse_object(line)
    request_id = line_protocol.request_id(body)
    ok = body.get('ok')
    if ok is True:
        return ApiReply(request_id, True, body.get('result'))
    if ok is not False:
        raise ProtocolError('"ok" must be true or false')
    error = body.get('error')
    if not isinstance(error, dict) or not isinstance(error.get('message'), str):
        raise ProtocolError('"error" must be an object with a text "message"')
    try:
        kind = ErrorKind(error.get('kind'))
    except ValueError:
        raise ProtocolError(f'unknown error kind: {line_protocol.echoed(repr(error.get("kind")))}') from None
    return ApiReply(request_id, False, None, kind, error['message'])
