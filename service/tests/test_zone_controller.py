import unittest

from hosepipe.hardware.contract import Settings, ZoneError
from hosepipe.hardware.zone_controller import ZoneController


class RecordingOutputs:
    def __init__(self, open_error=None):
        self.calls = []
        self.open_error = open_error

    def open_zone(self, zone):
        self.calls.append(('open', zone))
        if self.open_error:
            raise self.open_error

    def close_all(self):
        self.calls.append(('close_all',))


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


class ZoneControllerTest(unittest.TestCase):
    def setUp(self):
        self.outputs = RecordingOutputs()
        self.clock = FakeClock()
        self.controller = ZoneController(
            self.outputs, Settings(max_zone_seconds=3600), self.clock
        )

    def test_open_records_the_run_and_its_end(self):
        run = self.controller.open_zone(3, 600)
        self.assertEqual((run.zone, run.started_at, run.ends_at), (3, 1000.0, 1600.0))
        self.assertEqual(self.controller.current_run, run)
        self.assertEqual(self.outputs.calls, [('open', 3)])

    def test_duration_above_max_is_reduced(self):
        run = self.controller.open_zone(1, 7200)
        self.assertEqual(run.ends_at, 1000.0 + 3600)

    def test_invalid_durations_raise(self):
        for seconds in (0, -5, True, 1.5, '60', None):
            with self.subTest(seconds=seconds):
                with self.assertRaises(ZoneError):
                    self.controller.open_zone(1, seconds)
        self.assertEqual(self.outputs.calls, [])
        self.assertIsNone(self.controller.current_run)

    def test_invalid_zones_raise(self):
        for zone in (0, 13, True):
            with self.subTest(zone=zone):
                with self.assertRaises(ZoneError):
                    self.controller.open_zone(zone, 60)
        self.assertEqual(self.outputs.calls, [])
        self.assertIsNone(self.controller.current_run)

    def test_remaining_seconds_counts_down_and_never_negative(self):
        self.assertEqual(self.controller.remaining_seconds(), 0)
        self.controller.open_zone(1, 10)
        self.assertEqual(self.controller.remaining_seconds(), 10)
        self.clock.now += 3.5
        self.assertEqual(self.controller.remaining_seconds(), 7)
        self.clock.now += 100
        self.assertEqual(self.controller.remaining_seconds(), 0)

    def test_close_if_expired_false_before_end_true_at_end(self):
        self.controller.open_zone(2, 10)
        self.clock.now += 9
        self.assertFalse(self.controller.close_if_expired())
        self.assertIsNotNone(self.controller.current_run)
        self.clock.now += 1
        self.assertTrue(self.controller.close_if_expired())
        self.assertIsNone(self.controller.current_run)
        self.assertEqual(self.outputs.calls[-1], ('close_all',))

    def test_close_if_expired_false_when_nothing_runs(self):
        self.assertFalse(self.controller.close_if_expired())
        self.assertEqual(self.outputs.calls, [])

    def test_replacing_running_zone_records_second_open_and_new_end(self):
        self.controller.open_zone(1, 100)
        self.clock.now += 50
        run = self.controller.open_zone(2, 100)
        self.assertEqual(self.outputs.calls, [('open', 1), ('open', 2)])
        self.assertEqual(run.ends_at, 1150.0)
        self.assertEqual(self.controller.current_run, run)

    def test_open_failure_propagates_and_fails_closed(self):
        self.outputs.open_error = RuntimeError('boom')
        with self.assertRaises(RuntimeError):
            self.controller.open_zone(1, 60)
        self.assertEqual(self.outputs.calls, [('open', 1), ('close_all',)])
        self.assertIsNone(self.controller.current_run)

    def test_close_zone_with_nothing_running_still_closes_all(self):
        self.controller.close_zone()
        self.assertEqual(self.outputs.calls, [('close_all',)])
        self.assertIsNone(self.controller.current_run)


if __name__ == '__main__':
    unittest.main()
