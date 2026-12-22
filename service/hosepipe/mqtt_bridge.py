"""The optional MQTT bridge between the irrigation daemon and Home Assistant.

A separate unprivileged process: it reaches the daemon only through ApiClient, never a valve or the
database. BridgeCore is pure (no network, no clock of its own) so it can be tested; run() and main()
are the paho edge.

Its contract: nothing a broker sends can make the bridge raise or exit (S2), nothing the daemon answers
can make poll(), on_message() or on_connected() raise (S5), and a valve opens only for a fresh,
well-formed command (S1). Nothing a broker sends is written to the log: the broker knows the password from the
login and could send it back. A refused message is logged as a fixed reason and the class of its topic only.
"""
from __future__ import annotations

import logging
import queue
import signal
import sys
import threading
import time
import traceback
from datetime import datetime
from typing import Callable, Protocol

from hosepipe import mqtt_link, mqtt_tls
from hosepipe import mqtt_messages as messages
from hosepipe.api_client import ApiClient, ApiError, ApiUnavailableError
from hosepipe.contract import (SECONDS_PER_MINUTE, STATION_WEATHER_SOURCE, Program, StoreError, ValidationError,
                               ValveError, Weather, Zone)
from hosepipe.systemd_notify import notify_systemd
from hosepipe.mqtt_config import ConfigError, MqttConfig, load_mqtt_config
from hosepipe.mqtt_link import LinkState
from hosepipe.mqtt_tls import LinkReporter, LinkTracker
from hosepipe.release import RELEASE_FILE, release_name
from hosepipe.update_status import IDLE, STATUS_FILE, create_apply_request, parse_status

POLL_INTERVAL_SECONDS = 1.0
CATALOG_REFRESH_SECONDS = 30.0
# A value from Home Assistant older than this is not sent on (the daemon keeps a reading up to its own,
# longer contract.WEATHER_MAX_AGE_SECONDS; a station that stopped publishing must not look current that long).
# Values the daemon refused are not sent again for as long: a refusal caused by a wrong clock must not last.
STATION_VALUE_MAX_AGE_SECONDS = 30 * 60
WEATHER_MIN_INTERVAL_SECONDS = 60.0
OFFLINE_PUBLISH_TIMEOUT_SECONDS = 2.0
# Long enough for the broker to send every retained discovery config after the subscription.
DISCOVERY_SCAN_SECONDS = 5.0
# Per main-loop cycle, so the watchdog ping and the poll always run, even during a flood.
MAX_EVENTS_PER_CYCLE = 200
# A command can wait up to the API timeout for a hung daemon; this keeps a cycle far below WatchdogSec.
DRAIN_TIME_BUDGET_SECONDS = 10.0
# Messages waiting for the main loop; beyond this a flood is dropped instead of eating memory.
MAX_QUEUED_EVENTS = 2000
REJECTED_LOG_INTERVAL_SECONDS = 10.0
DAEMON_ERROR_LOG_INTERVAL_SECONDS = 60.0
UNEXPECTED_ERROR_LOG_INTERVAL_SECONDS = 60.0
# paho retries a failed connection every few seconds; a wrong host would otherwise repeat its line as often.
CONNECT_FAILURE_LOG_INTERVAL_SECONDS = 300.0
MQTT_QOS = 1
# Messages paho keeps for a broker that has not acknowledged them yet. A broker that withholds the
# acknowledgements must not grow the bridge's memory until systemd kills it; beyond this a publish is refused
# and counts as not sent.
MAX_QUEUED_OUTGOING_MESSAGES = 200
PAHO_SUCCESS = 0  # paho.mqtt.client.MQTT_ERR_SUCCESS
# sysexits EX_CONFIG: hosepipe-mqtt.service does not restart on it (RestartPreventExitStatus).
CONFIG_ERROR_EXIT_CODE = 78
WEATHER_FIELDS = ('temperature', 'rain', 'forecast')
# Errors with which the daemon answers; StoreBusyError is a StoreError, ApiUnavailableError an ApiError.
DAEMON_ANSWER_ERRORS = (ApiError, ValidationError, ValveError, StoreError)

