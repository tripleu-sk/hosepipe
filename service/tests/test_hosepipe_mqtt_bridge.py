import contextlib
import inspect
import json
import logging
import os
import queue
import random
import re
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from hosepipe import api_codec, mqtt_bridge, mqtt_link, update_status
from hosepipe import mqtt_messages
from hosepipe.api_client import ApiError, ApiUnavailableError
from hosepipe.contract import (Program, StoreBusyError, StoreError, ValidationError, ValveError, Weather, Zone)
from hosepipe.core import CoreStatus
from hosepipe.mqtt_bridge import BridgeCore
from hosepipe.runner import ActiveRun
from hosepipe.mqtt_config import ConfigError, MqttConfig
from hosepipe.mqtt_link import LinkState, LinkStatus

CONFIG = MqttConfig(host='b', default_zone_minutes=7, weather_temperature_topic='w/t',
                    weather_rain_24h_topic='w/r', weather_forecast_24h_topic='w/f')
START = datetime(2027, 5, 1, 6, 0, tzinfo=timezone.utc)
STATE = 'hosepipe/state'
STATUS_TOPIC = 'hosepipe/status'


class FakeClock:
    def __init__(self):
        self.seconds = 1000.0

    def monotonic(self):
        return self.seconds

    def now(self):
        return START + timedelta(seconds=self.seconds - 1000.0)

    def advance(self, seconds):
        self.seconds += seconds


def _single_step_run(zone, remaining_seconds):
    return ActiveRun(zone=zone, program_id=None, remaining_seconds=remaining_seconds,
                     total_seconds=remaining_seconds, position=1, step_count=1, queued_zones=(),
                     queued_program_ids=())


class FakeApi:
    def __init__(self):
        self.active = None
        self.unavailable = False
        self.fail_with = None  # raised by every command
        self.calls = []
        self.reads = []
        self.weather_sources = []
        self.zones_list = [Zone(1, True, 'Lawn'), Zone(2, True)]
        self.programs_list = [Program(1, 'Morning', True, 360, frozenset({0}), ((1, 5),))]

    def _check(self):
        if self.unavailable:
            raise ApiUnavailableError('down')

    def status(self):
        self._check()
        self.reads.append('status')
        # The real codec over a real CoreStatus: the bridge is tested against the shape the daemon sends.
        status = CoreStatus(
            active=None if self.active is None else _single_step_run(**self.active), clock_valid=True,
            store_failed=False, store_error='', valves_reachable=True, automatic_allowed=True, weather=None,
            upcoming=None, last_decisions={}, close_pending=False, weather_source='')
        return api_codec.status_to_json(status, 'UTC')

    def zones(self):
        self._check()
        self.reads.append('zones')
        return list(self.zones_list)

    def programs(self):
        self._check()
        return list(self.programs_list)

    def _command(self, *call):
        self._check()
        self.calls.append(call)
        if self.fail_with is not None:
            raise self.fail_with

    def start_zone(self, zone, seconds):
        self._command('start_zone', zone, seconds)

    def stop(self):
        self._command('stop')

    def run_program(self, program_id):
        self._command('run_program', program_id)

    def set_weather(self, weather, source):
        self.weather_sources.append(source)
        self._command('set_weather', weather)


class BridgeTestCase(unittest.TestCase):
    def setUp(self):
        self.api = FakeApi()
        self.clock = FakeClock()
        self.published = []
        self.broker_connected = True
        self.core = BridgeCore(CONFIG, self.api, self.publish, self.clock)

    def publish(self, topic, payload, retain):
        if self.broker_connected:
            self.published.append((topic, payload, retain))
        return self.broker_connected

    def take(self):
        published, self.published = self.published, []
        return published

    def topics(self, published):
        return [topic for topic, _, _ in published]

    def send(self, topic, payload=b'ON', retained=False, duplicate=False):
        self.core.on_message(topic, payload, retained, duplicate)


class ConnectionTest(BridgeTestCase):
    def test_connect_publishes_online_discovery_and_state(self):
        self.core.on_connected()
        published = self.take()
        self.assertEqual((STATUS_TOPIC, 'online', True), published[0])
        topics = self.topics(published)
        self.assertIn('homeassistant/switch/hosepipe_zone_1/config', topics)
        self.assertIn('homeassistant/button/hosepipe_program_1/config', topics)
        self.assertIn(STATE, topics)
        self.assertIn('hosepipe/zone/2/state', topics)
        self.assertTrue(all(retain for _, _, retain in published))

    def test_subscriptions_include_weather_topics(self):
        self.assertEqual(['hosepipe/zone/+/set', 'hosepipe/stop/set', 'hosepipe/program/+/run',
                          'hosepipe/software/install', 'w/t', 'w/r', 'w/f'],
                         self.core.subscription_topics())

    def test_connect_while_daemon_is_down_publishes_offline_once(self):
        self.api.unavailable = True
        self.core.on_connected()
        self.core.poll()
        self.core.poll()
        self.assertEqual([(STATUS_TOPIC, 'offline', True)], self.take())

    def test_reconnect_announces_everything_again(self):
        self.core.on_connected()
        self.take()
        self.core.on_connected()
        published = self.take()
        self.assertEqual((STATUS_TOPIC, 'online', True), published[0])
        self.assertIn(STATE, self.topics(published))


class PollTest(BridgeTestCase):
    def test_state_published_only_on_change(self):
        self.core.on_connected()
        self.take()
        self.core.poll()
        self.assertEqual([], self.take())
        self.api.active = {'zone': 2, 'remaining_seconds': 60}
        self.core.poll()
        published = self.take()
        self.assertEqual({STATE, 'hosepipe/zone/2/state'}, set(self.topics(published)))
        self.assertEqual(('hosepipe/zone/2/state', 'ON', True), [p for p in published if p[0].endswith('2/state')][0])
        self.core.poll()
        self.assertEqual([], self.take())

    def test_daemon_unavailable_then_back(self):
        self.core.on_connected()
        self.take()
        self.api.unavailable = True
        for _ in range(3):
            self.core.poll()
        self.assertEqual([(STATUS_TOPIC, 'offline', True)], self.take())
        self.api.unavailable = False
        self.core.poll()
        published = self.take()
        self.assertEqual((STATUS_TOPIC, 'online', True), published[0])
        self.assertIn(STATE, self.topics(published))
        self.assertIn('homeassistant/switch/hosepipe_zone_1/config', self.topics(published))

    def test_catalog_change_republishes_discovery_with_removals(self):
        self.core.on_connected()
        self.take()
        self.api.zones_list = [Zone(1, True, 'Lawn'), Zone(2, False)]
        self.api.programs_list = []
        self.core.poll()
        self.assertEqual([], self.take())  # not due yet: the catalog is read every 30 s
        self.clock.advance(31)
        self.core.poll()
        published = self.take()
        self.assertIn(('homeassistant/switch/hosepipe_zone_2/config', '', True), published)
        self.assertIn(('homeassistant/button/hosepipe_program_1/config', '', True), published)
        self.core.poll()
        self.clock.advance(31)
        self.core.poll()
        self.assertEqual([], self.take())  # unchanged catalog: no discovery again

    def test_status_error_is_logged_and_does_not_raise(self):
        self.core.on_connected()
        self.take()
        with mock.patch.object(self.api, 'status', side_effect=ApiError('boom')), \
                self.assertLogs('hosepipe.mqtt_bridge', 'WARNING'):
            self.core.poll()
        self.assertEqual([], self.take())

    def test_malformed_status_is_logged(self):
        with mock.patch.object(self.api, 'status', return_value={}), \
                self.assertLogs('hosepipe.mqtt_bridge', 'WARNING'):
            self.core.on_connected()
        self.assertEqual([], self.take())


