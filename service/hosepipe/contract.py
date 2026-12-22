"""Shared contract of the irrigation core (irrigationd): types, limits and ports every module codes against.

The core owns programs, the schedule, weather rules and the run history. It never touches hardware:
valves are reached through ValvePort (the valve daemon), storage through CatalogStore and Journal.

Time: every datetime in this package is timezone-aware. An instant (a start, an end, a measurement) is
stored as whole seconds since the Unix epoch in UTC; a program start is a local wall time of the device
(minute of day), because "06:00" must stay 06:00 across daylight-saving changes.
"""
from __future__ import annotations

import enum
from dataclasses import dataclass
from datetime import date, datetime
from typing import Protocol

ZONE_COUNT = 12
MINUTES_PER_DAY = 24 * 60
SECONDS_PER_MINUTE = 60
SECONDS_PER_HOUR = 60 * SECONDS_PER_MINUTE
MAX_ZONE_MINUTES = 60
# A zone started by hand runs for whole seconds in this range; short runs check that a valve works.
MIN_MANUAL_SECONDS = 10
# Enough for any garden, and it keeps the list of programs inside one API reply line.
MAX_PROGRAMS = 32
MONDAY, SUNDAY = 0, 6  # weekdays as in datetime.weekday()
MAX_MANUAL_SECONDS = MAX_ZONE_MINUTES * SECONDS_PER_MINUTE

FULL_PERCENT = 100
MIN_PERCENT = 40
MAX_PERCENT = 130
PERCENT_STEP = 5
# Share of the dose removed when rain and forecast together reach the program's rain threshold.
RAIN_DOSE_REDUCTION_PERCENT = 60
FORECAST_WEIGHT = 0.5
HOT_DAY_CELSIUS = 28.0
HOT_DAY_EXTRA_PERCENT = 20

