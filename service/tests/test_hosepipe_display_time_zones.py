import unittest
from unittest import mock
from datetime import datetime, timezone

from hosepipe.display import time_zones

WINTER = datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc)
SUMMER = datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc)


class KnownNamesTest(unittest.TestCase):
    def test_sorted_and_contains_common_zones(self):
        names = time_zones.known_zone_names()
        self.assertEqual(list(names), sorted(names))
        for name in ('UTC', 'Europe/Bratislava', 'America/Argentina/ComodRivadavia'):
            self.assertIn(name, names)


class CityAndRegionTest(unittest.TestCase):
    def test_city_has_spaces_and_region_is_the_rest(self):
        self.assertEqual(time_zones.city_and_region('America/Sao_Paulo'), ('Sao Paulo', 'America'))

    def test_deep_names_join_the_region(self):
        self.assertEqual(time_zones.city_and_region('America/Argentina/Buenos_Aires'),
                         ('Buenos Aires', 'America / Argentina'))

    def test_single_segment_has_no_region(self):
        self.assertEqual(time_zones.city_and_region('UTC'), ('UTC', ''))


class MatchesTest(unittest.TestCase):
    def test_diacritics_and_case_are_ignored(self):
        self.assertTrue(time_zones.matches('zürich', 'Europe/Zurich'))
        self.assertTrue(time_zones.matches('ZURICH', 'Europe/Zurich'))

    def test_underscore_and_slash_act_as_spaces(self):
        self.assertTrue(time_zones.matches('sao paulo', 'America/Sao_Paulo'))
        self.assertTrue(time_zones.matches('europe zurich', 'Europe/Zurich'))

    def test_every_word_must_match(self):
        self.assertTrue(time_zones.matches('amer paulo', 'America/Sao_Paulo'))
        self.assertFalse(time_zones.matches('amer berlin', 'America/Sao_Paulo'))

    def test_empty_query_matches_everything(self):
        self.assertTrue(time_zones.matches('', 'Europe/Zurich'))
        self.assertTrue(time_zones.matches('   ', 'Europe/Zurich'))


class SearchTest(unittest.TestCase):
    def test_finds_by_unaccented_city(self):
        self.assertIn('Europe/Zurich', time_zones.search('zurich'))
        self.assertIn('America/Sao_Paulo', time_zones.search('sao paulo'))

    def test_results_keep_sorted_order(self):
        found = time_zones.search('bra')
        self.assertEqual(list(found), sorted(found))
        self.assertIn('Europe/Bratislava', found)

    def test_empty_query_returns_all(self):
        self.assertEqual(time_zones.search(''), time_zones.known_zone_names())

    def test_unknown_query_returns_nothing(self):
        self.assertEqual(time_zones.search('qqqxx'), ())


class OffsetTextTest(unittest.TestCase):
    def test_follows_daylight_saving_time(self):
        self.assertEqual(time_zones.offset_text('Europe/Bratislava', WINTER), 'UTC+1')
        self.assertEqual(time_zones.offset_text('Europe/Bratislava', SUMMER), 'UTC+2')

    def test_utc(self):
        self.assertEqual(time_zones.offset_text('UTC', WINTER), 'UTC')

    def test_half_hour_zones(self):
        self.assertEqual(time_zones.offset_text('Asia/Kolkata', WINTER), 'UTC+5:30')
        self.assertEqual(time_zones.offset_text('Pacific/Marquesas', WINTER), 'UTC-9:30')
        self.assertEqual(time_zones.offset_text('America/St_Johns', WINTER), 'UTC-3:30')

    def test_negative_whole_hours_use_an_ascii_minus(self):
        self.assertEqual(time_zones.offset_text('America/Sao_Paulo', WINTER), 'UTC-3')

    def test_naive_datetime_is_refused(self):
        with self.assertRaises(ValueError):
            time_zones.offset_text('UTC', datetime(2026, 1, 1))


if __name__ == '__main__':
    unittest.main()


class SearchCacheTest(unittest.TestCase):
    QUERIES = ('', ' ', 'zurich', 'ZÜRICH', 'sao paulo', 'europe zurich', 'amer paulo', 'bra', 'qqqxx', 'utc', 'a/b')

    def setUp(self):
        time_zones.search.cache_clear()

    def test_results_equal_matching_every_name_one_by_one(self):
        for query in self.QUERIES:
            with self.subTest(query=query):
                expected = tuple(name for name in time_zones.known_zone_names() if time_zones.matches(query, name))
                self.assertEqual(time_zones.search(query), expected)

    def test_a_repeated_query_normalises_nothing(self):
        time_zones.search('warm up the names')
        time_zones.search('zurich')
        with mock.patch.object(time_zones, '_normalised', wraps=time_zones._normalised) as normalised:
            time_zones.search('zurich')
        normalised.assert_not_called()

    def test_a_new_query_normalises_only_the_query(self):
        time_zones.search('warm up the names')
        with mock.patch.object(time_zones, '_normalised', wraps=time_zones._normalised) as normalised:
            time_zones.search('bratislava')
        normalised.assert_called_once_with('bratislava')