class CommandTest(BridgeTestCase):
    def setUp(self):
        super().setUp()
        self.core.on_connected()
        self.take()

    def test_start_zone_with_default_and_explicit_minutes(self):
        self.send('hosepipe/zone/1/set', b'ON')
        self.send('hosepipe/zone/2/set', b'{"minutes": 20}')
        self.assertEqual([('start_zone', 1, 7 * 60), ('start_zone', 2, 20 * 60)], self.api.calls)

    def test_stop_zone_only_when_that_zone_runs(self):
        self.send('hosepipe/zone/1/set', b'OFF')
        self.assertEqual([], self.api.calls)
        self.api.active = {'zone': 2, 'remaining_seconds': 5}
        self.send('hosepipe/zone/1/set', b'OFF')
        self.assertEqual([], self.api.calls)
        self.send('hosepipe/zone/2/set', b'OFF')
        self.assertEqual([('stop',)], self.api.calls)

    def test_stop_all_and_run_program(self):
        self.send('hosepipe/stop/set', b'PRESS')
        self.send('hosepipe/program/1/run', b'PRESS')
        self.assertEqual([('stop',), ('run_program', 1)], self.api.calls)

    def test_retained_and_duplicate_never_reach_the_api(self):
        for topic in ('hosepipe/zone/1/set', 'hosepipe/stop/set', 'hosepipe/program/1/run'):
            with self.assertLogs('hosepipe.mqtt_bridge', 'WARNING'):
                self.send(topic, retained=True)
            self.clock.advance(mqtt_bridge.REJECTED_LOG_INTERVAL_SECONDS)
            with self.assertLogs('hosepipe.mqtt_bridge', 'WARNING'):
                self.send(topic, duplicate=True)
            self.clock.advance(mqtt_bridge.REJECTED_LOG_INTERVAL_SECONDS)
        self.assertEqual([], self.api.calls)

    def test_rejected_message_is_logged_and_costs_nothing(self):
        self.api.reads.clear()
        with self.assertLogs('hosepipe.mqtt_bridge', 'WARNING'):
            self.send('hosepipe/zone/1/set', b'ON', retained=True)
        self.core.poll()
        self.assertEqual([], self.api.calls)
        self.assertEqual(['status'], self.api.reads)  # the poll's own status read, no catalog reload
        self.assertEqual([], self.take())

    def test_every_api_error_is_logged_and_does_not_raise(self):
        for error in (ValidationError('v'), ValveError('v'), StoreError('s'), StoreBusyError('b'), ApiError('a')):
            with self.subTest(error=error):
                self.api.fail_with = error
                with self.assertLogs('hosepipe.mqtt_bridge', 'WARNING'):
                    self.send('hosepipe/zone/1/set', b'ON')
                self.core.poll()
                self.assertIn(STATE, self.topics(self.take()))

    def test_daemon_unavailable_during_command(self):
        self.api.unavailable = True
        with self.assertLogs('hosepipe.mqtt_bridge', 'WARNING'):
            self.send('hosepipe/stop/set', b'PRESS')
            self.core.poll()
        self.assertEqual([(STATUS_TOPIC, 'offline', True)], self.take())

    def test_state_is_republished_after_a_command_even_if_unchanged(self):
        self.send('hosepipe/zone/1/set', b'ON')
        self.core.poll()
        published = self.take()
        self.assertIn(('hosepipe/zone/1/state', 'OFF', True), published)

    def test_catalog_is_read_again_after_a_command(self):
        self.api.zones_list = [Zone(1, True), Zone(2, False)]
        self.send('hosepipe/stop/set', b'PRESS')
        self.core.poll()
        self.assertIn(('homeassistant/switch/hosepipe_zone_2/config', '', True), self.take())


class WeatherTest(BridgeTestCase):
    def setUp(self):
        super().setUp()
        self.core.on_connected()
        self.take()

    def weather_calls(self):
        return [call[1] for call in self.api.calls if call[0] == 'set_weather']

    def send_all(self, temperature=b'12.5', rain=b'0', forecast=b'1.5', gap=0):
        for topic, payload in (('w/t', temperature), ('w/r', rain), ('w/f', forecast)):
            self.send(topic, payload)
            self.clock.advance(gap)

    def test_three_fresh_values_send_once_with_the_oldest_arrival(self):
        self.send_all(gap=10)
        self.core.poll()
        self.assertEqual([Weather(12.5, 0.0, 1.5, START)], self.weather_calls())
        self.assertEqual(['station'], self.api.weather_sources)  # Home Assistant's sensors are the station
        self.core.poll()
        self.assertEqual(1, len(self.weather_calls()))

    def test_missing_value_sends_nothing(self):
        self.send('w/t', b'12')
        self.send('w/r', b'0')
        self.core.poll()
        self.assertEqual([], self.weather_calls())

    def test_stale_value_sends_nothing(self):
        self.send('w/t', b'12')
        self.clock.advance(31 * 60)
        self.send('w/r', b'0')
        self.send('w/f', b'0')
        self.core.poll()
        self.assertEqual([], self.weather_calls())

    def test_values_going_stale_clear_the_reading_once(self):
        self.send_all()
        self.core.poll()
        self.clock.advance(31 * 60)
        self.send('w/t', b'13')
        self.core.poll()
        self.clock.advance(61)
        self.core.poll()
        self.assertEqual([Weather(12.5, 0.0, 1.5, START), None], self.weather_calls())

    def test_unknown_value_removes_the_reading(self):
        self.send_all()
        self.send('w/r', b'unavailable')
        self.core.poll()
        self.assertEqual([], self.weather_calls())

    def test_retained_weather_is_ignored(self):
        for topic in ('w/t', 'w/r', 'w/f'):
            self.send(topic, b'5', retained=True)
        self.core.poll()
        self.assertEqual([], self.weather_calls())

    def test_bad_weather_payload_is_logged_and_ignored(self):
        with self.assertLogs('hosepipe.mqtt_bridge', 'WARNING'):
            self.send('w/t', b'nan')
        self.assertEqual([], self.api.calls)

    def test_weather_never_opens_a_valve(self):
        self.send('w/t', b'ON')
        self.assertEqual([], [call for call in self.api.calls if call[0] != 'set_weather'])

    def test_rate_limit_and_change_only(self):
        self.send_all()
        self.core.poll()
        self.clock.advance(10)
        self.send('w/t', b'14')
        self.core.poll()
        self.assertEqual(1, len(self.weather_calls()))  # changed but sent less than a minute ago
        self.clock.advance(60)
        self.send('w/t', b'14')
        self.core.poll()
        self.assertEqual(2, len(self.weather_calls()))
        self.assertEqual(14.0, self.weather_calls()[1].outdoor_celsius)

    def test_failed_send_is_logged_and_retried_after_a_minute(self):
        self.send_all()
        self.api.fail_with = ApiError('x')
        with self.assertLogs('hosepipe.mqtt_bridge', 'WARNING'):
            self.core.poll()
        self.core.poll()
        self.assertEqual(1, len(self.weather_calls()))
        self.api.fail_with = None
        self.clock.advance(61)
        self.core.poll()
        self.assertEqual(2, len(self.weather_calls()))