_REJECTED_FORMAT = 'rejected a message on a %s topic: %s'
_WEATHER_PARSERS = {
    'temperature': messages.parse_weather_number,
    'rain': messages.parse_weather_amount,
    'forecast': messages.parse_weather_amount,
}
_NOTHING_REJECTED = object()

_LOG = logging.getLogger('hosepipe.mqtt_bridge')

Publish = Callable[[str, str, bool], bool]  # True when the message was handed to the broker client
ReadText = Callable[[str], str]  # path -> content; raises OSError when it cannot be read
MAX_SOFTWARE_FILE_CHARACTERS = 4096  # the release and status files are a few dozen bytes


def read_text_file(path: str) -> str:
    with open(path, encoding='utf-8') as file:
        return file.read(MAX_SOFTWARE_FILE_CHARACTERS)


class Clock(Protocol):
    def monotonic(self) -> float: ...
    def now(self) -> datetime: ...


def _rejection_reason(error: Exception) -> str:
    """A fixed text for the log: a CommandError's own (never broker text), else only the type of the error."""
    if isinstance(error, messages.CommandError):
        return str(error)
    return type(error).__name__


class MissingMqttLibraryError(RuntimeError):
    """paho-mqtt is not installed, so the bridge cannot connect."""


class RateLimitedLog:
    """Lines that the broker or a sick daemon could trigger many times a second: at most one per key and
    interval, followed by how many were left out, so a flood cannot fill the journal. One thread only."""

    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._last_logged_at: dict[object, float] = {}
        self._left_out: dict[object, int] = {}

    def warning(self, key: object, interval_seconds: float, message: str, *arguments: object) -> None:
        left_out = self._take_turn(key, interval_seconds)
        if left_out is not None:
            _LOG.warning(*self._with_count(message, arguments, left_out))

    def unexpected(self, where: str, error: Exception) -> None:
        """With its traceback, once per exception type and minute."""
        left_out = self._take_turn(type(error), UNEXPECTED_ERROR_LOG_INTERVAL_SECONDS)
        if left_out is None:
            return
        # The stack only, without the error's text: that text may quote what the broker sent.
        stack = ''.join(traceback.format_tb(error.__traceback__))
        _LOG.error(*self._with_count('unexpected %s in %s; the bridge goes on; traceback:\n%s',
                                     (type(error).__name__, where, stack), left_out))

    def _take_turn(self, key: object, interval_seconds: float) -> int | None:
        """None while the key is muted, else how many lines were muted since its last one."""
        now = self._clock.monotonic()
        last = self._last_logged_at.get(key)
        if last is not None and now - last < interval_seconds:
            self._left_out[key] = self._left_out.get(key, 0) + 1
            return None
        self._last_logged_at[key] = now
        return self._left_out.pop(key, 0)

    @staticmethod
    def _with_count(message: str, arguments: tuple, left_out: int) -> tuple:
        if not left_out:
            return (message, *arguments)
        return (message + ' (%d similar lines left out)', *arguments, left_out)


