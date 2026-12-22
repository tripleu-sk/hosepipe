import http.server
import io
import json
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from hosepipe import weather_source
from hosepipe.contract import ValidationError, Weather
from hosepipe.weather_source import WeatherPoller, WeatherSourceError, fetch_weather, forecast_url, parse_forecast

FIXTURE = (Path(__file__).parent / 'fixtures' / 'open_meteo_forecast.json').read_bytes()
# 21:45 UTC on 2026-12-09, the "current" time of the fixture. An hourly value stamped t is the rain of (t - 1 h, t].
NOW = datetime.fromtimestamp(1796852700, tz=timezone.utc)
ON_THE_HOUR = datetime.fromtimestamp(1796850000, tz=timezone.utc)  # 21:00 UTC on 2026-12-09
HOUR = 3600


def payload_with(hourly_times, hourly_values, **current):
    body = {'current': {'time': 1796852700, 'temperature_2m': 10.0, **current},
            'hourly': {'time': hourly_times, 'precipitation': hourly_values}}
    return json.dumps(body).encode()


def hours_around(now_hour, values_before, values_after):
    """Hour stamps for a window pair: the past ends with the stamp now_hour, the forecast starts an hour later."""
    before = [now_hour - HOUR * (len(values_before) - 1 - index) for index in range(len(values_before))]
    after = [now_hour + HOUR * (index + 1) for index in range(len(values_after))]
    return before + after, list(values_before) + list(values_after)


class ForecastUrlTest(unittest.TestCase):
    def test_parameters(self):
        parts = urllib.parse.urlsplit(forecast_url(48.15, 17.11))
        query = urllib.parse.parse_qs(parts.query)
        self.assertEqual('https://api.open-meteo.com/v1/forecast', f'{parts.scheme}://{parts.netloc}{parts.path}')
        self.assertEqual({
            'latitude': ['48.15'], 'longitude': ['17.11'], 'current': ['temperature_2m'],
            'hourly': ['precipitation'], 'past_days': ['1'], 'forecast_days': ['2'],
            'timezone': ['UTC'], 'timeformat': ['unixtime']}, query)

    def test_coordinates_are_rounded_to_two_decimals(self):
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(forecast_url(48.15132, -17.09844)).query)
        self.assertEqual(['48.15'], query['latitude'])
        self.assertEqual(['-17.10'], query['longitude'])

    def test_limits_are_accepted(self):
        for latitude, longitude in ((-90, -180), (90, 180)):
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(forecast_url(latitude, longitude)).query)
            self.assertEqual(([f'{latitude}.00'], [f'{longitude}.00']), (query['latitude'], query['longitude']))

    def test_invalid_coordinates(self):
        cases = [(90.1, 0), (-90.1, 0), (0, 180.1), (0, -180.1), (float('nan'), 0), (0, float('inf')),
                 (True, 0), (0, False), ('48', 17), (None, 17)]
        for latitude, longitude in cases:
            with self.subTest(latitude=latitude, longitude=longitude):
                with self.assertRaises(ValidationError):
                    forecast_url(latitude, longitude)


