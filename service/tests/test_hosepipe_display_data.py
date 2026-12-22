import copy
import unittest
from datetime import date, datetime, timedelta, timezone

from hosepipe import api_codec
from hosepipe.api_client import ApiError, ApiUnavailableError
from hosepipe.contract import Decision, Occurrence, Program, RunOutcome, RunRecord, SkipReason, Weather, Zone
from hosepipe.core import CoreStatus
from hosepipe.display.data import HELPER_POLL_SECONDS, DeviceReader
from hosepipe.display.ui import ActiveRun, DeviceData, LastRun, UpcomingStart
from hosepipe.mqtt_link import LinkState, LinkStatus
from hosepipe.runner import ActiveRun as RunnerActiveRun
from hosepipe.scheduled_starts import UpcomingStart as CoreUpcomingStart
from hosepipe.system_client import SystemHelperError, SystemHelperUnavailableError
from hosepipe.system_protocol import ClockStatus, ErrorKind, WifiStatus

UTC = timezone.utc
BRATISLAVA = 'Europe/Bratislava'
LOGGER_NAME = 'hosepipe.display.data'
NOW = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)  # 14:00 in Bratislava (UTC+2)


def local(zone_name, *args):
    from zoneinfo import ZoneInfo
    return datetime(*args, tzinfo=ZoneInfo(zone_name))


def make_status(**changes):
    values = dict(
        active=None, clock_valid=True, store_failed=False, store_error='', valves_reachable=True,
        automatic_allowed=True, weather=None, upcoming=None, last_decisions={},
    )
    values.update(changes)
    return api_codec.status_to_json(CoreStatus(**values), BRATISLAVA)


def run_record(zone, started_at, ended_at, outcome=RunOutcome.COMPLETED):
    return RunRecord(id=zone, zone=zone, program_id=None, started_at=started_at, ended_at=ended_at,
                     planned_seconds=600, outcome=outcome)


class FakeApi:
    def __init__(self, status=None, settings=None, history=None):
        self.status_json = make_status() if status is None else status
        self.settings_json = settings or {'time_zone': BRATISLAVA, 'language': 'sk', 'latitude': None,
                                          'longitude': None, 'setup_done': True}
        self.history_json = history or api_codec.history_to_json({}, {})
        self.zone_list = [Zone(id=1, used=True, name='Lawn'), Zone(id=2)]
        self.program_list = [Program(id=3, name=None, enabled=True, start_minute=360, weekdays=frozenset({0}),
                                     zone_minutes=((1, 10),))]
        self.failure = None
        self.history_days = None
        self.full_reads = 0

    def _check(self):
        if self.failure is not None:
            raise self.failure

    def status(self):
        self._check()
        return copy.deepcopy(self.status_json)

    def zones(self):
        self._check()
        return list(self.zone_list)

    def programs(self):
        self._check()
        return list(self.program_list)

    def settings(self):
        self._check()
        return dict(self.settings_json)

    def history(self, days):
        self._check()
        self.history_days = days
        self.full_reads += 1
        return copy.deepcopy(self.history_json)


def history_of(days=None, last_runs=None):
    return api_codec.history_to_json(days or {}, last_runs or {})