class WeatherForwarder:
    """Passes Home Assistant's weather to the daemon: all three values while they are fresh, and None once
    any of them is not, so the daemon stops using a reading the bridge gave it."""

    def __init__(self, config: MqttConfig, api, clock: Clock, log: RateLimitedLog) -> None:
        self._api = api
        self._clock = clock
        self._log = log
        self._topic_fields = {
            topic: field for field, topic in zip(WEATHER_FIELDS, config.weather_topics) if topic is not None}
        # field -> (value, arrival on the monotonic clock, arrival as a date)
        self._values: dict[str, tuple[float, float, datetime]] = {}
        self._daemon_holds: Weather | None = None  # what the daemon has from the bridge; None = nothing
        self._rejected_values: object = _NOTHING_REJECTED  # refused by the daemon as invalid
        self._rejected_at = 0.0  # monotonic; the refused values are sent again STATION_VALUE_MAX_AGE_SECONDS later
        self._attempted_at: float | None = None

    def topics(self) -> list[str]:
        return list(self._topic_fields)

    def handles(self, topic: str) -> bool:
        return topic in self._topic_fields

    def forget_sent(self) -> None:
        self._daemon_holds = None  # a restarted daemon has forgotten the weather

    def on_message(self, topic: str, payload: bytes, retained: bool) -> None:
        # A retained value is as old as the broker's last restart, but would look as fresh as the moment
        # we received it. Home Assistant must publish sensor states with retain false.
        if retained:
            self._log.warning('retained weather', REJECTED_LOG_INTERVAL_SECONDS,
                              'ignoring a retained %s value', messages.WEATHER_TOPIC)
            return
        field = self._topic_fields[topic]
        try:
            value = _WEATHER_PARSERS[field](payload)
        except Exception as error:
            # Whatever parsing raises, the value is refused: nothing a broker sends may stop the bridge.
            self._log.warning('rejected weather', REJECTED_LOG_INTERVAL_SECONDS, _REJECTED_FORMAT,
                              messages.WEATHER_TOPIC, _rejection_reason(error))
            return
        if value is None:
            self._values.pop(field, None)
            return
        self._values[field] = (value, self._clock.monotonic(), self._clock.now())

    def send_if_due(self) -> None:
        wanted = self._fresh_weather()
        now = self._clock.monotonic()
        if wanted == self._daemon_holds or self._was_refused_recently(wanted, now):
            return
        if self._attempted_at is not None and now - self._attempted_at < WEATHER_MIN_INTERVAL_SECONDS:
            return
        self._attempted_at = now  # also after a failure: try again in a minute, not every second
        try:
            self._api.set_weather(wanted, source=STATION_WEATHER_SOURCE)
        except ValidationError as error:
            self._rejected_values = _values_of(wanted)
            self._rejected_at = now
            self._log.warning('weather refused', DAEMON_ERROR_LOG_INTERVAL_SECONDS,
                              'the daemon refused the weather as invalid; these values wait %d s before they are '
                              'sent again: %s', STATION_VALUE_MAX_AGE_SECONDS, error)
            return
        except DAEMON_ANSWER_ERRORS as error:
            self._log.warning('weather failed', DAEMON_ERROR_LOG_INTERVAL_SECONDS,
                              'the daemon did not take the weather; trying again in a minute: %s', error)
            return
        self._daemon_holds = wanted

    def _was_refused_recently(self, wanted: Weather | None, now: float) -> bool:
        if _values_of(wanted) != self._rejected_values:
            return False
        return now - self._rejected_at < STATION_VALUE_MAX_AGE_SECONDS

    def _fresh_weather(self) -> Weather | None:
        if len(self._values) != len(WEATHER_FIELDS):
            return None
        now = self._clock.monotonic()
        if any(now - arrived > STATION_VALUE_MAX_AGE_SECONDS for _, arrived, _ in self._values.values()):
            return None
        oldest_arrival = min(arrived_at for _, _, arrived_at in self._values.values())
        return Weather(
            outdoor_celsius=self._values['temperature'][0],
            rain_24h_mm=self._values['rain'][0],
            forecast_24h_mm=self._values['forecast'][0],
            measured_at=oldest_arrival,
        )


def _values_of(weather: Weather | None) -> tuple[float, float, float] | None:
    # Without measured_at: the same numbers sent again by Home Assistant arrive with a new time.
    if weather is None:
        return None
    return (weather.outdoor_celsius, weather.rain_24h_mm, weather.forecast_24h_mm)


