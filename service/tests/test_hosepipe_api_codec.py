import dataclasses
import itertools
import json
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest import mock
from zoneinfo import ZoneInfo

from hosepipe import api_codec
from hosepipe.contract import (
    DEFAULT_LANGUAGE, DEFAULT_TIME_ZONE, SETTING_LANGUAGE, SETTING_LATITUDE, SETTING_LONGITUDE,
    SETTING_SETUP_DONE, SETTING_TIME_ZONE, Program, RunOutcome, RunRecord, ValidationError, ValveError, ValveState,
    Weather, WeatherRules, Zone,
)
from hosepipe.core import IrrigationCore
from hosepipe.store import open_store

ZONE = ZoneInfo('Europe/Bratislava')
TODAY = date(2026, 12, 9)
SIX_AM = 6 * 60
EVERY_DAY = frozenset(range(7))
UTC = timezone.utc


def at(hour, minute=0, second=0):
    return datetime(2026, 12, 9, hour, minute, second, tzinfo=ZONE)


def monotonic(now):
    return (now - datetime(2026, 1, 1, tzinfo=UTC)).total_seconds()


def through_json(value):
    return json.loads(json.dumps(value, allow_nan=False))


class FakeValves:
    def __init__(self):
        self.zone, self.deadline, self.clock = None, 0.0, 0.0

    def open_zone(self, zone, seconds, request_id):
        self.zone, self.deadline = zone, self.clock + seconds

    def close_zone(self, request_id):
        self.zone = None

    def state(self):
        if self.zone is None or self.clock >= self.deadline:
            return ValveState(0, 0)
        return ValveState(self.zone, int(self.deadline - self.clock))


class AssertsInvalid(unittest.TestCase):
    def assertInvalid(self, function, argument, field):
        with self.assertRaises(ValidationError) as caught:
            function(argument)
        self.assertIn(field, str(caught.exception))


class ZoneCodecTest(AssertsInvalid):
    def test_round_trip(self):
        for zone in (Zone(3, True, 'Lawn', 'lawn.jpg'), Zone(12)):
            self.assertEqual(api_codec.zone_from_json(through_json(api_codec.zone_to_json(zone))), zone)

    def test_name_and_photo_are_optional(self):
        self.assertEqual(api_codec.zone_from_json({'id': 1, 'used': True}), Zone(1, True))

    def test_id_and_used_are_required(self):
        self.assertInvalid(api_codec.zone_from_json, {'used': True}, 'zone.id is required')
        self.assertInvalid(api_codec.zone_from_json, {'id': 1}, 'zone.used is required')

    def test_rejects_bad_values(self):
        cases = [
            ({'id': 0, 'used': True}, 'zone.id'),
            ({'id': 13, 'used': True}, 'zone.id'),
            ({'id': True, 'used': True}, 'zone.id'),
            ({'id': 1.0, 'used': True}, 'zone.id'),
            ({'id': 1, 'used': 1}, 'zone.used'),
            ({'id': 1, 'used': True, 'name': 5}, 'zone.name'),
            ({'id': 1, 'used': True, 'photo': '../x.jpg'}, 'zone.photo'),
            ({'id': 1, 'used': True, 'photo': '/etc/passwd'}, 'zone.photo'),
            ({'id': 1, 'used': True, 'colour': 'red'}, 'zone.colour'),
        ]
        for body, field in cases:
            with self.subTest(body=body):
                self.assertInvalid(api_codec.zone_from_json, body, field)

    def test_rejects_non_objects(self):
        for value in (None, [], 'zone', 3):
            self.assertInvalid(api_codec.zone_from_json, value, 'zone must be an object')


