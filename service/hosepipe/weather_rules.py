"""Pure weather decision for one program start, and the plan of the run that follows."""
from __future__ import annotations

import math
from datetime import datetime, timezone

from hosepipe.contract import (
    FORECAST_WEIGHT, FULL_PERCENT, HOT_DAY_CELSIUS, HOT_DAY_EXTRA_PERCENT, MAX_PERCENT,
    MAX_ZONE_MINUTES, MIN_PERCENT, PERCENT_STEP, RAIN_DOSE_REDUCTION_PERCENT, SECONDS_PER_MINUTE,
    WEATHER_MAX_AGE_SECONDS, Decision, Program, RunStep, SkipReason, ValidationError, Weather,
    WeatherRules,
)
from hosepipe.schedule import require_aware

# A measurement slightly ahead of our clock is normal (clock drift); further ahead means one clock is wrong.
FUTURE_TOLERANCE_SECONDS = 60
MIN_STEP_SECONDS = 1


def usable_weather(weather: Weather | None, now: datetime) -> Weather | None:
    """The weather itself when it is fresh and sane, otherwise None (= treat as unknown)."""
    require_aware(now, 'now')
    if weather is None:
        return None
    require_aware(weather.measured_at, 'measured_at')
    numbers = (weather.outdoor_celsius, weather.rain_24h_mm, weather.forecast_24h_mm)
    if not all(math.isfinite(number) for number in numbers):
        return None
    # A negative amount of rain is a sensor or parser fault; scaling by it would raise the dose.
    if weather.rain_24h_mm < 0 or weather.forecast_24h_mm < 0:
        return None
    # Between UTC instants: same-zone datetimes subtract by wall clock, wrong in the repeated hour of a fall-back night.
    age_seconds = (now.astimezone(timezone.utc) - weather.measured_at.astimezone(timezone.utc)).total_seconds()
    if age_seconds > WEATHER_MAX_AGE_SECONDS or age_seconds < -FUTURE_TOLERANCE_SECONDS:
        return None
    return weather


def _reaches(amount_mm: float, threshold_mm: float) -> bool:
    # Threshold 0 means "skip on any measurable amount", so 0 mm must not skip.
    if threshold_mm <= 0:
        return amount_mm > 0
    return amount_mm >= threshold_mm


def _skip_reason(rules: WeatherRules, weather: Weather) -> SkipReason | None:
    if weather.outdoor_celsius <= rules.skip_below_celsius:
        return SkipReason.FROST
    if _reaches(weather.rain_24h_mm, rules.skip_rain_mm):
        return SkipReason.RAIN
    if _reaches(weather.forecast_24h_mm, rules.skip_forecast_mm):
        return SkipReason.FORECAST
    return None


def _scaled_percent(rules: WeatherRules, weather: Weather) -> int:
    wetness = weather.rain_24h_mm + FORECAST_WEIGHT * weather.forecast_24h_mm
    percent = FULL_PERCENT - RAIN_DOSE_REDUCTION_PERCENT * wetness / max(rules.skip_rain_mm, 1)
    if weather.outdoor_celsius >= HOT_DAY_CELSIUS:
        percent += HOT_DAY_EXTRA_PERCENT
    percent = min(max(percent, MIN_PERCENT), MAX_PERCENT)
    # Round half up explicitly; Python's round() would send exact halves to the even step.
    return math.floor(percent / PERCENT_STEP + 0.5) * PERCENT_STEP


def decide(rules: WeatherRules, weather: Weather | None, now: datetime) -> Decision:
    usable = usable_weather(weather, now)
    if usable is None:
        return Decision(percent=FULL_PERCENT, weather_used=False)
    skip_reason = _skip_reason(rules, usable)
    if skip_reason is not None:
        return Decision(percent=0, skip_reason=skip_reason)
    if not rules.scale_dose:
        return Decision(percent=FULL_PERCENT)
    return Decision(percent=_scaled_percent(rules, usable))


def plan_steps(program: Program, used_zone_ids: frozenset[int], percent: int) -> tuple[RunStep, ...]:
    if not 0 <= percent <= MAX_PERCENT:
        raise ValidationError(f'percent must be 0..{MAX_PERCENT}, got {percent}')
    if percent == 0:
        return ()
    longest_seconds = MAX_ZONE_MINUTES * SECONDS_PER_MINUTE
    steps = []
    for zone, minutes in sorted(program.zone_minutes):
        if zone not in used_zone_ids:
            continue
        seconds = round(minutes * SECONDS_PER_MINUTE * percent / FULL_PERCENT)
        steps.append(RunStep(zone=zone, seconds=min(max(seconds, MIN_STEP_SECONDS), longest_seconds)))
    return tuple(steps)


def program_total_minutes(program: Program, used_zone_ids: frozenset[int]) -> int:
    return sum(minutes for zone, minutes in program.zone_minutes if zone in used_zone_ids)