class BridgeCore:
    """Everything the bridge decides. Its entry points on_connected, on_message and poll never raise."""

    def __init__(self, config: MqttConfig, api, publish: Publish, clock: Clock, *,
                 read_text: ReadText = read_text_file,
                 request_install: Callable[[], None] = create_apply_request) -> None:
        self._read_text = read_text
        self._request_install = request_install
        self._config = config
        self._api = api
        self._publish = publish
        self._clock = clock
        self._log = RateLimitedLog(clock)
        self._weather = WeatherForwarder(config, api, clock, self._log)
        self._daemon_online: bool | None = None  # None = not yet known on this broker connection
        self._zones: list[Zone] = []
        self._programs: list[Program] = []
        self._catalog_loaded_at: float | None = None
        self._catalog_refresh_requested = False
        self._state_refresh_requested = False
        self._announced: frozenset[str] = frozenset()
        # Empty retained configs still to publish; kept until the broker client has taken them.
        self._pending_removals: set[str] = set()
        self._published: dict[str, tuple[str, bool]] = {}
        self._discovery_scan_ends_at: float | None = None

    def subscription_topics(self) -> list[str]:
        return messages.command_subscriptions(self._config.base_topic) + self._weather.topics()

    def discovery_scan_topic(self) -> str:
        return messages.program_discovery_scan_topic(self._config)

    # Entry points

    def on_connected(self) -> None:
        """A fresh broker session: everything is announced again as soon as the daemon answers."""
        self._guarded('on_connected', self._start_session)

    def on_message(self, topic: str, payload: bytes, retained: bool, duplicate: bool) -> None:
        self._guarded('on_message', lambda: self._route(topic, payload, retained, duplicate))

    def poll(self) -> None:
        self._guarded('poll', self._poll_daemon)
        self._guarded('weather forwarding', self._weather.send_if_due)

    def _guarded(self, where: str, action: Callable[[], None]) -> None:
        try:
            action()
        except Exception as error:
            # Last line of defence: a surprise from the broker, the daemon or a bug of ours is logged with its
            # traceback and the bridge goes on; a restart would only run into the same input again.
            self._log.unexpected(where, error)

    def _start_session(self) -> None:
        self._daemon_online = None
        # An earlier run may have announced zones that are unused now; announcing removes them.
        self._pending_removals |= messages.zone_discovery_topics(self._config)
        self._discovery_scan_ends_at = self._clock.monotonic() + DISCOVERY_SCAN_SECONDS
        self.poll()

    # Messages

    def _route(self, topic: str, payload: bytes, retained: bool, duplicate: bool) -> None:
        if self._weather.handles(topic):
            self._weather.on_message(topic, payload, retained)
        elif messages.is_discovery_scan_topic(self._config, topic):
            self._on_discovery_config(topic, retained)
        else:
            self._on_command(topic, payload, retained, duplicate)

    def _on_discovery_config(self, topic: str, retained: bool) -> None:
        # Retained discovery configs are the ONLY retained messages the bridge acts on, and only to remove
        # its own stale program buttons: nothing on this path can start anything. Other devices' buttons and
        # live configs (our own echo among them) are the expected traffic of the scan subscription.
        if not retained or not self._discovery_scan_running() or topic in self._announced:
            return
        if not messages.is_own_program_discovery_topic(self._config, topic):
            return
        self._pending_removals.add(topic)
        if self._daemon_online is True:  # the catalog is known, so the button is really gone
            self._flush_removals()

    def _discovery_scan_running(self) -> bool:
        ends_at = self._discovery_scan_ends_at
        return ends_at is not None and self._clock.monotonic() <= ends_at

    def _on_command(self, topic: str, payload: bytes, retained: bool, duplicate: bool) -> None:
        try:
            command = messages.parse_command(self._config, topic, payload, retained, duplicate)
        except Exception as error:
            # Whatever parsing raises, the message is refused, at the cost of one rate-limited line: a flood
            # of refused messages can neither stop the bridge, nor starve it, nor fill the journal.
            self._log.warning('rejected command', REJECTED_LOG_INTERVAL_SECONDS, _REJECTED_FORMAT,
                              messages.topic_class(self._config, topic), _rejection_reason(error))
            return
        # Home Assistant's optimistic switch must snap back to the truth: the next poll republishes everything.
        self._state_refresh_requested = True
        try:
            self._execute(command)
        except DAEMON_ANSWER_ERRORS as error:
            # ApiUnavailableError included: the next poll finds the daemon down and reports it offline.
            self._log.warning(('failed command', type(error)), REJECTED_LOG_INTERVAL_SECONDS,
                              'command on a %s topic failed: %s', messages.topic_class(self._config, topic), error)

    def _execute(self, command: messages.Command) -> None:
        if isinstance(command, messages.StartZone):
            minutes = command.minutes or self._config.default_zone_minutes
            self._api.start_zone(command.zone, minutes * SECONDS_PER_MINUTE)
        elif isinstance(command, messages.StopZone):
            active = self._api.status().get('active')
            # Stopping stops whatever runs: only do it when it is the zone the person switched off.
            if isinstance(active, dict) and active.get('zone') == command.zone:
                self._api.stop()
        elif isinstance(command, messages.StopAll):
            self._api.stop()
        elif isinstance(command, messages.RunProgram):
            self._api.run_program(command.program_id)
        elif isinstance(command, messages.InstallUpdate):
            self._install_update()

    def _install_update(self) -> None:
        # The device side refuses while watering or when nothing is staged, so no check here.
        try:
            self._request_install()
        except OSError as error:
            _LOG.error('cannot ask the device to install the update: %s', error)

    def _software_message(self) -> tuple[str, str, bool]:
        try:
            installed = release_name(self._read_text(RELEASE_FILE))
        except (OSError, ValueError):  # ValueError: not UTF-8
            installed = None
        try:
            status = parse_status(self._read_text(STATUS_FILE))
        except (OSError, ValueError):
            status = IDLE
        return messages.software_state_message(self._config, installed, status)

    # Polling

    def _poll_daemon(self) -> None:
        try:
            self._sync_with_daemon()
        except ApiUnavailableError as error:
            self._mark_daemon_offline(error)
        except DAEMON_ANSWER_ERRORS as error:
            # The daemon answered but is unhealthy: it stays online, what was published stands, and the
            # next poll tries again.
            self._log.warning(('daemon error', type(error)), DAEMON_ERROR_LOG_INTERVAL_SECONDS,
                              'the irrigation daemon answered with an error: %s', error)
        except messages.StatusError as error:
            self._log.warning('unusable status', DAEMON_ERROR_LOG_INTERVAL_SECONDS,
                              'unusable status from the irrigation daemon: %s', error)

    def _sync_with_daemon(self) -> None:
        status = self._api.status()
        if self._state_refresh_requested:
            self._state_refresh_requested = False
            self._published.clear()
            self._catalog_refresh_requested = True
        catalog_changed = self._refresh_catalog_if_due()
        if self._daemon_online is not True:
            self._announce(status)
            return
        if catalog_changed:
            self._publish_discovery()
        self._publish_changed(self._state_messages(status))

    def _state_messages(self, status: dict) -> list[tuple[str, str, bool]]:
        return messages.state_messages(self._config, status, self._zones) + [self._software_message()]

    def _catalog_due(self) -> bool:
        if self._catalog_loaded_at is None or self._catalog_refresh_requested:
            return True
        return self._clock.monotonic() - self._catalog_loaded_at >= CATALOG_REFRESH_SECONDS

    def _refresh_catalog_if_due(self) -> bool:
        """Whether zones or programs changed. A daemon error keeps the catalog read before, if there is one."""
        if not self._catalog_due():
            return False
        try:
            zones, programs = self._api.zones(), self._api.programs()
        except ApiUnavailableError:
            raise
        except DAEMON_ANSWER_ERRORS as error:
            if self._catalog_loaded_at is None:
                raise  # nothing to announce with yet
            self._log.warning(('catalog error', type(error)), DAEMON_ERROR_LOG_INTERVAL_SECONDS,
                              'cannot read zones and programs, keeping the last ones: %s', error)
            return False
        self._catalog_loaded_at = self._clock.monotonic()
        self._catalog_refresh_requested = False
        changed = (zones, programs) != (self._zones, self._programs)
        self._zones, self._programs = zones, programs
        return changed

    def _mark_daemon_offline(self, error: ApiUnavailableError) -> None:
        if self._daemon_online is False:
            return
        _LOG.warning('the irrigation daemon is unavailable: %s', error)
        self._daemon_online = False
        self._publish(messages.availability_topic(self._config.base_topic), messages.OFFLINE, True)

    def _announce(self, status: dict) -> None:
        # Build before publishing: a malformed status must not leave a half-announced device.
        state = self._state_messages(status)
        self._daemon_online = True
        self._weather.forget_sent()
        self._published.clear()
        self._publish(messages.availability_topic(self._config.base_topic), messages.ONLINE, True)
        self._publish_discovery()
        self._publish_changed(state)

    def _publish_discovery(self) -> None:
        discovery = messages.discovery_messages(
            self._config, self._zones, self._programs, self._announced | self._pending_removals)
        self._announced = messages.announced_topics(discovery)
        self._pending_removals = {topic for topic, payload in discovery if not payload}
        for topic, payload in discovery:
            if payload:
                self._publish(topic, payload, True)
        self._flush_removals()

    def _flush_removals(self) -> None:
        # A removal lost while the broker is away would leave a dead entity in Home Assistant for good.
        for topic in sorted(self._pending_removals):
            if self._publish(topic, '', True):
                self._pending_removals.discard(topic)

    def _publish_changed(self, state: list[tuple[str, str, bool]]) -> None:
        for topic, payload, retain in state:
            # Only what the broker client took counts as published; the rest is tried again on the next poll.
            if self._published.get(topic) != (payload, retain) and self._publish(topic, payload, retain):
                self._published[topic] = (payload, retain)


