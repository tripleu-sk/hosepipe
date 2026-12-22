"""SocketValves: the ValvePort the irrigation core uses to reach the valve daemon over its Unix socket."""
from __future__ import annotations

import logging
import uuid
from typing import Callable

from hosepipe import valve_protocol
from hosepipe.contract import ZONE_COUNT, ValidationError, ValveError, ValveState
from hosepipe.line_client import ConnectionLost, LineTransport
from hosepipe.valve_protocol import (MAX_LINE_BYTES, MAX_REQUEST_ID_LENGTH, Operation, ProtocolError, ValveReply,
                                     ValveRequest, is_whole_number)

DEFAULT_TIMEOUT_SECONDS = 2.0
REFUSED_WITHOUT_TEXT = 'the valve daemon refused the request'
PEER_NAME = 'valve daemon'

_LOG = logging.getLogger('hosepipe.valve_client')


def _validate_request_id(request_id: object) -> None:
    if not isinstance(request_id, str) or not request_id or len(request_id) > MAX_REQUEST_ID_LENGTH:
        raise ValidationError(f'request_id must be a non-empty string of at most {MAX_REQUEST_ID_LENGTH} characters')


def _validate_open(zone: object, seconds: object, request_id: object) -> None:
    if not is_whole_number(zone) or not 1 <= zone <= ZONE_COUNT:
        raise ValidationError(f'zone must be a whole number from 1 to {ZONE_COUNT}')
    if not is_whole_number(seconds) or seconds < 1:
        raise ValidationError('seconds must be a whole number of at least 1')
    _validate_request_id(request_id)


class SocketValves:
    """Talks to the valve daemon over one persistent Unix-socket connection, opened on first use.

    NOT thread-safe: use one instance from a single thread. It starts no threads of its own.

    Every call sends one request line and reads exactly one reply line (see line_client.LineTransport).
    Every failure surfaces as ValveError and drops the connection, so the next call starts on a fresh one
    and can never read a stale reply. If the connection turns out dead before any byte of the reply arrived,
    the same line (same request id) is sent once more on a new connection; the daemon is idempotent per id,
    so this cannot open a valve twice. A timeout while waiting for the reply is never retried.

    After ANY ValveError the state of the valves is unknown: the daemon may have carried out the
    request although no reply was read. The caller must then close (or ask for the state), never assume.
    """

    def __init__(self, socket_path: str = valve_protocol.SOCKET_PATH,
                 timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
                 new_request_id: Callable[[], str] = lambda: uuid.uuid4().hex) -> None:
        self._transport = LineTransport(socket_path, timeout_seconds, MAX_LINE_BYTES, PEER_NAME, ValveError)
        self._new_request_id = new_request_id

    def open_zone(self, zone: int, seconds: int, request_id: str) -> ValveState:
        """Returns the valves after the open; it may show fewer seconds than asked (the daemon clamped)."""
        _validate_open(zone, seconds, request_id)
        return self._call(ValveRequest(request_id, Operation.OPEN, zone, seconds)).state

    def close_zone(self, request_id: str) -> ValveState:
        _validate_request_id(request_id)
        return self._call(ValveRequest(request_id, Operation.CLOSE)).state

    def state(self) -> ValveState:
        return self._call(ValveRequest(self._new_request_id(), Operation.STATE)).state

    def close(self) -> None:
        self._transport.close()

    def _call(self, request: ValveRequest) -> ValveReply:
        reply = self._exchange(request)
        if not reply.ok:
            raise ValveError(reply.error or REFUSED_WITHOUT_TEXT)
        return reply

    def _exchange(self, request: ValveRequest) -> ValveReply:
        try:
            line = valve_protocol.encode_request(request)
        except ProtocolError as error:
            raise ValidationError(str(error)) from error
        try:
            return self._transport.exchange(line, request.request_id, valve_protocol.decode_reply)
        except ConnectionLost:
            # Sent once more below: the daemon answers a repeated id without acting twice.
            _LOG.debug('the valve daemon connection was lost before its reply; sending %s again', request.request_id)
        try:
            return self._transport.exchange(line, request.request_id, valve_protocol.decode_reply)
        except ConnectionLost as error:
            raise ValveError('connection to the valve daemon was lost') from error
