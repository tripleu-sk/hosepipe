"""Reads the irrigation daemon and converts the replies into the display's DeviceData snapshot.

The display polls about twice a second, so a failure is logged only when it is new (see DeviceReader).
"""
from __future__ import annotations

import dataclasses
import logging
import time
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Callable
from zoneinfo import ZoneInfo

from hosepipe import api_codec, release, update_status
from hosepipe.api_client import ApiError
from hosepipe.contract import Program, Zone
from hosepipe.display.ui import ActiveRun, DeviceData, LastRun, UpcomingStart
from hosepipe.mqtt_link import LinkStatus
from hosepipe.system_client import SystemHelperError
from hosepipe.system_protocol import WifiStatus

log = logging.getLogger('hosepipe.display.data')

HISTORY_DAYS = 7
FALLBACK_TIME_ZONE = timezone.utc
# Wi-Fi and clock change slowly and each question is a socket round trip; the screen needs no fresher view.
HELPER_POLL_SECONDS = 5.0
# Zones, programs, settings and the history are read again when the daemon's revision or the running watering
# changed, and at least this often (the history's days roll over). Reading all of them twice a second cost the
# daemon 7.6 % of the board's core while nothing watered (0.7 % without the display; measured 2026-12-14).
FULL_READ_SECONDS = 60.0


def read_text_file(path: str) -> str:
    with open(path, encoding='utf-8') as file:
        return file.read()


def _int(value: object, label: str) -> int:
    # bool is an int subclass, but a flag where a count belongs is a malformed reply.
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f'{label} must be an integer, got {value!r}')
    return value


def _optional_int(value: object, label: str) -> int | None:
    return None if value is None else _int(value, label)


def _bool(value: object, label: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f'{label} must be a boolean, got {value!r}')
    return value


def _text(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f'{label} must be a string, got {value!r}')
    return value


def _mapping(value: object, label: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f'{label} must be an object, got {value!r}')
    return value


def _items(value: object, label: str, item_type: type | None = None) -> list:
    if not isinstance(value, (list, tuple)):
        raise ValueError(f'{label} must be a list, got {value!r}')
    for item in value:
        if item_type is not None and not isinstance(item, item_type):
            raise ValueError(f'{label} must hold {item_type.__name__} items, got {item!r}')
    return list(value)


def _parse_instant(text: str, zone: tzinfo) -> datetime:
    instant = datetime.fromisoformat(_text(text, 'instant'))
    if instant.utcoffset() is None:
        raise ValueError(f'instant without a UTC offset: {text}')
    return instant.astimezone(zone)


def _active_from_json(body: dict | None) -> ActiveRun | None:
    if body is None:
        return None
    _mapping(body, 'active')
    return ActiveRun(
        zone=_int(body['zone'], 'active.zone'),
        program_id=_optional_int(body['program_id'], 'active.program_id'),
        remaining_seconds=_int(body['remaining_seconds'], 'active.remaining_seconds'),
        total_seconds=_int(body['total_seconds'], 'active.total_seconds'),
        position=_int(body['position'], 'active.position'),
        step_count=_int(body['step_count'], 'active.step_count'),
        queued_zones=tuple(_int(zone, 'active.queued_zones item')
                           for zone in _items(body['queued_zones'], 'active.queued_zones')),
    )


def _upcoming_from_json(body: dict | None, zone: tzinfo) -> UpcomingStart | None:
    if body is None:
        return None
    _mapping(body, 'upcoming')
    decision = _mapping(body['decision'], 'upcoming.decision')
    skip_reason = decision['skip_reason']
    return UpcomingStart(
        program_id=_int(body['program_id'], 'upcoming.program_id'),
        starts_at=_parse_instant(body['starts_at'], zone),
        percent=_int(decision['percent'], 'upcoming.percent'),
        skip_reason=None if skip_reason is None else _text(skip_reason, 'upcoming.skip_reason'),
        weather_used=_bool(decision['weather_used'], 'upcoming.weather_used'),
    )