class EdgeTest(unittest.TestCase):
    def test_run_without_paho_raises_a_clear_error(self):
        with mock.patch.dict(sys.modules, {'paho': None, 'paho.mqtt': None, 'paho.mqtt.client': None}):
            with self.assertRaises(mqtt_bridge.MissingMqttLibraryError) as caught:
                mqtt_bridge.run(CONFIG, FakeApi(), threading.Event())
        self.assertIn('paho-mqtt', str(caught.exception))

    def test_drain_events(self):
        core = mock.Mock()
        core.subscription_topics.return_value = ['a']
        session = mock.Mock(connected=False)
        events = queue.SimpleQueue()
        events.put(('connected', True))
        mqtt_bridge.drain_events(events, core, session)
        core.on_connected.assert_not_called()
        self.assertFalse(session.connected)

        events.put(('connected', False))
        events.put(('message', 't', b'ON', False, True))
        mqtt_bridge.drain_events(events, core, session)
        self.assertTrue(session.connected)
        session.subscribe.assert_called_once_with(['a'])
        core.on_connected.assert_called_once_with()
        core.on_message.assert_called_once_with('t', b'ON', False, True)
        self.assertTrue(events.empty())

        events.put(('disconnected',))
        mqtt_bridge.drain_events(events, core, session)
        self.assertFalse(session.connected)

    def test_session_publishes_only_while_connected(self):
        client = mock.Mock()
        session = mqtt_bridge.BrokerSession(client)
        session.publish('t', 'p', True)
        client.publish.assert_not_called()
        session.connected = True
        session.publish('t', 'p', True)
        client.publish.assert_called_once_with('t', 'p', qos=1, retain=True)


HUGE = '9' * 5000
DAEMON_ERRORS = (StoreError('s'), StoreBusyError('b'), ValveError('v'), ValidationError('x'), ApiError('a'))
SURPRISES = (RuntimeError('r'), KeyError('k'), TypeError('t'), ValueError('w'))


class HugeNumberTest(BridgeTestCase):
    def setUp(self):
        super().setUp()
        self.core.on_connected()
        self.take()

    def test_huge_numbers_are_rejected_without_raising(self):
        for topic, payload in (('hosepipe/zone/' + HUGE + '/set', b'ON'), ('hosepipe/program/' + HUGE + '/run', b'PRESS'),
                               ('hosepipe/zone/1/set', b'{"minutes": ' + HUGE.encode() + b'}'), ('w/t', HUGE.encode()),
                               ('hosepipe/zone/01/set', b'ON')):
            with self.subTest(topic=topic[:30]), self.assertLogs('hosepipe.mqtt_bridge', 'WARNING') as logs:
                self.send(topic, payload)
                self.clock.advance(mqtt_bridge.REJECTED_LOG_INTERVAL_SECONDS)
            self.assertLess(len(logs.output[0]), 600)  # the line holds a shortened topic, never all 5000 digits
        self.assertEqual([], self.api.calls)

    def test_any_exception_from_parsing_is_a_rejected_command(self):
        with mock.patch.object(mqtt_messages, 'parse_command', side_effect=RuntimeError('parser bug')), \
                self.assertLogs('hosepipe.mqtt_bridge', 'WARNING') as logs:
            self.send('hosepipe/zone/1/set', b'ON')
        self.assertIn('rejected', logs.output[0])
        self.assertEqual([], self.api.calls)


class DaemonErrorTest(BridgeTestCase):
    """Nothing the daemon answers may make poll, on_message or on_connected raise (S5)."""

    def test_typed_errors_on_reads_keep_the_bridge_online(self):
        self.core.on_connected()
        self.take()
        for error in DAEMON_ERRORS:
            for read in ('status', 'zones', 'programs'):
                with self.subTest(error=error, read=read), mock.patch.object(self.api, read, side_effect=error), \
                        self.assertLogs('hosepipe.mqtt_bridge', 'WARNING'):
                    self.clock.advance(mqtt_bridge.CATALOG_REFRESH_SECONDS)
                    self.core.poll()
                    self.core.on_connected()
                    self.send('hosepipe/zone/1/set', b'OFF')
                    self.clock.advance(mqtt_bridge.DAEMON_ERROR_LOG_INTERVAL_SECONDS)
                self.assertNotIn((STATUS_TOPIC, 'offline', True), self.take())

    def test_state_is_published_with_the_last_catalog_when_the_catalog_read_fails(self):
        self.core.on_connected()
        self.take()
        self.clock.advance(mqtt_bridge.CATALOG_REFRESH_SECONDS)
        self.api.active = {'zone': 1, 'remaining_seconds': 60}
        with mock.patch.object(self.api, 'zones', side_effect=StoreBusyError('busy')), \
                self.assertLogs('hosepipe.mqtt_bridge', 'WARNING'):
            self.core.poll()
        self.assertIn(('hosepipe/zone/1/state', 'ON', True), self.take())

    def test_typed_error_before_any_catalog_announces_nothing_and_retries(self):
        with mock.patch.object(self.api, 'zones', side_effect=StoreError('s')), \
                self.assertLogs('hosepipe.mqtt_bridge', 'WARNING'):
            self.core.on_connected()
        self.assertEqual([], self.take())
        self.core.poll()
        self.assertEqual((STATUS_TOPIC, 'online', True), self.take()[0])

    def test_any_exception_of_the_api_is_contained(self):
        for error in DAEMON_ERRORS + SURPRISES + (ApiUnavailableError('down'),):
            for method in ('status', 'zones', 'programs', 'start_zone', 'stop', 'run_program', 'set_weather'):
                with self.subTest(error=error, method=method), mock.patch.object(self.api, method, side_effect=error), \
                        self.assertLogs('hosepipe.mqtt_bridge', 'DEBUG'):
                    self.core = BridgeCore(CONFIG, self.api, self.publish, self.clock)
                    self.core.on_connected()
                    for topic, payload in (('hosepipe/zone/1/set', b'ON'), ('hosepipe/zone/1/set', b'OFF'),
                                           ('hosepipe/stop/set', b'PRESS'), ('hosepipe/program/1/run', b'PRESS'),
                                           ('w/t', b'1'), ('w/r', b'1'), ('w/f', b'1')):
                        self.send(topic, payload)
                    self.clock.advance(mqtt_bridge.WEATHER_MIN_INTERVAL_SECONDS)
                    self.core.poll()
                    self.core.poll()

    def test_malformed_status_on_stop_zone_is_contained(self):
        self.core.on_connected()
        with mock.patch.object(self.api, 'status', return_value={'active': 'zone 1'}), \
                self.assertLogs('hosepipe.mqtt_bridge', 'WARNING'):
            self.send('hosepipe/zone/1/set', b'OFF')
            self.core.poll()
        self.assertEqual([], self.api.calls)

    def test_unexpected_error_is_logged_with_traceback_once_per_type_and_minute(self):
        self.core.on_connected()
        with mock.patch.object(self.api, 'status', side_effect=RuntimeError('surprise')), \
                self.assertLogs('hosepipe.mqtt_bridge', 'ERROR') as logs:
            for _ in range(5):
                self.core.poll()
                self.clock.advance(1)
            self.clock.advance(mqtt_bridge.UNEXPECTED_ERROR_LOG_INTERVAL_SECONDS)
            self.core.poll()
        self.assertEqual(2, len(logs.records))
        # The stack is logged, the error's own text is not: it may quote what the broker sent.
        self.assertIn('File "', logs.output[0])
        self.assertIn('RuntimeError', logs.output[0])
        self.assertNotIn('surprise', logs.output[0])
        self.assertIn('4 similar lines left out', logs.output[1])


