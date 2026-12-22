import math
import unittest
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from hosepipe.contract import (
    Decision, Program, RunStep, SkipReason, ValidationError, Weather, WeatherRules,
)
from hosepipe.weather_rules import decide, plan_steps, program_total_minutes, usable_weather

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
RULES = WeatherRules(skip_rain_mm=5.0, skip_forecast_mm=5.0, skip_below_celsius=3.0, scale_dose=True)
NO_SCALE = WeatherRules(scale_dose=False)


def weather(celsius=15.0, rain=0.0, forecast=0.0, age_seconds=0):
    return Weather(celsius, rain, forecast, NOW - timedelta(seconds=age_seconds))


def program(zone_minutes):
    return Program(1, None, True, 360, frozenset(range(7)), tuple(zone_minutes))


class UsableWeatherTest(unittest.TestCase):
    def test_freshness_boundaries(self):
        cases = [('fresh', 0, True), ('just inside age', 3 * 3600 - 1, True),
                 ('exactly max age', 3 * 3600, True), ('just stale', 3 * 3600 + 1, False),
                 ('future in tolerance', -60, True), ('future beyond tolerance', -61, False)]
        for label, age, expected in cases:
            with self.subTest(label):
                sample = weather(age_seconds=age)
                self.assertEqual(usable_weather(sample, NOW), sample if expected else None)

    def test_age_is_measured_between_instants_in_the_repeated_hour_of_a_fall_back_night(self):
        bratislava = ZoneInfo('Europe/Bratislava')  # 2027-10-31: 03:00 CEST becomes 02:00 CET
        measured_at = datetime(2027, 10, 31, 2, 40, tzinfo=bratislava, fold=0)  # 00:40 UTC
        now = datetime(2027, 10, 31, 2, 0, tzinfo=bratislava, fold=1)  # 01:00 UTC: twenty minutes later
        frost = Weather(-2.0, 0.0, 0.0, measured_at)
        self.assertIs(usable_weather(frost, now), frost)
        self.assertEqual(decide(RULES, frost, now).skip_reason, SkipReason.FROST)

    def test_none(self):
        self.assertIsNone(usable_weather(None, NOW))

    def test_non_finite_numbers(self):
        for field in ('celsius', 'rain', 'forecast'):
            for bad in (math.nan, math.inf, -math.inf):
                with self.subTest(field=field, bad=bad):
                    self.assertIsNone(usable_weather(weather(**{field: bad}), NOW))

    def test_naive_datetimes_rejected(self):
        naive = datetime(2026, 6, 1, 12, 0)
        with self.subTest('now'), self.assertRaises(ValidationError):
            usable_weather(weather(), naive)
        with self.subTest('measured_at'), self.assertRaises(ValidationError):
            usable_weather(Weather(15.0, 0.0, 0.0, naive), NOW)
        with self.subTest('now with None weather'), self.assertRaises(ValidationError):
            usable_weather(None, naive)


class DecideSkipTest(unittest.TestCase):
    def test_unknown_weather_gives_full_dose(self):
        expected = Decision(percent=100, weather_used=False)
        for label, sample in (('none', None), ('stale', weather(age_seconds=4 * 3600)),
                              ('nan', weather(rain=math.nan))):
            with self.subTest(label):
                self.assertEqual(decide(RULES, sample, NOW), expected)

    def test_thresholds(self):
        cases = [
            ('frost below', weather(celsius=2.9), SkipReason.FROST),
            ('frost at', weather(celsius=3.0), SkipReason.FROST),
            ('frost above', weather(celsius=3.1), None),
            ('rain below', weather(rain=4.9), None),
            ('rain at', weather(rain=5.0), SkipReason.RAIN),
            ('rain above', weather(rain=5.1), SkipReason.RAIN),
            ('forecast below', weather(forecast=4.9), None),
            ('forecast at', weather(forecast=5.0), SkipReason.FORECAST),
            ('forecast above', weather(forecast=5.1), SkipReason.FORECAST),
        ]
        for label, sample, reason in cases:
            with self.subTest(label):
                result = decide(NO_SCALE, sample, NOW)
                self.assertEqual(result.skip_reason, reason)
                self.assertEqual(result.percent, 0 if reason else 100)
                self.assertTrue(result.weather_used)

    def test_order_when_several_apply(self):
        cases = [('all', weather(celsius=0, rain=9, forecast=9), SkipReason.FROST),
                 ('rain and forecast', weather(rain=9, forecast=9), SkipReason.RAIN),
                 ('forecast only', weather(forecast=9), SkipReason.FORECAST)]
        for label, sample, reason in cases:
            with self.subTest(label):
                self.assertEqual(decide(RULES, sample, NOW).skip_reason, reason)

    def test_zero_thresholds_skip_on_any_measurable_amount(self):
        rules = WeatherRules(skip_rain_mm=0, skip_forecast_mm=0, skip_below_celsius=3.0, scale_dose=False)
        cases = [('nothing', weather(), None), ('trace rain', weather(rain=0.1), SkipReason.RAIN),
                 ('trace forecast', weather(forecast=0.1), SkipReason.FORECAST)]
        for label, sample, reason in cases:
            with self.subTest(label):
                self.assertEqual(decide(rules, sample, NOW).skip_reason, reason)


