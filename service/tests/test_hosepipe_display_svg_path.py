from __future__ import annotations

import math
import unittest

from hosepipe.display.icons import ICON_PATHS
from hosepipe.display.svg_path import PathError, Subpath, flatten


def points_of(path_data: str) -> list[tuple[float, float]]:
    (subpath,) = flatten(path_data)
    return list(subpath.points)


class StraightCommandTests(unittest.TestCase):
    def test_absolute_and_relative_lines(self) -> None:
        self.assertEqual(points_of('M1 2L4 6'), [(1, 2), (4, 6)])
        self.assertEqual(points_of('M1 2l3 4'), [(1, 2), (4, 6)])

    def test_horizontal_and_vertical(self) -> None:
        self.assertEqual(points_of('M1 2H5V9'), [(1, 2), (5, 2), (5, 9)])
        self.assertEqual(points_of('M1 2h4v7'), [(1, 2), (5, 2), (5, 9)])

    def test_relative_moveto_starts_a_second_subpath_from_the_current_point(self) -> None:
        subpaths = flatten('M1 1l2 0m1 1l0 2')
        self.assertEqual([s.points for s in subpaths], [((1, 1), (3, 1)), ((4, 2), (4, 4))])

    def test_implicit_repetition_after_moveto_means_lineto(self) -> None:
        self.assertEqual(points_of('M0 0 1 1 2 0'), [(0, 0), (1, 1), (2, 0)])
        self.assertEqual(points_of('M0 0 l1 1 1 -1'), [(0, 0), (1, 1), (2, 0)])
        self.assertEqual(points_of('m1 1 1 1'), [(1, 1), (2, 2)])

    def test_implicit_repetition_of_lineto_and_horizontal(self) -> None:
        self.assertEqual(points_of('M0 0L1 0 1 1'), [(0, 0), (1, 0), (1, 1)])
        self.assertEqual(points_of('M0 0h1 1 1'), [(0, 0), (1, 0), (2, 0), (3, 0)])

    def test_compact_number_forms(self) -> None:
        self.assertEqual(points_of('M3 11l9-8 9 8'), [(3, 11), (12, 3), (21, 11)])
        self.assertEqual(points_of('M.5.5L1.5.5'), [(0.5, 0.5), (1.5, 0.5)])
        self.assertEqual(points_of('M1e1 2E0L-1e-1+3'), [(10, 2), (-0.1, 3)])

    def test_closing_marks_the_subpath_and_returns_to_its_start(self) -> None:
        square, open_line = flatten('M4 6h16v14H4zM1 1l1 1')
        self.assertEqual(square, Subpath(((4, 6), (20, 6), (20, 20), (4, 20)), True))
        self.assertFalse(open_line.closed)

    def test_drawing_after_close_starts_from_the_subpath_start(self) -> None:
        first, second = flatten('M2 2h4v4zl1 0')
        self.assertTrue(first.closed)
        self.assertEqual(second.points, ((2, 2), (3, 2)))


class CurveTests(unittest.TestCase):
    def test_cubic_ends_at_its_endpoint_and_stays_within_tolerance(self) -> None:
        tolerance = 0.05
        start, c1, c2, end = (0, 0), (0, 10), (10, 10), (10, 0)
        (subpath,) = flatten('M0 0C0 10 10 10 10 0', tolerance)
        self.assertEqual(subpath.points[-1], end)
        curve = [_cubic_at(start, c1, c2, end, step / 4000) for step in range(4001)]
        worst = max(_distance_to_polyline(p, subpath.points) for p in curve)
        self.assertLessEqual(worst, tolerance)

    def test_relative_cubic(self) -> None:
        self.assertEqual(points_of('M5 5c0 10 10 10 10 0')[-1], (15, 5))

    def test_smooth_cubic_reflects_the_previous_control_point(self) -> None:
        explicit = flatten('M0 0C0 5 5 5 5 0C5 -5 10 -5 10 0')
        smooth = flatten('M0 0C0 5 5 5 5 0S10 -5 10 0')
        self.assertEqual(explicit, smooth)

    def test_smooth_cubic_without_previous_curve_uses_current_point(self) -> None:
        self.assertEqual(flatten('M0 0S5 5 10 0'), flatten('M0 0C0 0 5 5 10 0'))

    def test_quadratic_and_smooth_quadratic(self) -> None:
        self.assertEqual(points_of('M0 0Q5 10 10 0')[-1], (10, 0))
        self.assertEqual(points_of('M0 0q5 10 10 0')[-1], (10, 0))
        explicit = flatten('M0 0Q5 5 10 0Q15 -5 20 0')
        self.assertEqual(flatten('M0 0Q5 5 10 0T20 0'), explicit)
        self.assertEqual(flatten('M0 0Q5 5 10 0t10 0'), explicit)

    def test_quadratic_points_lie_on_the_parabola(self) -> None:
        for x, y in points_of('M0 0Q5 10 10 0'):  # this curve is y = x (10 - x) / 5
            self.assertAlmostEqual(y, x * (10 - x) / 5, delta=1e-9)