class ParseForecastTest(unittest.TestCase):
    def test_fixture(self):
        weather = parse_forecast(FIXTURE, NOW)
        # By hand. Past, stamps 12-08 22:00 .. 12-09 21:00: 0.6 (09 11:00) + 0.1 + 0.1 + 0.4 + 0.4 + 0.6 + 0.3
        # + 0.6 (09 21:00) = 3.1. Forecast, stamps 12-09 22:00 .. 12-10 21:00: 1.0 + 0.5 + 0.5 + 0.4 (10 01:00)
        # + 0.1 + 0.1 + 0.2 (10 08:00 .. 10:00) + 0.1 + 0.1 + 0.6 + 0.9 + 0.6 + 0.5 (10 16:00 .. 21:00) = 5.6.
        self.assertEqual(Weather(2.9, 3.1, 5.6, NOW), weather)
        self.assertEqual(timezone.utc, weather.measured_at.tzinfo)
        self.assertTrue(weather_source.ATTRIBUTION.startswith('Weather data by Open-Meteo.com'))

    def test_fixture_on_the_hour_counts_the_hour_ending_now_as_past(self):
        body = json.loads(FIXTURE)
        body['current']['time'] = int(ON_THE_HOUR.timestamp())
        weather = parse_forecast(json.dumps(body).encode(), ON_THE_HOUR)
        # The same stamps as above: the 0.6 stamped 21:00 fell before now and is past rain, not forecast.
        self.assertEqual((3.1, 5.6), (weather.rain_24h_mm, weather.forecast_24h_mm))

    def test_window_edges(self):
        now = datetime.fromtimestamp(100 * HOUR, tz=timezone.utc)  # exactly on an hour
        stamps = [hour * HOUR for hour in range(76, 126)]
        values = [0.0] * len(stamps)
        rain = {
            76: 40.0,  # covers 75 h .. 76 h, ended exactly 24 h ago: outside
            77: 1.0,  # covers 76 h .. 77 h: the first past hour
            100: 3.0,  # covers 99 h .. now: the last past hour
            101: 2.0,  # covers now .. 101 h: the first forecast hour
            124: 4.0,  # covers 123 h .. 124 h, ends exactly 24 h ahead: the last forecast hour
            125: 50.0,  # beyond the forecast window
        }
        for hour, amount in rain.items():
            values[hour - 76] = amount
        weather = parse_forecast(payload_with(stamps, values, time=100 * HOUR), now)
        self.assertEqual(4.0, weather.rain_24h_mm)
        self.assertEqual(6.0, weather.forecast_24h_mm)

    def test_sums_are_rounded_to_one_decimal(self):
        stamps, values = hours_around(100 * HOUR, [0.04] * 24, [0.06] * 24)
        weather = parse_forecast(payload_with(stamps, values, time=100 * HOUR),
                                 datetime.fromtimestamp(100 * HOUR, tz=timezone.utc))
        self.assertEqual((1.0, 1.4), (weather.rain_24h_mm, weather.forecast_24h_mm))

    def test_missing_hours_count_as_zero_from_eighteen_of_twenty_four(self):
        now = datetime.fromtimestamp(100 * HOUR, tz=timezone.utc)
        for label, past_missing, future_missing, ok in [
                ('six missing each', 6, 6, True), ('seven missing past', 7, 0, False),
                ('seven missing future', 0, 7, False)]:
            with self.subTest(label):
                past = [None] * past_missing + [1.0] * (24 - past_missing)
                future = [None] * future_missing + [1.0] * (24 - future_missing)
                stamps, values = hours_around(100 * HOUR, past, future)
                payload = payload_with(stamps, values, time=100 * HOUR)
                if ok:
                    weather = parse_forecast(payload, now)
                    self.assertEqual((18.0, 18.0), (weather.rain_24h_mm, weather.forecast_24h_mm))
                else:
                    with self.assertRaises(WeatherSourceError):
                        parse_forecast(payload, now)

    def test_window_beyond_the_data_is_an_error(self):
        stamps, values = hours_around(100 * HOUR, [0.0] * 24, [0.0] * 10)  # forecast cut short
        with self.assertRaises(WeatherSourceError):
            parse_forecast(payload_with(stamps, values, time=100 * HOUR),
                           datetime.fromtimestamp(100 * HOUR, tz=timezone.utc))

    def test_naive_now(self):
        with self.assertRaises(ValidationError):
            parse_forecast(FIXTURE, datetime(2026, 12, 9, 14, 25))

    def test_structural_errors(self):
        def mutated(change):
            body = json.loads(FIXTURE)
            change(body)
            return json.dumps(body).encode()

        cases = {
            'not json': b'<html>',
            'not an object': b'[1, 2]',
            'no current': mutated(lambda b: b.pop('current')),
            'no temperature': mutated(lambda b: b['current'].pop('temperature_2m')),
            'no current time': mutated(lambda b: b['current'].pop('time')),
            'no hourly': mutated(lambda b: b.pop('hourly')),
            'no precipitation': mutated(lambda b: b['hourly'].pop('precipitation')),
            'no hourly time': mutated(lambda b: b['hourly'].pop('time')),
            'length mismatch': mutated(lambda b: b['hourly']['precipitation'].pop()),
            'text temperature': mutated(lambda b: b['current'].update(temperature_2m='warm')),
            'null temperature': mutated(lambda b: b['current'].update(temperature_2m=None)),
            'text precipitation': mutated(lambda b: b['hourly']['precipitation'].__setitem__(30, 'wet')),
            'negative precipitation': mutated(lambda b: b['hourly']['precipitation'].__setitem__(30, -0.1)),
            'text current time': mutated(lambda b: b['current'].update(time='now')),
            'absurd current time': mutated(lambda b: b['current'].update(time=1e30)),
            'lists expected': mutated(lambda b: b['hourly'].update(time='x')),
        }
        for label, payload in cases.items():
            with self.subTest(label):
                with self.assertRaises(WeatherSourceError):
                    parse_forecast(payload, NOW)

    def test_a_reading_dated_more_than_a_minute_ahead_is_refused(self):
        body = json.loads(FIXTURE)
        body['current']['time'] = NOW.timestamp() + 60
        self.assertEqual(NOW + timedelta(seconds=60), parse_forecast(json.dumps(body).encode(), NOW).measured_at)
        body['current']['time'] = NOW.timestamp() + 61
        with self.assertRaisesRegex(WeatherSourceError, 'after our clock'):
            parse_forecast(json.dumps(body).encode(), NOW)

    def test_error_body_carries_the_reason(self):
        payload = json.dumps({'error': True, 'reason': 'Latitude must be in range of -90 to 90'}).encode()
        with self.assertRaisesRegex(WeatherSourceError, 'Latitude must be in range'):
            parse_forecast(payload, NOW)


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.requests.append((self.path, self.headers.get('User-Agent')))
        mode = self.server.mode
        if mode == 'slow':
            self.server.release.wait(5)
            return
        if mode == 'drip':
            self.send_response(200)
            self.send_header('Content-Length', str(len(self.server.body)))
            self.end_headers()
            for byte_index in range(len(self.server.body)):  # each byte well inside the socket timeout
                if self.server.release.wait(0.02):
                    return
                self.wfile.write(self.server.body[byte_index:byte_index + 1])
                self.wfile.flush()
            return
        body = self.server.body if mode == 'ok' else b'x' * (300 * 1024) if mode == 'big' else b'oops'
        self.send_response(200 if mode in ('ok', 'big') else 500)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *arguments):
        pass