class FloodTest(BridgeTestCase):
    def setUp(self):
        super().setUp()
        self.core.on_connected()
        self.take()
        self.api.reads.clear()

    def test_rejected_messages_cost_one_rate_limited_line(self):
        with self.assertLogs('hosepipe.mqtt_bridge', 'WARNING') as logs:
            for index in range(1000):
                self.send(f'hosepipe/zone/{index + 13}/set', b'ON', retained=index % 2 == 0)
            self.clock.advance(mqtt_bridge.REJECTED_LOG_INTERVAL_SECONDS)
            self.send('hosepipe/zone/1/set', b'ON', retained=True)
        self.assertEqual(2, len(logs.output))
        self.assertIn('999 similar lines left out', logs.output[1])
        self.assertEqual(([], [], []), (self.api.calls, self.api.reads, self.take()))

    def test_accepted_commands_refresh_the_state_once_per_drain_cycle(self):
        for _ in range(20):
            self.send('hosepipe/zone/1/set', b'ON')
        self.assertEqual([], self.api.reads)
        self.core.poll()
        self.assertEqual(['status', 'zones'], self.api.reads)
        self.assertIn(STATE, self.topics(self.take()))
        self.core.poll()
        self.assertEqual([], self.take())

    def test_drain_events_is_bounded(self):
        core, session = mock.Mock(), mock.Mock()
        events = queue.SimpleQueue()
        for _ in range(mqtt_bridge.MAX_EVENTS_PER_CYCLE + 5):
            events.put(('message', 't', b'', False, False))
        mqtt_bridge.drain_events(events, core, session)
        self.assertEqual(mqtt_bridge.MAX_EVENTS_PER_CYCLE, core.on_message.call_count)
        self.assertEqual(5, events.qsize())

    def test_drain_events_stops_after_its_time_budget(self):
        core, session = mock.Mock(), mock.Mock()
        events = queue.SimpleQueue()
        for _ in range(10):
            events.put(('message', 't', b'', False, False))
        ticks = iter([0.0, 0.0, mqtt_bridge.DRAIN_TIME_BUDGET_SECONDS + 1])
        mqtt_bridge.drain_events(events, core, session, monotonic=lambda: next(ticks))
        self.assertEqual(1, core.on_message.call_count)

    def test_inbox_drops_a_flood_and_never_raises(self):
        events = queue.SimpleQueue()
        inbox = mqtt_bridge.MessageInbox(events)
        message = mock.Mock(topic='t', payload=b'x', retain=0, dup=0)
        with self.assertLogs('hosepipe.mqtt_bridge', 'WARNING') as logs:
            for _ in range(mqtt_bridge.MAX_QUEUED_EVENTS + 50):
                inbox(None, None, message)
        self.assertEqual(mqtt_bridge.MAX_QUEUED_EVENTS, events.qsize())
        self.assertEqual(1, len(logs.output))
        self.assertEqual(('message', 't', b'x', False, False), events.get_nowait())

        broken = mock.Mock(payload=b'x', retain=0, dup=0)
        type(broken).topic = mock.PropertyMock(side_effect=UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'bad'))
        with self.assertLogs('hosepipe.mqtt_bridge', 'WARNING'):
            mqtt_bridge.MessageInbox(queue.SimpleQueue())(None, None, broken)


class ConnectFailureTest(unittest.TestCase):
    def test_a_failed_connection_is_logged_rate_limited_and_without_the_login(self):
        clock = FakeClock()
        callback = mqtt_bridge.ConnectFailureLog('broker.example', 8883, clock)
        with self.assertLogs('hosepipe.mqtt_bridge', 'WARNING') as logs:
            for _ in range(5):
                callback(None, None)
            clock.advance(mqtt_bridge.CONNECT_FAILURE_LOG_INTERVAL_SECONDS)
            callback(None, None)
        self.assertEqual(2, len(logs.output))
        self.assertIn('broker.example port 8883', logs.output[0])
        self.assertIn('4 similar lines left out', logs.output[1])

    def test_the_client_gets_the_callback_and_the_password_stays_out_of_the_log(self):
        config = MqttConfig(host='broker.example', username='garden', password='secret-value')
        mqtt = mock.Mock()
        client = mqtt_bridge._build_client(mqtt, config, queue.SimpleQueue())
        self.assertIsInstance(client.on_connect_fail, mqtt_bridge.ConnectFailureLog)
        with self.assertLogs('hosepipe.mqtt_bridge', 'WARNING') as logs:
            client.on_connect_fail(client, None)
        self.assertNotIn('secret-value', ''.join(logs.output))
        self.assertNotIn('garden', ''.join(logs.output))


