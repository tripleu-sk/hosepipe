"""Wire format between the display and the system helper: one JSON object per line over a Unix socket.

Part of the contract: the daemon side (system_service, system_daemon) and the client side (system_client) both
code against this module and never build or parse the JSON themselves.

Request:  {"id": "<1..64 characters>", "operation": "<name>", ...arguments}
Reply:    {"id": "<same id>", "ok": true, "result": {...}}
          {"id": "<same id>", "ok": false, "error": {"kind": "<ErrorKind>", "message": "<one line>"}}

Operations (arguments -> result):
  wifi_status                      -> {"connected", "ssid", "signal_dbm", "address"}
  wifi_scan                        -> {"networks": [{"ssid", "signal_dbm", "secured", "known"}, ...]}
  wifi_connect  ssid, passphrase   -> {"connected": true, "ssid"}   (passphrase null: an open network)
  wifi_forget                      -> {}
  clock_status                     -> {"now": "<ISO 8601 UTC with offset>", "synchronised"}
  set_clock     epoch_seconds      -> {}
  mqtt_status                      -> {"state", "broker_url", "offered_fingerprint"}   (mqtt_link.LinkStatus)
  mqtt_settings                    -> {"configured", "enabled", "broker_url", "username", "has_password",
                                       "pin_certificate", "certificate_fingerprint"}   (MqttSettings)
  mqtt_save     enabled, broker_url, username, password, pin_certificate, certificate_fingerprint -> {}
                (password null: keep the stored one; certificate_fingerprint null: none confirmed)

Nothing here ever puts a passphrase or a password into a message: validation errors say which argument is wrong,
never its value.
"""
from __future__ import annotations

import enum
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, datetime

from hosepipe import line_protocol, mqtt_link
from hosepipe.line_protocol import (LINE_END, MAX_REQUEST_ID_LENGTH, UNREADABLE_REQUEST_ID,  # noqa: F401
                                    ProtocolError, is_whole_number)

SOCKET_PATH = '/run/hosepipe-system/system.sock'  # its own directory: see hosepipe-system.service
MAX_LINE_BYTES = 16384
MAX_SSID_BYTES = 32  # the 802.11 limit
MIN_PASSPHRASE_CHARACTERS = 8
MAX_PASSPHRASE_CHARACTERS = 63
FIRST_PRINTABLE_ASCII = 0x20
LAST_PRINTABLE_ASCII = 0x7E
MAX_SCAN_NETWORKS = 30
# The device schedules nothing before 2026 and a clock beyond 2100 is a typing error, not a time.
MIN_EPOCH_SECONDS = int(datetime(2026, 1, 1, tzinfo=UTC).timestamp())
MAX_EPOCH_SECONDS = int(datetime(2100, 1, 1, tzinfo=UTC).timestamp())


class Operation(enum.Enum):
    WIFI_STATUS = 'wifi_status'
    WIFI_SCAN = 'wifi_scan'
    WIFI_CONNECT = 'wifi_connect'
    WIFI_FORGET = 'wifi_forget'
    CLOCK_STATUS = 'clock_status'
    SET_CLOCK = 'set_clock'
    MQTT_STATUS = 'mqtt_status'
    MQTT_SETTINGS = 'mqtt_settings'
    MQTT_SAVE = 'mqtt_save'


class ErrorKind(enum.Enum):
    INVALID = 'invalid'
    UNAVAILABLE = 'unavailable'  # no Wi-Fi control socket (no stick yet)
    WRONG_PASSPHRASE = 'wrong_passphrase'
    NOT_FOUND = 'not_found'
    TIMEOUT = 'timeout'
    FAILED = 'failed'
    SYNCHRONISED = 'synchronised'  # the network keeps the clock: setting it by hand is refused
    INTERNAL = 'internal'
    BUSY = 'busy'  # asked again inside the operation's cooldown: try again in a moment


# Right-to-left and direction-isolate controls change how the text around them is drawn: a name holding one could
# imitate another network on the screen.
BIDIRECTIONAL_CONTROLS = frozenset('\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\u200e\u200f')

_ARGUMENTS = {
    Operation.WIFI_CONNECT: ('ssid', 'passphrase'),
    Operation.SET_CLOCK: ('epoch_seconds',),
    Operation.MQTT_SAVE: ('enabled', 'broker_url', 'username', 'password', 'pin_certificate',
                          'certificate_fingerprint'),
}
_MQTT_SAVE_FIELDS = ('enabled', 'broker_url', 'username', 'password', 'pin_certificate', 'certificate_fingerprint')


