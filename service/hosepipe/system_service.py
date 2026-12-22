"""The system helper's request handling: pure (no sockets, no processes), Wi-Fi, clock and the MQTT settings are injected.

Requests are served one at a time (a lock), also a request that arrives during a 20 s connect: it waits.

There is no request-id memory like the valve service has. A repeated request is executed again, and that is
harmless here: connecting to the same network twice ends the same, setting the clock twice ends the same, a
scan or a status read has no effect, and forgetting twice finds nothing the second time. (The valve service
needs the memory because opening a valve twice is not the same as once.)
"""
from __future__ import annotations

import logging
import threading
from dataclasses import asdict
from typing import Callable, Protocol

from hosepipe import system_protocol
from hosepipe.clock_control import ClockError
from hosepipe.mqtt_settings_store import MqttSettingsError, MqttSettingsStore
from hosepipe.system_protocol import ErrorKind, Operation, Reply, Request, failure
from hosepipe.wifi_control import WifiError
from hosepipe.wpa_socket import WpaError, WpaUnavailableError

_LOG = logging.getLogger('hosepipe.system_service')

# The least time between the END of one request of an operation and the start of the next. It keeps a stuck
# touch or a misbehaving client from wearing the flash (connect, forget), flooding the radio (scan) or
# spawning processes (set_clock; the clock page steps by taps, so its limit only stops a tight loop).
# Status reads are never limited.
COOLDOWN_SECONDS = {
    Operation.WIFI_CONNECT: 3.0,
    Operation.WIFI_FORGET: 3.0,
    Operation.WIFI_SCAN: 2.0,
    Operation.SET_CLOCK: 0.2,
    Operation.MQTT_SAVE: 3.0,  # writes the flash and restarts the bridge
}


class WifiPort(Protocol):
    def status(self): ...

    def scan(self): ...

    def connect(self, ssid: str, passphrase: str | None) -> None: ...

    def forget(self) -> None: ...


class ClockPort(Protocol):
    def status(self): ...

    def set(self, epoch_seconds: int) -> None: ...


class MqttPort(Protocol):
    def read_settings(self): ...

    def read_status(self, settings): ...

    def read_status_safely(self): ...

    def save_settings(self, enabled, broker_url, username, password, pin_certificate, certificate_fingerprint) -> None: ...

    def restart_bridge(self) -> None: ...


class SystemService:
    def __init__(self, wifi: WifiPort, clock: ClockPort, monotonic: Callable[[], float],
                 mqtt: MqttPort | None = None) -> None:
        self._wifi = wifi
        self._clock = clock
        self._mqtt = mqtt if mqtt is not None else MqttSettingsStore()
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._last_finished_at: dict[Operation, float] = {}

    def handle_line(self, line: bytes) -> bytes:
        try:
            request = system_protocol.decode_request(line)
        except system_protocol.InvalidRequestError as error:
            return system_protocol.encode_reply(failure(error.request_id, ErrorKind.INVALID, str(error)))
        with self._lock:
            if self._is_cooling_down(request.operation):
                return system_protocol.encode_reply(failure(request.request_id, ErrorKind.BUSY, 'try again in a moment'))
            try:
                reply = self._reply_to(request)
            finally:
                if request.operation in COOLDOWN_SECONDS:
                    self._last_finished_at[request.operation] = self._monotonic()
            return system_protocol.encode_reply(reply)

    def _is_cooling_down(self, operation: Operation) -> bool:
        cooldown = COOLDOWN_SECONDS.get(operation)
        finished_at = self._last_finished_at.get(operation)
        return cooldown is not None and finished_at is not None and self._monotonic() - finished_at < cooldown

    def _reply_to(self, request: Request) -> Reply:
        try:
            return Reply(request.request_id, True, self._perform(request))
        except (WifiError, ClockError) as error:
            return failure(request.request_id, error.kind, str(error))
        except MqttSettingsError as error:
            return failure(request.request_id, ErrorKind.FAILED, str(error))
        except WpaUnavailableError:
            return failure(request.request_id, ErrorKind.UNAVAILABLE, 'Wi-Fi is not available')
        except WpaError as error:
            return failure(request.request_id, ErrorKind.FAILED, f'Wi-Fi control failed: {error}')
        except Exception:
            # The traceback holds code lines, not argument values; the request is not in the message.
            _LOG.exception('unexpected failure on %s', request.operation.value)
            return failure(request.request_id, ErrorKind.INTERNAL, 'unexpected failure')

    def _perform(self, request: Request) -> dict:
        operation = request.operation
        if operation is Operation.WIFI_STATUS:
            return asdict(self._wifi.status())
        if operation is Operation.WIFI_SCAN:
            return {'networks': [asdict(network) for network in self._wifi.scan()]}
        if operation is Operation.WIFI_CONNECT:
            self._wifi.connect(request.ssid, request.passphrase)
            return {'connected': True, 'ssid': request.ssid}
        if operation is Operation.WIFI_FORGET:
            self._wifi.forget()
            return {}
        if operation is Operation.CLOCK_STATUS:
            return asdict(self._clock.status())
        if operation is Operation.MQTT_STATUS:
            return system_protocol.mqtt_status_result(self._mqtt.read_status_safely())
        if operation is Operation.MQTT_SETTINGS:
            return system_protocol.mqtt_settings_result(self._mqtt.read_settings())
        if operation is Operation.MQTT_SAVE:
            self._mqtt.save_settings(request.enabled, request.broker_url, request.username, request.password,
                                     request.pin_certificate, request.certificate_fingerprint)
            self._mqtt.restart_bridge()
            return {}
        self._clock.set(request.epoch_seconds)
        return {}