class DecideScalingTest(unittest.TestCase):
    def test_scale_off_gives_full(self):
        self.assertEqual(decide(NO_SCALE, weather(rain=4.0, celsius=30), NOW), Decision(percent=100))

    def test_scaling_table(self):
        # percent = 100 - 60 * (rain + 0.5 * forecast) / max(skip_rain, 1), +20 when hot, clamped, step 5
        cases = [
            ('dry', weather(), RULES, 100),
            ('hot bonus just below', weather(celsius=27.9), RULES, 100),
            ('hot bonus at', weather(celsius=28.0), RULES, 120),
            ('hot bonus clamped at max', weather(celsius=35.0), WeatherRules(scale_dose=True), 120),
            ('rain 2.5 mm', weather(rain=2.5), RULES, 70),
            ('forecast counts half', weather(forecast=4.0), RULES, 75),
            ('lower clamp', weather(rain=4.9, forecast=4.9), RULES, 40),
            ('threshold below one uses one', weather(rain=0.5), WeatherRules(skip_rain_mm=0.8), 70),
            ('rain with hot day', weather(rain=2.5, celsius=30), RULES, 90),
        ]
        for label, sample, rules, expected in cases:
            with self.subTest(label):
                self.assertEqual(decide(rules, sample, NOW).percent, expected)

    def test_dry_hot_day_gives_the_highest_reachable_dose(self):
        rules = WeatherRules(skip_rain_mm=5.0, scale_dose=True)
        self.assertEqual(decide(rules, weather(celsius=30.0), NOW).percent, 120)

    def test_negative_rain_or_forecast_is_a_fault_and_gives_the_full_dose(self):
        rules = WeatherRules(skip_rain_mm=5.0, scale_dose=True)
        for label, sample in (('rain', weather(celsius=30.0, rain=-5.0)), ('forecast', weather(forecast=-0.1))):
            with self.subTest(label):
                decision = decide(rules, sample, NOW)
                self.assertEqual((decision.percent, decision.weather_used), (100, False))

    def test_half_step_rounds_up(self):
        # rain 3.125 mm -> 100 - 37.5 = 62.5, an exact half step: up to 65 (banker's rounding gives 60)
        cases = [('62.5 up to 65', weather(rain=3.125), 65),
                 ('below half stays', weather(rain=3.2), 60)]
        for label, sample, expected in cases:
            with self.subTest(label):
                self.assertEqual(decide(RULES, sample, NOW).percent, expected)


class PlanStepsTest(unittest.TestCase):
    def test_used_zones_only_ascending(self):
        sample = program([(3, 10), (1, 5), (2, 7)])
        self.assertEqual(plan_steps(sample, frozenset({1, 3}), 100), (RunStep(1, 300), RunStep(3, 600)))

    def test_scaling_seconds(self):
        sample = program([(1, 10)])
        for percent, seconds in ((40, 240), (50, 300), (100, 600), (130, 780)):
            with self.subTest(percent):
                self.assertEqual(plan_steps(sample, frozenset({1}), percent), (RunStep(1, seconds),))

    def test_capped_not_rejected(self):
        sample = program([(1, 60), (2, 50)])
        self.assertEqual(plan_steps(sample, frozenset({1, 2}), 130), (RunStep(1, 3600), RunStep(2, 3600)))

    def test_minimum_one_second(self):
        self.assertEqual(plan_steps(program([(1, 1)]), frozenset({1}), 1), (RunStep(1, 1),))

    def test_percent_zero_is_empty(self):
        self.assertEqual(plan_steps(program([(1, 10)]), frozenset({1}), 0), ())

    def test_invalid_percent(self):
        for percent in (-1, 131, 1000):
            with self.subTest(percent), self.assertRaises(ValidationError):
                plan_steps(program([(1, 10)]), frozenset({1}), percent)

    def test_no_used_zones(self):
        self.assertEqual(plan_steps(program([(1, 10)]), frozenset(), 100), ())


class TotalMinutesTest(unittest.TestCase):
    def test_sums_used_zones_only(self):
        sample = program([(1, 5), (2, 7), (3, 10)])
        cases = [(frozenset({1, 3}), 15), (frozenset(), 0), (frozenset({1, 2, 3, 4}), 22)]
        for used, expected in cases:
            with self.subTest(used=sorted(used)):
                self.assertEqual(program_total_minutes(sample, used), expected)


if __name__ == '__main__':
    unittest.main()
