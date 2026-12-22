"""Conversion between the appliance's types and the JSON values of the local API (see api_protocol).

Pure: no I/O. Everything read from JSON is untrusted, so every reader checks type and range, rejects
unknown keys (a typo must not be silently ignored) and names the offending field in its ValidationError.
Every instant travels as ISO 8601 text with a UTC offset and is written back in UTC.
"""
from __future__ import annotations

import functools
import math
import re
from collections.abc import Mapping
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from hosepipe.contract import (
    DEFAULT_LANGUAGE, DEFAULT_TIME_ZONE, MAX_ZONE_MINUTES, MINUTES_PER_DAY, MONDAY, SETTING_LANGUAGE,
    SETTING_LATITUDE, SETTING_LONGITUDE, SETTING_SETUP_DONE, SETTING_TIME_ZONE, SUNDAY, ZONE_COUNT, Decision, Program,
    RunRecord, ValidationError, Weather, WeatherRules, Zone,
)
from hosepipe.core import CoreStatus, StartResult, UpcomingStart
from hosepipe.line_protocol import echoed
from hosepipe.weather_source import MAX_LATITUDE, MAX_LONGITUDE

MAX_PROGRAM_ID = 2**31 - 1
# The same value as store.MAX_TEXT_LENGTH, the store's limit for names and photo file names; checked here too
# so the error names the field. Not imported: the codec must not depend on the database module.
MAX_TEXT_LENGTH = 64
LANGUAGE_PATTERN = re.compile(r'[a-z]{2,3}(-[A-Z]{2})?')
PATH_SEPARATORS = ('/', '\\')

_WEATHER_KEYS = ('outdoor_celsius', 'rain_24h_mm', 'forecast_24h_mm', 'measured_at')
_RULES_KEYS = ('skip_rain_mm', 'skip_forecast_mm', 'skip_below_celsius', 'scale_dose')
_PROGRAM_KEYS = ('id', 'name', 'enabled', 'start_minute', 'weekdays', 'zones', 'rules')
_PROGRAM_REQUIRED_KEYS = ('enabled', 'start_minute', 'weekdays', 'zones')
_TRUE_TEXT = 'true'  # how SETTING_SETUP_DONE is stored
_FALSE_TEXT = 'false'
_SETTINGS_KEYS = ('time_zone', 'language', 'latitude', 'longitude', 'setup_done')


# Field readers: each takes the untrusted value and the dotted name used in error messages.

def _object(value: object, field: str, allowed: tuple[str, ...], required: tuple[str, ...] = ()) -> dict:
    if not isinstance(value, dict):
        raise ValidationError(f'{field} must be an object')
    for key in value:
        if key not in allowed:
            raise ValidationError(f'{field}.{echoed(key)} is not a known field')
    for key in required:
        if key not in value:
            raise ValidationError(f'{field}.{key} is required')
    return value


def _integer(value: object, field: str, minimum: int, maximum: int) -> int:
    # bool is an int in Python; true must never pass as 1.
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ValidationError(f'{field} must be {minimum}..{maximum}')
    return value