class ReadDeviceDataTest(unittest.TestCase):
    def test_converts_a_busy_device_completely(self):
        weather = Weather(18.5, 1.0, 2.0, datetime(2026, 7, 10, 11, 55, tzinfo=UTC))
        active = RunnerActiveRun(zone=1, program_id=3, remaining_seconds=120, total_seconds=600, position=1,
                                 step_count=2, queued_zones=(2,), queued_program_ids=(3,))
        program = Program(id=3, name=None, enabled=True, start_minute=360, weekdays=frozenset({0}),
                          zone_minutes=((1, 10),))
        occurrence = Occurrence(program_id=3, local_date=date(2026, 7, 11),
                                starts_at=datetime(2026, 7, 11, 4, 0, tzinfo=UTC))
        upcoming = CoreUpcomingStart(program, occurrence, Decision(percent=0, skip_reason=SkipReason.RAIN,
                                                                   weather_used=True))
        api = FakeApi(
            status=make_status(active=active, weather=weather, upcoming=upcoming, store_failed=True,
                               valves_reachable=False),
            history=history_of(
                {date(2026, 7, 9): 12, date(2026, 7, 10): 7},
                {1: run_record(1, datetime(2026, 7, 10, 10, 0, tzinfo=UTC), datetime(2026, 7, 10, 10, 10, tzinfo=UTC))},
            ),
        )

        data = DeviceReader(api).read(NOW)

        zone = local(BRATISLAVA, 2026, 7, 10, 14, 0)
        self.assertEqual(data, DeviceData(
            reachable=True, now=zone, language='sk', time_zone=BRATISLAVA,
            setup_done=True, zones=tuple(api.zone_list), programs=tuple(api.program_list),
            active=ActiveRun(zone=1, program_id=3, remaining_seconds=120, total_seconds=600, position=1,
                             step_count=2, queued_zones=(2,)),
            upcoming=UpcomingStart(program_id=3, starts_at=local(BRATISLAVA, 2026, 7, 11, 6, 0), percent=0,
                                   skip_reason='rain', weather_used=True),
            weather=weather, store_failed=True, valves_reachable=False,
            daily_minutes=tuple((date(2026, 7, day), minutes)
                                for day, minutes in ((4, 0), (5, 0), (6, 0), (7, 0), (8, 0), (9, 12), (10, 7))),
            last_runs={1: LastRun(started_at=local(BRATISLAVA, 2026, 7, 10, 12, 0), seconds=600)},
        ))
        self.assertEqual(api.history_days, 7)
        self.assertEqual(data.now.utcoffset(), timedelta(hours=2))

    def test_idle_device_has_no_active_upcoming_or_weather(self):
        data = DeviceReader(FakeApi()).read(NOW)

        self.assertTrue(data.reachable)
        self.assertIsNone(data.active)
        self.assertIsNone(data.upcoming)
        self.assertIsNone(data.weather)
        self.assertEqual(data.last_runs, {})
        self.assertEqual(len(data.daily_minutes), 7)

    def test_an_instant_late_in_utc_belongs_to_the_next_local_day(self):
        api = FakeApi(history=history_of({date(2026, 7, 11): 5}))

        data = DeviceReader(api).read(datetime(2026, 7, 10, 23, 30, tzinfo=UTC))

        self.assertEqual(data.now.date(), date(2026, 7, 11))
        self.assertEqual(data.daily_minutes[-1], (date(2026, 7, 11), 5))
        self.assertEqual(data.daily_minutes[0][0], date(2026, 7, 5))

    def test_the_window_follows_the_local_day_across_a_daylight_saving_change(self):
        # Clocks went forward on 2026-03-29; the window is calendar days, not 24-hour steps.
        data = DeviceReader(FakeApi()).read(datetime(2026, 3, 30, 12, 0, tzinfo=UTC))

        self.assertEqual([day for day, _ in data.daily_minutes],
                         [date(2026, 3, 24) + timedelta(days=offset) for offset in range(7)])

    def test_last_run_across_a_daylight_saving_change_counts_real_seconds(self):
        started = datetime(2026, 3, 29, 0, 55, tzinfo=UTC)  # 01:55 local, five minutes before the jump
        api = FakeApi(history=history_of(last_runs={1: run_record(1, started, started + timedelta(minutes=10))}))

        data = DeviceReader(api).read(datetime(2026, 3, 29, 12, 0, tzinfo=UTC))

        self.assertEqual(data.last_runs[1].seconds, 600)
        self.assertEqual(data.last_runs[1].started_at.hour, 1)

    def test_history_gaps_count_zero_and_days_outside_the_window_are_dropped(self):
        api = FakeApi(history=history_of({date(2026, 7, 3): 99, date(2026, 7, 6): 4, date(2026, 7, 11): 98}))

        data = DeviceReader(api).read(NOW)

        self.assertEqual(data.daily_minutes, tuple(
            (date(2026, 7, day), 4 if day == 6 else 0) for day in range(4, 11)))

    def test_an_open_last_run_is_omitted(self):
        started = datetime(2026, 7, 10, 11, 0, tzinfo=UTC)
        api = FakeApi(history=history_of(last_runs={
            1: run_record(1, started, None, outcome=None),
            2: run_record(2, started, started + timedelta(minutes=3)),
        }))

        data = DeviceReader(api).read(NOW)

        self.assertEqual(list(data.last_runs), [2])

    def test_seconds_are_rounded_to_the_nearest(self):
        started = datetime(2026, 7, 10, 10, 0, tzinfo=UTC)
        api = FakeApi(history=history_of(last_runs={
            1: run_record(1, started, started + timedelta(seconds=89.4)),
            2: run_record(2, started, started + timedelta(seconds=91.6)),
        }))

        data = DeviceReader(api).read(NOW)

        self.assertEqual((data.last_runs[1].seconds, data.last_runs[2].seconds), (89, 92))

    def test_unknown_time_zone_falls_back_to_utc_and_is_logged_once(self):
        api = FakeApi(settings={'time_zone': 'Mars/Olympus', 'language': 'en', 'setup_done': False})
        reader = DeviceReader(api)

        with self.assertLogs(LOGGER_NAME, 'WARNING') as logged:
            first = reader.read(NOW)
            second = reader.read(NOW)

        self.assertEqual(len(logged.records), 1)
        self.assertIn('Mars/Olympus', logged.output[0])
        self.assertTrue(first.reachable and second.reachable)
        self.assertEqual(first.time_zone, 'UTC')
        self.assertEqual(first.now, NOW)

    def test_naive_now_is_rejected(self):
        with self.assertRaises(ValueError):
            DeviceReader(FakeApi()).read(datetime(2026, 7, 10, 12, 0))


