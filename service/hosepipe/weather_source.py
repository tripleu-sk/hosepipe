"""Outdoor weather for the garden from the Open-Meteo forecast API (no key needed)."""

import http.client
import json
import math
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from hosepipe.contract import SECONDS_PER_MINUTE, ValidationError, Weather
from hosepipe.weather_rules import FUTURE_TOLERANCE_SECONDS

# Open-Meteo asks non-commercial users to credit it; the UI shows this line.
ATTRIBUTION = 'Weather data by Open-Meteo.com'

FORECAST_ENDPOINT = 'https://api.open-meteo.com/v1/forecast'
USER_AGENT = 'Hosepipe irrigation controller'
# A garden needs no more precision, and it avoids sending the exact home position.
COORDINATE_DECIMALS = 2
MAX_LATITUDE = 90.0
MAX_LONGITUDE = 180.0
MAX_BODY_BYTES = 256 * 1024
HTTP_OK = 200
# The socket timeout bounds each read only: an answer dripping a byte at a time could hold the weather thread
# for days. This bounds the whole body.
BODY_DEADLINE_SECONDS = 30.0
READ_CHUNK_BYTES = 16 * 1024

SECONDS_PER_HOUR = 3600
WINDOW_HOURS = 24
# A window with fewer numbers than this is a half-empty answer, not "no rain".
MIN_HOURS_WITH_VALUES = 18
SUM_DECIMALS = 1

RETRY_BACKOFF_MINUTES = (1, 2, 4, 8, 15, 30)  # the last step repeats
REFRESH_INTERVAL_SECONDS = 30 * 60


class WeatherSourceError(RuntimeError):
    """The weather service cannot be reached or its answer cannot be used."""


def _check_coordinate(name: str, value: float, limit: float) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValidationError(f'{name} must be a finite number')
    if not -limit <= value <= limit:
        raise ValidationError(f'{name} must be between {-limit:g} and {limit:g}')


def forecast_url(latitude: float, longitude: float) -> str:
    _check_coordinate('latitude', latitude, MAX_LATITUDE)
    _check_coordinate('longitude', longitude, MAX_LONGITUDE)
    query = urllib.parse.urlencode([
        ('latitude', f'{latitude:.{COORDINATE_DECIMALS}f}'),
        ('longitude', f'{longitude:.{COORDINATE_DECIMALS}f}'),
        ('current', 'temperature_2m'),
        ('hourly', 'precipitation'),
        ('past_days', 1),
        ('forecast_days', 2),
        ('timezone', 'UTC'),
        ('timeformat', 'unixtime'),
    ])
    return f'{FORECAST_ENDPOINT}?{query}'


def _is_number(value) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def _member(container, key: str, description: str):
    if not isinstance(container, dict) or key not in container:
        raise WeatherSourceError(f'weather answer has no {description}')
    return container[key]


def _decode(payload: bytes) -> dict:
    try:
        body = json.loads(payload)
    except ValueError as error:
        raise WeatherSourceError('weather answer is not JSON') from error
    if not isinstance(body, dict):
        raise WeatherSourceError('weather answer is not a JSON object')
    if body.get('error') is True:
        raise WeatherSourceError(f'weather service refused the request: {body.get("reason", "no reason given")}')
    return body


def _hourly_series(body: dict) -> list[tuple[int, float | None]]:
    hourly = _member(body, 'hourly', 'hourly section')
    stamps = _member(hourly, 'time', 'hourly time list')
    values = _member(hourly, 'precipitation', 'hourly precipitation list')
    if not isinstance(stamps, list) or not isinstance(values, list):
        raise WeatherSourceError('hourly time and precipitation must be lists')
    if len(stamps) != len(values):
        raise WeatherSourceError('hourly time and precipitation lists differ in length')
    # Sub-hourly or repeated stamps would be summed as if each were a full hour and inflate the rain.
    if len(set(stamps)) != len(stamps):
        raise WeatherSourceError('hourly time holds a repeated stamp')
    for stamp, value in zip(stamps, values):
        if not _is_number(stamp):
            raise WeatherSourceError('hourly time holds a non-numeric stamp')
        if stamp % SECONDS_PER_HOUR != 0:
            raise WeatherSourceError('hourly time holds a stamp that is not on the hour')
        if value is not None and not _is_number(value):
            raise WeatherSourceError('hourly precipitation holds a non-numeric value')
        if value is not None and value < 0:
            raise WeatherSourceError('hourly precipitation holds a negative value')
    return list(zip(stamps, values))


def _window_sum(series: list[tuple[int, float | None]], after: float, up_to: float, label: str) -> float:
    """The rain of the hours whose stamp t lies in (after, up_to]; see parse_forecast for why."""
    values = [value for stamp, value in series if after < stamp <= up_to and value is not None]
    if len(values) < MIN_HOURS_WITH_VALUES:
        raise WeatherSourceError(
            f'{label} precipitation has only {len(values)} of {WINDOW_HOURS} hours')
    return round(sum(values), SUM_DECIMALS)


def _utc_from_seconds(seconds: float) -> datetime:
    try:
        return datetime.fromtimestamp(seconds, tz=timezone.utc)
    except (OverflowError, OSError, ValueError) as error:
        raise WeatherSourceError('current time is out of range') from error


