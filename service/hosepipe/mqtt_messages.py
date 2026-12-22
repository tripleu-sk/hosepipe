"""MQTT topics, Home Assistant discovery payloads, state messages and command parsing of the bridge.

Pure functions only, so the bridge itself just moves bytes. Everything that arrives from the broker is
untrusted: a command is accepted only when it is fresh, well formed and inside the appliance's limits.

Nothing the broker sends is ever quoted in a CommandError, because the bridge logs the error: the broker knows
the password from the login and could send it back as a payload or inside a topic. A CommandError's text is a
fixed reason, and a topic is logged only as its class (topic_class).
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass

from hosepipe.api_codec import MAX_PROGRAM_ID
from hosepipe.contract import MAX_ZONE_MINUTES, ZONE_COUNT, Program, Zone
from hosepipe.mqtt_config import MqttConfig
from hosepipe.update_status import UpdatePhase, UpdateStatus

ONLINE = 'online'
OFFLINE = 'offline'
ON = 'ON'
OFF = 'OFF'
PRESS = 'PRESS'
DEVICE_NAME = 'Hosepipe'
UNKNOWN_WEATHER_PAYLOADS = ('', 'unknown', 'unavailable')
# The longest valid payload is '{"minutes": 60}'; a bound far above it keeps every parser's work small.
MAX_PAYLOAD_BYTES = 64
SWITCH_COMPONENT = 'switch'
BUTTON_COMPONENT = 'button'
UPDATE_COMPONENT = 'update'
INSTALL = 'install'  # the payload_install the discovery announces
UNKNOWN_VERSION = 'unknown'
_NUMBER_PATTERN = re.compile(r'[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?', re.ASCII)
_OBJECT_ID_UNSAFE = re.compile(r'[^a-zA-Z0-9_-]')
CLIENT_ID_PREFIX = 'hosepipe-'
# Brokers accept longer ids than MQTT 3.1.1's 23 characters in practice; this keeps the id well under 64.
MAX_CLIENT_ID_BASE_CHARACTERS = 32
CLIENT_ID_DIGEST_CHARACTERS = 8
# Classes of topics for the log, which must never hold a raw topic.
ZONE_COMMAND_TOPIC = 'zone command'
STOP_TOPIC = 'stop'
PROGRAM_RUN_TOPIC = 'program run'
SOFTWARE_INSTALL_TOPIC = 'software install'
WEATHER_TOPIC = 'weather'
DISCOVERY_TOPIC = 'discovery'
OTHER_TOPIC = 'other'


class CommandError(ValueError):
    """A message from the broker is refused; nothing is carried out. The text is a fixed reason, never broker text."""


class StatusError(ValueError):
    """The daemon's status JSON lacks a key or has the wrong shape."""


@dataclass(frozen=True)
class StartZone:
    zone: int
    minutes: int | None  # None = the configured default


@dataclass(frozen=True)
class StopZone:
    zone: int


@dataclass(frozen=True)
class StopAll:
    pass


@dataclass(frozen=True)
class RunProgram:
    program_id: int


@dataclass(frozen=True)
class InstallUpdate:
    pass


Command = StartZone | StopZone | StopAll | RunProgram | InstallUpdate


# Topics

def availability_topic(base: str) -> str:
    return f'{base}/status'


def state_topic(base: str) -> str:
    return f'{base}/state'


def zone_state_topic(base: str, zone: int) -> str:
    return f'{base}/zone/{zone}/state'


def zone_command_topic(base: str, zone: int) -> str:
    return f'{base}/zone/{zone}/set'


def stop_command_topic(base: str) -> str:
    return f'{base}/stop/set'


def program_command_topic(base: str, program_id: int) -> str:
    return f'{base}/program/{program_id}/run'


def software_state_topic(base: str) -> str:
    return f'{base}/software/state'


def software_install_topic(base: str) -> str:
    return f'{base}/software/install'


def command_subscriptions(base: str) -> list[str]:
    return [f'{base}/zone/+/set', stop_command_topic(base), f'{base}/program/+/run', software_install_topic(base)]


def client_id(base: str) -> str:
    """The MQTT client id of the bridge with this base topic: two appliances with different base topics on one
    broker must not share an id, or the broker disconnects one whenever the other connects. The digest keeps
    base topics apart that sanitising or cutting would make equal."""
    digest = hashlib.sha256(base.encode('utf-8')).hexdigest()[:CLIENT_ID_DIGEST_CHARACTERS]
    return f'{CLIENT_ID_PREFIX}{_object_prefix(base)[:MAX_CLIENT_ID_BASE_CHARACTERS]}-{digest}'


