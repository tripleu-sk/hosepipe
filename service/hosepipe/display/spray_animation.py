"""The animated spray over a finished frame, and its upkeep between frames.

The session hands over the rectangles a screen listed in Layout.sprays. Each one remembers the frame's pixels under
it (the background); a step pastes the spray of the current phase over that background, on the canvas and, written
alone with `show_region`, on the screen. A step is one paste and one small write, so the touch loop is not held up.
"""
from __future__ import annotations

import logging
from typing import Callable

from hosepipe.display.ui import Rect

_LOG = logging.getLogger('hosepipe.display')


def _overlay(width: int, height: int, phase: int):
    # Imported late: spray_logo needs Pillow and the session must load without it.
    from hosepipe.display import spray_logo
    return spray_logo.spray_overlay(width, height, phase)


def _phase_index(monotonic_seconds: float) -> int:
    from hosepipe.display import spray_logo
    return spray_logo.phase_index(monotonic_seconds)


def _same_backgrounds(new: list, old: list) -> bool:
    return len(new) == len(old) and all(new_rect == old_rect and new_picture.tobytes() == old_picture.tobytes()
                                        for (new_rect, new_picture), (old_rect, old_picture) in zip(new, old))


class SprayAnimation:
    def __init__(self, canvas, show_region: Callable[[object, int, int], None],
                 monotonic: Callable[[], float]) -> None:
        self._canvas = canvas
        self._show_region = show_region
        self._monotonic = monotonic
        self._backgrounds: list[tuple[Rect, object]] = []
        self._phase: int | None = None
        # Composed pictures per (rectangle number, phase): the background stays until the next full frame, so after
        # the first round a step is only a write. Fewer steps of work kept the spray from stuttering on the board.
        self._composed_pictures: dict[tuple[int, int], object] = {}
        self._last_failure: str | None = None  # the write failure already logged

    @property
    def is_active(self) -> bool:
        return bool(self._backgrounds)

    def start(self, rects: tuple[Rect, ...]) -> None:
        """Takes the background under every rectangle of a freshly drawn frame and paints the first phase on the
        canvas only; the caller shows the whole frame. No rectangles: nothing is kept and nothing is done."""
        backgrounds = [(rect, self._canvas.copy_region(rect)) for rect in rects if rect.width > 0 and rect.height > 0]
        # While a zone waters the countdown redraws the whole frame every second; the picture under the spray stays
        # the same, so the composed phases stay valid. Throwing them away made the spray stutter once a second.
        if not _same_backgrounds(backgrounds, self._backgrounds):
            self._composed_pictures = {}
        self._backgrounds = backgrounds
        if not self._backgrounds:
            self._phase = None
            return
        self._phase = _phase_index(self._monotonic())
        for number, (rect, background) in enumerate(self._backgrounds):
            self._canvas.paste_region(rect, self._composed(number, rect, background, self._phase))

    def stop(self) -> None:
        self._backgrounds = []
        self._composed_pictures = {}
        self._phase = None

    def advance(self) -> None:
        """When the phase has changed, repaints only the spray rectangles; nothing at all otherwise."""
        if not self._backgrounds:
            return
        phase = _phase_index(self._monotonic())
        if phase == self._phase:
            return
        self._phase = phase
        for number, (rect, background) in enumerate(self._backgrounds):
            composed = self._composed(number, rect, background, phase)
            self._canvas.paste_region(rect, composed)  # the canvas stays what the screen shows (press feedback)
            self._write(composed, rect)

    def _composed(self, number: int, rect: Rect, background, phase: int):
        key = (number, phase)
        if key not in self._composed_pictures:
            spray = _overlay(rect.width, rect.height, phase)
            picture = background.copy()
            picture.paste(spray, (0, 0), spray)
            self._composed_pictures[key] = picture
        return self._composed_pictures[key]

    def _write(self, composed, rect: Rect) -> None:
        try:
            self._show_region(composed, rect.x, rect.y)
        except (OSError, ValueError) as error:
            # Like a failing frame: logged once while it lasts, the loop goes on and the next full frame may work.
            failure = f'{type(error).__name__}: {error}'
            if failure != self._last_failure:
                self._last_failure = failure
                _LOG.exception('writing the spray failed')
            return
        self._last_failure = None
