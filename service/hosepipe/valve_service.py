"""The valve daemon's request handling: pure (no sockets, no hardware), the zone controller is injected."""
from __future__ import annotations

import logging
from collections import OrderedDict
from typing import Protocol

from hosepipe import valve_protocol
from hosepipe.contract import ValveState
from hosepipe.line_protocol import UNREADABLE_REQUEST_ID
from hosepipe.valve_protocol import Operation, ValveReply, ValveRequest
from hosepipe.hardware.contract import ZoneError

REMEMBERED_REQUEST_COUNT = 64
REUSED_REQUEST_ID_ERROR = 'request id was already used for a different request'

_LOG = logging.getLogger('hosepipe.valve_service')


class ZoneControllerPort(Protocol):
    @property
    def current_run(self): ...

    def open_zone(self, zone: int, seconds: int): ...

    def close_zone(self) -> None: ...

    def remaining_seconds(self) -> int: ...

    def close_if_expired(self) -> bool: ...


class ValveService:
    def __init__(self, controller: ZoneControllerPort) -> None:
        self._controller = controller
        # Replies of the latest requests, oldest first, so a retried request is answered without acting again.
        self._remembered: OrderedDict[str, tuple[ValveRequest, ValveReply]] = OrderedDict()

    def handle_line(self, line: bytes) -> bytes:
        try:
            request = valve_protocol.decode_request(line)
        except valve_protocol.ProtocolError as error:
            return valve_protocol.encode_reply(ValveReply(UNREADABLE_REQUEST_ID, False, str(error), self._state()))
        return valve_protocol.encode_reply(self._reply_to(request))

    def tick(self) -> None:
        self._controller.close_if_expired()

    def _reply_to(self, request: ValveRequest) -> ValveReply:
        remembered = self._remembered.get(request.request_id)
        # A close is always executed, remembered or not: closing is always safe, and a late duplicate of an
        # earlier close that arrives after a newer open must not leave that run open.
        if remembered is not None and request.operation is not Operation.CLOSE:
            return self._remembered_reply(request, remembered)
        error = self._act(request)
        reply = ValveReply(request.request_id, not error, error, self._state())
        if request.operation is not Operation.STATE:
            self._remember(request, reply)
        return reply

    def _remembered_reply(self, request: ValveRequest, remembered: tuple[ValveRequest, ValveReply]) -> ValveReply:
        earlier_request, earlier_reply = remembered
        if earlier_request == request:
            # A retry: answered without acting again. The state is refreshed: the run may have advanced.
            return ValveReply(earlier_reply.request_id, earlier_reply.ok, earlier_reply.error, self._state())
        # An id that comes back with a different request is a caller bug, not a retry; acting on it could open
        # the wrong zone.
        return ValveReply(request.request_id, False, REUSED_REQUEST_ID_ERROR, self._state())

    def _remember(self, request: ValveRequest, reply: ValveReply) -> None:
        self._remembered[reply.request_id] = (request, reply)
        self._remembered.move_to_end(reply.request_id)
        while len(self._remembered) > REMEMBERED_REQUEST_COUNT:
            self._remembered.popitem(last=False)

    def _act(self, request: ValveRequest) -> str:
        """Performs the request; returns the error text, empty on success."""
        try:
            if request.operation is Operation.OPEN:
                self._controller.open_zone(request.zone, request.seconds)
            elif request.operation is Operation.CLOSE:
                self._controller.close_zone()
        except ZoneError as error:
            return str(error)
        except Exception as error:
            _LOG.exception('unexpected failure on %s, forcing the valves closed', request.operation.value)
            self._force_close()
            return f'{type(error).__name__}: {error}'
        return ''

    def _force_close(self) -> None:
        try:
            self._controller.close_zone()
        except Exception:
            # Nothing more can be done from here and the reply must still go out; the failure is logged,
            # and the run deadline plus the daemon watchdog remain as the backstop.
            _LOG.exception('forcing the valves closed failed too')

    def _state(self) -> ValveState:
        run = self._controller.current_run
        return ValveState(run.zone if run else 0, self._controller.remaining_seconds())