class FailureTest(unittest.TestCase):
    def test_unavailable_daemon_gives_unreachable_data_and_one_warning(self):
        api = FakeApi()
        api.failure = ApiUnavailableError('socket gone')
        reader = DeviceReader(api)

        with self.assertLogs(LOGGER_NAME, 'WARNING') as logged:
            results = [reader.read(NOW) for _ in range(5)]

        self.assertEqual(results, [DeviceData()] * 5)
        self.assertFalse(results[0].reachable)
        self.assertEqual(len(logged.records), 1)

    def test_a_new_message_and_a_new_failure_after_recovery_are_logged_again(self):
        api = FakeApi()
        reader = DeviceReader(api)

        with self.assertLogs(LOGGER_NAME, 'WARNING') as logged:
            api.failure = ApiUnavailableError('socket gone')
            reader.read(NOW)
            api.failure = ApiError('internal fault')
            reader.read(NOW)
            reader.read(NOW)
            api.failure = None
            self.assertTrue(reader.read(NOW).reachable)
            api.failure = ApiError('internal fault')
            reader.read(NOW)

        self.assertEqual(len(logged.records), 3)

    def test_an_unreadable_daemon_keeps_the_last_known_language(self):
        api = FakeApi()
        reader = DeviceReader(api)
        self.assertEqual(reader.read(NOW).language, 'sk')
        api.failure = ApiUnavailableError('socket gone')
        with self.assertLogs(LOGGER_NAME, 'WARNING'):
            unreadable = reader.read(NOW)
        self.assertEqual(unreadable, DeviceData(language='sk'))
        self.assertFalse(unreadable.reachable)

    def test_the_language_is_English_until_one_was_ever_read(self):
        api = FakeApi()
        api.failure = ApiUnavailableError('socket gone')
        with self.assertLogs(LOGGER_NAME, 'WARNING'):
            self.assertEqual(DeviceReader(api).read(NOW).language, 'en')

    def test_the_return_of_the_daemon_is_logged_once_at_info(self):
        api = FakeApi()
        reader = DeviceReader(api)
        with self.assertLogs(LOGGER_NAME, 'INFO') as logged:
            api.failure = ApiUnavailableError('socket gone')
            reader.read(NOW)
            api.failure = None
            reader.read(NOW)
            reader.read(NOW)
        recoveries = [record for record in logged.records if record.levelname == 'INFO']
        self.assertEqual(len(recoveries), 1)

    def test_a_first_successful_read_logs_nothing(self):
        reader = DeviceReader(FakeApi(), read_file=lambda path: '')  # the release files are logged at the start
        with self.assertNoLogs(LOGGER_NAME, 'INFO'):
            reader.read(NOW)

    def test_malformed_status_is_not_reachable_and_does_not_raise(self):
        missing_key = make_status()
        del missing_key['store_failed']
        wrong_type = make_status()
        wrong_type['active'] = 'busy'
        bad_instant = make_status()
        bad_instant['upcoming'] = {'program_id': 1, 'starts_at': 'tomorrow',
                                   'decision': {'percent': 100, 'skip_reason': None, 'weather_used': True}}
        bad_weather = make_status()
        bad_weather['weather'] = {'outdoor_celsius': 'warm'}

        for label, status in (('missing key', missing_key), ('wrong type', wrong_type),
                              ('bad instant', bad_instant), ('bad weather', bad_weather)):
            with self.subTest(label), self.assertLogs(LOGGER_NAME, 'WARNING'):
                self.assertEqual(DeviceReader(FakeApi(status=status)).read(NOW), DeviceData())

    def test_malformed_history_is_not_reachable(self):
        api = FakeApi(history={'days': [{'date': 'not a date', 'minutes': 1}], 'last_runs': {}})

        with self.assertLogs(LOGGER_NAME, 'WARNING'):
            self.assertFalse(DeviceReader(api).read(NOW).reachable)

    def test_instants_beyond_the_convertible_range_are_not_reachable(self):
        far_future = '9999-12-31T23:59:59-05:00'
        upcoming_status = make_status()
        upcoming_status['upcoming'] = {'program_id': 1, 'starts_at': far_future,
                                       'decision': {'percent': 100, 'skip_reason': None, 'weather_used': True}}
        last_run_history = {'days': [], 'last_runs': {'1': {'started_at': far_future, 'ended_at': far_future}}}

        for label, api in (('upcoming', FakeApi(status=upcoming_status)),
                           ('last run', FakeApi(history=last_run_history))):
            with self.subTest(label), self.assertLogs(LOGGER_NAME, 'WARNING'):
                self.assertEqual(DeviceReader(api).read(NOW), DeviceData())

    def test_replies_of_the_wrong_shape_are_not_reachable(self):
        for label, history in (('last_runs None', {'days': [], 'last_runs': None}),
                               ('last_runs str', {'days': [], 'last_runs': 'none'}),
                               ('last_runs list', {'days': [], 'last_runs': []}),
                               ('last run not an object', {'days': [], 'last_runs': {'1': None}}),
                               ('days not a list', {'days': None, 'last_runs': {}}),
                               ('day not an object', {'days': ['x'], 'last_runs': {}})):
            with self.subTest(label), self.assertLogs(LOGGER_NAME, 'WARNING'):
                self.assertEqual(DeviceReader(FakeApi(history=history)).read(NOW), DeviceData())
        for label, status in (('status list', []), ('upcoming str', {**make_status(), 'upcoming': 'x'})):
            with self.subTest(label), self.assertLogs(LOGGER_NAME, 'WARNING'):
                self.assertEqual(DeviceReader(FakeApi(status=status)).read(NOW), DeviceData())

    def test_values_of_the_wrong_type_are_not_reachable(self):
        active = RunnerActiveRun(zone=1, program_id=3, remaining_seconds=120, total_seconds=600, position=1,
                                 step_count=2, queued_zones=(2,), queued_program_ids=(3,))

        def with_active(**changes):
            status = make_status(active=active)
            status['active'].update(changes)
            return status

        def with_decision(**changes):
            status = make_status()
            status['upcoming'] = {'program_id': 3, 'starts_at': '2026-07-11T06:00:00+02:00',
                                  'decision': {'percent': 100, 'skip_reason': None, 'weather_used': True}}
            status['upcoming']['decision'].update(changes)
            return status

        cases = {
            'bool as zone': FakeApi(status=with_active(zone=True)),
            'str as remaining_seconds': FakeApi(status=with_active(remaining_seconds='120')),
            'float as total_seconds': FakeApi(status=with_active(total_seconds=600.0)),
            'None as position': FakeApi(status=with_active(position=None)),
            'str as step_count': FakeApi(status=with_active(step_count='2')),
            'bool in queued_zones': FakeApi(status=with_active(queued_zones=[True])),
            'queued_zones not a list': FakeApi(status=with_active(queued_zones=5)),
            'str as percent': FakeApi(status=with_decision(percent='100')),
            'int as skip_reason': FakeApi(status=with_decision(skip_reason=3)),
            'int as weather_used': FakeApi(status=with_decision(weather_used=1)),
            'str as store_failed': FakeApi(status={**make_status(), 'store_failed': 'no'}),
            'int as valves_reachable': FakeApi(status={**make_status(), 'valves_reachable': 1}),
            'int as language': FakeApi(settings={'time_zone': BRATISLAVA, 'language': 5}),
            'int as setup_done': FakeApi(settings={'time_zone': BRATISLAVA, 'language': 'sk', 'setup_done': 1}),
            'missing setup_done': FakeApi(settings={'time_zone': BRATISLAVA, 'language': 'sk'}),
            'None as time_zone': FakeApi(settings={'time_zone': None, 'language': 'sk'}),
            'negative minutes': FakeApi(history={'days': [{'date': '2026-07-10', 'minutes': -1}], 'last_runs': {}}),
            'str as minutes': FakeApi(history={'days': [{'date': '2026-07-10', 'minutes': '5'}], 'last_runs': {}}),
            'bool as minutes': FakeApi(history={'days': [{'date': '2026-07-10', 'minutes': True}], 'last_runs': {}}),
        }
        for label, api in cases.items():
            with self.subTest(label), self.assertLogs(LOGGER_NAME, 'WARNING'):
                self.assertEqual(DeviceReader(api).read(NOW), DeviceData())

        wrong_zones = FakeApi()
        wrong_zones.zone_list = [{'id': 1}]
        wrong_programs = FakeApi()
        wrong_programs.program_list = [None]
        for label, api in (('zones items', wrong_zones), ('programs items', wrong_programs)):
            with self.subTest(label), self.assertLogs(LOGGER_NAME, 'WARNING'):
                self.assertEqual(DeviceReader(api).read(NOW), DeviceData())

    def test_other_exceptions_are_not_swallowed(self):
        api = FakeApi()
        api.failure = RuntimeError('bug')

        with self.assertRaises(RuntimeError):
            DeviceReader(api).read(NOW)


