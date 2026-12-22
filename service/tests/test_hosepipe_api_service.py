import itertools
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest import mock
from zoneinfo import ZoneInfo

from hosepipe import api_codec, api_protocol
from hosepipe.api_protocol import ApiRequest, ErrorKind, Operation, decode_reply
from hosepipe.api_service import MIN_SECONDS_BETWEEN_STARTS, ApiService
from hosepipe.contract import (
    MAX_MANUAL_SECONDS, MAX_PROGRAMS, MIN_MANUAL_SECONDS, SETTING_LANGUAGE, SETTING_SETUP_DONE, SETTING_TIME_ZONE, ZONE_COUNT, Program, StoreBusyError, StoreError,
    ValveError, ValveState, WeatherRules, Zone,
)
from hosepipe.core import IrrigationCore
from hosepipe.store import open_store

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


class FakeClock:
    def __init__(self):
        self.instant = NOW
        self.seconds = 1000.0

    def now(self):
        return self.instant

    def monotonic(self):
        return self.seconds

    def advance(self, seconds):
        self.instant += timedelta(seconds=seconds)
        self.seconds += seconds


class FakeValves:
    def __init__(self):
        self.opened = []
        self.closed = 0
        self.fail = False

    def open_zone(self, zone, seconds, request_id):
        if self.fail:
            raise ValveError('valve daemon unreachable')
        self.opened.append((zone, seconds))

    def close_zone(self, request_id):
        self.closed += 1

    def state(self):
        return ValveState(0, 0)


PROGRAM = {'name': 'Morning', 'enabled': True, 'start_minute': 360, 'weekdays': [0, 2, 4],
           'zones': [{'zone': 1, 'minutes': 10}, {'zone': 2, 'minutes': 5}]}
DEFAULT_SETTINGS = {'time_zone': 'UTC', 'language': 'en', 'latitude': None, 'longitude': None, 'setup_done': False}


class ApiServiceCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp(prefix='hp')
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.store = open_store(os.path.join(self.directory, 'db'))
        self.addCleanup(self.store.close)
        self.clock = FakeClock()
        self.valves = FakeValves()
        ids = itertools.count()
        self.core = IrrigationCore(self.store, self.store, self.valves, ZoneInfo('UTC'), lambda: f'id{next(ids)}')
        self.core.start(self.clock.now(), self.clock.monotonic())
        self.service = ApiService(self.core, self.store, self.clock)
        self.request_number = 0

    def call(self, operation, **arguments):
        self.request_number += 1
        line = api_protocol.encode_request(ApiRequest(f'r{self.request_number}', operation, arguments))
        reply_line = self.service.handle_line(line)
        self.assertTrue(reply_line.endswith(b'\n'))
        return api_protocol.decode_reply(reply_line)

    def result(self, operation, **arguments):
        reply = self.call(operation, **arguments)
        self.assertTrue(reply.ok, (reply.error_kind, reply.error_message))
        return reply.result

    def assert_error(self, reply, kind):
        self.assertFalse(reply.ok)
        self.assertEqual(reply.error_kind, kind, reply.error_message)

    def use_zone(self, zone_id=1, name='Lawn'):
        self.result(Operation.SAVE_ZONE, zone={'id': zone_id, 'used': True, 'name': name})