class ProgramCodecTest(AssertsInvalid):
    PROGRAM = Program(
        7, 'Beds', True, 390, frozenset({0, 2, 4}), ((1, 10), (5, 60)),
        WeatherRules(2.5, 1.0, -1.5, False),
    )
    MINIMAL = {'enabled': True, 'start_minute': 0, 'weekdays': [], 'zones': []}

    def body(self, **changes):
        return {**self.MINIMAL, **changes}

    def test_round_trip(self):
        for program in (self.PROGRAM, Program(0, None, False, 1439, EVERY_DAY, ((12, 1),))):
            encoded = through_json(api_codec.program_to_json(program))
            self.assertEqual(api_codec.program_from_json(encoded), program)

    def test_output_is_ascending(self):
        program = Program(1, None, True, 0, frozenset({6, 1, 3}), ((2, 5), (9, 5)))
        self.assertEqual(api_codec.program_to_json(program)['weekdays'], [1, 3, 6])

    def test_defaults_for_id_name_and_rules(self):
        program = api_codec.program_from_json(self.MINIMAL)
        self.assertEqual((program.id, program.name, program.rules), (0, None, WeatherRules()))

    def test_partial_rules_take_defaults(self):
        program = api_codec.program_from_json(self.body(rules={'skip_rain_mm': 9}))
        self.assertEqual(program.rules, WeatherRules(skip_rain_mm=9.0))

    def test_input_order_is_normalized(self):
        program = api_codec.program_from_json(
            self.body(weekdays=[4, 0], zones=[{'zone': 5, 'minutes': 2}, {'zone': 1, 'minutes': 3}])
        )
        self.assertEqual((program.weekdays, program.zone_minutes), (frozenset({0, 4}), ((1, 3), (5, 2))))

    def test_required_keys(self):
        for key in self.MINIMAL:
            body = dict(self.MINIMAL)
            del body[key]
            self.assertInvalid(api_codec.program_from_json, body, f'program.{key} is required')

    def test_rejects_bad_values(self):
        zone = {'zone': 1, 'minutes': 5}
        cases = [
            (self.body(zones=[zone, {'zone': 2, 'minutes': 5}, {'zone': 3, 'minutes': 0}]), 'program.zones[2].minutes must be 1..60'),
            (self.body(zones=[zone, {'zone': 2, 'minutes': 61}]), 'program.zones[1].minutes'),
            (self.body(zones=[zone, {'zone': 1, 'minutes': 5}]), 'program.zones[1].zone repeats zone 1'),
            (self.body(zones=[{'zone': 13, 'minutes': 5}]), 'program.zones[0].zone'),
            (self.body(zones=[{'zone': 1}]), 'program.zones[0].minutes is required'),
            (self.body(zones=[{'zone': 1, 'minutes': 5, 'x': 1}]), 'program.zones[0].x'),
            (self.body(zones=[{'zone': 1, 'minutes': True}]), 'program.zones[0].minutes'),
            (self.body(zones={}), 'program.zones must be a list'),
            (self.body(start_minute=1440), 'program.start_minute'),
            (self.body(start_minute=-1), 'program.start_minute'),
            (self.body(start_minute=5.0), 'program.start_minute'),
            (self.body(start_minute=False), 'program.start_minute'),
            (self.body(weekdays=[0, 7]), 'program.weekdays[1]'),
            (self.body(weekdays=[1, 1]), 'program.weekdays must not repeat'),
            (self.body(weekdays='1'), 'program.weekdays must be a list'),
            (self.body(enabled='yes'), 'program.enabled'),
            (self.body(id=-1), 'program.id'),
            (self.body(name=3), 'program.name'),
            (self.body(rules=None), 'program.rules must be an object'),
            (self.body(rules={'skip_rain_mm': -1}), 'program.rules.skip_rain_mm'),
            (self.body(rules={'skip_forecast_mm': -0.1}), 'program.rules.skip_forecast_mm'),
            (self.body(rules={'skip_below_celsius': float('nan')}), 'program.rules.skip_below_celsius'),
            (self.body(rules={'skip_rain_mm': float('inf')}), 'program.rules.skip_rain_mm'),
            (self.body(rules={'skip_rain_mm': 10**400}), 'program.rules.skip_rain_mm'),
            (self.body(rules={'skip_rain_mm': True}), 'program.rules.skip_rain_mm'),
            (self.body(rules={'scale_dose': 1}), 'program.rules.scale_dose'),
            (self.body(rules={'rain': 1}), 'program.rules.rain'),
            (self.body(enable=True), 'program.enable'),
        ]
        for body, message in cases:
            with self.subTest(message=message):
                self.assertInvalid(api_codec.program_from_json, body, message)


