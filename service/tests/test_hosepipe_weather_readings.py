"""WeatherReadings on its own: one slot per source, the choice between sources, the bound on sources."""
import unittest
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from hosepipe.contract import MAX_WEATHER_SOURCES, ValidationError, Weather
from hosepipe.weather_readings import WeatherReadings

NOW = datetime(2026, 12, 9, 6, 0, tzinfo=timezone.utc)


def reading(age_minutes, celsius=15.0):
    return Weather(celsius, 0.0, 0.0, NOW - timedelta(minutes=age_minutes))


class ChoiceTest(unittest.TestCase):
    def setUp(self):
        self.readings = WeatherReadings()

    def test_a_usable_station_wins_over_a_newer_internet_reading(self):
        station, internet = reading(50), reading(5)
        self.readings.set(station, 'station', NOW)
        self.readings.set(internet, 'internet', NOW)
        self.assertEqual(self.readings.current(NOW), ('station', station))

    def test_a_stale_station_falls_back_to_the_newest_usable_other_source(self):
        internet, roof = reading(10), reading(30)
        self.readings.set(reading(200), 'station', NOW)
        self.readings.set(internet, 'internet', NOW)
        self.readings.set(roof, 'roof', NOW)
        self.assertEqual(self.readings.current(NOW), ('internet', internet))

    def test_no_usable_reading_is_none(self):
        self.readings.set(reading(200), 'station', NOW)
        self.assertIsNone(self.readings.current(NOW))


class SameSourceTest(unittest.TestCase):
    def test_a_future_reading_stored_without_now_is_corrected_by_the_next_one(self):
        readings = WeatherReadings()
        readings.set(reading(-24 * 60), 'internet', None)  # a day ahead; without now nothing can check it
        self.assertIsNone(readings.current(NOW))
        good = reading(10)
        readings.set(good, 'internet', None)
        self.assertEqual(readings.current(NOW), ('internet', good))

    def test_the_latest_submission_wins_even_when_measured_earlier(self):
        readings = WeatherReadings()
        earlier = reading(30, celsius=10.0)
        readings.set(reading(5, celsius=20.0), 'station', NOW)
        readings.set(earlier, 'station', NOW)
        self.assertEqual(readings.current(NOW), ('station', earlier))


class SourceBoundTest(unittest.TestCase):
    def setUp(self):
        self.readings = WeatherReadings()
        self.names = [f'source_{chr(ord("a") + index)}' for index in range(MAX_WEATHER_SOURCES)]
        for name in self.names:
            self.readings.set(reading(10), name, NOW)

    def test_a_ninth_source_is_refused(self):
        self.assertEqual(MAX_WEATHER_SOURCES, 8)
        with self.assertRaises(ValidationError):
            self.readings.set(reading(10), 'one_too_many', NOW)

    def test_the_well_known_sources_are_always_admitted(self):
        for name in ('internet', 'station'):
            self.readings.set(reading(10), name, NOW)
        self.assertEqual(self.readings.current(NOW)[0], 'station')

    def test_the_well_known_sources_do_not_count_against_the_others(self):
        readings = WeatherReadings()
        readings.set(reading(10), 'internet', NOW)
        readings.set(reading(10), 'station', NOW)
        for name in self.names:
            readings.set(reading(10), name, NOW)
        with self.assertRaises(ValidationError):
            readings.set(reading(10), 'one_too_many', NOW)

    def test_a_known_source_is_still_replaced_and_a_cleared_one_makes_room(self):
        newer = reading(1, celsius=20.0)
        self.readings.set(newer, self.names[0], NOW)
        self.assertEqual(self.readings.current(NOW), (self.names[0], newer))
        self.readings.set(None, self.names[1], NOW)
        self.readings.set(None, 'never_seen', NOW)  # clearing an unknown source stores nothing
        self.readings.set(reading(10), 'replacement', NOW)
        with self.assertRaises(ValidationError):
            self.readings.set(reading(10), 'one_too_many', NOW)


BRATISLAVA = ZoneInfo('Europe/Bratislava')


class FallBackNightTest(unittest.TestCase):
    """2027-10-31 in Bratislava: 03:00 CEST becomes 02:00 CET, so 02:00 to 03:00 happens twice."""

    def setUp(self):
        self.measured_at = datetime(2027, 10, 31, 2, 40, tzinfo=BRATISLAVA, fold=0)  # 00:40 UTC
        self.now = datetime(2027, 10, 31, 2, 0, tzinfo=BRATISLAVA, fold=1)  # 01:00 UTC, twenty minutes later

    def test_a_twenty_minute_old_reading_in_the_repeated_hour_is_accepted_and_used(self):
        readings = WeatherReadings()
        frost = Weather(-2.0, 0.0, 0.0, self.measured_at)
        readings.set(frost, 'station', self.now)
        self.assertEqual(readings.current(self.now), ('station', frost))

    def test_the_newest_reading_is_chosen_by_instant_not_by_wall_clock(self):
        readings = WeatherReadings()
        earlier = Weather(1.0, 0.0, 0.0, self.measured_at)
        later = Weather(2.0, 0.0, 0.0, datetime(2027, 10, 31, 2, 10, tzinfo=BRATISLAVA, fold=1))  # 01:10 UTC
        readings.set(earlier, 'internet', None)
        readings.set(later, 'roof', None)
        now = datetime(2027, 10, 31, 2, 45, tzinfo=BRATISLAVA, fold=1)  # both usable, by either reckoning
        self.assertEqual(readings.current(now), ('roof', later))


if __name__ == '__main__':
    unittest.main()