class DiscoveryCleanupTest(BridgeTestCase):
    SCAN_TOPIC = 'homeassistant/button/+/config'

    def removals(self, published):
        return {topic for topic, payload, retain in published if payload == '' and retain}

    def test_unused_zones_of_an_earlier_run_are_removed_on_connect(self):
        self.core.on_connected()
        removals = self.removals(self.take())
        self.assertEqual({f'homeassistant/switch/hosepipe_zone_{zone}/config' for zone in range(3, 13)}, removals)

    def test_removal_decided_while_disconnected_is_published_after_reconnect(self):
        self.core.on_connected()
        self.take()
        self.api.zones_list = [Zone(1, True, 'Lawn')]
        self.api.programs_list = []
        self.broker_connected = False
        self.clock.advance(mqtt_bridge.CATALOG_REFRESH_SECONDS)
        self.core.poll()
        self.broker_connected = True
        self.core.poll()
        self.assertEqual([], self.take())
        self.core.on_connected()
        removals = self.removals(self.take())
        self.assertIn('homeassistant/switch/hosepipe_zone_2/config', removals)
        self.assertIn('homeassistant/button/hosepipe_program_1/config', removals)

    def test_stale_program_buttons_of_an_earlier_run_are_removed(self):
        self.assertEqual(self.SCAN_TOPIC, self.core.discovery_scan_topic())
        self.core.on_connected()
        self.take()
        stale = 'homeassistant/button/hosepipe_program_9/config'
        self.send(stale, b'{"name": "old"}', retained=True)
        self.assertEqual([(stale, '', True)], self.take())
        self.send('homeassistant/button/hosepipe_program_1/config', b'{}', retained=True)  # announced now
        self.send('homeassistant/button/hosepipe_program_8/config', b'{}', retained=False)  # live, not retained
        self.send('homeassistant/button/other_program_8/config', b'{}', retained=True)  # another device
        self.send('homeassistant/button/hosepipe_x_program_8/config', b'{}', retained=True)  # prefix confusion
        self.clock.advance(mqtt_bridge.DISCOVERY_SCAN_SECONDS + 1)
        self.send('homeassistant/button/hosepipe_program_7/config', b'{}', retained=True)  # after the scan
        self.assertEqual([], self.take())
        self.assertEqual([], self.api.calls)

    def test_stale_button_seen_before_the_daemon_answers_is_removed_on_announce(self):
        self.api.unavailable = True
        self.core.on_connected()
        self.take()
        self.send('homeassistant/button/hosepipe_program_9/config', b'{}', retained=True)
        self.send('homeassistant/button/hosepipe_program_1/config', b'{}', retained=True)
        self.assertEqual([], self.take())
        self.api.unavailable = False
        self.core.poll()
        removals = self.removals(self.take())
        self.assertIn('homeassistant/button/hosepipe_program_9/config', removals)
        self.assertNotIn('homeassistant/button/hosepipe_program_1/config', removals)

    def test_a_retained_discovery_message_never_starts_anything(self):
        self.core.on_connected()
        for payload in (b'ON', b'PRESS', b'{"minutes": 5}', b'{"command_topic": "hosepipe/zone/1/set"}'):
            for topic in ('homeassistant/button/hosepipe_program_1/config', 'homeassistant/button/hosepipe_program_9/config',
                          'homeassistant/button/hosepipe_stop/config', 'homeassistant/button/x/config'):
                self.send(topic, payload, retained=True)
                self.send(topic, payload)
        self.assertEqual([], self.api.calls)

    def test_session_scans_for_a_while_then_unsubscribes(self):
        client = mock.Mock()
        now = [100.0]
        session = mqtt_bridge.BrokerSession(client, monotonic=lambda: now[0])
        session.start_discovery_scan(self.SCAN_TOPIC)
        client.subscribe.assert_called_once_with([(self.SCAN_TOPIC, 1)])
        session.end_discovery_scan_if_due()
        client.unsubscribe.assert_not_called()
        now[0] += mqtt_bridge.DISCOVERY_SCAN_SECONDS
        session.end_discovery_scan_if_due()
        session.end_discovery_scan_if_due()
        client.unsubscribe.assert_called_once_with(self.SCAN_TOPIC)

    def test_session_reports_whether_paho_took_the_message(self):
        client = mock.Mock()
        session = mqtt_bridge.BrokerSession(client)
        self.assertFalse(session.publish('t', '', True))
        session.connected = True
        client.publish.return_value = mock.Mock(rc=0)
        self.assertTrue(session.publish('t', '', True))
        client.publish.return_value = mock.Mock(rc=4)  # MQTT_ERR_NO_CONN
        self.assertFalse(session.publish('t', '', True))


class WeatherSafetyTest(BridgeTestCase):
    def setUp(self):
        super().setUp()
        self.core.on_connected()
        self.take()

    def weather_calls(self):
        return [call[1] for call in self.api.calls if call[0] == 'set_weather']

    def send_all(self, rain=b'0', forecast=b'1.5'):
        for topic, payload in (('w/t', b'12.5'), ('w/r', rain), ('w/f', forecast)):
            self.send(topic, payload)

    def test_negative_rain_or_forecast_is_rejected_by_the_bridge(self):
        for rain, forecast in ((b'-1', b'0'), (b'0', b'-0.5')):
            with self.subTest(rain=rain, forecast=forecast), self.assertLogs('hosepipe.mqtt_bridge', 'WARNING'):
                self.core = BridgeCore(CONFIG, self.api, self.publish, self.clock)
                self.send_all(rain, forecast)
                self.core.poll()
        self.assertEqual([], self.weather_calls())

    def test_negative_temperature_is_weather(self):
        self.send('w/t', b'-4')
        self.send('w/r', b'0')
        self.send('w/f', b'0')
        self.core.poll()
        self.assertEqual(-4.0, self.weather_calls()[0].outdoor_celsius)

    def test_unknown_value_after_a_reading_clears_it_once(self):
        self.send_all()
        self.core.poll()
        self.clock.advance(mqtt_bridge.WEATHER_MIN_INTERVAL_SECONDS)
        self.send('w/f', b'unavailable')
        for _ in range(3):
            self.core.poll()
            self.clock.advance(mqtt_bridge.WEATHER_MIN_INTERVAL_SECONDS)
        self.assertEqual(None, self.weather_calls()[-1])
        self.assertEqual(2, len(self.weather_calls()))

    def test_refused_weather_is_not_retried_with_the_same_values(self):
        self.send_all()
        self.api.fail_with = ValidationError('rain too high')
        with self.assertLogs('hosepipe.mqtt_bridge', 'WARNING'):
            self.core.poll()
        for _ in range(3):
            self.clock.advance(mqtt_bridge.WEATHER_MIN_INTERVAL_SECONDS)
            self.send_all()  # the same numbers again, as Home Assistant re-publishes them
            self.core.poll()
        self.assertEqual(1, len(self.weather_calls()))
        self.api.fail_with = None
        self.send('w/r', b'2')
        self.core.poll()
        self.assertEqual(2, len(self.weather_calls()))


    def test_refused_values_are_sent_again_after_the_station_value_age(self):
        self.send_all()
        self.api.fail_with = ValidationError('measured in the future')  # e.g. the device clock was wrong
        with self.assertLogs('hosepipe.mqtt_bridge', 'WARNING'):
            self.core.poll()
        self.api.fail_with = None
        self.clock.advance(mqtt_bridge.STATION_VALUE_MAX_AGE_SECONDS - 1)
        self.send_all()
        self.core.poll()
        self.assertEqual(1, len(self.weather_calls()))
        self.clock.advance(1)
        self.send_all()
        self.core.poll()
        self.assertEqual(2, len(self.weather_calls()))


MARKER = 'broker-secret-7d1e'
LOG_ALL = logging.DEBUG


class CapturingHandler(logging.Handler):
    def __init__(self):
        super().__init__(LOG_ALL)
        self.texts = []

    def emit(self, record):
        self.texts.append(logging.Formatter().format(record))