if __name__ == '__main__':
    unittest.main()


WIFI = WifiStatus(connected=True, ssid='Home', signal_dbm=-55, address='192.168.1.20')


class FakeSystem:
    def __init__(self):
        self.wifi = WIFI
        self.home_assistant = LinkStatus(LinkState.CONNECTED, 'mqtts://homeassistant.local:8883')
        self.synchronised = True
        self.failure = None
        self.status_calls = 0
        self.clock_calls = 0

    def wifi_status(self):
        self.status_calls += 1
        if self.failure is not None:
            raise self.failure
        return self.wifi

    def clock_status(self):
        self.clock_calls += 1
        if self.failure is not None:
            raise self.failure
        return ClockStatus(now='2026-07-10T12:00:00+00:00', synchronised=self.synchronised)

    def mqtt_status(self):
        if self.failure is not None:
            raise self.failure
        return self.home_assistant


class HelperViewTest(unittest.TestCase):
    def setUp(self):
        self.system = FakeSystem()
        self.monotonic = 1000.0
        self.reader = DeviceReader(FakeApi(), self.system, lambda: self.monotonic)

    def test_the_first_read_carries_the_helpers_view(self):
        data = self.reader.read(NOW)
        self.assertEqual((data.wifi, data.is_clock_synchronised), (WIFI, True))
        self.assertEqual(data.now, NOW.astimezone(data.now.tzinfo))  # the display's own clock, not the helper's

    def test_the_read_carries_the_home_assistant_link_status(self):
        self.assertEqual(self.reader.read(NOW).home_assistant, self.system.home_assistant)

    def test_the_link_status_is_unknown_while_the_helper_is_down_or_missing(self):
        self.system.failure = SystemHelperUnavailableError('no socket')
        with self.assertLogs(LOGGER_NAME, 'WARNING'):
            self.assertIsNone(self.reader.read(NOW).home_assistant)
        self.assertIsNone(DeviceReader(FakeApi()).read(NOW).home_assistant)

    def test_the_helper_is_asked_at_most_once_per_period(self):
        self.reader.read(NOW)
        self.monotonic += HELPER_POLL_SECONDS - 0.5
        self.system.wifi = WifiStatus(False, None, None, None)
        self.assertEqual(self.reader.read(NOW).wifi, WIFI)  # the last values are reused
        self.assertEqual((self.system.status_calls, self.system.clock_calls), (1, 1))
        self.monotonic += 0.5
        self.assertFalse(self.reader.read(NOW).wifi.connected)
        self.assertEqual((self.system.status_calls, self.system.clock_calls), (2, 2))

    def test_invalidating_asks_again_at_once(self):
        self.reader.read(NOW)
        self.system.synchronised = False
        self.reader.invalidate_helper()
        self.assertFalse(self.reader.read(NOW).is_clock_synchronised)
        self.assertEqual(self.system.status_calls, 2)

    def test_a_helper_that_is_down_leaves_the_device_reachable_and_is_logged_once(self):
        self.system.failure = SystemHelperUnavailableError('no socket')
        with self.assertLogs(LOGGER_NAME, 'WARNING') as logged:
            data = self.reader.read(NOW)
            self.reader.invalidate_helper()
            self.reader.read(NOW)
        self.assertTrue(data.reachable)
        self.assertEqual((data.wifi, data.is_clock_synchronised), (None, False))
        self.assertEqual(len(logged.records), 1)
        self.assertIn('no socket', logged.output[0])

    def test_a_refusing_helper_is_treated_like_a_missing_one(self):
        self.system.failure = SystemHelperError(ErrorKind.INTERNAL, 'broken')
        with self.assertLogs(LOGGER_NAME, 'WARNING'):
            data = self.reader.read(NOW)
        self.assertTrue(data.reachable)
        self.assertIsNone(data.wifi)

    def test_the_helper_answering_again_is_logged_once(self):
        self.system.failure = SystemHelperUnavailableError('no socket')
        with self.assertLogs(LOGGER_NAME, 'WARNING'):
            self.reader.read(NOW)
        self.system.failure = None
        self.reader.invalidate_helper()
        with self.assertLogs(LOGGER_NAME, 'INFO') as logged:
            data = self.reader.read(NOW)
            self.reader.invalidate_helper()
            self.reader.read(NOW)
        self.assertEqual(data.wifi, WIFI)
        self.assertEqual(len(logged.records), 1)
        self.assertIn('answers again', logged.output[0])

    def test_without_a_system_client_the_fields_stay_at_their_defaults(self):
        data = DeviceReader(FakeApi()).read(NOW)
        self.assertEqual((data.wifi, data.is_clock_synchronised), (None, False))
        self.reader.invalidate_helper()  # also fine without one
        DeviceReader(FakeApi()).invalidate_helper()

    def test_the_helper_is_not_asked_while_the_daemon_is_unreadable(self):
        api = FakeApi()
        api.failure = ApiError('down')
        reader = DeviceReader(api, self.system, lambda: self.monotonic)
        with self.assertLogs(LOGGER_NAME, 'WARNING'):
            reader.read(NOW)
        self.assertEqual(self.system.status_calls, 0)