def _number(value: object, field: str, minimum: float | None = None, maximum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(f'{field} must be a finite number')
    try:
        number = float(value)
    except OverflowError:  # an integer too large for a float
        raise ValidationError(f'{field} must be a finite number') from None
    if not math.isfinite(number):
        raise ValidationError(f'{field} must be a finite number')
    if minimum is not None and number < minimum:
        raise ValidationError(f'{field} must be at least {minimum:g}')
    if maximum is not None and number > maximum:
        raise ValidationError(f'{field} must be at most {maximum:g}')
    return number


def _boolean(value: object, field: str) -> bool:
    if not isinstance(value, bool):
        raise ValidationError(f'{field} must be true or false')
    return value


def _optional_text(value: object, field: str) -> str | None:
    """A name or file name: stripped, 1..MAX_TEXT_LENGTH printable characters, or null.

    The store has the same limits; checking here gives the person a message that names the field.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValidationError(f'{field} must be text or null')
    cleaned = value.strip()
    if not 1 <= len(cleaned) <= MAX_TEXT_LENGTH:
        raise ValidationError(f'{field} must be 1 to {MAX_TEXT_LENGTH} characters')
    # Control characters (a NUL above all) break file names and displays.
    if not cleaned.isprintable():
        raise ValidationError(f'{field} must not contain control characters')
    return cleaned


def _list(value: object, field: str) -> list:
    if not isinstance(value, list):
        raise ValidationError(f'{field} must be a list')
    return value


def _instant_from_json(value: object, field: str) -> datetime:
    if not isinstance(value, str):
        raise ValidationError(f'{field} must be ISO 8601 text with a UTC offset')
    try:
        instant = datetime.fromisoformat(value)
    except ValueError:
        raise ValidationError(f'{field} must be ISO 8601 text with a UTC offset') from None
    if instant.utcoffset() is None:
        raise ValidationError(f'{field} must include a UTC offset')
    try:
        return instant.astimezone(timezone.utc)
    except OverflowError:
        # Year 1 or 9999 with an offset has no UTC equivalent inside datetime's range.
        raise ValidationError(f'{field} is outside the supported range of dates') from None


def _instant_to_json(instant: datetime) -> str:
    return instant.astimezone(timezone.utc).isoformat()


# Zone

def zone_to_json(zone: Zone) -> dict:
    return {'id': zone.id, 'used': zone.used, 'name': zone.name, 'photo': zone.photo}


def zone_from_json(value: object) -> Zone:
    body = _object(value, 'zone', ('id', 'used', 'name', 'photo'), required=('id', 'used'))
    photo = _optional_text(body.get('photo'), 'zone.photo')
    # The photo is a file name inside the photo directory; a path would let a client reach any file.
    if photo is not None and (photo in ('.', '..') or any(mark in photo for mark in PATH_SEPARATORS)):
        raise ValidationError('zone.photo must be a file name without a path')
    return Zone(
        id=_integer(body['id'], 'zone.id', 1, ZONE_COUNT),
        used=_boolean(body['used'], 'zone.used'),
        name=_optional_text(body.get('name'), 'zone.name'),
        photo=photo,
    )


# Program

def _rules_to_json(rules: WeatherRules) -> dict:
    return {
        'skip_rain_mm': rules.skip_rain_mm,
        'skip_forecast_mm': rules.skip_forecast_mm,
        'skip_below_celsius': rules.skip_below_celsius,
        'scale_dose': rules.scale_dose,
    }


def _rules_from_json(value: object) -> WeatherRules:
    body = _object(value, 'program.rules', _RULES_KEYS)
    defaults = WeatherRules()
    return WeatherRules(
        skip_rain_mm=_number(body.get('skip_rain_mm', defaults.skip_rain_mm), 'program.rules.skip_rain_mm', 0),
        skip_forecast_mm=_number(
            body.get('skip_forecast_mm', defaults.skip_forecast_mm), 'program.rules.skip_forecast_mm', 0
        ),
        skip_below_celsius=_number(
            body.get('skip_below_celsius', defaults.skip_below_celsius), 'program.rules.skip_below_celsius'
        ),
        scale_dose=_boolean(body.get('scale_dose', defaults.scale_dose), 'program.rules.scale_dose'),
    )


def _weekdays_from_json(value: object) -> frozenset[int]:
    days = [
        _integer(day, f'program.weekdays[{index}]', MONDAY, SUNDAY)
        for index, day in enumerate(_list(value, 'program.weekdays'))
    ]
    if len(set(days)) != len(days):
        raise ValidationError('program.weekdays must not repeat a day')
    return frozenset(days)


def _zone_minutes_from_json(value: object) -> tuple[tuple[int, int], ...]:
    minutes_by_zone: dict[int, int] = {}
    for index, item in enumerate(_list(value, 'program.zones')):
        field = f'program.zones[{index}]'
        body = _object(item, field, ('zone', 'minutes'), required=('zone', 'minutes'))
        zone = _integer(body['zone'], f'{field}.zone', 1, ZONE_COUNT)
        if zone in minutes_by_zone:
            raise ValidationError(f'{field}.zone repeats zone {zone}')
        minutes_by_zone[zone] = _integer(body['minutes'], f'{field}.minutes', 1, MAX_ZONE_MINUTES)
    return tuple(sorted(minutes_by_zone.items()))


def program_to_json(program: Program) -> dict:
    return {
        'id': program.id,
        'name': program.name,
        'enabled': program.enabled,
        'start_minute': program.start_minute,
        'weekdays': sorted(program.weekdays),
        'zones': [{'zone': zone, 'minutes': minutes} for zone, minutes in program.zone_minutes],
        'rules': _rules_to_json(program.rules),
    }


def program_from_json(value: object) -> Program:
    body = _object(value, 'program', _PROGRAM_KEYS, required=_PROGRAM_REQUIRED_KEYS)
    return Program(
        id=_integer(body.get('id', 0), 'program.id', 0, MAX_PROGRAM_ID),
        name=_optional_text(body.get('name'), 'program.name'),
        enabled=_boolean(body['enabled'], 'program.enabled'),
        start_minute=_integer(body['start_minute'], 'program.start_minute', 0, MINUTES_PER_DAY - 1),
        weekdays=_weekdays_from_json(body['weekdays']),
        zone_minutes=_zone_minutes_from_json(body['zones']),
        rules=_rules_from_json(body['rules']) if 'rules' in body else WeatherRules(),
    )


# Weather

def weather_to_json(weather: Weather | None) -> dict | None:
    if weather is None:
        return None
    return {
        'outdoor_celsius': weather.outdoor_celsius,
        'rain_24h_mm': weather.rain_24h_mm,
        'forecast_24h_mm': weather.forecast_24h_mm,
        'measured_at': _instant_to_json(weather.measured_at),
    }


def weather_from_json(value: object) -> Weather | None:
    if value is None:
        return None
    body = _object(value, 'weather', _WEATHER_KEYS, required=_WEATHER_KEYS)
    return Weather(
        outdoor_celsius=_number(body['outdoor_celsius'], 'weather.outdoor_celsius'),
        rain_24h_mm=_number(body['rain_24h_mm'], 'weather.rain_24h_mm', 0),
        forecast_24h_mm=_number(body['forecast_24h_mm'], 'weather.forecast_24h_mm', 0),
        measured_at=_instant_from_json(body['measured_at'], 'weather.measured_at'),
    )


# Status

def _decision_to_json(decision: Decision) -> dict:
    return {
        'percent': decision.percent,
        'skip_reason': None if decision.skip_reason is None else decision.skip_reason.value,
        'weather_used': decision.weather_used,
    }


def _active_to_json(active: object) -> dict | None:
    if active is None:
        return None
    return {
        'zone': active.zone,
        'program_id': active.program_id,
        'remaining_seconds': active.remaining_seconds,
        'total_seconds': active.total_seconds,
        'position': active.position,
        'step_count': active.step_count,
        'queued_zones': list(active.queued_zones),
        'queued_program_ids': list(active.queued_program_ids),
    }


def _upcoming_to_json(upcoming: UpcomingStart | None) -> dict | None:
    if upcoming is None:
        return None
    occurrence = upcoming.occurrence
    return {
        'program_id': occurrence.program_id,
        'starts_at': _instant_to_json(occurrence.starts_at),
        'local_date': occurrence.local_date.isoformat(),
        'decision': _decision_to_json(upcoming.decision),
    }


def _start_result_to_json(result: StartResult) -> dict:
    return {
        'outcome': result.outcome.value,
        'starts_at': _instant_to_json(result.occurrence.starts_at),
        'local_date': result.occurrence.local_date.isoformat(),
        'decision': _decision_to_json(result.decision),
    }


def status_to_json(status: CoreStatus, zone_name: str) -> dict:
    return {
        'time_zone': zone_name,
        'clock_valid': status.clock_valid,
        'store_failed': status.store_failed,
        'store_error': status.store_error,
        'valves_reachable': status.valves_reachable,
        'automatic_allowed': status.automatic_allowed,
        'close_pending': status.close_pending,
        'weather': weather_to_json(status.weather),
        'weather_source': status.weather_source,
        'active': _active_to_json(status.active),
        'upcoming': _upcoming_to_json(status.upcoming),
        'last_decisions': {
            str(program_id): _start_result_to_json(result)
            for program_id, result in sorted(status.last_decisions.items())
        },
    }


# Settings

def _stored_coordinate(text: str | None) -> float | None:
    # A damaged stored value reads as "not set" so one bad row cannot take the whole settings page down.
    try:
        number = float(text) if text is not None else None
    except ValueError:
        return None
    return number if number is not None and math.isfinite(number) else None


def settings_to_json(settings: Mapping[str, str | None]) -> dict:
    return {
        'time_zone': settings.get(SETTING_TIME_ZONE) or DEFAULT_TIME_ZONE,
        'language': settings.get(SETTING_LANGUAGE) or DEFAULT_LANGUAGE,
        'latitude': _stored_coordinate(settings.get(SETTING_LATITUDE)),
        'longitude': _stored_coordinate(settings.get(SETTING_LONGITUDE)),
        'setup_done': settings.get(SETTING_SETUP_DONE) == _TRUE_TEXT,
    }


@functools.cache
def _known_time_zones() -> frozenset[str]:
    # Once per process: available_timezones() scans the zone database on disk, and save_settings runs on the
    # tick thread. A tzdata update takes effect at the next restart of the service.
    return frozenset(available_timezones())


def _time_zone_name_from_json(value: object) -> str:
    field = 'settings.time_zone'
    if not isinstance(value, str) or not value:
        raise ValidationError(f'{field} must be a time zone name')
    # ZoneInfo would follow an absolute path or "..": only names inside the zone database are allowed.
    if value.startswith('/') or '..' in value:
        raise ValidationError(f'{field} must be a time zone name such as Europe/Bratislava')
    # Membership instead of "ZoneInfo accepts it": a case-insensitive file system would take
    # "europe/bratislava", and stray files of the zone database ("posixrules") are not zones.
    if value not in _known_time_zones():
        raise ValidationError(f'{field} is not a known time zone')
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise ValidationError(f'{field} is not a known time zone') from None
    return value


def _language_from_json(value: object) -> str:
    if not isinstance(value, str) or LANGUAGE_PATTERN.fullmatch(value) is None:
        raise ValidationError('settings.language must look like "en" or "pt-BR"')
    return value


def settings_from_json(value: object) -> dict[str, str]:
    body = _object(value, 'settings', _SETTINGS_KEYS)
    if ('latitude' in body) != ('longitude' in body):
        raise ValidationError('settings.latitude and settings.longitude must be given together')
    stored: dict[str, str] = {}
    if 'time_zone' in body:
        stored[SETTING_TIME_ZONE] = _time_zone_name_from_json(body['time_zone'])
    if 'language' in body:
        stored[SETTING_LANGUAGE] = _language_from_json(body['language'])
    if 'latitude' in body:
        stored[SETTING_LATITUDE] = repr(_number(body['latitude'], 'settings.latitude', -MAX_LATITUDE, MAX_LATITUDE))
        stored[SETTING_LONGITUDE] = repr(
            _number(body['longitude'], 'settings.longitude', -MAX_LONGITUDE, MAX_LONGITUDE)
        )
    if 'setup_done' in body:
        if not isinstance(body['setup_done'], bool):
            raise ValidationError('settings.setup_done must be true or false')
        stored[SETTING_SETUP_DONE] = _TRUE_TEXT if body['setup_done'] else _FALSE_TEXT
    return stored


# History

def _run_to_json(record: RunRecord) -> dict:
    return {
        'started_at': _instant_to_json(record.started_at),
        'ended_at': None if record.ended_at is None else _instant_to_json(record.ended_at),
        'planned_seconds': record.planned_seconds,
        'program_id': record.program_id,
        'outcome': None if record.outcome is None else record.outcome.value,
    }


def history_to_json(daily_minutes: Mapping[date, int], last_runs: Mapping[int, RunRecord]) -> dict:
    return {
        'days': [{'date': day.isoformat(), 'minutes': minutes} for day, minutes in sorted(daily_minutes.items())],
        'last_runs': {str(zone): _run_to_json(record) for zone, record in sorted(last_runs.items())},
    }


# Arguments of the scalar operations

def integer_argument(arguments: Mapping, name: str, minimum: int, maximum: int) -> int:
    if name not in arguments:
        raise ValidationError(f'{name} is required')
    return _integer(arguments[name], name, minimum, maximum)


def object_argument(arguments: Mapping, name: str) -> dict:
    if name not in arguments:
        raise ValidationError(f'{name} is required')
    value = arguments[name]
    if not isinstance(value, dict):
        raise ValidationError(f'{name} must be an object')
    return value


def require_no_other_arguments(arguments: Mapping, allowed: tuple[str, ...]) -> None:
    for name in arguments:
        if name not in allowed:
            raise ValidationError(f'{echoed(name)} is not a known argument')