# Edge: paho

class BrokerSession:
    """The paho client plus whether the broker connection is up. Used from the main loop only."""

    def __init__(self, client, monotonic: Callable[[], float] = time.monotonic) -> None:
        self._client = client
        self._monotonic = monotonic
        self.connected = False
        self._scan_topic: str | None = None
        self._scan_ends_at = 0.0

    def subscribe(self, topics: list[str]) -> None:
        self._client.subscribe([(topic, MQTT_QOS) for topic in topics])

    def start_discovery_scan(self, topic: str) -> None:
        self.subscribe([topic])
        self._scan_topic = topic
        self._scan_ends_at = self._monotonic() + DISCOVERY_SCAN_SECONDS

    def end_discovery_scan_if_due(self) -> None:
        # Only the retained configs sent right after subscribing matter; kept longer, the subscription would
        # deliver every discovery change of the whole Home Assistant installation.
        if self._scan_topic is None or self._monotonic() < self._scan_ends_at:
            return
        self._client.unsubscribe(self._scan_topic)
        self._scan_topic = None

    def publish(self, topic: str, payload: str, retain: bool) -> bool:
        # Everything is announced again on reconnect, so nothing is queued while the broker is away.
        if not self.connected:
            return False
        info = self._client.publish(topic, payload, qos=MQTT_QOS, retain=retain)
        # A full outgoing queue (MQTT_ERR_QUEUE_SIZE) is no success either: the caller counts it as not sent.
        return info.rc == PAHO_SUCCESS