class FetchWeatherTest(unittest.TestCase):
    def setUp(self):
        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
        self.server.requests = []
        self.server.body = FIXTURE
        self.server.mode = 'ok'
        self.server.release = threading.Event()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.port = self.server.server_address[1]

    def stop_server(self):
        self.server.release.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def opener(self, request, timeout):
        # Same request, but aimed at the local server instead of the internet.
        local = f'http://127.0.0.1:{self.port}/?{urllib.parse.urlsplit(request.full_url).query}'
        local_request = urllib.request.Request(local, headers=dict(request.header_items()))
        return urllib.request.urlopen(local_request, timeout=timeout)

    def test_success_sends_user_agent_and_query(self):
        weather = fetch_weather(48.15, 17.11, NOW, open_url=self.opener)
        self.assertEqual(Weather(2.9, 3.1, 5.6, NOW), weather)
        path, user_agent = self.server.requests[0]
        self.assertEqual('Hosepipe irrigation controller', user_agent)
        self.assertIn('latitude=48.15', path)

    def test_server_error(self):
        self.server.mode = 'error'
        with self.assertRaisesRegex(WeatherSourceError, '500') as caught:
            fetch_weather(48.15, 17.11, NOW, open_url=self.opener)
        self.assertIsInstance(caught.exception.__cause__, urllib.error.HTTPError)

    def test_slow_answer_times_out(self):
        self.server.mode = 'slow'
        started = time.monotonic()
        with self.assertRaises(WeatherSourceError) as caught:
            fetch_weather(48.15, 17.11, NOW, open_url=self.opener, timeout_seconds=0.2)
        self.assertLess(time.monotonic() - started, 3)
        self.assertIsInstance(caught.exception.__cause__, OSError)

    def test_an_answer_dripping_in_slower_than_the_deadline_is_refused(self):
        self.server.mode = 'drip'
        with self.assertRaisesRegex(WeatherSourceError, 'took longer than 0.3 s'):
            fetch_weather(48.15, 17.11, NOW, open_url=self.opener, timeout_seconds=2, body_deadline_seconds=0.3)

    def test_oversized_body(self):
        self.server.mode = 'big'
        with self.assertRaisesRegex(WeatherSourceError, 'larger than'):
            fetch_weather(48.15, 17.11, NOW, open_url=self.opener)

    def test_connection_refused(self):
        self.stop_server()
        with self.assertRaises(WeatherSourceError) as caught:
            fetch_weather(48.15, 17.11, NOW, open_url=self.opener, timeout_seconds=2)
        self.assertIsInstance(caught.exception.__cause__, OSError)

    def test_non_200_success_status_is_refused(self):
        class Response(io.BytesIO):
            status = 204

            def __enter__(self):
                return self

        with self.assertRaisesRegex(WeatherSourceError, '204'):
            fetch_weather(48.15, 17.11, NOW, open_url=lambda request, timeout: Response(b''))

    def test_invalid_coordinates_never_reach_the_network(self):
        def forbidden(request, timeout):
            raise AssertionError('network used')

        with self.assertRaises(ValidationError):
            fetch_weather(91, 0, NOW, open_url=forbidden)

    def test_timeout_is_passed_to_the_opener(self):
        captured = {}

        def capture(request, timeout):
            captured['timeout'] = timeout
            raise urllib.error.URLError('stop')

        with self.assertRaises(WeatherSourceError):
            fetch_weather(48.15, 17.11, NOW, open_url=capture, timeout_seconds=7)
        self.assertEqual(7, captured['timeout'])