class OperationsTest(ApiServiceCase):
    def test_status_of_an_idle_core(self):
        status = self.result(Operation.STATUS)
        self.assertEqual((status['active'], status['time_zone'], status['weather'], status['weather_source']),
                         (None, 'UTC', None, ''))

    def test_zones_lists_all_and_save_zone_changes_one(self):
        self.use_zone(3, 'Roses')
        zones = self.result(Operation.ZONES)
        self.assertEqual(len(zones), 12)
        self.assertEqual(zones[2], {'id': 3, 'used': True, 'name': 'Roses', 'photo': None})

    def test_program_is_saved_listed_and_deleted(self):
        saved = self.result(Operation.SAVE_PROGRAM, program=PROGRAM)
        self.assertGreater(saved['id'], 0)
        self.assertEqual(self.result(Operation.PROGRAMS), [saved])
        self.assertIsNone(self.result(Operation.DELETE_PROGRAM, id=saved['id']))
        self.assertEqual(self.result(Operation.PROGRAMS), [])

    def test_start_zone_opens_the_valve_and_status_names_the_zone(self):
        self.use_zone(2, 'Roses')
        self.assertIsNone(self.result(Operation.START_ZONE, zone=2, seconds=180))
        self.assertEqual(self.valves.opened, [(2, 180)])
        active = self.result(Operation.STATUS)['active']
        self.assertEqual((active['zone'], active['remaining_seconds']), (2, 180))

    def test_start_zone_runs_for_exactly_the_seconds_asked(self):
        self.use_zone()
        self.assertIsNone(self.result(Operation.START_ZONE, zone=1, seconds=25))
        self.assertEqual(self.valves.opened, [(1, 25)])
        self.assertEqual(self.result(Operation.STATUS)['active']['remaining_seconds'], 25)

    def test_start_zone_accepts_the_shortest_and_the_longest_run(self):
        self.use_zone()
        self.result(Operation.START_ZONE, zone=1, seconds=MIN_MANUAL_SECONDS)
        self.clock.advance(MIN_SECONDS_BETWEEN_STARTS)
        self.result(Operation.START_ZONE, zone=1, seconds=MAX_MANUAL_SECONDS)
        self.assertEqual(self.valves.opened, [(1, 10), (1, 3600)])

    def test_stop_closes_the_valve(self):
        self.use_zone()
        self.result(Operation.START_ZONE, zone=1, seconds=180)
        self.result(Operation.STOP)
        self.assertIsNone(self.result(Operation.STATUS)['active'])
        self.assertGreaterEqual(self.valves.closed, 1)

    def test_extend_adds_time(self):
        self.use_zone()
        self.result(Operation.START_ZONE, zone=1, seconds=60)
        self.result(Operation.EXTEND, seconds=120)
        self.assertEqual(self.result(Operation.STATUS)['active']['remaining_seconds'], 180)

    def test_run_program_waters_its_first_zone_and_skip_step_moves_on(self):
        self.use_zone(1)
        self.use_zone(2)
        program = self.result(Operation.SAVE_PROGRAM, program=PROGRAM)
        self.result(Operation.RUN_PROGRAM, id=program['id'])
        self.assertEqual(self.result(Operation.STATUS)['active']['zone'], 1)
        self.clock.advance(MIN_SECONDS_BETWEEN_STARTS)  # a skip that opens a zone counts as a start
        self.result(Operation.SKIP_STEP)
        self.assertEqual(self.result(Operation.STATUS)['active']['zone'], 2)

    def test_set_weather_is_shown_and_null_forgets_it(self):
        weather = {'outdoor_celsius': 20.0, 'rain_24h_mm': 0.0, 'forecast_24h_mm': 1.0, 'measured_at': NOW.isoformat()}
        self.result(Operation.SET_WEATHER, weather=weather)
        self.assertEqual(self.result(Operation.STATUS)['weather'], weather)
        self.result(Operation.SET_WEATHER, weather=None)
        self.assertIsNone(self.result(Operation.STATUS)['weather'])

    def test_set_weather_is_a_station_reading_unless_a_source_is_named(self):
        weather = {'outdoor_celsius': 20.0, 'rain_24h_mm': 0.0, 'forecast_24h_mm': 1.0, 'measured_at': NOW.isoformat()}
        self.result(Operation.SET_WEATHER, weather=weather)
        self.assertEqual(self.result(Operation.STATUS)['weather_source'], 'station')
        self.result(Operation.SET_WEATHER, weather=None)
        self.result(Operation.SET_WEATHER, weather=weather, source='balcony')
        self.assertEqual(self.result(Operation.STATUS)['weather_source'], 'balcony')

    def test_set_weather_refuses_the_reserved_internet_source(self):
        weather = {'outdoor_celsius': 20.0, 'rain_24h_mm': 0.0, 'forecast_24h_mm': 1.0, 'measured_at': NOW.isoformat()}
        for reading in (weather, None):
            with self.subTest(reading=reading):
                reply = self.call(Operation.SET_WEATHER, weather=reading, source='internet')
                self.assert_error(reply, ErrorKind.VALIDATION)
                self.assertIn('reserved', reply.error_message)
        self.assertIsNone(self.result(Operation.STATUS)['weather'])

    def test_set_weather_refuses_a_bad_source_and_a_reading_from_the_future(self):
        weather = {'outdoor_celsius': 20.0, 'rain_24h_mm': 0.0, 'forecast_24h_mm': 1.0, 'measured_at': NOW.isoformat()}
        for source in ('Station!', '', 5):
            with self.subTest(source=source):
                self.assert_error(self.call(Operation.SET_WEATHER, weather=weather, source=source),
                                  ErrorKind.VALIDATION)
        ahead = {**weather, 'measured_at': (NOW + timedelta(minutes=2)).isoformat()}
        self.assert_error(self.call(Operation.SET_WEATHER, weather=ahead), ErrorKind.VALIDATION)
        self.assertIsNone(self.result(Operation.STATUS)['weather'])

    def test_settings_start_at_their_defaults_and_save_settings_replies_with_all_of_them(self):
        self.assertEqual(self.result(Operation.SETTINGS), DEFAULT_SETTINGS)
        saved = self.result(Operation.SAVE_SETTINGS, settings={SETTING_LANGUAGE: 'sk'})
        self.assertEqual(saved, {**DEFAULT_SETTINGS, 'language': 'sk'})
        self.assertEqual(self.store.setting(SETTING_LANGUAGE), 'sk')

    def test_setup_done_is_saved_and_can_be_set_back(self):
        saved = self.result(Operation.SAVE_SETTINGS, settings={'setup_done': True})
        self.assertEqual(saved, {**DEFAULT_SETTINGS, 'setup_done': True})
        self.assertEqual(self.store.setting(SETTING_SETUP_DONE), 'true')
        self.assertTrue(self.result(Operation.SETTINGS)['setup_done'])
        self.assertFalse(self.result(Operation.SAVE_SETTINGS, settings={'setup_done': False})['setup_done'])

    def test_a_non_boolean_setup_done_is_refused_and_nothing_is_saved(self):
        self.assert_error(self.call(Operation.SAVE_SETTINGS, settings={'setup_done': 1}), ErrorKind.VALIDATION)
        self.assertIsNone(self.store.setting(SETTING_SETUP_DONE))

    def test_history_counts_a_finished_run(self):
        self.use_zone()
        self.result(Operation.START_ZONE, zone=1, seconds=600)
        self.clock.advance(600)
        self.core.tick(self.clock.now(), self.clock.monotonic())
        history = self.result(Operation.HISTORY, days=3)
        self.assertEqual(history['days'], [{'date': '2026-12-08', 'minutes': 0}, {'date': '2026-12-09', 'minutes': 0},
                                           {'date': '2026-12-10', 'minutes': 10}])
        self.assertEqual(list(history['last_runs']), ['1'])

    def test_history_days_follow_the_device_time_zone(self):
        self.result(Operation.SAVE_SETTINGS, settings={SETTING_TIME_ZONE: 'Asia/Tokyo'})
        # 21:00 on the 10th in UTC is the 11th in Tokyo.
        self.clock.instant = datetime(2026, 12, 10, 21, 0, tzinfo=timezone.utc)
        self.assertEqual(self.result(Operation.HISTORY, days=1)['days'][0]['date'], date(2026, 12, 11).isoformat())