def _daily_minutes(history: dict, today: date) -> tuple[tuple[date, int], ...]:
    listed = {}
    for day in _items(history['days'], 'history.days'):
        minutes = _int(_mapping(day, 'history day')['minutes'], 'history day minutes')
        if minutes < 0:
            raise ValueError(f'history day minutes must not be negative, got {minutes}')
        listed[date.fromisoformat(_text(day['date'], 'history day date'))] = minutes
    window = [today - timedelta(days=back) for back in range(HISTORY_DAYS - 1, -1, -1)]
    return tuple((day, listed.get(day, 0)) for day in window)


def _last_runs(history: dict, zone: tzinfo) -> dict[int, LastRun]:
    runs: dict[int, LastRun] = {}
    for zone_id, run in _mapping(history['last_runs'], 'history.last_runs').items():
        _mapping(run, 'last run')
        if run['ended_at'] is None:
            continue  # still open: no finished watering to report
        # Subtracted in UTC: two datetimes of the same ZoneInfo subtract by wall clock, which is wrong over a
        # daylight-saving change.
        started_at = _parse_instant(run['started_at'], timezone.utc)
        ended_at = _parse_instant(run['ended_at'], timezone.utc)
        seconds = round((ended_at - started_at).total_seconds())
        runs[int(zone_id)] = LastRun(started_at=started_at.astimezone(zone), seconds=seconds)
    return runs