class FullReadTest(unittest.TestCase):
    """Zones, programs, settings and history are read only when they may have changed."""

    def setUp(self):
        self.monotonic = 1000.0
        self.api = FakeApi(status=dict(make_status(), revision='a-1'))
        self.reader = DeviceReader(self.api, monotonic=lambda: self.monotonic)
        self.reader.read(NOW)

    def test_an_unchanged_revision_reads_only_the_status(self):
        self.monotonic += 5
        self.reader.read(NOW)
        self.assertEqual(self.api.full_reads, 1)

    def test_a_new_revision_reads_everything_again(self):
        self.api.status_json['revision'] = 'a-2'
        self.reader.read(NOW)
        self.assertEqual(self.api.full_reads, 2)

    def test_a_watering_that_starts_or_ends_reads_the_history_again(self):
        self.api.status_json = dict(self.api.status_json, active={'zone': 1, 'program_id': None})
        self.reader._full_key = ('a-1', None)  # as read before the start
        self.reader._catalog_and_history(self.api.status_json)
        self.assertEqual(self.api.full_reads, 2)

    def test_everything_is_read_again_after_a_minute(self):
        self.monotonic += 60
        self.reader.read(NOW)
        self.assertEqual(self.api.full_reads, 2)

    def test_after_a_failure_everything_is_read_again(self):
        self.api.failure = ApiUnavailableError('gone')
        self.reader.read(NOW)
        self.api.failure = None
        self.reader.read(NOW)
        self.assertEqual(self.api.full_reads, 2)