class InvalidRequestError(ProtocolError):
    """A request that cannot be served; `request_id` is the id to answer with."""

    def __init__(self, message: str, request_id: str = UNREADABLE_REQUEST_ID) -> None:
        super().__init__(message)
        self.request_id = request_id


@dataclass(frozen=True)
class Request:
    request_id: str
    operation: Operation
    ssid: str | None = None
    # repr=False: a passphrase must not reach a log line through a dataclass repr.
    passphrase: str | None = field(default=None, repr=False)
    epoch_seconds: int | None = None
    # mqtt_save only.
    enabled: bool | None = None
    broker_url: str | None = None
    username: str | None = None
    password: str | None = field(default=None, repr=False)
    pin_certificate: bool | None = None
    certificate_fingerprint: str | None = None


@dataclass(frozen=True)
class MqttSettings:
    """What mqtt.toml says about the connection, without the password. `configured` False: there is no file."""
    configured: bool
    enabled: bool
    broker_url: str | None
    username: str
    has_password: bool
    pin_certificate: bool
    certificate_fingerprint: str | None


@dataclass(frozen=True)
class WifiStatus:
    connected: bool
    ssid: str | None
    signal_dbm: int | None
    address: str | None


@dataclass(frozen=True)
class WifiNetwork:
    ssid: str
    signal_dbm: int
    secured: bool
    known: bool


@dataclass(frozen=True)
class ClockStatus:
    now: str
    synchronised: bool


@dataclass(frozen=True)
class Reply:
    request_id: str
    ok: bool
    result: dict = field(default_factory=dict)
    error_kind: ErrorKind | None = None
    message: str = ''


def failure(request_id: str, kind: ErrorKind, message: str) -> Reply:
    return Reply(request_id, False, error_kind=kind, message=message)


def is_displayable_ssid(ssid: str) -> bool:
    """False for a name with control or text-direction characters: _check_ssid refuses it, so it must not be drawn."""
    return not any(unicodedata.category(character) == 'Cc' or character in BIDIRECTIONAL_CONTROLS for character in ssid)


def _check_ssid(ssid: object) -> None:
    if not isinstance(ssid, str):
        raise ProtocolError('"ssid" must be a string')
    try:
        length = len(ssid.encode('utf-8'))
    except UnicodeEncodeError:
        raise ProtocolError('"ssid" is not valid text') from None
    if not 1 <= length <= MAX_SSID_BYTES:
        raise ProtocolError(f'"ssid" must be 1..{MAX_SSID_BYTES} bytes of UTF-8')
    if any(unicodedata.category(character) == 'Cc' for character in ssid):
        raise ProtocolError('"ssid" must not contain control characters')


def _check_passphrase(passphrase: object) -> None:
    if passphrase is None:
        return
    if not isinstance(passphrase, str):
        raise ProtocolError('"passphrase" must be a string or null')
    if not MIN_PASSPHRASE_CHARACTERS <= len(passphrase) <= MAX_PASSPHRASE_CHARACTERS:
        raise ProtocolError(f'"passphrase" must be {MIN_PASSPHRASE_CHARACTERS}..{MAX_PASSPHRASE_CHARACTERS} characters')
    if not all(FIRST_PRINTABLE_ASCII <= ord(character) <= LAST_PRINTABLE_ASCII for character in passphrase):
        raise ProtocolError('"passphrase" must be printable ASCII')


def _check_epoch_seconds(epoch_seconds: object) -> None:
    if not is_whole_number(epoch_seconds):
        raise ProtocolError('"epoch_seconds" must be a whole number')
    if not MIN_EPOCH_SECONDS <= epoch_seconds <= MAX_EPOCH_SECONDS:
        raise ProtocolError('"epoch_seconds" must be between 2026-01-01 and 2100-01-01 UTC')


