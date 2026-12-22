"""Settings of the optional MQTT bridge, read from /etc/hosepipe/mqtt.toml.

The bridge is off until that file exists; the appliance does not need it for anything.
"""
from __future__ import annotations

import logging
import os
import tomllib
from dataclasses import dataclass, field

from hosepipe import mqtt_link
from hosepipe.contract import MAX_ZONE_MINUTES

DEFAULT_CONFIG_PATH = '/etc/hosepipe/mqtt.toml'
DEFAULT_PORT = 8883
DEFAULT_BASE_TOPIC = 'hosepipe'
DEFAULT_DISCOVERY_PREFIX = 'homeassistant'
DEFAULT_ZONE_MINUTES = 10
MAX_PORT = 65535
WORLD_READABLE_BIT = 0o004
# Whoever may change the file chooses the broker and the topics that start valves.
GROUP_OR_WORLD_WRITABLE_BITS = 0o022
OWNER_AND_GROUP = 'root:hosepipe-mqtt'
ROOT_USER_ID = 0
FORBIDDEN_TOPIC_CHARACTERS = ('#', '+', '\0')
WEATHER_TOPIC_KEYS = ('weather_temperature_topic', 'weather_rain_24h_topic', 'weather_forecast_24h_topic')

_LOG = logging.getLogger('hosepipe.mqtt_config')


class ConfigError(ValueError):
    """The configuration file is missing, unreadable or holds a value that is not allowed."""


@dataclass(frozen=True)
class MqttConfig:
    host: str
    port: int = DEFAULT_PORT
    tls: bool = True
    username: str = ''
    password: str = field(default='', repr=False)  # repr=False: a logged config must never show it
    base_topic: str = DEFAULT_BASE_TOPIC
    discovery_prefix: str = DEFAULT_DISCOVERY_PREFIX
    weather_temperature_topic: str | None = None
    weather_rain_24h_topic: str | None = None
    weather_forecast_24h_topic: str | None = None
    default_zone_minutes: int = DEFAULT_ZONE_MINUTES
    enabled: bool = True
    pin_certificate: bool = False
    certificate_fingerprint: str | None = None  # normalised: 64 lowercase hex digits

    @property
    def broker_url(self) -> str:
        return mqtt_link.BrokerAddress(tls=self.tls, host=self.host, port=self.port).url

    @property
    def weather_topics(self) -> tuple[str | None, str | None, str | None]:
        return (self.weather_temperature_topic, self.weather_rain_24h_topic, self.weather_forecast_24h_topic)


def _text(values: dict, key: str, default: str) -> str:
    value = values.get(key, default)
    if not isinstance(value, str):
        raise ConfigError(f'{key} must be text')
    return value


def _topic(values: dict, key: str, default: str | None) -> str | None:
    value = values.get(key, default)
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ConfigError(f'{key} must be non-empty text')
    if any(character.isspace() or character in FORBIDDEN_TOPIC_CHARACTERS for character in value):
        raise ConfigError(f'{key} must not contain whitespace, "#" or "+"')
    if value.startswith('/') or value.endswith('/'):
        raise ConfigError(f'{key} must not start or end with "/"')
    return value


def _check_levels(key: str, topic: str) -> None:
    # An empty level or a "$" level (the broker's own, like $SYS) would put our topics where they do not belong.
    if any(not level or level.startswith('$') for level in topic.split('/')):
        raise ConfigError(f'{key} must not have an empty level or a level starting with "$"')


def _integer(values: dict, key: str, default: int, minimum: int, maximum: int) -> int:
    value = values.get(key, default)
    # bool is an int in Python; TOML `true` must not pass as a number.
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ConfigError(f'{key} must be a whole number {minimum}..{maximum}')
    return value


def _boolean(values: dict, key: str, default: bool) -> bool:
    value = values.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f'{key} must be true or false')
    return value


def _host(values: dict) -> str:
    host = values.get('host')
    if not isinstance(host, str) or not host or any(character.isspace() for character in host):
        raise ConfigError('host is required and must be a host name or address')
    return host


def _address(values: dict) -> tuple[str, int, bool]:
    """host, port and tls from broker_url, or from the older host/port/tls keys; never from both."""
    if mqtt_link.KEY_BROKER_URL not in values:
        return _host(values), _integer(values, 'port', DEFAULT_PORT, 1, MAX_PORT), _boolean(values, 'tls', True)
    legacy = [key for key in mqtt_link.LEGACY_ADDRESS_KEYS if key in values]
    if legacy:
        raise ConfigError(f'{mqtt_link.KEY_BROKER_URL} replaces {", ".join(legacy)}; set only one form of the address')
    try:
        address = mqtt_link.parse_broker_url(values[mqtt_link.KEY_BROKER_URL])
    except mqtt_link.BrokerUrlError as error:
        raise ConfigError(f'{mqtt_link.KEY_BROKER_URL}: {error}') from error
    return address.host, address.port, address.tls