class MessageInbox:
    """paho's on_message callback, run on paho's own thread: it only queues the message for the main loop.

    It never raises, because an exception would end paho's network thread, and it drops messages once
    MAX_QUEUED_EVENTS wait, so a flood cannot exhaust the memory.
    """

    def __init__(self, events: queue.SimpleQueue) -> None:
        self._events = events
        self._log = RateLimitedLog(_SystemClock())  # its own: a RateLimitedLog serves one thread

    def __call__(self, _client, _userdata, message) -> None:
        if self._events.qsize() >= MAX_QUEUED_EVENTS:
            self._log.warning('flood', REJECTED_LOG_INTERVAL_SECONDS,
                              'more than %d messages wait; dropping new ones', MAX_QUEUED_EVENTS)
            return
        try:
            event = ('message', message.topic, bytes(message.payload), bool(message.retain), bool(message.dup))
        except Exception as error:
            # paho decodes the topic here; a broken one from the broker must not end paho's thread. Only the
            # type is logged: the error's text may quote the topic.
            self._log.warning('unreadable message', REJECTED_LOG_INTERVAL_SECONDS,
                              'dropping an unreadable message: %s', type(error).__name__)
            return
        self._events.put(event)


class ConnectFailureLog:
    """paho's on_connect_fail callback, run on paho's own thread when a connection attempt fails.

    Without it a wrong host or port or a failed TLS handshake logs nothing at all. paho hands over no reason,
    so the line names where the bridge tried to connect: host and port only, never the login.
    """

    def __init__(self, host: str, port: int, clock: Clock | None = None,
                 events: queue.SimpleQueue | None = None) -> None:
        self._host = host
        self._port = port
        self._events = events  # the main loop finds out why it failed, for the status
        self._log = RateLimitedLog(clock or _SystemClock())  # its own: a RateLimitedLog serves one thread

    def __call__(self, _client, _userdata) -> None:
        self._log.warning('connect failed', CONNECT_FAILURE_LOG_INTERVAL_SECONDS,
                          'cannot connect to the MQTT broker at %s port %d; check host, port and TLS in the '
                          'configuration; retrying', self._host, self._port)
        if self._events is not None:
            self._events.put(('connect_failed',))