class WeatherCodecTest(AssertsInvalid):
    WEATHER = Weather(-2.5, 1.5, 0.0, datetime(2026, 12, 9, 5, 30, tzinfo=UTC))
    BODY = {'outdoor_celsius': 1, 'rain_24h_mm': 0, 'forecast_24h_mm': 0, 'measured_at': '2026-12-09T05:30:00+00:00'}

    def test_round_trip(self):
        encoded = through_json(api_codec.weather_to_json(self.WEATHER))
        self.assertEqual(encoded['measured_at'], '2026-12-09T05:30:00+00:00')
        self.assertEqual(api_codec.weather_from_json(encoded), self.WEATHER)

    def test_none_both_ways(self):
        self.assertIsNone(api_codec.weather_to_json(None))
        self.assertIsNone(api_codec.weather_from_json(None))

    def test_offset_instant_is_the_same_instant_in_utc(self):
        weather = api_codec.weather_from_json({**self.BODY, 'measured_at': '2026-12-09T07:30:00+02:00'})
        self.assertEqual(weather.measured_at, datetime(2026, 12, 9, 5, 30, tzinfo=UTC))
        self.assertEqual(api_codec.weather_to_json(weather)['measured_at'], '2026-12-09T05:30:00+00:00')

    def test_output_in_utc_for_any_zone(self):
        weather = Weather(1.0, 0.0, 0.0, at(6, 30))
        self.assertEqual(api_codec.weather_to_json(weather)['measured_at'], '2026-12-09T05:30:00+00:00')

    def test_z_suffix_is_an_offset(self):
        weather = api_codec.weather_from_json({**self.BODY, 'measured_at': '2026-12-09T05:30:00Z'})
        self.assertEqual(weather.measured_at, self.WEATHER.measured_at)

    def test_rejects_bad_values(self):
        cases = [
            ({**self.BODY, 'measured_at': '2026-12-09T05:30:00'}, 'weather.measured_at must include a UTC offset'),
            ({**self.BODY, 'measured_at': '2026-12-09'}, 'weather.measured_at'),
            ({**self.BODY, 'measured_at': 'yesterday'}, 'weather.measured_at'),
            ({**self.BODY, 'measured_at': 1765258200}, 'weather.measured_at'),
            ({**self.BODY, 'outdoor_celsius': float('nan')}, 'weather.outdoor_celsius'),
            ({**self.BODY, 'outdoor_celsius': '5'}, 'weather.outdoor_celsius'),
            ({**self.BODY, 'outdoor_celsius': True}, 'weather.outdoor_celsius'),
            ({**self.BODY, 'rain_24h_mm': -1}, 'weather.rain_24h_mm'),
            ({**self.BODY, 'forecast_24h_mm': float('-inf')}, 'weather.forecast_24h_mm'),
            ({**self.BODY, 'wind': 3}, 'weather.wind'),
            ({'outdoor_celsius': 1}, 'weather.rain_24h_mm is required'),
            ([], 'weather must be an object'),
        ]
        for body, message in cases:
            with self.subTest(message=message, body=body):
                self.assertInvalid(api_codec.weather_from_json, body, message)