def _check_mqtt_save(request: Request) -> None:
    _boolean(request.enabled, 'enabled')
    try:
        address = mqtt_link.parse_broker_url(request.broker_url)
    except mqtt_link.BrokerUrlError as error:
        raise ProtocolError(f'"broker_url": {error}') from None
    if not mqtt_link.is_valid_login_text(request.username):
        raise ProtocolError(f'"username" must be text of at most {mqtt_link.MAX_LOGIN_CHARACTERS} characters '
                            'without control characters')
    if request.password is not None and not mqtt_link.is_valid_login_text(request.password):
        raise ProtocolError(f'"password" must be null or text of at most {mqtt_link.MAX_LOGIN_CHARACTERS} '
                            'characters without control characters')
    if request.password and not request.username:
        raise ProtocolError('a "password" needs a "username"')
    if _boolean(request.pin_certificate, 'pin_certificate') and not address.tls:
        raise ProtocolError('"pin_certificate" needs an mqtts:// address')
    if request.certificate_fingerprint is not None:
        if not request.pin_certificate:
            raise ProtocolError('"certificate_fingerprint" needs "pin_certificate"')
        try:
            if mqtt_link.normalise_fingerprint(request.certificate_fingerprint) != request.certificate_fingerprint:
                raise ProtocolError('"certificate_fingerprint" must be 64 lowercase hexadecimal digits')
        except ValueError:
            raise ProtocolError('"certificate_fingerprint" must be 64 lowercase hexadecimal digits') from None


def validate(request: Request) -> None:
    """Raises InvalidRequestError (carrying the request id) when an argument is missing, extra or out of range."""
    try:
        if not isinstance(request.operation, Operation):
            raise ProtocolError('unknown "operation"')
        if request.operation is Operation.WIFI_CONNECT:
            _check_ssid(request.ssid)
            _check_passphrase(request.passphrase)
        elif request.ssid is not None or request.passphrase is not None:
            raise ProtocolError('unexpected argument')
        if request.operation is Operation.SET_CLOCK:
            _check_epoch_seconds(request.epoch_seconds)
        elif request.epoch_seconds is not None:
            raise ProtocolError('unexpected argument')
        if request.operation is Operation.MQTT_SAVE:
            _check_mqtt_save(request)
        elif any(getattr(request, name) is not None for name in _MQTT_SAVE_FIELDS):
            raise ProtocolError('unexpected argument')
    except ProtocolError as error:
        raise InvalidRequestError(str(error), request.request_id) from None


def _serialize(body: dict) -> bytes:
    return line_protocol.serialize(body, MAX_LINE_BYTES)


def encode_request(request: Request) -> bytes:
    validate(request)
    body: dict = {'id': request.request_id, 'operation': request.operation.value}
    if request.operation is Operation.WIFI_CONNECT:
        body.update(ssid=request.ssid, passphrase=request.passphrase)
    elif request.operation is Operation.SET_CLOCK:
        body.update(epoch_seconds=request.epoch_seconds)
    elif request.operation is Operation.MQTT_SAVE:
        body.update({name: getattr(request, name) for name in _MQTT_SAVE_FIELDS})
    return _serialize(body)


def decode_request(line: bytes) -> Request:
    """Raises InvalidRequestError; its request_id is the line's own id when that could be read."""
    try:
        body = line_protocol.parse_object(line, MAX_LINE_BYTES)
    except ProtocolError as error:
        raise InvalidRequestError(str(error)) from None
    try:
        request_id = line_protocol.request_id(body)
    except ProtocolError as error:
        raise InvalidRequestError(str(error)) from None
    try:
        operation = Operation(body.get('operation'))
    except ValueError:
        raise InvalidRequestError('unknown "operation"', request_id) from None
    arguments = _ARGUMENTS.get(operation, ())
    unknown = sorted(set(body) - {'id', 'operation', *arguments})
    if unknown:
        raise InvalidRequestError(f'unknown key: {line_protocol.echoed(unknown[0])}', request_id)
    missing = [name for name in arguments if name not in body]
    if missing:
        raise InvalidRequestError(f'missing argument: {missing[0]}', request_id)
    request = Request(request_id, operation, body.get('ssid'), body.get('passphrase'), body.get('epoch_seconds'),
                      **{name: body.get(name) for name in _MQTT_SAVE_FIELDS})
    validate(request)
    return request


def encode_reply(reply: Reply) -> bytes:
    if reply.ok:
        return _serialize({'id': reply.request_id, 'ok': True, 'result': reply.result})
    assert reply.error_kind is not None
    return _serialize({'id': reply.request_id, 'ok': False,
                       'error': {'kind': reply.error_kind.value, 'message': reply.message}})