def handle_event(event: tuple, core: BridgeCore, session, link: LinkTracker | None = None) -> None:
    """`link`: told how the connection goes, for the status the display shows."""
    kind = event[0]
    if kind == 'message':
        _, topic, payload, retained, duplicate = event
        core.on_message(topic, payload, retained, duplicate)
    elif kind == 'disconnected':
        session.connected = False
        _LOG.warning('disconnected from the MQTT broker')
        if link:
            link.disconnected()
    elif kind == 'connect_failed':
        if link:
            link.connect_failed()
    elif kind == 'connected':
        if event[1]:
            _LOG.warning('the MQTT broker refused the connection')
            if link:
                link.refused(event[2] if len(event) > 2 else None)
            return
        if link:
            link.connected()
        session.connected = True
        session.subscribe(core.subscription_topics())
        session.start_discovery_scan(core.discovery_scan_topic())
        core.on_connected()


def drain_events(events: queue.SimpleQueue, core: BridgeCore, session,
                 monotonic: Callable[[], float] = time.monotonic, link: LinkTracker | None = None) -> None:
    """Handles what waits, but at most MAX_EVENTS_PER_CYCLE events and DRAIN_TIME_BUDGET_SECONDS per call."""
    started_at = monotonic()
    for _ in range(MAX_EVENTS_PER_CYCLE):
        if monotonic() - started_at > DRAIN_TIME_BUDGET_SECONDS:
            return
        try:
            event = events.get_nowait()
        except queue.Empty:
            return
        handle_event(event, core, session, link)


def _load_paho():
    try:
        import paho.mqtt.client as mqtt
    except ImportError as error:
        raise MissingMqttLibraryError('paho-mqtt (version 2) is not installed; the MQTT bridge needs it') from error
    return mqtt


def _build_client(mqtt, config: MqttConfig, events: queue.SimpleQueue, context=None):
    """`context`: the ssl.SSLContext to connect with, None for a plain connection."""
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=messages.client_id(config.base_topic))
    client.max_queued_messages_set(MAX_QUEUED_OUTGOING_MESSAGES)
    if config.username:
        client.username_pw_set(config.username, config.password)
    if context is not None:
        client.tls_set_context(context)
    client.will_set(messages.availability_topic(config.base_topic), messages.OFFLINE, qos=MQTT_QOS, retain=True)
    # Callbacks run on the paho thread: they only enqueue, the main loop does the work.
    client.on_connect = lambda _client, _userdata, _flags, reason_code, _properties: (
        events.put(('connected', reason_code.is_failure, reason_code.value)))
    client.on_disconnect = lambda _client, _userdata, _flags, _reason_code, _properties: (
        events.put(('disconnected',)))
    client.on_message = MessageInbox(events)
    client.on_connect_fail = ConnectFailureLog(config.host, config.port, events=events)
    client.connect_async(config.host, config.port)
    return client


class _SystemClock:
    def monotonic(self) -> float:
        return time.monotonic()

    def now(self) -> datetime:
        return datetime.now().astimezone()


