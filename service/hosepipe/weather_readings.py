"""WeatherReadings: the latest weather reading of every source, and the one the core decides with.

Several writers report weather (the internet poller, the MQTT bridge with a station on site). Each source has
its own slot, so a source that goes quiet (None) clears only its own reading, never another source's. Within a
source the latest submitted reading replaces the previous one whatever its measured_at: the source knows best,
and a bad reading (dated ahead, say) is always corrected by the next one. "Newest measured_at" is only the
rule between sources.

The reading used for decisions is chosen at decision time among the readings usable at that moment
(weather_rules.usable_weather: fresh, sane, not from the future), so a stored reading that is stale or dated
ahead can never shadow a good one. Priority when several are usable: STATION_WEATHER_SOURCE wins, because it
is measured on site; otherwise the reading with the newest measured_at. The status shows the same choice.

Besides the two well-known sources (internet, station), which are always admitted, at most MAX_WEATHER_SOURCES
other sources are kept, so a writer inventing names cannot slow every decision down or lock the known ones out.

Ages and orders of readings are taken between UTC instants: two datetimes with the same ZoneInfo compare and
subtract by wall clock, which is wrong in the repeated hour of a fall-back night.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

from hosepipe import weather_rules
from hosepipe.contract import (
    MAX_WEATHER_SOURCES, STATION_WEATHER_SOURCE, WELL_KNOWN_WEATHER_SOURCES, ValidationError, Weather,
)

_SOURCE_PATTERN = re.compile(r'[a-z_]{1,32}')


def _require_aware(instant: object, label: str) -> None:
    if not isinstance(instant, datetime) or instant.utcoffset() is None:
        raise ValidationError(f'{label} must be a timezone-aware datetime')


def _validate(weather: Weather | None, source: str, now: datetime | None) -> None:
    if not isinstance(source, str) or not _SOURCE_PATTERN.fullmatch(source):
        # The value is not quoted back: it comes from a client and may be of any length.
        raise ValidationError('a weather source must be 1 to 32 characters of a-z and _')
    if now is not None:
        _require_aware(now, 'now')
    if weather is None:
        return
    if not isinstance(weather, Weather):
        raise ValidationError(f'weather must be a Weather or None, got {weather!r}')
    _require_aware(weather.measured_at, 'weather.measured_at')


def _is_from_the_future(weather: Weather, now: datetime | None) -> bool:
    if now is None:
        return False
    ahead = weather.measured_at.astimezone(timezone.utc) - now.astimezone(timezone.utc)
    return ahead.total_seconds() > weather_rules.FUTURE_TOLERANCE_SECONDS


class WeatherReadings:
    def __init__(self) -> None:
        self._by_source: dict[str, Weather] = {}

    def set(self, weather: Weather | None, source: str, now: datetime | None) -> None:
        """Keep `weather` as the reading of `source`, replacing its previous one; None clears that source only.

        With `now`, a reading dated more than FUTURE_TOLERANCE_SECONDS ahead of it is refused (ValidationError,
        nothing stored).
        """
        _validate(weather, source, now)
        if weather is None:
            self._by_source.pop(source, None)
            return
        if _is_from_the_future(weather, now):
            raise ValidationError(f'weather measured at {weather.measured_at.isoformat()} lies in the future')
        if self._is_one_source_too_many(source):
            raise ValidationError(f'at most {MAX_WEATHER_SOURCES} other weather sources; clear one first')
        self._by_source[source] = weather

    def _is_one_source_too_many(self, source: str) -> bool:
        if source in self._by_source or source in WELL_KNOWN_WEATHER_SOURCES:
            return False
        other_sources = [name for name in self._by_source if name not in WELL_KNOWN_WEATHER_SOURCES]
        return len(other_sources) >= MAX_WEATHER_SOURCES

    def current(self, now: datetime) -> tuple[str, Weather] | None:
        """(source, reading) to decide with at `now`, or None when no source has a usable reading."""
        usable = {
            source: weather for source, weather in self._by_source.items()
            if weather_rules.usable_weather(weather, now) is not None
        }
        if STATION_WEATHER_SOURCE in usable:
            return STATION_WEATHER_SOURCE, usable[STATION_WEATHER_SOURCE]
        if not usable:
            return None
        newest = max(usable, key=lambda source: (usable[source].measured_at.astimezone(timezone.utc), source))
        return newest, usable[newest]