class SettingsCodecTest(AssertsInvalid):
    def test_to_json_with_values(self):
        stored = {SETTING_TIME_ZONE: 'Europe/Bratislava', SETTING_LANGUAGE: 'sk', SETTING_LATITUDE: '48.15',
                  SETTING_LONGITUDE: '17.1'}
        self.assertEqual(
            through_json(api_codec.settings_to_json(stored)),
            {'time_zone': 'Europe/Bratislava', 'language': 'sk', 'latitude': 48.15, 'longitude': 17.1,
             'setup_done': False},
        )

    def test_to_json_defaults(self):
        self.assertEqual(
            api_codec.settings_to_json({SETTING_LATITUDE: None}),
            {'time_zone': DEFAULT_TIME_ZONE, 'language': DEFAULT_LANGUAGE, 'latitude': None, 'longitude': None,
             'setup_done': False},
        )

    def test_setup_done_round_trips_both_ways_and_is_stored_as_text(self):
        for flag, text in ((True, 'true'), (False, 'false')):
            with self.subTest(flag=flag):
                stored = api_codec.settings_from_json({'setup_done': flag})
                self.assertEqual(stored, {SETTING_SETUP_DONE: text})
                self.assertIs(api_codec.settings_to_json(stored)['setup_done'], flag)

    def test_setup_done_must_be_a_json_boolean(self):
        for value in (1, 0, 'true', None, [True]):
            with self.subTest(value=value):
                self.assertInvalid(api_codec.settings_from_json, {'setup_done': value}, 'settings.setup_done')

    def test_damaged_coordinates_read_as_not_set(self):
        for text in ('north', 'nan', 'inf', ''):
            settings = api_codec.settings_to_json({SETTING_LATITUDE: text, SETTING_LONGITUDE: text})
            self.assertEqual((settings['latitude'], settings['longitude']), (None, None))

    def test_round_trip(self):
        body = {'time_zone': 'Europe/Bratislava', 'language': 'pt-BR', 'latitude': -48.5, 'longitude': 17.25,
                'setup_done': False}
        stored = api_codec.settings_from_json(body)
        self.assertEqual(stored, {SETTING_TIME_ZONE: 'Europe/Bratislava', SETTING_LANGUAGE: 'pt-BR',
                                  SETTING_LATITUDE: '-48.5', SETTING_LONGITUDE: '17.25',
                                  SETTING_SETUP_DONE: 'false'})
        self.assertEqual(through_json(api_codec.settings_to_json(stored)), body)

    def test_is_partial(self):
        self.assertEqual(api_codec.settings_from_json({}), {})
        self.assertEqual(api_codec.settings_from_json({'language': 'en'}), {SETTING_LANGUAGE: 'en'})

    def test_integer_coordinates_are_stored_as_floats(self):
        stored = api_codec.settings_from_json({'latitude': 48, 'longitude': 17})
        self.assertEqual((stored[SETTING_LATITUDE], stored[SETTING_LONGITUDE]), ('48.0', '17.0'))

    def test_time_zone_names(self):
        for name in ('Europe/Bratislava', 'UTC', 'America/Argentina/Buenos_Aires'):
            self.assertEqual(api_codec.settings_from_json({'time_zone': name}), {SETTING_TIME_ZONE: name})
        for name in ('../etc/passwd', '/etc/localtime', 'Not/AZone', '', 'Europe', 'a\x00b', 5, None, 'Europe/..'):
            with self.subTest(name=name):
                self.assertInvalid(api_codec.settings_from_json, {'time_zone': name}, 'settings.time_zone')

    def test_language(self):
        for language in ('en', 'sk', 'fil', 'pt-BR'):
            self.assertEqual(api_codec.settings_from_json({'language': language}), {SETTING_LANGUAGE: language})
        for language in ('EN', 'e', 'english', 'en-br', 'en_US', '../en', 'en\n', 5, None):
            with self.subTest(language=language):
                self.assertInvalid(api_codec.settings_from_json, {'language': language}, 'settings.language')

    def test_location(self):
        for body, field in [
            ({'latitude': 91, 'longitude': 0}, 'settings.latitude'),
            ({'latitude': -90.5, 'longitude': 0}, 'settings.latitude'),
            ({'latitude': 0, 'longitude': 181}, 'settings.longitude'),
            ({'latitude': 0, 'longitude': float('nan')}, 'settings.longitude'),
            ({'latitude': float('inf'), 'longitude': 0}, 'settings.latitude'),
            ({'latitude': True, 'longitude': 0}, 'settings.latitude'),
            ({'latitude': '48', 'longitude': 0}, 'settings.latitude'),
            ({'latitude': 48}, 'must be given together'),
            ({'longitude': 17}, 'must be given together'),
            ({'latitude': None, 'longitude': None}, 'settings.latitude'),
        ]:
            with self.subTest(body=body):
                self.assertInvalid(api_codec.settings_from_json, body, field)
        self.assertEqual(
            api_codec.settings_from_json({'latitude': -90, 'longitude': 180}),
            {SETTING_LATITUDE: '-90.0', SETTING_LONGITUDE: '180.0'},
        )

    def test_unknown_key_and_non_object(self):
        self.assertInvalid(api_codec.settings_from_json, {'timezone': 'UTC'}, 'settings.timezone')
        self.assertInvalid(api_codec.settings_from_json, [], 'settings must be an object')