class BrokerTextNeverLoggedTest(BridgeTestCase):
    """The broker knows the password from the login and may send it back: none of it reaches the log."""

    def capture_every_log_record(self):
        handler = CapturingHandler()
        root = logging.getLogger()
        previous_level = root.level
        root.addHandler(handler)
        root.setLevel(LOG_ALL)
        self.addCleanup(root.removeHandler, handler)
        self.addCleanup(root.setLevel, previous_level)
        return handler

    def test_a_rejected_message_leaves_no_trace_of_its_topic_or_payload(self):
        handler = self.capture_every_log_record()
        self.core.on_connected()
        payload = MARKER.encode()
        messages_to_reject = [
            (f'hosepipe/zone/{MARKER}/set', payload, False, False),
            ('hosepipe/zone/1/set', payload, False, False),
            ('hosepipe/zone/1/set', b'{"minutes": "' + payload + b'"}', False, False),
            ('hosepipe/zone/1/set', payload, True, False),
            ('hosepipe/zone/1/set', payload, False, True),
            ('hosepipe/stop/set', payload, False, False),
            (f'hosepipe/program/{MARKER}/run', payload, False, False),
            ('hosepipe/program/1/run', payload, False, False),
            (f'hosepipe/{MARKER}', payload, False, False),
            ('w/t', payload, False, False),
            ('w/r', b'-1', False, False),
            ('w/t', payload, True, False),
            (f'homeassistant/button/{MARKER}/config', payload, True, False),
        ]
        for topic, message_payload, retained, duplicate in messages_to_reject:
            self.send(topic, message_payload, retained, duplicate)
            self.clock.advance(mqtt_bridge.REJECTED_LOG_INTERVAL_SECONDS)
        with mock.patch.object(mqtt_messages, 'parse_command', side_effect=RuntimeError(MARKER)):
            self.send(f'hosepipe/zone/{MARKER}/set', payload)
        self.assertEqual([], self.api.calls)
        self.assertGreaterEqual(len(handler.texts), len(messages_to_reject) - 1)
        for text in handler.texts:
            self.assertNotIn(MARKER, text)

    def test_the_inbox_logs_no_trace_of_an_unreadable_topic(self):
        handler = self.capture_every_log_record()
        broken = mock.Mock(payload=MARKER.encode(), retain=0, dup=0)
        type(broken).topic = mock.PropertyMock(side_effect=ValueError(MARKER))
        mqtt_bridge.MessageInbox(queue.SimpleQueue())(None, None, broken)
        self.assertEqual(1, len(handler.texts))
        self.assertNotIn(MARKER, handler.texts[0])

    def test_a_rejected_message_is_logged_with_its_topic_class_and_reason(self):
        with self.assertLogs('hosepipe.mqtt_bridge', 'WARNING') as logs:
            self.send(f'hosepipe/zone/{MARKER}/set', b'ON')
        self.assertIn('zone command', logs.output[0])
        self.assertIn('invalid zone', logs.output[0])


class OutgoingQueueTest(BridgeTestCase):
    MQTT_ERR_QUEUE_SIZE = 15

    def test_the_client_bounds_its_outgoing_queue(self):
        mqtt = mock.Mock()
        client = mqtt_bridge._build_client(mqtt, CONFIG, queue.SimpleQueue())
        client.max_queued_messages_set.assert_called_once_with(mqtt_bridge.MAX_QUEUED_OUTGOING_MESSAGES)
        self.assertEqual(200, mqtt_bridge.MAX_QUEUED_OUTGOING_MESSAGES)

    def test_a_publish_refused_for_a_full_queue_is_not_sent_and_tried_again(self):
        client = mock.Mock()
        session = mqtt_bridge.BrokerSession(client)
        session.connected = True
        core = BridgeCore(CONFIG, self.api, session.publish, self.clock)
        client.publish.return_value = mock.Mock(rc=self.MQTT_ERR_QUEUE_SIZE)
        core.on_connected()
        refused = [call.args[0] for call in client.publish.call_args_list]
        self.assertIn(STATE, refused)
        client.publish.reset_mock()
        client.publish.return_value = mock.Mock(rc=mqtt_bridge.PAHO_SUCCESS)
        core.poll()
        self.assertIn(STATE, [call.args[0] for call in client.publish.call_args_list])
        client.publish.reset_mock()
        core.poll()
        self.assertNotIn(STATE, [call.args[0] for call in client.publish.call_args_list])


class ClientIdTest(unittest.TestCase):
    def test_the_client_id_follows_the_base_topic(self):
        mqtt = mock.Mock()
        mqtt_bridge._build_client(mqtt, MqttConfig(host='b', base_topic='garden/front'), queue.SimpleQueue())
        self.assertEqual(mqtt_messages.client_id('garden/front'), mqtt.Client.call_args.kwargs['client_id'])


class MainTest(unittest.TestCase):
    def test_config_error_exits_with_ex_config_instead_of_a_restart_loop(self):
        with mock.patch.object(mqtt_bridge, 'load_mqtt_config', side_effect=ConfigError('bad file')), \
                mock.patch.object(mqtt_bridge.logging, 'basicConfig'), \
                mock.patch.object(mqtt_bridge, 'run') as run, \
                self.assertLogs('hosepipe.mqtt_bridge', 'ERROR'):
            self.assertEqual(78, mqtt_bridge.main())
        run.assert_not_called()
        self.assertEqual(78, mqtt_bridge.CONFIG_ERROR_EXIT_CODE)


FINGERPRINT = 'ab' * 32
OFFERED_FINGERPRINT = 'cd' * 32


class FakeReporter:
    def __init__(self):
        self.reports = []

    def report(self, state, offered_fingerprint=None):
        self.reports.append((state, offered_fingerprint))


class LinkMainTest(unittest.TestCase):
    def run_main(self, **patched):
        with mock.patch.object(mqtt_bridge.logging, 'basicConfig'), \
                mock.patch.object(mqtt_bridge.mqtt_tls, 'write_status') as write_status, \
                mock.patch.object(mqtt_bridge, 'run') as run, \
                mock.patch.object(mqtt_bridge, 'ApiClient'), \
                mock.patch.object(mqtt_bridge, 'notify_systemd'), \
                mock.patch.object(mqtt_bridge, 'idle_until_stopped') as idle, \
                mock.patch.object(mqtt_bridge, 'load_mqtt_config', **patched):
            code = mqtt_bridge.main()
        self.idle = idle
        return code, [call.args[0] for call in write_status.call_args_list], run

    def test_config_error_writes_config_error_without_a_url(self):
        with self.assertLogs('hosepipe.mqtt_bridge', 'ERROR'):
            code, written, run = self.run_main(side_effect=ConfigError('bad file'))
        self.assertEqual(78, code)
        self.assertEqual([LinkStatus(LinkState.CONFIG_ERROR, None)], written)
        run.assert_not_called()

    def test_disabled_writes_disabled_and_idles_until_stopped(self):
        # An exit right after READY=1 could count as a failed start under Type=notify and be restarted forever.
        code, written, run = self.run_main(return_value=MqttConfig(host='b', enabled=False))
        self.assertEqual(0, code)
        self.assertEqual([LinkStatus(LinkState.DISABLED, 'mqtts://b:8883')], written)
        self.idle.assert_called_once()
        run.assert_not_called()

    def test_idle_keeps_the_watchdog_fed_and_ends_when_stopped(self):
        stop_event = threading.Event()
        sent = []

        def notify(message):
            sent.append(message)
            if message == 'WATCHDOG=1':
                stop_event.set()

        with mock.patch.object(mqtt_bridge, 'notify_systemd', notify):
            mqtt_bridge.idle_until_stopped(stop_event)
        self.assertEqual(['READY=1', 'WATCHDOG=1'], sent)

    def test_enabled_writes_connecting_then_runs(self):
        code, written, run = self.run_main(return_value=MqttConfig(host='b', port=1883, tls=False))
        self.assertEqual(0, code)
        self.assertEqual([LinkStatus(LinkState.CONNECTING, 'mqtt://b:1883')], written)
        run.assert_called_once()