class ArcTests(unittest.TestCase):
    def test_half_circle_lies_on_the_circle_and_sweep_flag_picks_the_side(self) -> None:
        tolerance = 0.05
        upper = points_of_with('M-5 0A5 5 0 0 1 5 0', tolerance)  # sweep 1: clockwise on screen, through y < 0
        lower = points_of_with('M-5 0A5 5 0 0 0 5 0', tolerance)
        for points, side in ((upper, -1), (lower, 1)):
            self.assertEqual(points[-1], (5, 0))
            for x, y in points:
                self.assertAlmostEqual(math.hypot(x, y), 5, delta=1e-9)
                self.assertGreaterEqual(side * y, -1e-9)
            self.assertAlmostEqual(max(side * y for _, y in points), 5, delta=tolerance)

    def test_chords_stay_within_tolerance_of_the_circle(self) -> None:
        tolerance = 0.05
        points = points_of_with('M-5 0A5 5 0 0 1 5 0', tolerance)
        for a, b in zip(points, points[1:]):
            midpoint = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
            self.assertLessEqual(5 - math.hypot(*midpoint), tolerance)

    def test_large_arc_flag_picks_the_longer_way(self) -> None:
        small = points_of('M5 0A5 5 0 0 1 0 5')
        large = points_of('M5 0A5 5 0 1 1 0 5')
        self.assertGreater(len(large), len(small))
        for x, y in small:  # the short way round the circle centred on the origin
            self.assertAlmostEqual(math.hypot(x, y), 5, delta=1e-9)
        for x, y in large:  # the long way round the other circle through both endpoints
            self.assertAlmostEqual(math.hypot(x - 5, y - 5), 5, delta=1e-9)

    def test_relative_arc(self) -> None:
        self.assertEqual(points_of('M10 10a5 5 0 0 1-10 0')[-1], (0, 10))

    def test_flags_without_separators(self) -> None:
        self.assertEqual(points_of('M0 0a5 5 0 0110 0'), points_of('M0 0a5 5 0 0 1 10 0'))
        self.assertEqual(points_of('M10 0a5 5 0 0 1-10 0'), points_of('M10 0a5 5 0 01-10 0'))

    def test_too_small_radii_scale_up_to_a_half_circle(self) -> None:
        points = points_of('M0 0A1 1 0 0 1 10 0')
        for x, y in points:
            self.assertAlmostEqual(math.hypot(x - 5, y), 5, delta=1e-9)

    def test_zero_radius_is_a_straight_line(self) -> None:
        self.assertEqual(points_of('M0 0A0 5 0 0 1 10 0'), [(0, 0), (10, 0)])

    def test_arc_to_the_same_point_draws_nothing(self) -> None:
        self.assertEqual(points_of('M0 0L1 1A5 5 0 0 1 1 1'), [(0, 0), (1, 1)])

    def test_rotated_ellipse_passes_through_its_endpoints(self) -> None:
        points = points_of('M0 0A10 4 30 0 1 12 6')
        self.assertEqual(points[0], (0, 0))
        self.assertEqual(points[-1], (12, 6))


class IconPathTests(unittest.TestCase):
    def test_every_icon_path_parses_inside_the_grid(self) -> None:
        for name, path_data in ICON_PATHS.items():
            with self.subTest(icon=name):
                subpaths = flatten(path_data)
                self.assertTrue(subpaths)
                for subpath in subpaths:
                    for x, y in subpath.points:
                        self.assertTrue(-1 <= x <= 25 and -1 <= y <= 25, (x, y))


class MalformedDataTests(unittest.TestCase):
    def test_malformed_data_raises_path_error_with_position(self) -> None:
        cases = {
            'empty': '',
            'not starting with M': 'L1 1',
            'unknown command': 'M0 0X1 1',
            'missing number': 'M0 0L1',
            'lone sign': 'M0 0L1 -',
            'bad arc flag': 'M0 0A5 5 0 2 1 5 5',
            'missing arc flag': 'M0 0A5 5 0',
            'garbage after command': 'M0 0Lx',
        }
        for label, path_data in cases.items():
            with self.subTest(case=label), self.assertRaises(PathError):
                flatten(path_data)

    def test_error_message_names_the_position(self) -> None:
        with self.assertRaisesRegex(PathError, 'position 8'):
            flatten('M0 0L1 1X')

    def test_non_positive_tolerance_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            flatten('M0 0L1 1', tolerance=0)


def points_of_with(path_data: str, tolerance: float) -> list[tuple[float, float]]:
    (subpath,) = flatten(path_data, tolerance)
    return list(subpath.points)


def _cubic_at(p0, p1, p2, p3, t: float) -> tuple[float, float]:
    u = 1 - t
    return tuple(u ** 3 * a + 3 * u * u * t * b + 3 * u * t * t * c + t ** 3 * d
                 for a, b, c, d in zip(p0, p1, p2, p3))


def _distance_to_polyline(point, polyline) -> float:
    return min(_distance_to_segment(point, a, b) for a, b in zip(polyline, polyline[1:]))


def _distance_to_segment(point, a, b) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    length_squared = dx * dx + dy * dy
    fraction = 0.0 if length_squared == 0 else max(0.0, min(1.0, ((point[0] - a[0]) * dx + (point[1] - a[1]) * dy)
                                                             / length_squared))
    return math.hypot(point[0] - a[0] - fraction * dx, point[1] - a[1] - fraction * dy)


if __name__ == '__main__':
    unittest.main()
