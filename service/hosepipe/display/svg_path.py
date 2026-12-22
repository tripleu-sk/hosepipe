"""Parser and flattener for SVG path data: curves and arcs become line segments, pure Python."""
from __future__ import annotations

import math
import re
from dataclasses import dataclass

Point = tuple[float, float]

_NUMBER = re.compile(r'[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?')
_SEPARATORS = ' \t\r\n,'
_NUMBER_START = '+-.0123456789'
_ARGUMENT_COUNTS = {'M': 2, 'L': 2, 'H': 1, 'V': 1, 'C': 6, 'S': 4, 'Q': 4, 'T': 2, 'A': 7, 'Z': 0}
_FLAG_ARGUMENT_INDEXES = (3, 4)  # the two arc flags of A: large-arc and sweep, single characters 0 or 1
_MOVE_REPEATS_AS = {'M': 'L', 'm': 'l'}  # extra coordinate pairs after a moveto are linetos


class PathError(ValueError):
    """Malformed path data; the message names the position."""


@dataclass(frozen=True)
class Subpath:
    points: tuple[Point, ...]
    closed: bool


class _Scanner:
    def __init__(self, text: str) -> None:
        self.text = text
        self.position = 0

    def fail(self, message: str) -> PathError:
        return PathError(f'{message} at position {self.position}')

    def skip_separators(self) -> None:
        while self.position < len(self.text) and self.text[self.position] in _SEPARATORS:
            self.position += 1

    def at_end(self) -> bool:
        self.skip_separators()
        return self.position >= len(self.text)

    def peek(self) -> str:
        return self.text[self.position]

    def at_number(self) -> bool:
        return not self.at_end() and self.peek() in _NUMBER_START

    def read_number(self) -> float:
        self.skip_separators()
        match = _NUMBER.match(self.text, self.position)
        if match is None:
            raise self.fail('number expected')
        self.position = match.end()
        return float(match.group())

    def read_flag(self) -> float:
        self.skip_separators()
        if self.position >= len(self.text) or self.peek() not in '01':
            raise self.fail('arc flag 0 or 1 expected')
        self.position += 1
        return float(self.text[self.position - 1])

    def read_arguments(self, count: int) -> list[float]:
        return [self.read_flag() if index in _FLAG_ARGUMENT_INDEXES and count == 7 else self.read_number()
                for index in range(count)]


def flatten(path_data: str, tolerance: float = 0.25) -> list[Subpath]:
    """Subpaths of `path_data` as polylines; no point of a flattened curve is further than `tolerance` from it."""
    if tolerance <= 0:
        raise ValueError('tolerance must be positive')
    scanner = _Scanner(path_data)
    builder = _Builder(tolerance)
    if scanner.at_end():
        raise scanner.fail('path data is empty')
    if scanner.peek() not in 'Mm':
        raise scanner.fail('path data must start with M')
    while not scanner.at_end():
        command = scanner.peek()
        if command.upper() not in _ARGUMENT_COUNTS:
            raise scanner.fail(f'unknown command {command!r}')
        scanner.position += 1
        count = _ARGUMENT_COUNTS[command.upper()]
        if count == 0:
            builder.close()
            continue
        while True:
            builder.apply(command, scanner.read_arguments(count))
            command = _MOVE_REPEATS_AS.get(command, command)
            if not scanner.at_number():
                break
    return builder.finish()