def topic_class(config: MqttConfig, topic: str) -> str:
    """What kind of topic this is, for the log: a raw topic from the broker is never logged."""
    if topic in config.weather_topics:
        return WEATHER_TOPIC
    if is_discovery_scan_topic(config, topic):
        return DISCOVERY_TOPIC
    prefix = config.base_topic + '/'
    if not topic.startswith(prefix):
        return OTHER_TOPIC
    match topic[len(prefix):].split('/'):
        case ['zone', _, 'set']:
            return ZONE_COMMAND_TOPIC
        case ['stop', 'set']:
            return STOP_TOPIC
        case ['program', _, 'run']:
            return PROGRAM_RUN_TOPIC
        case ['software', 'install']:
            return SOFTWARE_INSTALL_TOPIC
    return OTHER_TOPIC


# Discovery

def _object_prefix(base: str) -> str:
    return _OBJECT_ID_UNSAFE.sub('_', base)


def _object_id(config: MqttConfig, key: str) -> str:
    return f'{_object_prefix(config.base_topic)}_{key}'


def _discovery_topic(config: MqttConfig, component: str, key: str) -> str:
    return f'{config.discovery_prefix}/{component}/{_object_id(config, key)}/config'


def _discovery_message(config: MqttConfig, component: str, key: str, fields: dict) -> tuple[str, str]:
    object_id = _object_id(config, key)
    body = {
        **fields,
        'unique_id': object_id,
        'has_entity_name': True,
        'availability_topic': availability_topic(config.base_topic),
        'payload_available': ONLINE,
        'payload_not_available': OFFLINE,
        'device': {
            'identifiers': [_object_prefix(config.base_topic)],
            'name': DEVICE_NAME,
            'manufacturer': 'Hosepipe',
            'model': 'Irrigation controller',
        },
    }
    return _discovery_topic(config, component, key), json.dumps(body, sort_keys=True)


def _zone_switch(config: MqttConfig, zone: Zone) -> tuple[str, str]:
    base = config.base_topic
    return _discovery_message(config, SWITCH_COMPONENT, f'zone_{zone.id}', {
        'name': zone.name or f'Zone {zone.id}',
        'command_topic': zone_command_topic(base, zone.id),
        'state_topic': zone_state_topic(base, zone.id),
        'payload_on': ON,
        'payload_off': OFF,
        'icon': 'mdi:sprinkler',
    })


def _program_button(config: MqttConfig, program: Program) -> tuple[str, str]:
    return _discovery_message(config, BUTTON_COMPONENT, f'program_{program.id}', {
        'name': f'Run {program.name or f"Program {program.id}"}',
        'command_topic': program_command_topic(config.base_topic, program.id),
        'payload_press': PRESS,
    })


def _fixed_entities(config: MqttConfig) -> list[tuple[str, str]]:
    base = config.base_topic
    from_state = {'state_topic': state_topic(base)}
    return [
        _discovery_message(config, BUTTON_COMPONENT, 'stop', {
            'name': 'Stop watering', 'command_topic': stop_command_topic(base), 'payload_press': PRESS,
            'icon': 'mdi:stop',
        }),
        _discovery_message(config, UPDATE_COMPONENT, 'software', {
            'name': 'Software', 'device_class': 'firmware', 'entity_category': 'config',
            'state_topic': software_state_topic(base), 'command_topic': software_install_topic(base),
            'payload_install': INSTALL,
        }),
        _discovery_message(config, 'sensor', 'active_zone', {
            **from_state, 'name': 'Active zone', 'value_template': '{{ value_json.active_zone }}',
        }),
        _discovery_message(config, 'sensor', 'remaining_seconds', {
            **from_state, 'name': 'Remaining time', 'value_template': '{{ value_json.remaining_seconds }}',
            'unit_of_measurement': 's', 'device_class': 'duration',
        }),
        # A null start renders as "None", which Home Assistant reads as an unknown state.
        _discovery_message(config, 'sensor', 'next_start', {
            **from_state, 'name': 'Next start', 'value_template': '{{ value_json.next_start }}',
            'device_class': 'timestamp',
        }),
        _discovery_message(config, 'binary_sensor', 'valves_reachable', {
            **from_state, 'name': 'Valves reachable', 'device_class': 'connectivity',
            'value_template': "{{ 'ON' if value_json.valves_reachable else 'OFF' }}",
        }),
        _discovery_message(config, 'binary_sensor', 'store_failed', {
            **from_state, 'name': 'Database problem', 'device_class': 'problem',
            'value_template': "{{ 'ON' if value_json.store_failed else 'OFF' }}",
        }),
    ]


