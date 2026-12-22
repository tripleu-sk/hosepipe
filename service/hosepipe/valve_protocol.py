"""Wire format between the irrigation core and the valve daemon: one JSON object per line over a Unix socket.

Part of the contract: the daemon side (valve_service, valved) and the client side (valve_client) both
code against this module and never build or parse the JSON themselves.

Request:  {"id": "<request id>", "op": "open" | "close" | "state", "zone": 1..12, "seconds": >= 1}
          ("zone" and "seconds" only for "open")
Reply:    {"id": "<same id>", "ok": true | false, "error": "<text, empty when ok>", "zone": 0..12, "remaining": >= 0}
          ("zone"/"remaining" always describe the valves AFTER the request was handled)
"""
from __future__ import annotations

import enum
from dataclasses import dataclass

from hosepipe import line_protocol
from hosepipe.contract import ZONE_COUNT, ValveState
# Re-exported: both sides frame their lines through this module only.
from hosepipe.line_protocol import LINE_END, MAX_REQUEST_ID_LENGTH, ProtocolError, is_whole_number  # noqa: F401

SOCKET_PATH = '/run/hosepipe-valves/valved.sock'  # its own directory: see hosepipe-valved.service
MAX_LINE_BYTES = 1024


class Operation(enum.Enum):
    OPEN = 'open'
    CLOSE = 'close'
    STATE = 'state'


@dataclass(frozen=True)
class ValveRequest:
    request_id: str
    operation: Operation
    zone: int = 0  # only for OPEN
    seconds: int = 0  # only for OPEN


@dataclass(frozen=True)
class ValveReply:
    request_id: str
    ok: bool
    error: str = ''
    state: ValveState = ValveState(zone=0, remaining_seconds=0)


def _parse_object(line: bytes) -> dict:
    return line_protocol.parse_object(line, MAX_LINE_BYTES)


def _serialize(body: dict) -> bytes:
    return line_protocol.serialize(body, MAX_LINE_BYTES)


def encode_request(request: ValveRequest) -> bytes:
    body: dict = {'id': request.request_id, 'op': request.operation.value}
    if request.operation is Operation.OPEN:
        body.update(zone=request.zone, seconds=request.seconds)
    return _serialize(body)


def decode_request(line: bytes) -> ValveRequest:
    body = _parse_object(line)
    request_id = line_protocol.request_id(body)
    try:
        operation = Operation(body.get('op'))
    except ValueError:
        raise ProtocolError(f'unknown "op": {body.get("op")!r}') from None
    if operation is not Operation.OPEN:
        return ValveRequest(request_id, operation)
    zone, seconds = body.get('zone'), body.get('seconds')
    if not is_whole_number(zone) or not 1 <= zone <= ZONE_COUNT:
        raise ProtocolError(f'"zone" must be 1..{ZONE_COUNT}')
    if not is_whole_number(seconds) or seconds < 1:
        raise ProtocolError('"seconds" must be a whole number of at least 1')
    return ValveRequest(request_id, operation, zone, seconds)


def encode_reply(reply: ValveReply) -> bytes:
    return _serialize({'id': reply.request_id, 'ok': reply.ok, 'error': reply.error,
                       'zone': reply.state.zone, 'remaining': reply.state.remaining_seconds})


def decode_reply(line: bytes) -> ValveReply:
    body = _parse_object(line)
    request_id = line_protocol.request_id(body)
    ok, error, zone, remaining = body.get('ok'), body.get('error'), body.get('zone'), body.get('remaining')
    if not isinstance(ok, bool) or not isinstance(error, str):
        raise ProtocolError('"ok" must be a boolean and "error" a string')
    if not is_whole_number(zone) or not 0 <= zone <= ZONE_COUNT:
        raise ProtocolError(f'"zone" must be 0..{ZONE_COUNT}')
    if not is_whole_number(remaining) or remaining < 0:
        raise ProtocolError('"remaining" must be a whole number of at least 0')
    return ValveReply(request_id, ok, error, ValveState(zone, remaining))
