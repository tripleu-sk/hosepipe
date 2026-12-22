import importlib.util
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]


MODULE_NAME = 'bench_display'


def load_benchmark():
    path = REPOSITORY_ROOT / 'scripts' / 'bench_display.py'
    spec = importlib.util.spec_from_file_location(MODULE_NAME, path)
    module = importlib.util.module_from_spec(spec)
    # @dataclass looks its module up in sys.modules (Python 3.13), so the module must be registered while it runs.
    sys.modules[MODULE_NAME] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[MODULE_NAME]
        raise
    return module


bench = load_benchmark()


def tearDownModule():
    sys.modules.pop(MODULE_NAME, None)


def fabricated_timings(scroll_median_ms: float) -> dict:
    timing = bench.Timing(scroll_median_ms, scroll_median_ms * 1.2, scroll_median_ms * 2, 30)
    return {name: timing for name in ('grid_full_cached', 'grid_full_rescaled', 'scroll_total')}


class BenchmarkRunTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sink = bench.DisplaySink(force_memory=True)
        cls.scene = bench.Scene.build()
        cls.timings, cls.system = bench.run_benchmark(cls.sink, bench.FAST_LIMITS)

    def test_photos_and_screens_have_the_right_size(self):
        self.assertEqual(len(self.scene.photos), bench.PHOTO_COUNT)
        self.assertEqual(self.scene.photos[0].size, bench.PHOTO_SIZE)
        self.assertEqual(self.scene.thumbnails[0].size, bench.TILE_SIZE)
        screens = (bench.grid_screen(self.scene, self.scene.thumbnails), bench.list_screen(self.scene),
                   bench.chart_screen(self.scene), bench.keyboard_screen(self.scene, 3))
        for screen in screens:
            self.assertEqual(screen.size, bench.SCREEN_SIZE)

    def test_scroll_frame_has_screen_size_at_both_ends(self):
        tall = bench.tall_grid(self.scene)
        static_layer = bench.new_screen(self.scene, 'Zones')
        last_offset = tall.height - (bench.SCREEN_SIZE[1] - bench.HEADER_HEIGHT)
        for offset in (0, last_offset):
            self.assertEqual(bench.scroll_frame(static_layer, tall, offset).size, bench.SCREEN_SIZE)

    def test_every_measurement_is_positive_and_ordered(self):
        for name, timing in self.timings.items():
            with self.subTest(name):
                self.assertGreater(timing.median_ms, 0)
                self.assertLessEqual(timing.median_ms, timing.worst_ms)
                self.assertLessEqual(timing.p95_ms, timing.worst_ms)
                self.assertGreaterEqual(timing.frames, bench.FAST_LIMITS.frame_floor)

    def test_both_pixel_formats_are_measured_in_memory_mode(self):
        for name in ('encode_32bit', 'encode_16bit', 'partial_encode_write_16bit', 'scroll_total'):
            self.assertIn(name, self.timings)

    def test_report_ends_with_parsable_result_line(self):
        report = bench.build_report(self.timings, self.system, self.sink.is_real)
        result = [line for line in report.splitlines() if line.startswith('RESULT ')]
        self.assertEqual(len(result), 1)
        payload = json.loads(result[0][len('RESULT '):])
        self.assertIn('scroll_total', payload['timings_ms'])
        self.assertIn('not the real display', report)

    def test_unwritable_framebuffer_falls_back_to_memory(self):
        with tempfile.TemporaryDirectory() as directory:
            sink = bench.DisplaySink(path=os.path.join(directory, 'missing'))
        self.assertFalse(sink.is_real)


class VerdictTest(unittest.TestCase):
    def test_thresholds(self):
        self.assertEqual(bench.verdict_for(30)[0], bench.VERDICT_SMOOTH)
        self.assertEqual(bench.verdict_for(bench.SMOOTH_MAX_MS)[0], bench.VERDICT_SMOOTH)
        self.assertEqual(bench.verdict_for(80)[0], bench.VERDICT_ACCEPTABLE)
        self.assertEqual(bench.verdict_for(bench.ACCEPTABLE_MAX_MS)[0], bench.VERDICT_ACCEPTABLE)
        self.assertEqual(bench.verdict_for(250)[0], bench.VERDICT_TOO_SLOW)

    def test_verdict_is_five_lines_and_names_the_label(self):
        for scroll_ms, label in ((20, bench.VERDICT_SMOOTH), (70, bench.VERDICT_ACCEPTABLE),
                                 (300, bench.VERDICT_TOO_SLOW)):
            lines = bench.verdict_lines(fabricated_timings(scroll_ms), is_real_display=True)
            self.assertEqual(len(lines), 5)
            self.assertIn(label, lines[0])

    def test_memory_mode_is_flagged_in_the_verdict(self):
        lines = bench.verdict_lines(fabricated_timings(20), is_real_display=False)
        self.assertIn('not the real display: numbers are for comparison only', lines[-1])


class ReportFileNameTest(unittest.TestCase):
    def test_timestamp_comes_first(self):
        name = bench.report_file_name(datetime(2026, 12, 9, 7, 5))
        self.assertEqual(name, '20261209-0705-bench-display.txt')
        self.assertNotIn(':', name)


if __name__ == '__main__':
    unittest.main()