def _publish_offline(client, base_topic: str) -> None:
    info = client.publish(messages.availability_topic(base_topic), messages.OFFLINE, qos=MQTT_QOS, retain=True)
    try:
        info.wait_for_publish(OFFLINE_PUBLISH_TIMEOUT_SECONDS)
    except (RuntimeError, ValueError) as error:
        # The broker's last will says the same; a failed goodbye must not stop the shutdown.
        _LOG.warning('could not publish offline: %s', error)


def _connection_context(config: MqttConfig):
    if not config.tls:
        return None
    if config.pin_certificate:
        return mqtt_tls.pinned_context(mqtt_link.PINNED_CERTIFICATE_PATH)
    return mqtt_tls.system_context()


def idle_until_stopped(stop_event: threading.Event) -> None:
    """Switched off: no broker, no API, only the watchdog, until systemd stops the unit (a save restarts it)."""
    notify_systemd('READY=1')
    while not stop_event.is_set():
        notify_systemd('WATCHDOG=1')
        stop_event.wait(POLL_INTERVAL_SECONDS)


def _offer_certificate_until_stopped(config: MqttConfig, reporter: LinkReporter, stop_event: threading.Event) -> None:
    """Pinning is chosen but no certificate is confirmed: paho never starts, so no login leaves the device. The
    broker's certificate is offered to the display, and offered again to keep the status current."""
    notify_systemd('READY=1')
    next_offer_at = time.monotonic()
    while not stop_event.is_set():
        if time.monotonic() >= next_offer_at:
            mqtt_tls.offer_certificate(config, reporter)
            next_offer_at = time.monotonic() + mqtt_tls.OFFER_RETRY_SECONDS
        notify_systemd('WATCHDOG=1')
        stop_event.wait(POLL_INTERVAL_SECONDS)


def run(config: MqttConfig, api, stop_event: threading.Event, reporter: LinkReporter | None = None) -> None:
    mqtt = _load_paho()
    reporter = reporter or LinkReporter(config.broker_url, mqtt_tls.write_status)
    if config.pin_certificate and not mqtt_tls.pin_confirmed(config.certificate_fingerprint):
        _offer_certificate_until_stopped(config, reporter, stop_event)
        return
    events: queue.SimpleQueue = queue.SimpleQueue()
    context = _connection_context(config)
    client = _build_client(mqtt, config, events, context)
    session = BrokerSession(client)
    link = LinkTracker(config, reporter, context)
    core = BridgeCore(config, api, session.publish, _SystemClock())
    client.loop_start()
    try:
        notify_systemd('READY=1')
        while not stop_event.is_set():
            drain_events(events, core, session, link=link)
            session.end_discovery_scan_if_due()
            core.poll()
            notify_systemd('WATCHDOG=1')
            stop_event.wait(POLL_INTERVAL_SECONDS)
    finally:
        if session.connected:
            _publish_offline(client, config.base_topic)
        client.disconnect()
        client.loop_stop()


def main() -> int:
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(name)s: %(message)s')
    try:
        config = load_mqtt_config()
    except ConfigError as error:
        # A restart cannot fix the file: this exit code stops systemd from restarting every few seconds.
        _LOG.error('%s', error)
        LinkReporter(None, mqtt_tls.write_status).report(LinkState.CONFIG_ERROR)
        return CONFIG_ERROR_EXIT_CODE
    reporter = LinkReporter(config.broker_url, mqtt_tls.write_status)
    stop_event = threading.Event()
    for signal_number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signal_number, lambda _number, _frame: stop_event.set())
    if not config.enabled:
        # Stays running, idle: an exit right after READY=1 can reach systemd before the notification and count as
        # a failed start (Type=notify), which Restart=on-failure would repeat every few seconds.
        reporter.report(LinkState.DISABLED)
        _LOG.info('the MQTT bridge is switched off in the configuration (enabled = false)')
        idle_until_stopped(stop_event)
        return 0
    reporter.report(LinkState.CONNECTING)
    api = ApiClient()
    try:
        run(config, api, stop_event, reporter)
    finally:
        api.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