class PinnedStartTest(unittest.TestCase):
    """A pinned certificate that is not confirmed must never reach paho, so no login is sent."""

    def run_pinned(self, config, offered_fingerprint=OFFERED_FINGERPRINT, fetch_error=None, confirmed=False):
        stop_event = threading.Event()
        reporter = FakeReporter()
        paho = mock.Mock()

        def fetch(_host, _port, _timeout=None):
            stop_event.set()  # one round is enough
            if fetch_error:
                raise fetch_error
            return 'PEM'

        with mock.patch.object(mqtt_bridge, '_load_paho', return_value=paho), \
                mock.patch.object(mqtt_bridge.mqtt_tls, 'pin_confirmed', return_value=confirmed), \
                mock.patch.object(mqtt_bridge.mqtt_tls, 'fetch_offered_certificate', side_effect=fetch), \
                mock.patch.object(mqtt_bridge.mqtt_link, 'pem_fingerprint', return_value=offered_fingerprint), \
                mock.patch.object(mqtt_bridge.mqtt_tls, 'write_offered_certificate') as write_offered, \
                mock.patch.object(mqtt_bridge, 'notify_systemd'), \
                self.assertLogs('hosepipe.mqtt_tls', 'WARNING') if fetch_error else contextlib.nullcontext():
            mqtt_bridge.run(config, FakeApi(), stop_event, reporter)
        return paho, reporter, write_offered

    def test_unconfirmed_certificate_is_offered_and_paho_never_starts(self):
        config = MqttConfig(host='b', pin_certificate=True)
        paho, reporter, write_offered = self.run_pinned(config)
        paho.Client.assert_not_called()
        write_offered.assert_called_once_with('PEM')
        self.assertEqual([(LinkState.CERTIFICATE_UNCONFIRMED, OFFERED_FINGERPRINT)], reporter.reports)

    def test_a_certificate_that_does_not_match_is_reported_as_changed(self):
        config = MqttConfig(host='b', pin_certificate=True, certificate_fingerprint=FINGERPRINT)
        paho, reporter, _ = self.run_pinned(config)
        paho.Client.assert_not_called()
        self.assertEqual([(LinkState.CERTIFICATE_CHANGED, OFFERED_FINGERPRINT)], reporter.reports)

    def test_an_unreachable_broker_is_reported_as_unreachable(self):
        config = MqttConfig(host='b', pin_certificate=True)
        paho, reporter, write_offered = self.run_pinned(config, fetch_error=OSError('no route'))
        paho.Client.assert_not_called()
        write_offered.assert_not_called()
        self.assertEqual([(LinkState.UNREACHABLE, None)], reporter.reports)

    def test_a_confirmed_certificate_connects_with_the_pinned_context(self):
        config = MqttConfig(host='b', pin_certificate=True, certificate_fingerprint=FINGERPRINT)
        stop_event = threading.Event()
        stop_event.set()
        paho = mock.Mock()
        with mock.patch.object(mqtt_bridge, '_load_paho', return_value=paho), \
                mock.patch.object(mqtt_bridge.mqtt_tls, 'pin_confirmed', return_value=True), \
                mock.patch.object(mqtt_bridge.mqtt_tls, 'pinned_context', return_value='pinned') as pinned, \
                mock.patch.object(mqtt_bridge, 'notify_systemd'):
            mqtt_bridge.run(config, FakeApi(), stop_event, FakeReporter())
        pinned.assert_called_once_with(mqtt_link.PINNED_CERTIFICATE_PATH)
        paho.Client.return_value.tls_set_context.assert_called_once_with('pinned')

    def test_without_pinning_the_system_context_is_used_and_plain_has_none(self):
        for config, expected in ((MqttConfig(host='b'), 1), (MqttConfig(host='b', tls=False), 0)):
            with self.subTest(tls=config.tls), \
                    mock.patch.object(mqtt_bridge.mqtt_tls, 'system_context', return_value='system'):
                client = mock.Mock()
                mqtt_bridge._build_client(mock.Mock(Client=mock.Mock(return_value=client)), config,
                                          queue.SimpleQueue(), mqtt_bridge._connection_context(config))
                self.assertEqual(expected, client.tls_set_context.call_count)


class LinkEventsTest(unittest.TestCase):
    def drain(self, *events):
        queue_of_events = queue.SimpleQueue()
        for event in events:
            queue_of_events.put(event)
        link = mock.Mock()
        mqtt_bridge.drain_events(queue_of_events, mock.Mock(), mock.Mock(), link=link)
        return link

    def test_events_reach_the_link(self):
        link = self.drain(('connected', False, 0), ('disconnected',), ('connected', True, 4),
                          ('connect_failed',))
        self.assertEqual([mock.call.connected(), mock.call.disconnected(), mock.call.refused(4),
                          mock.call.connect_failed()], link.method_calls)

    def test_a_refusal_without_a_reason_is_still_handled(self):
        self.assertEqual([mock.call.refused(None)], self.drain(('connected', True)).method_calls)

    def test_paho_callbacks_enqueue_the_reason_and_the_failure(self):
        client, events = mock.Mock(), queue.SimpleQueue()
        mqtt_bridge._build_client(mock.Mock(Client=mock.Mock(return_value=client)), MqttConfig(host='b'), events)
        client.on_connect(client, None, None, mock.Mock(is_failure=True, value=5), None)
        with self.assertLogs('hosepipe.mqtt_bridge', 'WARNING'):
            client.on_connect_fail(client, None)
        self.assertEqual(('connected', True, 5), events.get_nowait())
        self.assertEqual(('connect_failed',), events.get_nowait())


class RandomApi(FakeApi):
    """Raises a random exception from every call now and then, and sometimes answers nonsense."""

    def __init__(self, randomness):
        super().__init__()
        self.random = randomness
        self.programs_list.append(Program(4294967, None, True, 60, frozenset({1}), ((2, 3),)))

    def _check(self):
        if self.random.random() < 0.25:
            raise self.random.choice(DAEMON_ERRORS + SURPRISES + (ApiUnavailableError('down'),))

    def status(self):
        if self.random.random() < 0.05:
            return self.random.choice([{}, {'active': 'x'}, {'active': {'zone': 'y'}}, {'active': None, 'upcoming': 5}])
        self.active = self.random.choice([None, {'zone': 1, 'remaining_seconds': 5}])
        return super().status()

    def _command(self, *call):
        self.calls.append(call)  # recorded before a failure: the attempt is what counts for S1
        self._check()


ZONE_TOPIC = re.compile(r'hosepipe/zone/([1-9]|1[0-2])/set')
PROGRAM_TOPIC = re.compile(r'hosepipe/program/([1-9][0-9]{0,9})/run')