def discovery_messages(config: MqttConfig, zones: Iterable[Zone], programs: Iterable[Program],
                       previous_topics: Collection[str] = ()) -> list[tuple[str, str]]:
    """The discovery messages to publish: current entities, then an empty payload for every entity that
    was announced before (`previous_topics`, see announced_topics) and is gone now."""
    current = [_zone_switch(config, zone) for zone in zones if zone.used]
    current += [_program_button(config, program) for program in programs]
    current += _fixed_entities(config)
    current_topics = {topic for topic, _ in current}
    removals = [(topic, '') for topic in sorted(set(previous_topics) - current_topics)]
    return current + removals


def announced_topics(messages: Iterable[tuple[str, str]]) -> frozenset[str]:
    return frozenset(topic for topic, payload in messages if payload)


def zone_discovery_topics(config: MqttConfig) -> frozenset[str]:
    """Every zone switch this device can ever announce: the unused ones among them are removed on connect."""
    return frozenset(_discovery_topic(config, SWITCH_COMPONENT, f'zone_{zone_id}') for zone_id in range(1, ZONE_COUNT + 1))


def program_discovery_scan_topic(config: MqttConfig) -> str:
    """Subscribed briefly after connect to find program buttons announced by an earlier run."""
    return f'{config.discovery_prefix}/{BUTTON_COMPONENT}/+/config'


def is_discovery_scan_topic(config: MqttConfig, topic: str) -> bool:
    """Whether the topic is one the scan subscription delivers (any device's button config)."""
    prefix = f'{config.discovery_prefix}/{BUTTON_COMPONENT}/'
    rest = topic[len(prefix):]
    return topic.startswith(prefix) and rest.endswith('/config') and rest.count('/') == 1


def is_own_program_discovery_topic(config: MqttConfig, topic: str) -> bool:
    # The id part is bounded and exact, so another device whose object ids merely start like ours never matches.
    program_id = f'[1-9][0-9]{{0,{len(str(MAX_PROGRAM_ID)) - 1}}}'
    pattern = (re.escape(f'{config.discovery_prefix}/{BUTTON_COMPONENT}/{_object_id(config, "program_")}')
               + program_id + re.escape('/config'))
    return re.fullmatch(pattern, topic, re.ASCII) is not None


# State

def _required(status: dict, key: str):
    if not isinstance(status, dict) or key not in status:
        raise StatusError(f'status lacks {key}')
    return status[key]


def state_messages(config: MqttConfig, status_json: dict, zones: Iterable[Zone]) -> list[tuple[str, str, bool]]:
    """(topic, payload, retain) of the one state document and of every used zone's ON/OFF."""
    base = config.base_topic
    active = _required(status_json, 'active')
    upcoming = _required(status_json, 'upcoming')
    try:
        active_zone = 0 if active is None else active['zone']
        document = {
            'active_zone': active_zone,
            'remaining_seconds': 0 if active is None else active['remaining_seconds'],
            'automatic_allowed': _required(status_json, 'automatic_allowed'),
            'valves_reachable': _required(status_json, 'valves_reachable'),
            'store_failed': _required(status_json, 'store_failed'),
            'close_pending': _required(status_json, 'close_pending'),
            'next_program_id': None if upcoming is None else upcoming['program_id'],
            'next_start': None if upcoming is None else upcoming['starts_at'],
            'next_decision_percent': None if upcoming is None else upcoming['decision']['percent'],
        }
    except (KeyError, TypeError) as error:
        raise StatusError(f'status has an unexpected shape: {error!r}') from error
    messages = [(state_topic(base), json.dumps(document, sort_keys=True), True)]
    for zone in zones:
        if zone.used:
            messages.append((zone_state_topic(base, zone.id), ON if zone.id == active_zone else OFF, True))
    return messages


def software_state_message(config: MqttConfig, installed: str | None, status: UpdateStatus) -> tuple[str, str, bool]:
    """(topic, payload, retain) of the update entity: what runs, what waits to be installed and how far a write is."""
    installed_version = installed or UNKNOWN_VERSION
    staged = status.phase is UpdatePhase.STAGED and status.version
    document = {
        'installed_version': installed_version,
        'latest_version': status.version if staged else installed_version,
        'in_progress': status.phase in (UpdatePhase.WRITING, UpdatePhase.APPLYING, UpdatePhase.VERIFYING),
        'update_percentage': status.percent if status.phase is UpdatePhase.WRITING else None,
        'title': DEVICE_NAME,
    }
    return software_state_topic(config.base_topic), json.dumps(document, sort_keys=True), True