# Weather older than this is treated as missing: the program then runs with the full dose.
WEATHER_MAX_AGE_SECONDS = 3 * 60 * 60
# A clock before this year has never been set (no network, empty RTC): nothing is scheduled.
MIN_VALID_YEAR = 2026
# A start is run only if it is noticed within this window after its wall time; later it counts as missed.
START_GRACE_SECONDS = 5 * 60
# A program is not started by the schedule again before this much MONOTONIC time has passed since its last
# scheduled start: a wall clock stepped forward (a broken or hostile NTP or DHCP server) must not replay it.
# Twelve hours, so a daily program still runs across daylight-saving changes (23 h) and after it was moved
# to an earlier time the next day. Kept per boot across restarts of the service (see start_guard.py).
MIN_SECONDS_BETWEEN_SCHEDULED_STARTS = 12 * 60 * 60
# Hard limits of the runner's plan, the running step included: a plan beyond them is refused before it acts.
# The largest valid program (every zone for the longest time) at the highest dose, rounded up to a whole hour
# (16 h), so it always fits when nothing else is queued; a second one behind it does not.
_LARGEST_PROGRAM_SECONDS = ZONE_COUNT * MAX_ZONE_MINUTES * SECONDS_PER_MINUTE * MAX_PERCENT // FULL_PERCENT
MAX_QUEUED_SECONDS = -(-_LARGEST_PROGRAM_SECONDS // SECONDS_PER_HOUR) * SECONDS_PER_HOUR  # ceiling division
MAX_QUEUED_STEPS = 48


class ValidationError(ValueError):
    """A zone, program or command holds a value that is not allowed."""


class QueueFullError(ValidationError):
    """The plan would exceed MAX_QUEUED_SECONDS or MAX_QUEUED_STEPS; nothing was changed."""


class ValveError(RuntimeError):
    """The valve daemon refused a request or cannot be reached."""


class StoreError(RuntimeError):
    """The database is missing, unreadable or damaged. Automatic watering must stop."""


class StoreBusyError(StoreError):
    """The database was locked by someone else for too long. Nothing is damaged: the call may be repeated.

    Unlike its parent this must NOT stop automatic watering; the caller reports the failed call and goes on.
    """


@dataclass(frozen=True)
class Zone:
    """One of the twelve terminals. `used` is set by the user once a valve is wired to it."""

    id: int  # 1..ZONE_COUNT
    used: bool = False
    name: str | None = None  # None = the display shows its translated default name
    photo: str | None = None  # file name inside the photo directory


@dataclass(frozen=True)
class WeatherRules:
    skip_rain_mm: float = 5.0  # skip when at least this much rain fell in the last 24 h
    skip_forecast_mm: float = 5.0  # skip when at least this much rain is forecast for the next 24 h
    skip_below_celsius: float = 3.0  # skip when it is this cold or colder
    scale_dose: bool = True  # shorten or lengthen the run by the weather


@dataclass(frozen=True)
class Program:
    id: int  # 0 = not stored yet
    name: str | None  # None = the display shows its translated default name
    enabled: bool
    start_minute: int  # local minute of day, 0..MINUTES_PER_DAY-1
    weekdays: frozenset[int]  # MONDAY..SUNDAY
    zone_minutes: tuple[tuple[int, int], ...]  # (zone id, minutes 1..MAX_ZONE_MINUTES), ascending zone id
    rules: WeatherRules = WeatherRules()


@dataclass(frozen=True)
class Weather:
    outdoor_celsius: float
    rain_24h_mm: float
    forecast_24h_mm: float
    measured_at: datetime


# Names of weather sources (IrrigationCore.set_weather). Any name of 1..32 characters a-z and _ is allowed;
# these two are the known writers. A usable reading of the station (measured on site) wins over the others.
# Besides the two known names, at most MAX_WEATHER_SOURCES other names are kept at once: every decision looks
# at all of them, and foreign names must never lock the known writers out.
MAX_WEATHER_SOURCES = 8
INTERNET_WEATHER_SOURCE = 'internet'
STATION_WEATHER_SOURCE = 'station'
WELL_KNOWN_WEATHER_SOURCES = frozenset({INTERNET_WEATHER_SOURCE, STATION_WEATHER_SOURCE})


class SkipReason(enum.Enum):
    FROST = 'frost'
    RAIN = 'rain'
    FORECAST = 'forecast'


@dataclass(frozen=True)
class Decision:
    """What the weather rules say about one start of a program."""

    percent: int  # dose in percent of the programmed minutes; 0 when skipped
    skip_reason: SkipReason | None = None
    weather_used: bool = True  # False = no usable weather, the full dose is given


@dataclass(frozen=True)
class Occurrence:
    """One scheduled start of a program. (program_id, local_date) identifies it: it runs at most once."""

    program_id: int
    local_date: date
    starts_at: datetime


class RunOutcome(enum.Enum):
    COMPLETED = 'completed'  # ran for the planned time
    STOPPED = 'stopped'  # ended early by a person or by the next command
    INTERRUPTED = 'interrupted'  # the service or the power went away while it ran


@dataclass(frozen=True)
class RunRecord:
    id: int
    zone: int
    program_id: int | None  # None = started by hand
    started_at: datetime
    ended_at: datetime | None  # None = still running
    planned_seconds: int
    outcome: RunOutcome | None  # None = still running


@dataclass(frozen=True)
class RunStep:
    zone: int
    seconds: int


@dataclass(frozen=True)
class ValveState:
    zone: int  # 0 = every valve is closed
    remaining_seconds: int


class ValvePort(Protocol):
    """The valve daemon as the core sees it. The daemon itself enforces its own hard time limit.

    open_zone and close_zone return the state of the valves AFTER the request, as the daemon's reply carries
    it: open may show fewer seconds than asked (the daemon clamped to its limit). A port that returns None
    instead is treated as "state unknown".
    """

    def open_zone(self, zone: int, seconds: int, request_id: str) -> ValveState:
        """Open `zone` for `seconds`, closing any other zone. Repeating the same request_id changes nothing."""

    def close_zone(self, request_id: str) -> ValveState:
        """Close whatever is open. Repeating the same request_id changes nothing."""

    def state(self) -> ValveState: ...


class CatalogStore(Protocol):
    """Zones and programs. Every write is durable (survives a power cut) before the call returns."""

    def zones(self) -> list[Zone]:
        """All ZONE_COUNT zones, ascending id."""

    def save_zone(self, zone: Zone) -> None: ...

    def programs(self) -> list[Program]:
        """All programs, ascending id."""

    def save_program(self, program: Program) -> Program:
        """Insert (id 0) or update; returns the stored program with its id."""

    def delete_program(self, program_id: int) -> None: ...


class Journal(Protocol):
    """Occurrence claims and the run history. Every write is durable before the call returns."""

    def claim(self, occurrence: Occurrence) -> bool:
        """Record that this occurrence is being started. False when it was already claimed: do not run it."""

    def start_run(self, zone: int, program_id: int | None, started_at: datetime, planned_seconds: int) -> int:
        """Open a history record; returns its id."""

    def finish_run(self, run_id: int, ended_at: datetime, outcome: RunOutcome) -> None: ...

    def extend_run(self, run_id: int, planned_seconds: int) -> None:
        """Raise the planned_seconds of an OPEN record (an extended step), never lower it.

        So an interrupted extended run is counted up to its real end. ValidationError for a run that is unknown
        or finished, or for fewer seconds than recorded.
        """

    def interrupt_open_runs(self, ended_at: datetime) -> int:
        """Close every record left open by a crash or power cut as INTERRUPTED; returns how many.

        Each ends at min(ended_at, started_at + planned_seconds): it cannot have watered past its planned end.
        """

    def runs_since(self, instant: datetime) -> list[RunRecord]:
        """Records that started at or after `instant`, oldest first."""


class SettingsStore(Protocol):
    """Small device settings as text values (time zone name, language, location). Durable like the rest.

    Keys are 1..64 characters of a-z, 0-9 and _.
    """

    def setting(self, key: str) -> str | None:
        """The stored value, or None when the key was never set."""

    def save_setting(self, key: str, value: str) -> None: ...

    def delete_setting(self, key: str) -> None:
        """Remove the key; a key that was never set is no error."""

    def setting_keys(self, prefix: str) -> list[str]:
        """The stored keys that start with `prefix`, ascending."""


# Keys of SettingsStore. Values are text; the module that owns a setting parses and validates it.
SETTING_TIME_ZONE = 'time_zone'  # IANA name, e.g. "Europe/Bratislava"
SETTING_LANGUAGE = 'language'  # locale file name without extension, e.g. "en"
SETTING_LATITUDE = 'latitude'  # decimal degrees, north positive
SETTING_LONGITUDE = 'longitude'  # decimal degrees, east positive
# "true" once the first-run setup on the display is finished, "false" or unset before. Only the display reads it;
# the irrigation core ignores it, and it is stored here so it survives restarts and is the same for every client.
SETTING_SETUP_DONE = 'setup_done'
# One more key per program, written by start_guard.StartGuard: "guard_program_<id>", its clock-step guard.
DEFAULT_TIME_ZONE = 'UTC'
DEFAULT_LANGUAGE = 'en'