class HistoryCodecTest(unittest.TestCase):
    def test_days_and_last_runs(self):
        started = datetime(2026, 12, 9, 5, 0, tzinfo=UTC)
        runs = {
            5: RunRecord(2, 5, None, started, None, 300, None),
            1: RunRecord(1, 1, 7, started, started + timedelta(minutes=10), 600, RunOutcome.STOPPED),
        }
        days = {date(2026, 12, 9): 10, date(2026, 12, 8): 0}
        result = through_json(api_codec.history_to_json(days, runs))
        self.assertEqual(result['days'], [{'date': '2026-12-08', 'minutes': 0}, {'date': '2026-12-09', 'minutes': 10}])
        self.assertEqual(list(result['last_runs']), ['1', '5'])
        self.assertEqual(result['last_runs']['1'], {
            'started_at': '2026-12-09T05:00:00+00:00', 'ended_at': '2026-12-09T05:10:00+00:00',
            'planned_seconds': 600, 'program_id': 7, 'outcome': 'stopped',
        })
        self.assertEqual(result['last_runs']['5']['ended_at'], None)
        self.assertEqual(result['last_runs']['5']['outcome'], None)

    def test_empty(self):
        self.assertEqual(api_codec.history_to_json({}, {}), {'days': [], 'last_runs': {}})


class ArgumentReadersTest(AssertsInvalid):
    def test_integer_argument(self):
        self.assertEqual(api_codec.integer_argument({'days': 31}, 'days', 1, 31), 31)
        for arguments in ({}, {'days': 0}, {'days': 32}, {'days': True}, {'days': 1.0}, {'days': '3'}, {'days': None}):
            with self.subTest(arguments=arguments):
                with self.assertRaises(ValidationError) as caught:
                    api_codec.integer_argument(arguments, 'days', 1, 31)
                self.assertIn('days', str(caught.exception))

    def test_object_argument(self):
        self.assertEqual(api_codec.object_argument({'zone': {'a': 1}}, 'zone'), {'a': 1})
        for arguments in ({}, {'zone': []}, {'zone': None}, {'zone': 'x'}):
            with self.subTest(arguments=arguments):
                with self.assertRaises(ValidationError) as caught:
                    api_codec.object_argument(arguments, 'zone')
                self.assertIn('zone', str(caught.exception))

    def test_require_no_other_arguments(self):
        api_codec.require_no_other_arguments({}, ())
        api_codec.require_no_other_arguments({'id': 1}, ('id',))
        with self.assertRaises(ValidationError) as caught:
            api_codec.require_no_other_arguments({'id': 1, 'idd': 2}, ('id',))
        self.assertIn('idd', str(caught.exception))


class StatusCodecTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = open_store(os.path.join(directory.name, 'hosepipe.db'))
        self.addCleanup(self.store.close)
        for zone_id in (1, 2, 3):
            self.store.save_zone(Zone(zone_id, used=True))
        self.valves = FakeValves()
        ids = itertools.count(1)
        self.core = IrrigationCore(self.store, self.store, self.valves, ZONE, lambda: f'req-{next(ids)}')
        self.core.start(at(0), monotonic(at(0)))

    def tick(self, now):
        self.valves.clock = monotonic(now)
        self.core.tick(now, monotonic(now))

    def status_json(self, now):
        return api_codec.status_to_json(self.core.status(now, monotonic(now)), 'Europe/Bratislava')

    def test_idle_without_programs(self):
        self.tick(at(1))
        result = self.status_json(at(1))
        self.assertEqual(
            (result['time_zone'], result['clock_valid'], result['store_failed'], result['store_error']),
            ('Europe/Bratislava', True, False, ''),
        )
        self.assertEqual((result['active'], result['upcoming'], result['weather'], result['last_decisions']),
                         (None, None, None, {}))
        self.assertEqual((result['close_pending'], result['weather_source']), (False, ''))
        json.dumps(result, allow_nan=False)

    def test_upcoming_with_weather(self):
        program = self.store.save_program(Program(0, None, True, SIX_AM, EVERY_DAY, ((1, 10),)))
        self.core.set_weather(Weather(-5.0, 0.0, 0.0, at(4)))
        self.tick(at(5))
        result = through_json(self.status_json(at(5)))
        self.assertEqual(result['weather']['measured_at'], '2026-12-09T03:00:00+00:00')
        self.assertEqual(result['weather_source'], 'internet')
        self.assertEqual(result['upcoming'], {
            'program_id': program.id, 'starts_at': '2026-12-09T05:00:00+00:00', 'local_date': '2026-12-09',
            'decision': {'percent': 0, 'skip_reason': 'frost', 'weather_used': True},
        })

    def test_active_run_with_queue_and_last_decision(self):
        program = self.store.save_program(Program(0, None, True, SIX_AM, EVERY_DAY, ((1, 10), (2, 5))))
        self.core.start_zone(3, 600, at(5, 58), monotonic(at(5, 58)))
        self.tick(at(6))
        result = through_json(self.status_json(at(6, 1)))
        self.assertEqual(result['active']['zone'], 3)
        self.assertEqual(result['active']['program_id'], None)
        self.assertEqual(result['active']['queued_zones'], [1, 2])
        self.assertEqual(result['active']['queued_program_ids'], [program.id, program.id])
        self.assertEqual(
            sorted(result['active']),
            ['position', 'program_id', 'queued_program_ids', 'queued_zones', 'remaining_seconds', 'step_count',
             'total_seconds', 'zone'],
        )
        self.assertEqual(result['last_decisions'][str(program.id)], {
            'outcome': 'started', 'starts_at': '2026-12-09T05:00:00+00:00', 'local_date': '2026-12-09',
            'decision': {'percent': 100, 'skip_reason': None, 'weather_used': False},
        })

    def test_close_pending_is_read_from_the_status(self):
        status = dataclasses.replace(self.core.status(at(1), monotonic(at(1))), close_pending=True)
        self.assertIs(api_codec.status_to_json(status, 'UTC')['close_pending'], True)