class VerifierFindingsTest(unittest.TestCase):
    """Malformed answers and transport faults found by the independent verification."""

    def fixture(self):
        return json.loads(FIXTURE)

    def test_a_number_too_large_for_a_float_is_a_source_error(self):
        body = self.fixture()
        body['current']['temperature_2m'] = 10 ** 400
        with self.assertRaises(WeatherSourceError):
            parse_forecast(json.dumps(body).encode(), NOW)

    def test_rain_that_sums_to_infinity_is_a_source_error(self):
        body = self.fixture()
        body['hourly']['precipitation'] = [1e308] * len(body['hourly']['precipitation'])
        with self.assertRaises(WeatherSourceError):
            parse_forecast(json.dumps(body).encode(), NOW)

    def test_repeated_or_sub_hourly_stamps_cannot_inflate_the_rain(self):
        repeated, quarter_hourly = self.fixture(), self.fixture()
        repeated['hourly']['time'][1] = repeated['hourly']['time'][0]
        quarter_hourly['hourly']['time'] = [quarter_hourly['hourly']['time'][0] + 900 * step
                                            for step in range(len(quarter_hourly['hourly']['time']))]
        for label, body in (('repeated', repeated), ('quarter-hourly', quarter_hourly)):
            with self.subTest(label):
                with self.assertRaises(WeatherSourceError):
                    parse_forecast(json.dumps(body).encode(), NOW)

    def test_a_truncated_answer_is_a_source_error(self):
        import http.client

        class Truncated:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *exception_details):
                return False

            def read1(self, limit):
                raise http.client.IncompleteRead(b'{"cur')

        with self.assertRaises(WeatherSourceError) as caught:
            fetch_weather(48.15, 17.11, NOW, open_url=lambda request, timeout: Truncated())
        self.assertIsInstance(caught.exception.__cause__, http.client.IncompleteRead)

    def test_an_http_error_answer_is_closed(self):
        closed = []
        error = urllib.error.HTTPError('https://example.invalid', 500, 'boom', {}, io.BytesIO(b''))
        really_close = error.close
        error.close = lambda: (closed.append(True), really_close())

        def failing_open(request, timeout):
            raise error

        with self.assertRaises(WeatherSourceError):
            fetch_weather(48.15, 17.11, NOW, open_url=failing_open)
        self.assertEqual(closed, [True])

    def test_redirects_are_followed_only_to_https(self):
        handler = weather_source._HttpsOnlyRedirects()
        request = urllib.request.Request(weather_source.FORECAST_ENDPOINT)
        self.assertIsNone(handler.redirect_request(request, None, 302, 'Found', {}, 'http://example.invalid/forecast'))
        followed = handler.redirect_request(request, None, 302, 'Found', {}, 'https://example.invalid/forecast')
        self.assertEqual(followed.full_url, 'https://example.invalid/forecast')

    def test_the_fixture_holds_no_position_finer_than_the_request(self):
        body = self.fixture()
        self.assertEqual((body['latitude'], body['longitude']), (round(body['latitude'], 2), round(body['longitude'], 2)))


class WeatherPollerTest(unittest.TestCase):
    def test_first_fetch_is_due_immediately(self):
        self.assertTrue(WeatherPoller().due(0))

    def test_after_success_next_in_thirty_minutes(self):
        poller = WeatherPoller()
        poller.record_success(1000)
        self.assertFalse(poller.due(1000))
        self.assertFalse(poller.due(1000 + 30 * 60 - 1))
        self.assertTrue(poller.due(1000 + 30 * 60))

    def test_failure_backoff_is_capped_and_resets_on_success(self):
        poller = WeatherPoller()
        now = 5000.0
        for minutes in [1, 2, 4, 8, 15, 30, 30, 30]:
            poller.record_failure(now)
            self.assertFalse(poller.due(now + minutes * 60 - 1), minutes)
            self.assertTrue(poller.due(now + minutes * 60), minutes)
            now += minutes * 60
        poller.record_success(now)
        poller.record_failure(now + 30 * 60)
        self.assertFalse(poller.due(now + 30 * 60 + 59))
        self.assertTrue(poller.due(now + 30 * 60 + 60))

    def test_first_failure_waits_instead_of_retrying_at_once(self):
        poller = WeatherPoller()
        poller.record_failure(0)
        self.assertFalse(poller.due(30))


if __name__ == '__main__':
    unittest.main()
