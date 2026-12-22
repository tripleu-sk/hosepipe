"""The irrigation daemon's request handling: pure (no sockets, no threads), core, store and clock are injected.

One request line in, one reply line out, and never an exception: every failure becomes an error reply whose
kind the client can act on (see api_protocol.ErrorKind). The JSON shapes are api_codec's business.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Callable, Protocol
import secrets
from zoneinfo import ZoneInfo

from hosepipe import api_codec, api_protocol, history, line_protocol, schedule
from hosepipe.api_protocol import ApiReply, ApiRequest, ErrorKind, Operation
from hosepipe.contract import (
    INTERNET_WEATHER_SOURCE, MAX_MANUAL_SECONDS, MAX_ZONE_MINUTES, MIN_MANUAL_SECONDS, SECONDS_PER_MINUTE,
    SETTING_LANGUAGE, SETTING_LATITUDE,
    SETTING_LONGITUDE, SETTING_SETUP_DONE, SETTING_TIME_ZONE, STATION_WEATHER_SOURCE, ZONE_COUNT, StoreBusyError, StoreError,
    ValidationError, ValveError,
)

STORED_SETTING_KEYS = (SETTING_TIME_ZONE, SETTING_LANGUAGE, SETTING_LATITUDE, SETTING_LONGITUDE, SETTING_SETUP_DONE)
MIN_ID = 1
MAX_ID = 2**31 - 1
MIN_EXTEND_SECONDS = 1
MAX_EXTEND_SECONDS = MAX_ZONE_MINUTES * SECONDS_PER_MINUTE  # one more full run at most
MIN_HISTORY_DAYS = 1
MAX_HISTORY_DAYS = 31
REPLY_TOO_LARGE_MESSAGE = 'reply too large'
# No client may switch valves many times a second: an accepted start_zone, run_program or skip_step that opens
# the next zone blocks the next one for this long. stop (and a skip_step that only ends the run) is never limited.
MIN_SECONDS_BETWEEN_STARTS = 2.0
TOO_SOON_MESSAGE = 'too soon after the previous start; try again in a moment'

_LOG = logging.getLogger('hosepipe.api_service')


class Clock(Protocol):
    def now(self) -> datetime:
        """The current instant, timezone-aware."""

    def monotonic(self) -> float: ...


def _readable_request_id(line: bytes) -> str:
    """The id of a line that decode_request refused, so the client can still match the error to its request."""
    try:
        body = json.loads(line.decode('utf-8'))
    except (ValueError, RecursionError):
        # RecursionError: deeply nested brackets, which Python before 3.14 cannot unwind in its JSON parser.
        return api_protocol.UNREADABLE_REQUEST_ID
    request_id = body.get('id') if isinstance(body, dict) else None
    if line_protocol.is_valid_request_id(request_id):
        return request_id
    return api_protocol.UNREADABLE_REQUEST_ID


def _error_reply(request_id: str, kind: ErrorKind, message: str) -> ApiReply:
    return ApiReply(request_id, False, None, kind, message)


# Operations that change what zones, programs or settings return: each one that succeeds gives the status a new
# revision, so a client (the display) reads those only when they changed instead of twice a second.
_CATALOG_CHANGES = frozenset({Operation.SAVE_ZONE, Operation.SAVE_PROGRAM, Operation.DELETE_PROGRAM,
                              Operation.SAVE_SETTINGS})


class ApiService:
    def __init__(self, core, store, clock: Clock) -> None:
        self._core = core
        # A new prefix per start of the daemon: a restarted daemon never repeats an old revision.
        self._revision_prefix = secrets.token_hex(4)
        self._catalog_changes = 0
        self._store = store
        self._clock = clock
        self._last_start_at: float | None = None  # clock.monotonic() of the last accepted start
        self._handlers: dict[Operation, Callable[[dict], object]] = {
            Operation.STATUS: self._status,
            Operation.ZONES: self._zones,
            Operation.SAVE_ZONE: self._save_zone,
            Operation.PROGRAMS: self._programs,
            Operation.SAVE_PROGRAM: self._save_program,
            Operation.DELETE_PROGRAM: self._delete_program,
            Operation.START_ZONE: self._start_zone,
            Operation.RUN_PROGRAM: self._run_program,
            Operation.STOP: self._stop,
            Operation.SKIP_STEP: self._skip_step,
            Operation.EXTEND: self._extend,
            Operation.SET_WEATHER: self._set_weather,
            Operation.SETTINGS: self._settings,
            Operation.SAVE_SETTINGS: self._save_settings,
            Operation.HISTORY: self._history,
        }

    def handle_line(self, line: bytes) -> bytes:
        reply = self._reply_to(line)
        try:
            return api_protocol.encode_reply(reply)
        except api_protocol.ProtocolError as error:
            # An answer too large or not JSON is a bug of ours, not of the client's request.
            _LOG.error('reply to %s cannot be encoded: %s', reply.request_id, error)
            message = REPLY_TOO_LARGE_MESSAGE if isinstance(error, api_protocol.LineTooLongError) else 'ProtocolError'
            return api_protocol.encode_reply(_error_reply(reply.request_id, ErrorKind.INTERNAL, message))

    def _reply_to(self, line: bytes) -> ApiReply:
        try:
            request = api_protocol.decode_request(line)
        except api_protocol.ProtocolError as error:
            return _error_reply(_readable_request_id(line), ErrorKind.PROTOCOL, str(error))
        try:
            result = self._handlers[request.operation](request.arguments)
        except Exception as error:
            return self._error_reply_for(request, error)
        if request.operation in _CATALOG_CHANGES:
            self._catalog_changes += 1
        return ApiReply(request.request_id, True, result)

    @staticmethod
    def _error_reply_for(request: ApiRequest, error: Exception) -> ApiReply:
        for error_type, kind in ((api_protocol.ProtocolError, ErrorKind.PROTOCOL),
                                 (ValidationError, ErrorKind.VALIDATION),
                                 (ValveError, ErrorKind.VALVE),
                                 (StoreBusyError, ErrorKind.BUSY),  # before its parent StoreError
                                 (StoreError, ErrorKind.STORE)):
            if isinstance(error, error_type):
                return _error_reply(request.request_id, kind, str(error))
        _LOG.exception('request %s (%s) failed unexpectedly', request.request_id, request.operation.value)
        # The client only gets the class name: messages of unexpected errors may hold paths or SQL.
        return _error_reply(request.request_id, ErrorKind.INTERNAL, type(error).__name__)

    # Reading

    def _status(self, arguments: dict) -> object:
        api_codec.require_no_other_arguments(arguments, ())
        status = self._core.status(self._clock.now(), self._clock.monotonic())
        reply = api_codec.status_to_json(status, self._core.time_zone.key)
        reply['revision'] = f'{self._revision_prefix}-{self._catalog_changes}'
        return reply

    def _zones(self, arguments: dict) -> object:
        api_codec.require_no_other_arguments(arguments, ())
        return [api_codec.zone_to_json(zone) for zone in self._core.zones()]

    def _programs(self, arguments: dict) -> object:
        api_codec.require_no_other_arguments(arguments, ())
        return [api_codec.program_to_json(program) for program in self._core.programs()]

    def _settings(self, arguments: dict) -> object:
        api_codec.require_no_other_arguments(arguments, ())
        return self._stored_settings_json()

    def _stored_settings_json(self) -> dict:
        return api_codec.settings_to_json({key: self._store.setting(key) for key in STORED_SETTING_KEYS})

    def _history(self, arguments: dict) -> object:
        api_codec.require_no_other_arguments(arguments, ('days',))
        days = api_codec.integer_argument(arguments, 'days', MIN_HISTORY_DAYS, MAX_HISTORY_DAYS)
        now = self._clock.now()
        # The core's zone, not the stored setting: history days must match the days the scheduler waters by.
        zone = self._core.time_zone
        last_day = now.astimezone(zone).date()
        first_day = last_day.fromordinal(last_day.toordinal() - (days - 1))
        records = self._store.runs_since(schedule.local_day_bounds(first_day, zone)[0])
        return api_codec.history_to_json(
            history.daily_minutes(records, first_day, last_day, zone, now), history.last_run_by_zone(records))

    # Catalog

    def _save_zone(self, arguments: dict) -> object:
        api_codec.require_no_other_arguments(arguments, ('zone',))
        zone = api_codec.zone_from_json(api_codec.object_argument(arguments, 'zone'))
        self._core.save_zone(zone, self._clock.now(), self._clock.monotonic())

    def _save_program(self, arguments: dict) -> object:
        api_codec.require_no_other_arguments(arguments, ('program',))
        program = api_codec.program_from_json(api_codec.object_argument(arguments, 'program'))
        return api_codec.program_to_json(self._core.save_program(program))

    def _delete_program(self, arguments: dict) -> object:
        api_codec.require_no_other_arguments(arguments, ('id',))
        self._core.delete_program(api_codec.integer_argument(arguments, 'id', MIN_ID, MAX_ID))

    # Watering

    def _start_zone(self, arguments: dict) -> object:
        api_codec.require_no_other_arguments(arguments, ('zone', 'seconds'))
        zone = api_codec.integer_argument(arguments, 'zone', 1, ZONE_COUNT)
        seconds = api_codec.integer_argument(arguments, 'seconds', MIN_MANUAL_SECONDS, MAX_MANUAL_SECONDS)
        self._start(lambda now, now_monotonic: self._core.start_zone(zone, seconds, now, now_monotonic))

    def _run_program(self, arguments: dict) -> object:
        api_codec.require_no_other_arguments(arguments, ('id',))
        program_id = api_codec.integer_argument(arguments, 'id', MIN_ID, MAX_ID)
        self._start(lambda now, now_monotonic: self._core.run_program(program_id, now, now_monotonic))

    def _start(self, start: Callable[[datetime, float], None]) -> None:
        """Runs `start` unless the last accepted start was less than MIN_SECONDS_BETWEEN_STARTS ago."""
        now_monotonic = self._clock.monotonic()
        if self._last_start_at is not None and now_monotonic - self._last_start_at < MIN_SECONDS_BETWEEN_STARTS:
            raise ValidationError(TOO_SOON_MESSAGE)
        start(self._clock.now(), now_monotonic)
        self._last_start_at = now_monotonic  # only a start the core accepted counts

    def _stop(self, arguments: dict) -> object:
        api_codec.require_no_other_arguments(arguments, ())
        self._core.stop(self._clock.now(), self._clock.monotonic())

    def _skip_step(self, arguments: dict) -> object:
        api_codec.require_no_other_arguments(arguments, ())
        if self._skip_opens_a_zone():
            self._start(self._core.skip_step)
            return
        # Skipping the last step only stops the run, and a stop is never limited.
        self._core.skip_step(self._clock.now(), self._clock.monotonic())

    def _skip_opens_a_zone(self) -> bool:
        active = self._core.status(self._clock.now(), self._clock.monotonic()).active
        return active is not None and bool(active.queued_zones)

    def _extend(self, arguments: dict) -> object:
        api_codec.require_no_other_arguments(arguments, ('seconds',))
        seconds = api_codec.integer_argument(arguments, 'seconds', MIN_EXTEND_SECONDS, MAX_EXTEND_SECONDS)
        self._core.extend(seconds, self._clock.now(), self._clock.monotonic())

    # Weather and settings

    def _set_weather(self, arguments: dict) -> object:
        api_codec.require_no_other_arguments(arguments, ('weather', 'source'))
        if 'weather' not in arguments:
            raise ValidationError('"weather" is required (an object, or null to forget the reading)')
        # API clients are stations on site; the daemon's own internet poller calls the core directly.
        source = arguments.get('source', STATION_WEATHER_SOURCE)
        if source == INTERNET_WEATHER_SOURCE:
            raise ValidationError(f'the weather source "{INTERNET_WEATHER_SOURCE}" is reserved for the daemon')
        weather = api_codec.weather_from_json(arguments['weather'])
        self._core.set_weather(weather, source=source, now=self._clock.now())

    def _save_settings(self, arguments: dict) -> object:
        """Validates everything, switches the core's zone, then saves; a failed save switches the core back.

        The time zone is saved last, so whenever saving fails the stored zone is still the one the core is
        switched back to: status, history and the scheduler never disagree about the device zone.
        """
        api_codec.require_no_other_arguments(arguments, ('settings',))
        changes = api_codec.settings_from_json(api_codec.object_argument(arguments, 'settings'))
        new_zone = self._changed_time_zone(changes)
        if new_zone is None:
            self._save(changes)
            return self._stored_settings_json()
        previous_zone = self._core.time_zone
        now = self._clock.now()
        try:
            # The running core must switch at once, not at the next restart.
            self._core.set_time_zone(new_zone, now)
            self._save(changes)
        except Exception:
            self._switch_back(previous_zone, now)
            raise
        return self._stored_settings_json()

    def _save(self, changes: dict[str, str]) -> None:
        ordered = sorted(changes.items(), key=lambda item: item[0] == SETTING_TIME_ZONE)
        for key, value in ordered:
            self._store.save_setting(key, value)

    def _switch_back(self, previous_zone: ZoneInfo, now: datetime) -> None:
        try:
            self._core.set_time_zone(previous_zone, now)
        except StoreError as error:
            # The core changes its zone even when a claim fails (see IrrigationCore.set_time_zone), so the zone
            # is back; the claim failure has latched the store failure, which status shows.
            _LOG.warning('switching back to %s after a failed save hit the store: %s', previous_zone.key, error)

    def _changed_time_zone(self, changes: dict) -> ZoneInfo | None:
        """The new zone when the change holds one that differs from the core's; checked before anything is saved."""
        name = changes.get(SETTING_TIME_ZONE)
        if name is None or name == self._core.time_zone.key:
            return None
        try:
            return ZoneInfo(name)
        except (KeyError, ValueError, OSError) as error:
            raise ValidationError(f'unknown time zone: {name!r}') from error