# Commands

def _positive_decimal(text: str, maximum: int, what: str) -> int:
    """A plain decimal 1..maximum without leading zeros. The length is checked before int(), which refuses
    (ValueError) anything over 4300 digits and is slow long before that."""
    max_digits = len(str(maximum))
    # str.isdigit alone would accept non-ASCII digits such as superscripts.
    well_formed = text.isascii() and text.isdigit() and not text.startswith('0') and len(text) <= max_digits
    if not well_formed or int(text) > maximum:
        raise CommandError(f'invalid {what}')
    return int(text)


def _object_without_repeated_keys(pairs: list[tuple[str, object]]) -> dict:
    # json.loads would keep the last of '{"minutes": 5, "minutes": 60}'; such a payload is ambiguous, not a command.
    if len({key for key, _ in pairs}) != len(pairs):
        raise CommandError('a key is repeated')
    return dict(pairs)


def _zone_command(zone: int, text: str) -> Command:
    if text == ON:
        return StartZone(zone, None)
    if text == OFF:
        return StopZone(zone)
    try:
        body = json.loads(text, object_pairs_hook=_object_without_repeated_keys)
    except (ValueError, RecursionError) as error:
        raise CommandError('invalid zone payload') from error
    if not isinstance(body, dict) or set(body) != {'minutes'}:
        raise CommandError('invalid zone payload')
    minutes = body['minutes']
    # bool is an int subclass and 10.0 is a float: neither is a whole number of minutes.
    if isinstance(minutes, bool) or not isinstance(minutes, int) or not 1 <= minutes <= MAX_ZONE_MINUTES:
        raise CommandError(f'minutes must be a whole number 1..{MAX_ZONE_MINUTES}')
    return StartZone(zone, minutes)


def _decode(payload: bytes) -> str:
    if len(payload) > MAX_PAYLOAD_BYTES:
        raise CommandError(f'payload longer than {MAX_PAYLOAD_BYTES} bytes')
    try:
        return payload.decode('utf-8').strip()
    except UnicodeDecodeError as error:
        raise CommandError('payload is not UTF-8') from error


def _require_press(payload: bytes) -> None:
    # Exactly what the discovery announces as payload_press: anything else is not a button press.
    text = _decode(payload)
    if text != PRESS:
        raise CommandError(f'button payload must be {PRESS}')


def _require_install(payload: bytes) -> None:
    if _decode(payload) != INSTALL:
        raise CommandError(f'update payload must be {INSTALL}')


def parse_command(config: MqttConfig, topic: str, payload: bytes, retained: bool, duplicate: bool) -> Command:
    # A retained ON replayed after a reconnect, or a redelivered one, must never open a valve.
    if retained:
        raise CommandError('retained command rejected')
    if duplicate:
        raise CommandError('duplicate delivery rejected')
    prefix = config.base_topic + '/'
    if not topic.startswith(prefix):
        raise CommandError('unknown topic')
    match topic[len(prefix):].split('/'):
        case ['zone', zone, 'set']:
            return _zone_command(_positive_decimal(zone, ZONE_COUNT, 'zone'), _decode(payload))
        case ['stop', 'set']:
            _require_press(payload)
            return StopAll()
        case ['program', program_id, 'run']:
            program = RunProgram(_positive_decimal(program_id, MAX_PROGRAM_ID, 'program id'))
            _require_press(payload)
            return program
        case ['software', 'install']:
            _require_install(payload)
            return InstallUpdate()
    raise CommandError('unknown topic')


def parse_weather_number(payload: bytes) -> float | None:
    """A finite number, or None for Home Assistant's "unknown", "unavailable" and empty states."""
    text = _decode(payload)
    if text in UNKNOWN_WEATHER_PAYLOADS:
        return None
    if _NUMBER_PATTERN.fullmatch(text) is None:
        raise CommandError('not a number')
    number = float(text)
    if not math.isfinite(number):
        raise CommandError('not a finite number')
    return number


def parse_weather_amount(payload: bytes) -> float | None:
    """Like parse_weather_number, for rain amounts: a negative one is a broken sensor, not weather."""
    amount = parse_weather_number(payload)
    if amount is not None and amount < 0:
        raise CommandError('a rain amount cannot be negative')
    return amount