class FuzzTest(unittest.TestCase):
    """S1, S2 and S5 together: random broker traffic against a daemon that fails at random."""

    MESSAGES = 4000
    TOPICS = ['hosepipe/zone/1/set', 'hosepipe/zone/12/set', 'hosepipe/zone/13/set', 'hosepipe/zone/0/set',
              'hosepipe/zone/01/set', 'hosepipe/zone/' + HUGE + '/set', 'hosepipe/zone/+/set', 'hosepipe/zone//set',
              'hosepipe/zone/1/set/x', 'hosepipe//zone/1/set', 'hosepipeX/zone/1/set', 'xhosepipe/zone/1/set',
              '/hosepipe/zone/1/set', 'hosepipe/zone/1', 'hosepipe/stop/set', 'hosepipe/stop/run',
              'hosepipe/program/1/run', 'hosepipe/program/4294967/run', 'hosepipe/program/2147483648/run',
              'hosepipe/program/' + HUGE + '/run', 'hosepipe/program/007/run', 'hosepipe/program/1/set',
              'hosepipe/state', 'hosepipe/status', 'w/t', 'w/r', 'w/f', 'w/t/x', 'homeassistant/button/hosepipe_program_1/config',
              'homeassistant/button/hosepipe_program_77/config', 'homeassistant/button/hosepipe_zone_1/config',
              'homeassistant/switch/hosepipe_zone_5/config', '', '#', 'hosepipe/zone/\u00b9/set', 'hosepipe/zone/\u0661/set']
    PAYLOADS = [b'ON', b'OFF', b'PRESS', b' PRESS ', b'press', b'', b'{"minutes": 5}', b'{"minutes": 60}',
                b'{"minutes": 61}', b'{"minutes": 0}', b'{"minutes": 05}', b'{"minutes": true}', b'{"minutes": 1e1}',
                b'{"minutes": ' + HUGE.encode() + b'}', HUGE.encode(), b'-1', b'12.5', b'nan', b'unknown', b'\xff\xfe',
                b'[' * 5000, b'{"minutes": 5, "minutes": 6}', b'ON\x00']

    def random_message(self, randomness):
        topic = randomness.choice(self.TOPICS)
        if randomness.random() < 0.1:
            topic = ''.join(randomness.choice('hosepipe/zone/program/123+#$') for _ in range(randomness.randint(0, 30)))
        payload = randomness.choice(self.PAYLOADS)
        if randomness.random() < 0.1:
            payload = bytes(randomness.randrange(256) for _ in range(randomness.randint(0, 80)))
        return topic, payload, randomness.random() < 0.3, randomness.random() < 0.2

    def expected_starts(self, topic, payload, retained, duplicate):
        """The start_zone/run_program calls a message may cause; anything else must cause none."""
        if retained or duplicate:
            return []
        text = payload.strip()
        zone = ZONE_TOPIC.fullmatch(topic)
        if zone and text == b'ON':
            return [('start_zone', int(zone.group(1)), CONFIG.default_zone_minutes * 60)]
        if zone and text in (b'{"minutes": 5}', b'{"minutes": 60}'):
            return [('start_zone', int(zone.group(1)), json.loads(text)['minutes'] * 60)]
        program = PROGRAM_TOPIC.fullmatch(topic)
        if program and text == b'PRESS' and int(program.group(1)) < 2**31:
            return [('run_program', int(program.group(1)))]
        return []

    def test_random_traffic(self):
        randomness = random.Random(20261210)
        api, clock = RandomApi(randomness), FakeClock()
        core = BridgeCore(CONFIG, api, lambda topic, payload, retain: randomness.random() < 0.9, clock)
        # A mock logger: formatting hundreds of tracebacks would make this test slow, not stronger.
        with mock.patch.object(mqtt_bridge, '_LOG') as log:
            for index in range(self.MESSAGES):
                if index % 50 == 0:
                    core.on_connected()
                topic, payload, retained, duplicate = self.random_message(randomness)
                before = len(api.calls)
                core.on_message(topic, payload, retained, duplicate)
                starts = [call for call in api.calls[before:] if call[0] in ('start_zone', 'run_program')]
                self.assertEqual(self.expected_starts(topic, payload, retained, duplicate), starts,
                                 (topic[:40], payload[:40], retained, duplicate))
                before = len(api.calls)
                core.poll()
                self.assertEqual([], [call for call in api.calls[before:] if call[0] in ('start_zone', 'run_program')])
                clock.advance(randomness.choice([0, 1, 30, 600]))
        self.assertTrue(log.error.called)  # the random surprises did reach the last line of defence


class SoftwareEntityTest(BridgeTestCase):
    """The update entity: state from the release and status files, Install through the apply request."""

    def setUp(self):
        super().setUp()
        self.files = {mqtt_bridge.RELEASE_FILE: 'v1\n'}
        self.requests = []
        self.request_error = None
        self.core = BridgeCore(CONFIG, self.api, self.publish, self.clock, read_text=self.read_text,
                               request_install=self.request_install)

    def read_text(self, path):
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]

    def request_install(self):
        if self.request_error:
            raise self.request_error
        self.requests.append('apply')

    def software(self):
        return [(payload, retain) for topic, payload, retain in self.take() if topic == 'hosepipe/software/state']

    def test_published_with_the_first_state_and_only_when_changed(self):
        self.core.poll()
        [(payload, retain)] = self.software()
        self.assertTrue(retain)
        self.assertEqual('v1', json.loads(payload)['installed_version'])
        self.core.poll()
        self.assertEqual([], self.software())
        self.files[mqtt_bridge.STATUS_FILE] = '{"phase": "writing", "version": "v2", "percent": 42}'
        self.core.poll()
        [(payload, _)] = self.software()
        self.assertEqual({'installed_version': 'v1', 'latest_version': 'v1', 'in_progress': True,
                          'update_percentage': 42, 'title': 'Hosepipe'}, json.loads(payload))

    def test_staged_version_is_the_latest(self):
        self.files[mqtt_bridge.STATUS_FILE] = '{"phase": "staged", "version": "v2"}'
        self.core.poll()
        [(payload, _)] = self.software()
        state = json.loads(payload)
        self.assertEqual(('v1', 'v2'), (state['installed_version'], state['latest_version']))

    def test_unreadable_files_mean_unknown_and_idle(self):
        self.files = {}
        self.core.poll()
        [(payload, _)] = self.software()
        self.assertEqual({'installed_version': 'unknown', 'latest_version': 'unknown', 'in_progress': False,
                          'update_percentage': None, 'title': 'Hosepipe'}, json.loads(payload))

    def test_unusable_status_text_means_idle(self):
        self.files[mqtt_bridge.STATUS_FILE] = 'not json'
        self.core.poll()
        [(payload, _)] = self.software()
        self.assertFalse(json.loads(payload)['in_progress'])

    def test_install_creates_the_request(self):
        self.core.poll()
        self.send('hosepipe/software/install', b'install')
        self.assertEqual(['apply'], self.requests)
        self.assertEqual([], self.api.calls)

    def test_other_payload_is_ignored_with_a_warning(self):
        with self.assertLogs('hosepipe.mqtt_bridge', 'WARNING'):
            self.send('hosepipe/software/install', b'PRESS')
        self.assertEqual([], self.requests)

    def test_retained_install_is_ignored(self):
        self.send('hosepipe/software/install', b'install', retained=True)
        self.assertEqual([], self.requests)

    def test_failing_request_is_logged_and_the_bridge_goes_on(self):
        self.request_error = PermissionError('denied')
        with self.assertLogs('hosepipe.mqtt_bridge', 'ERROR'):
            self.send('hosepipe/software/install', b'install')
        self.request_error = None
        self.send('hosepipe/software/install', b'install')
        self.assertEqual(['apply'], self.requests)

    def test_default_request_is_the_shared_helper(self):
        default = inspect.signature(BridgeCore).parameters['request_install'].default
        self.assertIs(update_status.create_apply_request, default)

    def test_symlink_at_the_request_path_is_not_followed_and_is_logged(self):
        with tempfile.TemporaryDirectory() as directory:
            target = os.path.join(directory, 'target')
            path = os.path.join(directory, 'apply')
            os.symlink(target, path)
            core = BridgeCore(CONFIG, self.api, self.publish, self.clock, read_text=self.read_text,
                              request_install=lambda: update_status.create_apply_request(path))
            with self.assertLogs('hosepipe.mqtt_bridge', 'ERROR'):
                core.on_message('hosepipe/software/install', b'install', False, False)
            self.assertFalse(os.path.exists(target))


if __name__ == '__main__':
    unittest.main()
