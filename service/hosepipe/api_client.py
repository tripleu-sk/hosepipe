"""ApiClient: what the display, the web page and the MQTT bridge use to talk to the irrigation daemon.

It hides the lines and the JSON of api_protocol and api_codec: callers pass and get the appliance's types.
"""
from __future__ import annotations

import logging
import uuid
from typing import Callable

from hosepipe import api_codec, api_protocol
from hosepipe.api_protocol import ApiReply, ApiRequest, ErrorKind, MAX_LINE_BYTES, Operation, ProtocolError
from hosepipe.contract import (STATION_WEATHER_SOURCE, Program, StoreBusyError, StoreError, ValidationError, ValveError,
                               Weather, Zone)

from hosepipe.line_client import ConnectionLost, LineTransport

DEFAULT_TIMEOUT_SECONDS = 5.0
PEER_NAME = 'irrigation daemon'

_LOG = logging.getLogger('hosepipe.api_client')


class ApiError(RuntimeError):
    """The daemon answered with an error that has no type of its own (PROTOCOL, INTERNAL), or sent a reply
    of the wrong shape. `kind` is the daemon's ErrorKind, or None when the client itself found the fault."""

    def __init__(self, message: str, kind: ErrorKind | None = None) -> None:
        super().__init__(message)
        self.kind = kind


class ApiUnavailableError(ApiError):
    """The daemon could not be reached or its reply could not be read; the cause is chained.

    For a command (anything that changes something) the daemon may or may not have carried it out.
    """


# Kinds that have an exception of their own; the rest become ApiError.
_ERROR_TYPES: dict[ErrorKind, Callable[[str], Exception]] = {
    ErrorKind.VALIDATION: ValidationError,
    ErrorKind.VALVE: ValveError,
    ErrorKind.STORE: StoreError,
    ErrorKind.BUSY: StoreBusyError,
}


def _raise_for_error(reply: ApiReply) -> None:
    error_type = _ERROR_TYPES.get(reply.error_kind)
    if error_type is not None:
        raise error_type(reply.error_message)
    raise ApiError(reply.error_message, reply.error_kind)


def _dict_result(result: object, operation: Operation) -> dict:
    if not isinstance(result, dict):
        raise ApiError(f'the reply to {operation.value} is not an object', ErrorKind.PROTOCOL)
    return result


def _list_result(result: object, operation: Operation) -> list:
    if not isinstance(result, list):
        raise ApiError(f'the reply to {operation.value} is not a list', ErrorKind.PROTOCOL)
    return result