class RevisionTest(ApiServiceCase):
    def revision(self):
        return self.result(Operation.STATUS)['revision']

    def test_a_saved_zone_or_setting_gives_a_new_revision(self):
        first = self.revision()
        self.use_zone(1)
        second = self.revision()
        self.result(Operation.SAVE_SETTINGS, settings={'setup_done': True})
        self.assertEqual(len({first, second, self.revision()}), 3)

    def test_reading_and_a_refused_change_keep_the_revision(self):
        first = self.revision()
        self.result(Operation.ZONES)
        self.result(Operation.PROGRAMS)
        self.assert_error(self.call(Operation.SAVE_ZONE, zone={'id': 99, 'used': True}), ErrorKind.VALIDATION)
        self.assertEqual(self.revision(), first)

    def test_a_restarted_daemon_does_not_repeat_a_revision(self):
        other = ApiService(self.core, self.store, self.clock)
        reply = api_protocol.decode_reply(other.handle_line(
            api_protocol.encode_request(ApiRequest('x', Operation.STATUS, {}))))
        self.assertNotEqual(reply.result['revision'], self.revision())


class TimeZoneSwitchTest(ApiServiceCase):
    def test_a_changed_zone_switches_the_running_core(self):
        with mock.patch.object(self.core, 'set_time_zone', wraps=self.core.set_time_zone) as switch:
            saved = self.result(Operation.SAVE_SETTINGS, settings={SETTING_TIME_ZONE: 'Europe/Bratislava'})
        switch.assert_called_once_with(ZoneInfo('Europe/Bratislava'), NOW)
        self.assertEqual(saved[SETTING_TIME_ZONE], 'Europe/Bratislava')

    def test_the_same_zone_does_not_touch_the_core(self):
        self.result(Operation.SAVE_SETTINGS, settings={SETTING_TIME_ZONE: 'UTC'})
        with mock.patch.object(self.core, 'set_time_zone') as switch:
            self.result(Operation.SAVE_SETTINGS, settings={SETTING_TIME_ZONE: 'UTC', SETTING_LANGUAGE: 'sk'})
        switch.assert_not_called()

    def test_a_failed_save_switches_the_core_back_and_stores_no_zone(self):
        original_save = self.store.save_setting

        def busy_on_language(key, value):
            if key == SETTING_LANGUAGE:
                raise StoreBusyError('locked, try again')
            original_save(key, value)

        with mock.patch.object(self.store, 'save_setting', side_effect=busy_on_language):
            reply = self.call(Operation.SAVE_SETTINGS, settings={SETTING_TIME_ZONE: 'Asia/Tokyo', SETTING_LANGUAGE: 'sk'})
        self.assert_error(reply, ErrorKind.BUSY)
        self.assertEqual(self.core.time_zone, ZoneInfo('UTC'))
        self.assertIsNone(self.store.setting(SETTING_TIME_ZONE))  # the zone is saved last, so it was never written
        self.assertEqual(self.result(Operation.STATUS)['time_zone'], 'UTC')

    def test_a_failed_save_of_the_zone_itself_switches_the_core_back(self):
        with mock.patch.object(self.store, 'save_setting', side_effect=StoreError('disk full')):
            reply = self.call(Operation.SAVE_SETTINGS, settings={SETTING_TIME_ZONE: 'Asia/Tokyo'})
        self.assert_error(reply, ErrorKind.STORE)
        self.assertEqual(self.core.time_zone, ZoneInfo('UTC'))

    def test_a_store_failure_while_switching_back_is_logged_and_the_zone_is_still_restored(self):
        switch = self.core.set_time_zone
        calls = []

        def switch_failing_on_the_way_back(zone, now):
            calls.append(zone)
            switch(zone, now)
            if len(calls) == 2:
                raise StoreError('claims failed')

        with mock.patch.object(self.store, 'save_setting', side_effect=StoreBusyError('locked')), \
                mock.patch.object(self.core, 'set_time_zone', side_effect=switch_failing_on_the_way_back), \
                self.assertLogs('hosepipe.api_service', 'WARNING'):
            reply = self.call(Operation.SAVE_SETTINGS, settings={SETTING_TIME_ZONE: 'Asia/Tokyo'})
        self.assert_error(reply, ErrorKind.BUSY)
        self.assertEqual(calls, [ZoneInfo('Asia/Tokyo'), ZoneInfo('UTC')])
        self.assertEqual(self.core.time_zone, ZoneInfo('UTC'))

    def test_an_unknown_zone_is_refused_and_nothing_is_saved(self):
        reply = self.call(Operation.SAVE_SETTINGS, settings={SETTING_TIME_ZONE: 'Mars/Base', SETTING_LANGUAGE: 'sk'})
        self.assert_error(reply, ErrorKind.VALIDATION)
        self.assertIsNone(self.store.setting(SETTING_LANGUAGE))