class DeviceReader:
    """Turns the daemon's replies into DeviceData; an unreachable or unreadable daemon gives DeviceData().

    With a system client the snapshot also carries the helper's Wi-Fi, clock and Home Assistant link state, asked
    every HELPER_POLL_SECONDS. The helper being down never makes the device unreachable: irrigation works without it."""

    def __init__(self, api, system=None, monotonic: Callable[[], float] = time.monotonic,
                 read_file: Callable[[str], str] = read_text_file) -> None:
        self._api = api
        self._read_file = read_file
        self._system = system
        self._monotonic = monotonic
        self._full: tuple | None = None  # (zones, programs, settings, history) of the last full read
        self._full_key: tuple | None = None  # (revision, running watering) it was read for
        self._full_read_at = 0.0
        self._helper_polled_at: float | None = None  # None = ask at the next read
        self._helper_view: tuple[WifiStatus | None, bool, LinkStatus | None] = (None, False, None)
        self._last_helper_failure: str | None = None
        self._last_failure: str | None = None  # the failure already logged; None while the daemon answers
        self._unknown_time_zones: set[str] = set()
        # Kept for the "does not answer" notice, so it does not suddenly turn English when the daemon goes away.
        self._last_language = DeviceData().language
        # Read once: neither changes while the display runs (a deploy or an update restarts it).
        self._software_version = self._read_one(read_file, release.RELEASE_FILE, release.release_name)
        self._system_slot = self._read_one(read_file, release.KERNEL_COMMAND_LINE, release.booted_slot)

    @staticmethod
    def _read_one(read_file: Callable[[str], str], path: str, parse: Callable[[str], str | None]) -> str | None:
        try:
            return parse(read_file(path))
        except (OSError, ValueError) as error:  # a development tree has no release file
            log.info('%s not readable: %s', path, error)
            return None

    def read(self, now: datetime) -> DeviceData:
        if now.utcoffset() is None:
            raise ValueError('now must be timezone-aware')
        try:
            data = self._convert(now)
        # KeyError, TypeError and ValueError: a reply of an unexpected shape, e.g. while the daemon is updated.
        # OverflowError: an instant too close to year 9999 to convert to the device's zone.
        except (ApiError, KeyError, TypeError, ValueError, OverflowError) as error:
            self._full = None  # read everything again once the daemon answers
            self._note_failure(f'{type(error).__name__}: {error}')
            return self._with_local_files(DeviceData(language=self._last_language))
        if self._last_failure is not None:
            log.info('irrigation daemon readable again')
        self._last_failure = None
        self._last_language = data.language
        return self._with_helper_view(self._with_local_files(data))

    def _with_local_files(self, data: DeviceData) -> DeviceData:
        return dataclasses.replace(data, software_version=self._software_version, system_slot=self._system_slot,
                                   update=self._read_update_status())

    def _read_update_status(self) -> update_status.UpdateStatus | None:
        """The status file is a few bytes in memory and changes every second while an update is written, so it is
        read at every read. Not there (nothing ever updated) or unreadable: no update to show."""
        try:
            return update_status.parse_status(self._read_file(update_status.STATUS_FILE))
        except (OSError, ValueError):
            return None

    def invalidate_helper(self) -> None:
        """The next read asks the helper again: a command to it has just changed what it would say."""
        self._helper_polled_at = None

    def _with_helper_view(self, data: DeviceData) -> DeviceData:
        if self._system is None:
            return data
        wifi, is_clock_synchronised, home_assistant = self._current_helper_view()
        return dataclasses.replace(data, wifi=wifi, is_clock_synchronised=is_clock_synchronised,
                                   home_assistant=home_assistant)

    def _current_helper_view(self) -> tuple[WifiStatus | None, bool, LinkStatus | None]:
        now = self._monotonic()
        if self._helper_polled_at is not None and now - self._helper_polled_at < HELPER_POLL_SECONDS:
            return self._helper_view
        self._helper_polled_at = now
        try:
            self._helper_view = (self._system.wifi_status(), self._system.clock_status().synchronised,
                                 self._system.mqtt_status())
        except SystemHelperError as error:
            self._helper_view = (None, False, None)
            message = f'{type(error).__name__}: {error}'
            if message != self._last_helper_failure:
                self._last_helper_failure = message
                log.warning('system helper not answering: %s', message)
            return self._helper_view
        if self._last_helper_failure is not None:
            log.info('system helper answers again')
        self._last_helper_failure = None
        return self._helper_view

    def _note_failure(self, message: str) -> None:
        if message == self._last_failure:
            return
        self._last_failure = message
        log.warning('irrigation daemon not readable: %s', message)

    def _device_zone(self, name: str) -> tzinfo:
        try:
            return ZoneInfo(name)
        except (KeyError, ValueError, OSError):  # ZoneInfoNotFoundError is a KeyError
            if name not in self._unknown_time_zones:
                self._unknown_time_zones.add(name)
                log.warning('unknown time zone %r, using UTC', name)
            return FALLBACK_TIME_ZONE

    def _catalog_and_history(self, status: dict) -> tuple:
        """Zones, programs, settings and history: read again only when they may have changed."""
        active = status['active']
        # A malformed value is left to the conversion below, which reports it.
        running = (active.get('zone'), active.get('program_id')) if isinstance(active, dict) else repr(active)
        key = (status.get('revision'), running)
        now = self._monotonic()
        if self._full is None or key != self._full_key or now - self._full_read_at >= FULL_READ_SECONDS:
            self._full = (_items(self._api.zones(), 'zones', Zone), _items(self._api.programs(), 'programs', Program),
                          _mapping(self._api.settings(), 'settings'),
                          _mapping(self._api.history(HISTORY_DAYS), 'history'))
            self._full_key, self._full_read_at = key, now
        return self._full

    def _convert(self, now: datetime) -> DeviceData:
        status = _mapping(self._api.status(), 'status')
        zones, programs, settings, history = self._catalog_and_history(status)

        time_zone = _text(settings['time_zone'], 'settings.time_zone')
        device_zone = self._device_zone(time_zone)
        local_now = now.astimezone(device_zone)
        return DeviceData(
            reachable=True,
            now=local_now,
            language=_text(settings['language'], 'settings.language'),
            time_zone=time_zone if device_zone is not FALLBACK_TIME_ZONE else 'UTC',
            setup_done=_bool(settings['setup_done'], 'settings.setup_done'),
            zones=tuple(zones),
            programs=tuple(programs),
            active=_active_from_json(status['active']),
            upcoming=_upcoming_from_json(status['upcoming'], device_zone),
            weather=api_codec.weather_from_json(status['weather']),
            store_failed=_bool(status['store_failed'], 'status.store_failed'),
            valves_reachable=_bool(status['valves_reachable'], 'status.valves_reachable'),
            daily_minutes=_daily_minutes(history, local_now.date()),
            last_runs=_last_runs(history, device_zone),
        )