class _Builder:
    def __init__(self, tolerance: float) -> None:
        self.tolerance = tolerance
        self.subpaths: list[Subpath] = []
        self.points: list[Point] = []
        self.start: Point = (0.0, 0.0)
        self.current: Point = (0.0, 0.0)
        self.previous_control: Point | None = None  # reflected by S (after C/S) and T (after Q/T)
        self.previous_kind = ''

    def apply(self, command: str, arguments: list[float]) -> None:
        relative = command.islower()
        kind = command.upper()
        x0, y0 = self.current
        ox, oy = (x0, y0) if relative else (0.0, 0.0)
        if kind == 'M':
            self.flush(closed=False)
            self.current = self.start = (arguments[0] + ox, arguments[1] + oy)
        elif kind == 'L':
            self.line_to((arguments[0] + ox, arguments[1] + oy))
        elif kind == 'H':
            self.line_to((arguments[0] + ox, y0))
        elif kind == 'V':
            self.line_to((x0, arguments[0] + oy))
        elif kind == 'C':
            a, b, c, d, e, f = arguments
            self.cubic((a + ox, b + oy), (c + ox, d + oy), (e + ox, f + oy))
        elif kind == 'S':
            a, b, c, d = arguments
            self.cubic(self.reflected('C', 'S'), (a + ox, b + oy), (c + ox, d + oy))
        elif kind == 'Q':
            a, b, c, d = arguments
            self.quadratic((a + ox, b + oy), (c + ox, d + oy))
        elif kind == 'T':
            self.quadratic(self.reflected('Q', 'T'), (arguments[0] + ox, arguments[1] + oy))
        else:
            radius_x, radius_y, rotation, large_arc, sweep, x, y = arguments
            self.arc(radius_x, radius_y, rotation, bool(large_arc), bool(sweep), (x + ox, y + oy))
        self.previous_kind = kind

    def reflected(self, *previous_kinds: str) -> Point:
        if self.previous_kind not in previous_kinds or self.previous_control is None:
            return self.current
        return (2 * self.current[0] - self.previous_control[0], 2 * self.current[1] - self.previous_control[1])

    def begin_if_needed(self) -> None:
        if not self.points:
            self.points.append(self.current)

    def line_to(self, point: Point) -> None:
        self.begin_if_needed()
        self.points.append(point)
        self.current = point

    def cubic(self, control1: Point, control2: Point, end: Point) -> None:
        start = self.current
        # |B''| <= 6 * max second difference; chord error of n pieces <= max|B''| / (8 n^2)
        second_difference = max(_distance(_second_difference(start, control1, control2)),
                                _distance(_second_difference(control1, control2, end)))
        pieces = _pieces_for(6 * second_difference, self.tolerance)
        for step in range(1, pieces + 1):
            t = step / pieces
            u = 1 - t
            self.line_to((
                u ** 3 * start[0] + 3 * u * u * t * control1[0] + 3 * u * t * t * control2[0] + t ** 3 * end[0],
                u ** 3 * start[1] + 3 * u * u * t * control1[1] + 3 * u * t * t * control2[1] + t ** 3 * end[1]))
        self.current = end
        self.previous_control = control2

    def quadratic(self, control: Point, end: Point) -> None:
        start = self.current
        pieces = _pieces_for(2 * _distance(_second_difference(start, control, end)), self.tolerance)
        for step in range(1, pieces + 1):
            t = step / pieces
            u = 1 - t
            self.line_to((u * u * start[0] + 2 * u * t * control[0] + t * t * end[0],
                          u * u * start[1] + 2 * u * t * control[1] + t * t * end[1]))
        self.current = end
        self.previous_control = control

    def arc(self, radius_x: float, radius_y: float, rotation_degrees: float, large_arc: bool, sweep: bool,
            end: Point) -> None:
        start = self.current
        radius_x, radius_y = abs(radius_x), abs(radius_y)
        if start == end:
            return  # the specification omits the arc entirely
        if radius_x == 0 or radius_y == 0:
            self.line_to(end)
            return
        phi = math.radians(rotation_degrees)
        cos_phi, sin_phi = math.cos(phi), math.sin(phi)
        half_dx, half_dy = (start[0] - end[0]) / 2, (start[1] - end[1]) / 2
        x1 = cos_phi * half_dx + sin_phi * half_dy
        y1 = -sin_phi * half_dx + cos_phi * half_dy
        scale = x1 * x1 / radius_x ** 2 + y1 * y1 / radius_y ** 2
        if scale > 1:  # radii too small to span the endpoints: scale them up until they just do
            radius_x *= math.sqrt(scale)
            radius_y *= math.sqrt(scale)
        numerator = radius_x ** 2 * radius_y ** 2 - radius_x ** 2 * y1 ** 2 - radius_y ** 2 * x1 ** 2
        denominator = radius_x ** 2 * y1 ** 2 + radius_y ** 2 * x1 ** 2
        factor = math.sqrt(max(0.0, numerator / denominator))
        if large_arc == sweep:
            factor = -factor
        centre_x1 = factor * radius_x * y1 / radius_y
        centre_y1 = -factor * radius_y * x1 / radius_x
        centre_x = cos_phi * centre_x1 - sin_phi * centre_y1 + (start[0] + end[0]) / 2
        centre_y = sin_phi * centre_x1 + cos_phi * centre_y1 + (start[1] + end[1]) / 2
        start_angle = math.atan2((y1 - centre_y1) / radius_y, (x1 - centre_x1) / radius_x)
        end_angle = math.atan2((-y1 - centre_y1) / radius_y, (-x1 - centre_x1) / radius_x)
        sweep_angle = end_angle - start_angle
        if sweep and sweep_angle < 0:
            sweep_angle += 2 * math.pi
        elif not sweep and sweep_angle > 0:
            sweep_angle -= 2 * math.pi
        # sagitta of a chord spanning angle a on a circle of radius r is r (1 - cos(a / 2)); the larger radius bounds it
        largest_radius = max(radius_x, radius_y)
        step_angle = 2 * math.acos(max(-1.0, 1 - self.tolerance / largest_radius))
        pieces = max(1, math.ceil(abs(sweep_angle) / step_angle)) if step_angle > 0 else 1
        for step in range(1, pieces):
            angle = start_angle + sweep_angle * step / pieces
            ex, ey = radius_x * math.cos(angle), radius_y * math.sin(angle)
            self.line_to((cos_phi * ex - sin_phi * ey + centre_x, sin_phi * ex + cos_phi * ey + centre_y))
        self.line_to(end)

    def close(self) -> None:
        self.flush(closed=True)
        self.current = self.start
        self.previous_kind = 'Z'

    def flush(self, closed: bool) -> None:
        if self.points:
            self.subpaths.append(Subpath(tuple(self.points), closed))
        self.points = []

    def finish(self) -> list[Subpath]:
        self.flush(closed=False)
        return self.subpaths


def _second_difference(a: Point, b: Point, c: Point) -> Point:
    return (a[0] - 2 * b[0] + c[0], a[1] - 2 * b[1] + c[1])


def _distance(vector: Point) -> float:
    return math.hypot(vector[0], vector[1])


def _pieces_for(maximum_second_derivative: float, tolerance: float) -> int:
    return max(1, math.ceil(math.sqrt(maximum_second_derivative / (8 * tolerance))))