class StartRateLimitTest(ApiServiceCase):
    def setUp(self):
        super().setUp()
        self.use_zone(1)
        self.program = self.result(Operation.SAVE_PROGRAM, program={**PROGRAM, 'zones': [{'zone': 1, 'minutes': 1}]})

    def test_a_second_start_within_the_interval_is_refused_and_one_after_it_accepted(self):
        self.result(Operation.START_ZONE, zone=1, seconds=60)
        self.clock.advance(MIN_SECONDS_BETWEEN_STARTS - 0.5)
        for operation, arguments in ((Operation.START_ZONE, {'zone': 1, 'seconds': 120}),
                                     (Operation.RUN_PROGRAM, {'id': self.program['id']})):
            with self.subTest(operation=operation):
                reply = self.call(operation, **arguments)
                self.assert_error(reply, ErrorKind.VALIDATION)
                self.assertIn('too soon after the previous start', reply.error_message)
        self.assertEqual(self.valves.opened, [(1, 60)])
        self.clock.advance(0.5)
        self.result(Operation.RUN_PROGRAM, id=self.program['id'])
        self.assertEqual(self.valves.opened, [(1, 60), (1, 60)])

    def test_stop_is_never_limited(self):
        self.result(Operation.START_ZONE, zone=1, seconds=60)
        self.result(Operation.STOP)
        self.result(Operation.STOP)
        self.assertIsNone(self.result(Operation.STATUS)['active'])

    def test_a_skip_step_that_opens_the_next_zone_is_limited_and_counts_as_a_start(self):
        self.use_zone(2)
        two_zones = self.result(Operation.SAVE_PROGRAM, program=PROGRAM)
        self.result(Operation.RUN_PROGRAM, id=two_zones['id'])
        self.clock.advance(MIN_SECONDS_BETWEEN_STARTS - 0.5)
        reply = self.call(Operation.SKIP_STEP)
        self.assert_error(reply, ErrorKind.VALIDATION)
        self.assertIn('too soon after the previous start', reply.error_message)
        self.assertEqual(self.result(Operation.STATUS)['active']['zone'], 1)
        self.clock.advance(0.5)
        self.result(Operation.SKIP_STEP)
        self.assertEqual(self.result(Operation.STATUS)['active']['zone'], 2)
        self.assert_error(self.call(Operation.START_ZONE, zone=1, seconds=60), ErrorKind.VALIDATION)

    def test_a_skip_step_that_only_ends_the_run_is_never_limited(self):
        self.result(Operation.START_ZONE, zone=1, seconds=60)
        self.result(Operation.SKIP_STEP)
        self.assertIsNone(self.result(Operation.STATUS)['active'])

    def test_a_refused_start_does_not_count(self):
        self.assert_error(self.call(Operation.START_ZONE, zone=5, seconds=60), ErrorKind.VALIDATION)  # not used
        self.result(Operation.START_ZONE, zone=1, seconds=60)
        self.assertEqual(self.valves.opened, [(1, 60)])