def parse_forecast(payload: bytes, now: datetime) -> Weather:
    """The weather of an Open-Meteo answer at `now`.

    Open-Meteo's hourly `precipitation` stamped t is the sum of the PRECEDING hour: it covers (t - 1 h, t].
    So rain_24h_mm sums the values with now - 24 h < t <= now, and forecast_24h_mm those with
    now < t <= now + 24 h. Off the hour, the first hour of each window lies partly outside it.
    """
    if now.tzinfo is None:
        raise ValidationError('now must be timezone-aware')
    try:
        weather = _weather_from(payload, now)
    except (ArithmeticError, ValueError, TypeError) as error:
        # e.g. a JSON integer too large for a float: a malformed answer must not crash the poller.
        if isinstance(error, (WeatherSourceError, ValidationError)):
            raise
        raise WeatherSourceError(f'weather answer holds an unusable number: {error}') from error
    if not math.isfinite(weather.rain_24h_mm) or not math.isfinite(weather.forecast_24h_mm):
        raise WeatherSourceError('weather answer sums to a non-finite amount of rain')
    return weather


def _weather_from(payload: bytes, now: datetime) -> Weather:
    body = _decode(payload)
    current = _member(body, 'current', 'current section')
    celsius = _member(current, 'temperature_2m', 'current temperature')
    measured = _member(current, 'time', 'current time')
    if not _is_number(celsius):
        raise WeatherSourceError('current temperature is not a number')
    if not _is_number(measured):
        raise WeatherSourceError('current time is not a number')
    series = _hourly_series(body)
    now_seconds = now.timestamp()
    # A reading from the future means one of the clocks is wrong: the core would refuse it anyway.
    if measured > now_seconds + FUTURE_TOLERANCE_SECONDS:
        raise WeatherSourceError('current time lies more than a minute after our clock')
    window_seconds = WINDOW_HOURS * SECONDS_PER_HOUR
    return Weather(
        outdoor_celsius=float(celsius),
        rain_24h_mm=_window_sum(series, now_seconds - window_seconds, now_seconds, 'past 24 h'),
        forecast_24h_mm=_window_sum(series, now_seconds, now_seconds + window_seconds, 'next 24 h'),
        measured_at=_utc_from_seconds(measured),
    )


class _HttpsOnlyRedirects(urllib.request.HTTPRedirectHandler):
    """Follows a redirect only to another https address."""

    def redirect_request(self, request, file_pointer, code, message, headers, new_url):
        # The answer decides whether the garden is watered: it must never arrive over plain http.
        if not new_url.lower().startswith('https://'):
            return None  # urllib then reports the redirect itself as an HTTP error
        return super().redirect_request(request, file_pointer, code, message, headers, new_url)


_OPENER = urllib.request.build_opener(_HttpsOnlyRedirects)


def _read_body(response, deadline_seconds: float) -> bytes:
    """At most MAX_BODY_BYTES + 1 bytes, read within deadline_seconds; read1 makes one system call per chunk."""
    deadline = time.monotonic() + deadline_seconds
    chunks: list[bytes] = []
    size = 0
    while size <= MAX_BODY_BYTES:
        if time.monotonic() > deadline:
            raise WeatherSourceError(f'weather answer took longer than {deadline_seconds:g} s')
        chunk = response.read1(min(READ_CHUNK_BYTES, MAX_BODY_BYTES + 1 - size))
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    return b''.join(chunks)


def fetch_weather(latitude: float, longitude: float, now: datetime, open_url=_OPENER.open,
                  timeout_seconds: float = 10, body_deadline_seconds: float = BODY_DEADLINE_SECONDS) -> Weather:
    url = forecast_url(latitude, longitude)
    request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    try:
        # The default SSL context stays on: the answer decides whether the garden is watered.
        with open_url(request, timeout=timeout_seconds) as response:
            if response.status != HTTP_OK:
                raise WeatherSourceError(f'weather service answered HTTP {response.status}')
            payload = _read_body(response, body_deadline_seconds)
    except urllib.error.HTTPError as error:
        error.close()  # it holds the response socket
        raise WeatherSourceError(f'weather service answered HTTP {error.code}') from error
    except (OSError, http.client.HTTPException) as error:
        # URLError and socket timeouts are OSError; a truncated or garbled answer is an HTTPException.
        raise WeatherSourceError(f'weather service cannot be reached: {error}') from error
    if len(payload) > MAX_BODY_BYTES:
        raise WeatherSourceError(f'weather answer is larger than {MAX_BODY_BYTES} bytes')
    return parse_forecast(payload, now)


class WeatherPoller:
    """Decides when to fetch: every 30 minutes after a success, with growing delays after a failure."""

    def __init__(self) -> None:
        self._next_due = 0.0  # the first fetch is due immediately
        self._failures = 0
        self._started = False

    def due(self, now_monotonic: float) -> bool:
        return not self._started or now_monotonic >= self._next_due

    def record_success(self, now_monotonic: float) -> None:
        self._started = True
        self._failures = 0
        self._next_due = now_monotonic + REFRESH_INTERVAL_SECONDS

    def record_failure(self, now_monotonic: float) -> None:
        self._started = True
        retry_minutes = RETRY_BACKOFF_MINUTES[min(self._failures, len(RETRY_BACKOFF_MINUTES) - 1)]
        self._failures += 1
        self._next_due = now_monotonic + retry_minutes * SECONDS_PER_MINUTE