def _pinning(values: dict, tls: bool) -> tuple[bool, str | None]:
    pin = _boolean(values, mqtt_link.KEY_PIN_CERTIFICATE, False)
    if pin and not tls:
        raise ConfigError(f'{mqtt_link.KEY_PIN_CERTIFICATE} needs an encrypted connection (mqtts://)')
    if mqtt_link.KEY_CERTIFICATE_FINGERPRINT not in values:
        return pin, None
    if not pin:
        raise ConfigError(f'{mqtt_link.KEY_CERTIFICATE_FINGERPRINT} needs {mqtt_link.KEY_PIN_CERTIFICATE} = true')
    try:
        # The message names the rule only, never the value.
        return pin, mqtt_link.normalise_fingerprint(values[mqtt_link.KEY_CERTIFICATE_FINGERPRINT])
    except ValueError as error:
        raise ConfigError(f'{mqtt_link.KEY_CERTIFICATE_FINGERPRINT}: {error}') from error


def _check_weather_topics(base_topic: str, topics: tuple[str | None, ...]) -> None:
    # A weather topic inside the bridge's own topics could turn a number into a command or loop our own state back.
    for key, topic in zip(WEATHER_TOPIC_KEYS, topics):
        if topic is not None and (topic == base_topic or topic.startswith(base_topic + '/')):
            raise ConfigError(f'{key} must not be under base_topic {base_topic!r}')
    configured = [topic for topic in topics if topic is not None]
    if len(set(configured)) != len(configured):
        raise ConfigError('the weather topics must be different from each other')


def _build(values: dict) -> MqttConfig:
    unknown = sorted(set(values) - set(MqttConfig.__dataclass_fields__) - {mqtt_link.KEY_BROKER_URL})
    if unknown:
        raise ConfigError(f'unknown key: {unknown[0]}')
    base_topic = _topic(values, 'base_topic', DEFAULT_BASE_TOPIC)
    _check_levels('base_topic', base_topic)
    discovery_prefix = _topic(values, 'discovery_prefix', DEFAULT_DISCOVERY_PREFIX)
    _check_levels('discovery_prefix', discovery_prefix)
    weather = {key: _topic(values, key, None) for key in WEATHER_TOPIC_KEYS}
    _check_weather_topics(base_topic, tuple(weather.values()))
    username, password = _text(values, 'username', ''), _text(values, 'password', '')
    if password and not username:
        raise ConfigError('password is set but username is empty; the broker login needs both')
    host, port, tls = _address(values)
    pin_certificate, certificate_fingerprint = _pinning(values, tls)
    return MqttConfig(
        host=host,
        port=port,
        tls=tls,
        enabled=_boolean(values, mqtt_link.KEY_ENABLED, True),
        pin_certificate=pin_certificate,
        certificate_fingerprint=certificate_fingerprint,
        username=username,
        password=password,
        base_topic=base_topic,
        discovery_prefix=discovery_prefix,
        default_zone_minutes=_integer(values, 'default_zone_minutes', DEFAULT_ZONE_MINUTES, 1, MAX_ZONE_MINUTES),
        **weather,
    )


def _fix_it(path: str) -> str:
    return f'fix it with: chown {OWNER_AND_GROUP} {path} && chmod 640 {path}'


def load_mqtt_config(path: str = DEFAULT_CONFIG_PATH,
                     allowed_owner_ids: tuple[int, ...] = (ROOT_USER_ID,)) -> MqttConfig:
    """`allowed_owner_ids`: the user ids that may own the file; only root on a device (tests pass their own)."""
    try:
        with open(path, 'rb') as config_file:
            file_status = os.fstat(config_file.fileno())
            values = tomllib.load(config_file)
    except FileNotFoundError as error:
        raise ConfigError(f'{path} does not exist; the MQTT bridge needs it (see mqtt.toml.example)') from error
    except UnicodeDecodeError as error:
        raise ConfigError(f'cannot read {path}: it is not UTF-8 text') from error
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ConfigError(f'cannot read {path}: {error}') from error
    mode = file_status.st_mode
    if file_status.st_uid not in allowed_owner_ids:
        # Its owner can chmod it at will, so only root may own the file that chooses the broker and the topics.
        raise ConfigError(f'{path} belongs to user id {file_status.st_uid}, but only root may own it; {_fix_it(path)}')
    if mode & GROUP_OR_WORLD_WRITABLE_BITS:
        raise ConfigError(f'{path} can be changed by users other than its owner; {_fix_it(path)}')
    config = _build(values)
    if config.password and mode & WORLD_READABLE_BIT:
        raise ConfigError(f'{path} holds a password but can be read by every user; {_fix_it(path)}')
    if config.password and not config.tls:
        _LOG.warning('%s sets a password with tls = false: the password travels unencrypted to the broker', path)
    return config
