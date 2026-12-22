"""Turns touch events into what the user meant: a press, a tap, or a scroll of a list."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from hosepipe.display.input_events import TouchDown, TouchMove, TouchUp
from hosepipe.display.theme import DRAG_THRESHOLD_PIXELS
from hosepipe.display.ui import Action, Layout, ScrollArea


@dataclass(frozen=True)
class Pressed:
    action: Action  # the finger went down on a target: draw press feedback


@dataclass(frozen=True)
class Released:
    """Press feedback ends; always follows a Pressed, on lift or when a drag starts."""


@dataclass(frozen=True)
class Tapped:
    action: Action  # the finger lifted without dragging: do it


@dataclass(frozen=True)
class Scrolled:
    name: str
    offset: int  # the new absolute offset of that scroll area


Gesture = Pressed | Released | Tapped | Scrolled


@dataclass(frozen=True)
class _Touch:
    """What the screen looked like when the finger went down; later layouts are ignored (it may be redrawn)."""

    start_y: int
    pressed: Action | None
    scroll_area: ScrollArea | None
    start_offset: int


class GestureRecogniser:
    def __init__(self) -> None:
        self._touch: _Touch | None = None
        self._dragging = False
        self._press_shown = False
        self._last_offset = 0

    def feed(self, event: TouchDown | TouchMove | TouchUp, layout: Layout,
             scroll_offsets: Mapping[str, int]) -> list[Gesture]:
        if isinstance(event, TouchDown):
            return self._on_down(event, layout, scroll_offsets)
        if self._touch is None:
            return []
        if isinstance(event, TouchMove):
            return self._on_move(event)
        return self._on_up()

    def reset(self) -> None:
        """Drops the gesture in progress without reporting anything: its lift-up will never arrive."""
        self._touch = None
        self._dragging = False
        self._press_shown = False

    def _on_down(self, event: TouchDown, layout: Layout, scroll_offsets: Mapping[str, int]) -> list[Gesture]:
        gestures = self._release()
        target = next((target for target in reversed(layout.targets) if target.rect.contains(event.x, event.y)), None)
        scroll_area = next((area for area in reversed(layout.scroll_areas) if area.rect.contains(event.x, event.y)),
                           None)
        start_offset = 0 if scroll_area is None else scroll_offsets.get(scroll_area.name, 0)
        pressed = None if target is None else target.action
        self._touch = _Touch(event.y, pressed, scroll_area, start_offset)
        self._dragging = False
        self._last_offset = start_offset
        self._press_shown = pressed is not None
        if pressed is not None:
            gestures.append(Pressed(pressed))
        return gestures

    def _on_move(self, event: TouchMove) -> list[Gesture]:
        touch = self._touch
        if touch.scroll_area is None:
            return []
        moved = event.y - touch.start_y
        gestures: list[Gesture] = []
        if not self._dragging:
            if abs(moved) <= DRAG_THRESHOLD_PIXELS:
                return []
            self._dragging = True
            gestures = self._release()
        area = touch.scroll_area
        largest_offset = max(0, area.content_height - area.rect.height)
        offset = min(max(touch.start_offset - moved, 0), largest_offset)
        if offset != self._last_offset:
            self._last_offset = offset
            gestures.append(Scrolled(area.name, offset))
        return gestures

    def _on_up(self) -> list[Gesture]:
        touch, dragging = self._touch, self._dragging
        gestures = self._release()
        self._touch = None
        self._dragging = False
        if dragging or touch.pressed is None:
            return gestures
        return [*gestures, Tapped(touch.pressed)]

    def _release(self) -> list[Gesture]:
        """Ends the press feedback of the current touch, if it still shows one."""
        if not self._press_shown:
            return []
        self._press_shown = False
        return [Released()]