def decode_reply(line: bytes) -> Reply:
    body = line_protocol.parse_object(line, MAX_LINE_BYTES)
    request_id = line_protocol.request_id(body)
    ok = body.get('ok')
    if not isinstance(ok, bool):
        raise ProtocolError('"ok" must be a boolean')
    if ok:
        result = body.get('result')
        if not isinstance(result, dict):
            raise ProtocolError('"result" must be an object')
        return Reply(request_id, True, result)
    error = body.get('error')
    if not isinstance(error, dict) or not isinstance(error.get('message'), str):
        raise ProtocolError('"error" must be an object with a "message"')
    try:
        kind = ErrorKind(error.get('kind'))
    except ValueError:
        raise ProtocolError('unknown error "kind"') from None
    return Reply(request_id, False, error_kind=kind, message=error['message'])


def _optional(value: object, expected: type, name: str):
    if value is not None and (not isinstance(value, expected) or isinstance(value, bool) and expected is int):
        raise ProtocolError(f'"{name}" has the wrong type')
    return value


def _boolean(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise ProtocolError(f'"{name}" must be a boolean')
    return value


def wifi_status_from(result: dict) -> WifiStatus:
    return WifiStatus(_boolean(result.get('connected'), 'connected'), _optional(result.get('ssid'), str, 'ssid'),
                      _optional(result.get('signal_dbm'), int, 'signal_dbm'),
                      _optional(result.get('address'), str, 'address'))


def wifi_networks_from(result: dict) -> list[WifiNetwork]:
    entries = result.get('networks')
    if not isinstance(entries, list):
        raise ProtocolError('"networks" must be a list')
    networks = []
    for entry in entries[:MAX_SCAN_NETWORKS]:
        if not isinstance(entry, dict) or not isinstance(entry.get('ssid'), str) \
                or not is_whole_number(entry.get('signal_dbm')):
            raise ProtocolError('a network needs an "ssid" and a whole "signal_dbm"')
        networks.append(WifiNetwork(entry['ssid'], entry['signal_dbm'], _boolean(entry.get('secured'), 'secured'),
                                    _boolean(entry.get('known'), 'known')))
    return networks


def clock_status_from(result: dict) -> ClockStatus:
    now = result.get('now')
    if not isinstance(now, str):
        raise ProtocolError('"now" must be a string')
    return ClockStatus(now, _boolean(result.get('synchronised'), 'synchronised'))


def mqtt_status_result(status: mqtt_link.LinkStatus) -> dict:
    return {'state': status.state.value, 'broker_url': status.broker_url,
            'offered_fingerprint': status.offered_fingerprint}


def mqtt_status_from(result: dict) -> mqtt_link.LinkStatus:
    try:
        state = mqtt_link.LinkState(result.get('state'))
    except ValueError:
        raise ProtocolError('unknown "state"') from None
    offered = _optional(result.get('offered_fingerprint'), str, 'offered_fingerprint')
    if offered is not None:
        try:
            offered = mqtt_link.normalise_fingerprint(offered)
        except ValueError:
            raise ProtocolError('"offered_fingerprint" is not a fingerprint') from None
    return mqtt_link.LinkStatus(state, _optional(result.get('broker_url'), str, 'broker_url'), offered)


def mqtt_settings_result(settings: MqttSettings) -> dict:
    return {'configured': settings.configured, 'enabled': settings.enabled, 'broker_url': settings.broker_url,
            'username': settings.username, 'has_password': settings.has_password,
            'pin_certificate': settings.pin_certificate, 'certificate_fingerprint': settings.certificate_fingerprint}


def mqtt_settings_from(result: dict) -> MqttSettings:
    username = result.get('username')
    if not isinstance(username, str):
        raise ProtocolError('"username" must be a string')
    return MqttSettings(
        configured=_boolean(result.get('configured'), 'configured'),
        enabled=_boolean(result.get('enabled'), 'enabled'),
        broker_url=_optional(result.get('broker_url'), str, 'broker_url'),
        username=username,
        has_password=_boolean(result.get('has_password'), 'has_password'),
        pin_certificate=_boolean(result.get('pin_certificate'), 'pin_certificate'),
        certificate_fingerprint=_optional(result.get('certificate_fingerprint'), str, 'certificate_fingerprint'),
    )
