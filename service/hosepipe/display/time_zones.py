"""The time zones the device offers: which names, how to show and search them. Pure; no Pillow."""
from __future__ import annotations

import functools
import unicodedata
from datetime import datetime
from zoneinfo import ZoneInfo, available_timezones

SEGMENT_SEPARATOR = '/'
REGION_SEPARATOR = ' / '
MINUTES_PER_HOUR = 60
SECONDS_PER_MINUTE = 60
SEARCH_CACHE_SIZE = 64  # the few queries a person types and edits


@functools.cache
def known_zone_names() -> tuple[str, ...]:
    # The same rule as api_codec._known_time_zones, which decides what the device accepts when it saves a
    # setting: membership in the zone database, not "ZoneInfo can open it". Kept in step by hand because that
    # function is private to the codec.
    return tuple(sorted(available_timezones()))


def city_and_region(name: str) -> tuple[str, str]:
    *region_segments, city = name.split(SEGMENT_SEPARATOR)
    return city.replace('_', ' '), REGION_SEPARATOR.join(region_segments).replace('_', ' ')


def _normalised(text: str) -> str:
    decomposed = unicodedata.normalize('NFD', text.lower())
    without_accents = ''.join(character for character in decomposed if not unicodedata.combining(character))
    return without_accents.replace('_', ' ').replace(SEGMENT_SEPARATOR, ' ')


def matches(query: str, name: str) -> bool:
    words = _normalised(query).split()
    normalised_name = _normalised(name)
    return all(word in normalised_name for word in words)


@functools.cache
def _normalised_names() -> tuple[tuple[str, str], ...]:
    # Normalised once: the time zone screen searches on every frame, also while scrolling.
    return tuple((name, _normalised(name)) for name in known_zone_names())


@functools.lru_cache(maxsize=SEARCH_CACHE_SIZE)
def search(query: str) -> tuple[str, ...]:
    words = _normalised(query).split()
    return tuple(name for name, normalised_name in _normalised_names()
                 if all(word in normalised_name for word in words))


def offset_text(name: str, at: datetime) -> str:
    """The zone's offset from UTC at that instant: 'UTC', 'UTC+1', 'UTC-9:30'. ASCII minus, for the display font."""
    if at.tzinfo is None:
        raise ValueError('offset_text needs an aware datetime')
    offset = at.astimezone(ZoneInfo(name)).utcoffset()
    total_minutes = round(offset.total_seconds() / SECONDS_PER_MINUTE)
    if total_minutes == 0:
        return 'UTC'
    hours, minutes = divmod(abs(total_minutes), MINUTES_PER_HOUR)
    sign = '+' if total_minutes > 0 else '-'
    return f'UTC{sign}{hours}:{minutes:02d}' if minutes else f'UTC{sign}{hours}'
