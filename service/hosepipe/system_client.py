"""SystemClient: how the display reaches the system helper (Wi-Fi, clock, Home Assistant link) over its Unix socket."""
from __future__ import annotations

import logging
import uuid
from typing import Callable

from hosepipe import system_protocol
from hosepipe.line_client import ConnectionLost, LineTransport
from hosepipe.mqtt_link import LinkStatus
from hosepipe.system_protocol import (MAX_LINE_BYTES, ClockStatus, ErrorKind, MqttSettings, Operation, ProtocolError,
                                      Reply, Request, WifiNetwork, WifiStatus)

SLOW_TIMEOUT_SECONDS = 30.0  # connect (up to 20 s) and scan (up to 8 s) outlast the usual wait
FAST_TIMEOUT_SECONDS = 5.0
PEER_NAME = 'system helper'

_LOG = logging.getLogger('hosepipe.system_client')


class SystemHelperError(Exception):
    """The helper refused or could not do the request; `kind` says why (an ErrorKind)."""

    def __init__(self, kind: ErrorKind, message: str) -> None:
        super().__init__(message)
        self.kind = kind


class SystemHelperUnavailableError(SystemHelperError):
    """The helper's socket cannot be reached, or the exchange broke down."""

    def __init__(self, message: str) -> None:
        super().__init__(ErrorKind.UNAVAILABLE, message)


class SystemClient:
    """NOT thread-safe: one instance, one thread. Two connections, so each call has the timeout it needs.

    A request is sent once more when its connection turned out dead before any reply byte: every operation
    is harmless to repeat (see system_service).
    """

    def __init__(self, socket_path: str = system_protocol.SOCKET_PATH,
                 new_request_id: Callable[[], str] = lambda: uuid.uuid4().hex) -> None:
        self._fast = LineTransport(socket_path, FAST_TIMEOUT_SECONDS, MAX_LINE_BYTES, PEER_NAME,
                                   SystemHelperUnavailableError)
        self._slow = LineTransport(socket_path, SLOW_TIMEOUT_SECONDS, MAX_LINE_BYTES, PEER_NAME,
                                   SystemHelperUnavailableError)
        self._new_request_id = new_request_id

    def wifi_status(self) -> WifiStatus:
        return self._decoded(self._call(Operation.WIFI_STATUS, self._fast), system_protocol.wifi_status_from)

    def wifi_scan(self) -> list[WifiNetwork]:
        return self._decoded(self._call(Operation.WIFI_SCAN, self._slow), system_protocol.wifi_networks_from)

    def wifi_connect(self, ssid: str, passphrase: str | None) -> None:
        self._call(Operation.WIFI_CONNECT, self._slow, ssid=ssid, passphrase=passphrase)

    def wifi_forget(self) -> None:
        self._call(Operation.WIFI_FORGET, self._fast)

    def clock_status(self) -> ClockStatus:
        return self._decoded(self._call(Operation.CLOCK_STATUS, self._fast), system_protocol.clock_status_from)

    def set_clock(self, epoch_seconds: int) -> None:
        self._call(Operation.SET_CLOCK, self._fast, epoch_seconds=epoch_seconds)

    def mqtt_status(self) -> LinkStatus:
        return self._decoded(self._call(Operation.MQTT_STATUS, self._fast), system_protocol.mqtt_status_from)

    def mqtt_settings(self) -> MqttSettings:
        return self._decoded(self._call(Operation.MQTT_SETTINGS, self._fast), system_protocol.mqtt_settings_from)

    def save_mqtt(self, enabled: bool, broker_url: str, username: str, password: str | None,
                  pin_certificate: bool, certificate_fingerprint: str | None) -> None:
        # The slow connection: the helper restarts the bridge while it saves. password None keeps the stored one.
        self._call(Operation.MQTT_SAVE, self._slow, enabled=enabled, broker_url=broker_url, username=username,
                   password=password, pin_certificate=pin_certificate,
                   certificate_fingerprint=certificate_fingerprint)

    def close(self) -> None:
        self._fast.close()
        self._slow.close()

    def _call(self, operation: Operation, transport: LineTransport, **arguments) -> Reply:
        request = Request(self._new_request_id(), operation, **arguments)
        try:
            line = system_protocol.encode_request(request)
        except ProtocolError as error:
            raise SystemHelperError(ErrorKind.INVALID, str(error)) from None
        reply = self._exchange(transport, line, request.request_id)
        if not reply.ok:
            raise SystemHelperError(reply.error_kind, reply.message)
        return reply

    def _exchange(self, transport: LineTransport, line: bytes, request_id: str) -> Reply:
        try:
            return transport.exchange(line, request_id, system_protocol.decode_reply)
        except ConnectionLost:
            _LOG.debug('the system helper connection was lost before its reply; sending %s again', request_id)
        try:
            return transport.exchange(line, request_id, system_protocol.decode_reply)
        except ConnectionLost as error:
            raise SystemHelperUnavailableError('connection to the system helper was lost') from error

    @staticmethod
    def _decoded(reply: Reply, decode: Callable[[dict], object]):
        try:
            return decode(reply.result)
        except ProtocolError as error:
            raise SystemHelperUnavailableError(f'unreadable reply from the system helper: {error}') from error