class VerifierFindingsTest(unittest.TestCase):
    """Inputs the independent verification got past the codec."""

    def test_names_and_photos_follow_the_store_limits_and_name_the_field(self):
        cases = {'zone.name': {'id': 1, 'used': True, 'name': ''}, 'zone.name blank': {'id': 1, 'used': True, 'name': '   '},
                 'zone.name long': {'id': 1, 'used': True, 'name': 'x' * 65}, 'zone.photo': {'id': 1, 'used': True, 'photo': 'x' * 65},
                 'zone.photo control': {'id': 1, 'used': True, 'photo': 'a\x00b.jpg'}, 'zone.name control': {'id': 1, 'used': True, 'name': 'a\nb'}}
        for label, value in cases.items():
            with self.subTest(label):
                with self.assertRaises(ValidationError) as caught:
                    api_codec.zone_from_json(value)
                self.assertIn(label.split()[0], str(caught.exception))

    def test_a_program_name_follows_the_same_limits(self):
        program = {'enabled': True, 'start_minute': 360, 'weekdays': [0], 'zones': [{'zone': 1, 'minutes': 5}], 'name': 'x' * 65}
        with self.assertRaises(ValidationError) as caught:
            api_codec.program_from_json(program)
        self.assertIn('program.name', str(caught.exception))

    def test_text_is_stored_stripped(self):
        self.assertEqual(api_codec.zone_from_json({'id': 1, 'used': True, 'name': '  Hedge  '}).name, 'Hedge')

    def test_an_instant_outside_the_date_range_is_a_validation_error(self):
        for measured_at in ('0001-01-01T00:00:00+01:00', '9999-12-31T23:59:59-01:00'):
            with self.subTest(measured_at):
                with self.assertRaises(ValidationError):
                    api_codec.weather_from_json({'outdoor_celsius': 1, 'rain_24h_mm': 0, 'forecast_24h_mm': 0, 'measured_at': measured_at})

    def test_the_zone_database_is_scanned_once_per_process(self):
        api_codec._known_time_zones.cache_clear()
        self.addCleanup(api_codec._known_time_zones.cache_clear)
        with mock.patch.object(api_codec, 'available_timezones', return_value={'Europe/Bratislava'}) as scan:
            for _ in range(3):
                api_codec.settings_from_json({'time_zone': 'Europe/Bratislava'})
        self.assertEqual(scan.call_count, 1)

    def test_only_exact_zone_names_are_time_zones(self):
        for name in ('europe/bratislava', 'posixrules', 'Europe/Bratislava '):
            with self.subTest(name):
                with self.assertRaises(ValidationError):
                    api_codec.settings_from_json({'time_zone': name})
        self.assertEqual(api_codec.settings_from_json({'time_zone': 'Europe/Bratislava'}), {'time_zone': 'Europe/Bratislava'})


if __name__ == '__main__':
    unittest.main()