class ApiClient:
    """Talks to the irrigation daemon over one persistent Unix-socket connection, opened on first use.

    NOT thread-safe: use one instance from a single thread. It starts no threads of its own.

    Every call sends one request line and reads exactly one reply line. Failures of the transport raise
    ApiUnavailableError and drop the connection, so the next call starts on a fresh one and can never
    read a stale reply. The daemon closes idle clients; that is invisible here: a connection that is
    already closed when a call starts is replaced before anything is sent.

    Reads (status, zones, programs, settings, history) are sent once more on a fresh connection when the
    connection turns out dead before any byte of the reply arrived.

    Commands (everything else) are NEVER resent: the daemon does not de-duplicate requests, so a second
    send could water twice or save twice. After ApiUnavailableError from a command the caller cannot know
    whether it was applied and must read the state again (status, programs, ...) before deciding.

    A reply with ok=False raises by kind: ValidationError, ValveError, StoreError, StoreBusyError, and
    ApiError for PROTOCOL and INTERNAL. A reply whose result has the wrong shape raises ApiError
    (kind PROTOCOL) without dropping the connection.
    """

    def __init__(self, socket_path: str = api_protocol.SOCKET_PATH,
                 timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
                 new_request_id: Callable[[], str] = lambda: uuid.uuid4().hex) -> None:
        self._transport = LineTransport(socket_path, timeout_seconds, MAX_LINE_BYTES, PEER_NAME, ApiUnavailableError)
        self._new_request_id = new_request_id

    # Reads

    def status(self) -> dict:
        """The status JSON as the daemon built it; its keys are those of api_codec.status_to_json."""
        return _dict_result(self._read(Operation.STATUS), Operation.STATUS)

    def zones(self) -> list[Zone]:
        return [self._convert(api_codec.zone_from_json, item)
                for item in _list_result(self._read(Operation.ZONES), Operation.ZONES)]

    def programs(self) -> list[Program]:
        return [self._convert(api_codec.program_from_json, item)
                for item in _list_result(self._read(Operation.PROGRAMS), Operation.PROGRAMS)]

    def settings(self) -> dict:
        """time_zone, language, latitude, longitude (the last two may be None) and setup_done, as api_codec.settings_to_json."""
        return _dict_result(self._read(Operation.SETTINGS), Operation.SETTINGS)

    def history(self, days: int) -> dict:
        """Daily minutes and the last run per zone for the last `days` (1..31); see api_codec.history_to_json."""
        return _dict_result(self._read(Operation.HISTORY, days=days), Operation.HISTORY)

    # Commands

    def save_zone(self, zone: Zone) -> None:
        self._command(Operation.SAVE_ZONE, zone=api_codec.zone_to_json(zone))

    def save_program(self, program: Program) -> Program:
        """Saves the program; the result carries the id the daemon gave it."""
        result = self._command(Operation.SAVE_PROGRAM, program=api_codec.program_to_json(program))
        return self._convert(api_codec.program_from_json, result)

    def delete_program(self, program_id: int) -> None:
        self._command(Operation.DELETE_PROGRAM, id=program_id)

    def start_zone(self, zone_id: int, seconds: int) -> None:
        self._command(Operation.START_ZONE, zone=zone_id, seconds=seconds)

    def run_program(self, program_id: int) -> None:
        self._command(Operation.RUN_PROGRAM, id=program_id)

    def stop(self) -> None:
        self._command(Operation.STOP)

    def skip_step(self) -> None:
        self._command(Operation.SKIP_STEP)

    def extend(self, seconds: int) -> None:
        self._command(Operation.EXTEND, seconds=seconds)

    def set_weather(self, weather: Weather | None, source: str = STATION_WEATHER_SOURCE) -> None:
        """Keeps `weather` as the reading of `source`; None makes the daemon forget that source's reading."""
        self._command(Operation.SET_WEATHER, weather=api_codec.weather_to_json(weather), source=source)

    def save_settings(self, **changes: object) -> dict:
        """Changes some of time_zone, language, latitude, longitude (the last two only together), setup_done; returns all settings."""
        result = self._command(Operation.SAVE_SETTINGS, settings=changes)
        return _dict_result(result, Operation.SAVE_SETTINGS)

    def close(self) -> None:
        self._transport.close()

    # Calls

    @staticmethod
    def _convert(from_json: Callable[[object], object], value: object):
        try:
            return from_json(value)
        except ValidationError as error:
            # The daemon sent a well-formed line with a result our codec refuses: a fault of the daemon, not of the caller.
            raise ApiError(f'the daemon sent an unreadable result: {error}', ErrorKind.PROTOCOL) from error

    def _read(self, operation: Operation, **arguments: object) -> object:
        request = ApiRequest(self._new_request_id(), operation, arguments)
        line = self._encode(request)
        try:
            return self._result_of(self._exchange(line, request.request_id))
        except ConnectionLost:
            # Sent once more below: a read changes nothing, so a second send is harmless.
            _LOG.debug('the irrigation daemon connection was lost before its reply; asking again')
        try:
            return self._result_of(self._exchange(line, request.request_id))
        except ConnectionLost as error:
            raise ApiUnavailableError('connection to the irrigation daemon was lost') from error

    def _command(self, operation: Operation, **arguments: object) -> object:
        request = ApiRequest(self._new_request_id(), operation, arguments)
        line = self._encode(request)
        try:
            return self._result_of(self._exchange(line, request.request_id))
        except ConnectionLost as error:
            raise ApiUnavailableError(
                'connection to the irrigation daemon was lost; the command may or may not have been applied'
            ) from error

    @staticmethod
    def _encode(request: ApiRequest) -> bytes:
        try:
            return api_protocol.encode_request(request)
        except ProtocolError as error:
            raise ValidationError(str(error)) from error

    @staticmethod
    def _result_of(reply: ApiReply) -> object:
        if not reply.ok:
            _raise_for_error(reply)
        return reply.result

    def _exchange(self, line: bytes, request_id: str) -> ApiReply:
        return self._transport.exchange(line, request_id, api_protocol.decode_reply)