class ReleaseTest(unittest.TestCase):
    def reader_of(self, files, api=None):
        def read_file(path):
            if path not in files:
                raise FileNotFoundError(path)
            return files[path]
        return DeviceReader(api or FakeApi(), read_file=read_file)

    def test_the_release_and_the_booted_slot_are_in_the_snapshot(self):
        reader = self.reader_of({'/etc/hosepipe-release': 'v1.0.0\n',
                                 '/proc/cmdline': 'console=ttyS0 hosepipe.slot=b ro'})
        data = reader.read(NOW)
        self.assertEqual((data.software_version, data.system_slot), ('v1.0.0', 'b'))

    def test_missing_files_give_none_and_are_logged_once(self):
        with self.assertLogs(LOGGER_NAME, 'INFO') as logs:
            reader = self.reader_of({})
            reader.read(NOW)
            data = reader.read(NOW)
        self.assertEqual((data.software_version, data.system_slot), (None, None))
        self.assertEqual(len(logs.records), 2)  # one line per file, however often the display reads

    def test_an_unreachable_daemon_still_carries_them(self):
        api = FakeApi()
        api.failure = ApiUnavailableError('gone')
        reader = self.reader_of({'/etc/hosepipe-release': 'v1.0.0\n', '/proc/cmdline': 'hosepipe.slot=a'}, api)
        with self.assertLogs(LOGGER_NAME, 'WARNING'):
            data = reader.read(NOW)
        self.assertEqual((data.reachable, data.software_version, data.system_slot), (False, 'v1.0.0', 'a'))