class ErrorMappingTest(ApiServiceCase):
    def test_garbage_is_a_protocol_error_with_an_unreadable_id(self):
        reply = api_protocol.decode_reply(self.service.handle_line(b'garbage\n'))
        self.assert_error(reply, ErrorKind.PROTOCOL)
        self.assertEqual(reply.request_id, '?')

    def test_an_id_that_cannot_be_encoded_gets_the_unreadable_id_in_the_error(self):
        for line in (b'{"id":"\\ud800","op":"nope"}\n', b'{"id":"\\ud800","op":"status"}\n'):
            reply = api_protocol.decode_reply(self.service.handle_line(line))
            self.assert_error(reply, ErrorKind.PROTOCOL)
            self.assertEqual(reply.request_id, '?')

    def test_a_long_unknown_operation_name_is_a_protocol_error_with_a_bounded_echo(self):
        # 60 kB of a character Python's repr escapes to six: an unbounded echo overflows the reply line.
        operation = '\u200b' * (60 * 1024 // 3)
        line = json.dumps({'id': 'abc', 'op': operation}, ensure_ascii=False).encode() + b'\n'
        self.assertLess(len(line), api_protocol.MAX_LINE_BYTES)
        reply = api_protocol.decode_reply(self.service.handle_line(line))
        self.assert_error(reply, ErrorKind.PROTOCOL)
        self.assertEqual(reply.request_id, 'abc')
        self.assertLessEqual(len(reply.error_message), 100)
        self.assertTrue(reply.error_message.endswith('…'))

    def test_long_unknown_argument_and_field_names_are_cut_in_the_message(self):
        long_name = 'x' * 1000
        for operation, arguments in ((Operation.STATUS, {long_name: 1}),
                                     (Operation.SAVE_PROGRAM, {'program': {**PROGRAM, long_name: 1}})):
            with self.subTest(operation=operation):
                reply = self.call(operation, **arguments)
                self.assert_error(reply, ErrorKind.VALIDATION)
                self.assertLessEqual(len(reply.error_message), 100)

    def test_an_unknown_operation_keeps_its_readable_id(self):
        reply = api_protocol.decode_reply(self.service.handle_line(b'{"id":"abc","op":"explode"}\n'))
        self.assert_error(reply, ErrorKind.PROTOCOL)
        self.assertEqual(reply.request_id, 'abc')

    def test_validation_error(self):
        self.use_zone()
        for bad in (0, 9, 3601, True, 25.5, '25'):
            with self.subTest(seconds=bad):
                self.assert_error(self.call(Operation.START_ZONE, zone=1, seconds=bad), ErrorKind.VALIDATION)
        self.assert_error(self.call(Operation.START_ZONE, zone=1, minutes=1), ErrorKind.VALIDATION)
        self.assert_error(self.call(Operation.START_ZONE, zone=1, seconds=60, minutes=1), ErrorKind.VALIDATION)
        self.assert_error(self.call(Operation.START_ZONE, zone=1), ErrorKind.VALIDATION)
        self.assert_error(self.call(Operation.EXTEND, seconds=3601), ErrorKind.VALIDATION)
        self.assert_error(self.call(Operation.HISTORY, days=32), ErrorKind.VALIDATION)
        self.assert_error(self.call(Operation.SET_WEATHER), ErrorKind.VALIDATION)

    def test_a_core_refusal_is_a_validation_error(self):
        self.assert_error(self.call(Operation.START_ZONE, zone=5, seconds=60), ErrorKind.VALIDATION)  # not used

    def test_unknown_arguments_are_rejected_for_every_operation(self):
        for operation in Operation:
            with self.subTest(operation=operation):
                self.assert_error(self.call(operation, surprise=1), ErrorKind.VALIDATION)

    def test_valve_error(self):
        self.use_zone()
        self.valves.fail = True
        self.assert_error(self.call(Operation.START_ZONE, zone=1, seconds=60), ErrorKind.VALVE)

    def test_store_error(self):
        self.store.close()
        self.assert_error(self.call(Operation.ZONES), ErrorKind.STORE)
        self.assert_error(self.call(Operation.SETTINGS), ErrorKind.STORE)

    def test_a_database_locked_by_another_process_is_busy_not_a_store_failure(self):
        self.store.close()
        database_path = os.path.join(self.directory, 'db')
        self.store = open_store(database_path, busy_timeout_seconds=0.05)
        self.addCleanup(self.store.close)
        self.core = IrrigationCore(self.store, self.store, self.valves, ZoneInfo('UTC'), lambda: 'id')
        self.service = ApiService(self.core, self.store, self.clock)
        locker = sqlite3.connect(database_path, isolation_level=None)
        self.addCleanup(locker.close)
        locker.execute('BEGIN IMMEDIATE')
        reply = self.call(Operation.SAVE_PROGRAM, program=PROGRAM)
        self.assert_error(reply, ErrorKind.BUSY)
        self.assertIn('try again', reply.error_message)
        self.assertFalse(self.result(Operation.STATUS)['store_failed'])
        locker.rollback()
        self.assertGreater(self.result(Operation.SAVE_PROGRAM, program=PROGRAM)['id'], 0)

    def test_busy_is_reported_before_its_parent_store_error(self):
        with mock.patch.object(self.core, 'zones', side_effect=StoreBusyError('locked, try again')):
            self.assert_error(self.call(Operation.ZONES), ErrorKind.BUSY)

    def test_an_unexpected_exception_is_internal_and_leaks_nothing(self):
        secret = 'database at /var/lib/secret exploded'
        with mock.patch.object(self.core, 'zones', side_effect=RuntimeError(secret)):
            with self.assertLogs('hosepipe.api_service', 'ERROR') as logged:
                reply = self.call(Operation.ZONES)
        self.assert_error(reply, ErrorKind.INTERNAL)
        self.assertEqual(reply.error_message, 'RuntimeError')
        self.assertIn('Traceback', logged.output[0])
        self.assertIn(secret, logged.output[0])

    def test_a_reply_that_cannot_be_encoded_is_internal(self):
        with mock.patch.object(self.core, 'zones', return_value=[Zone(1)]):
            with mock.patch.object(api_codec, 'zone_to_json', return_value={'id': float('nan')}):
                with self.assertLogs('hosepipe.api_service', 'ERROR'):
                    reply = self.call(Operation.ZONES)
        self.assert_error(reply, ErrorKind.INTERNAL)

    def test_a_reply_too_large_is_internal_and_says_so(self):
        with mock.patch.object(self.core, 'zones', return_value=[Zone(1)]):
            with mock.patch.object(api_codec, 'zone_to_json', return_value={'name': 'x' * api_protocol.MAX_LINE_BYTES}):
                with self.assertLogs('hosepipe.api_service', 'ERROR'):
                    reply = self.call(Operation.ZONES)
        self.assert_error(reply, ErrorKind.INTERNAL)
        self.assertEqual(reply.error_message, 'reply too large')

    def test_status_and_history_use_the_core_zone_not_the_stored_setting(self):
        self.result(Operation.SAVE_SETTINGS, settings={SETTING_TIME_ZONE: 'Europe/Bratislava'})
        self.store.save_setting(SETTING_TIME_ZONE, 'Mars/Olympus')  # damaged behind the daemon's back
        self.assertEqual(self.result(Operation.STATUS)['time_zone'], 'Europe/Bratislava')
        with mock.patch.object(self.store, 'setting', side_effect=StoreError('settings unreadable')):
            self.assertEqual(self.result(Operation.STATUS)['time_zone'], 'Europe/Bratislava')
            self.assertEqual(len(self.result(Operation.HISTORY, days=2)['days']), 2)

    def test_a_line_of_deeply_nested_brackets_is_a_protocol_error(self):
        reply = decode_reply(self.service.handle_line(b'[' * 30000 + b']' * 30000 + b'\n'))
        self.assert_error(reply, ErrorKind.PROTOCOL)


# The longest program the store accepts: 64 characters of four UTF-8 bytes each, every zone, every day.
LONGEST_NAME = '\U0001F33B' * 64
LONGEST_RULES = WeatherRules(1.2345678901234567e+300, 2.2250738585072014e-308, -1.7976931348623157e+308, True)


class ProgramLimitTest(unittest.TestCase):
    """With the real api_codec: the most programs the store allows, each as large as possible, fit in one reply."""

    def setUp(self):
        directory = tempfile.mkdtemp(prefix='hp')
        self.addCleanup(shutil.rmtree, directory, True)
        self.store = open_store(os.path.join(directory, 'db'))
        self.addCleanup(self.store.close)
        core = IrrigationCore(self.store, self.store, FakeValves(), ZoneInfo('UTC'), lambda: 'id')
        self.service = ApiService(core, self.store, FakeClock())

    def call(self, operation, **arguments):
        line = self.service.handle_line(api_protocol.encode_request(ApiRequest('r', operation, arguments)))
        return line, decode_reply(line)

    def test_max_programs_of_the_largest_size_fit_in_one_reply_line(self):
        zone_minutes = tuple((zone_id, 60) for zone_id in range(1, ZONE_COUNT + 1))
        for start_minute in range(MAX_PROGRAMS):
            self.store.save_program(Program(0, LONGEST_NAME, True, start_minute, frozenset(range(7)), zone_minutes,
                                            LONGEST_RULES))
        line, reply = self.call(Operation.PROGRAMS)
        self.assertTrue(reply.ok, reply.error_message)
        self.assertEqual(len(reply.result), MAX_PROGRAMS)
        self.assertLessEqual(len(line), api_protocol.MAX_LINE_BYTES)

    def test_one_program_more_is_a_validation_error(self):
        for start_minute in range(MAX_PROGRAMS):
            self.store.save_program(Program(0, None, True, start_minute, frozenset({0}), ((1, 1),)))
        _line, reply = self.call(Operation.SAVE_PROGRAM, program={
            'name': None, 'enabled': True, 'start_minute': 0, 'weekdays': [0], 'zones': [{'zone': 1, 'minutes': 1}]})
        self.assertEqual((reply.ok, reply.error_kind), (False, ErrorKind.VALIDATION))
        self.assertIn(f'at most {MAX_PROGRAMS} programs', reply.error_message)


if __name__ == '__main__':
    unittest.main()
