"""The display's testable heart: touch bytes in, frames out, with every outside world passed in as a port.

It owns the UiState and the latest DeviceData, turns gestures into controller calls, sends the resulting commands
and redraws only when what is visible has changed. It opens no device and reads no clock of its own; app.py wires
the real framebuffer, touch panel, API and clock around it. Nothing here imports Pillow, so it runs without it.
"""
from __future__ import annotations

import dataclasses
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from hosepipe.api_client import ApiError, ApiUnavailableError
from hosepipe.contract import StoreBusyError, StoreError, ValidationError, ValveError
from hosepipe.display import controller, theme
from hosepipe.display.gestures import GestureRecogniser, Pressed, Released, Scrolled, Tapped
from hosepipe.display.input_events import KeyPress
from hosepipe.display.spray_animation import SprayAnimation
from hosepipe.display.touch_input import TouchDecoder
from hosepipe.display.ui import ActionKind, Command, CommandKind, DeviceData, Layout, Rect, UiState
from hosepipe.i18n import Catalog, Translator
from hosepipe.system_client import SystemHelperError
from hosepipe.system_protocol import ErrorKind

POLL_SECONDS = 0.5

_LOG = logging.getLogger('hosepipe.display')

class UpdateRequestError(RuntimeError):
    """The apply request file could not be created (app.create_apply_request); the text is the one-line reason."""


# What ApiClient raises when the daemon refuses or cannot carry out a command: its own ApiError and the contract's
# types it re-raises, and the system helper's SystemHelperError (which covers SystemHelperUnavailableError).
# Anything else is a programming error and must surface.
COMMAND_FAILURES = (ApiError, ValidationError, ValveError, StoreError, SystemHelperError,
                    UpdateRequestError)  # StoreError covers StoreBusyError
HELPER_COMMAND_KINDS = frozenset({CommandKind.SCAN_WIFI, CommandKind.CONNECT_WIFI, CommandKind.FORGET_WIFI,
                                  CommandKind.SET_CLOCK, CommandKind.SAVE_HOME_ASSISTANT})
# A framebuffer write error (OSError from `show`) is deliberately not handled here: nothing useful can be drawn
# without a screen, so the process exits and systemd restarts the unit.


def _helper_failure_kind(error: SystemHelperError) -> controller.FailureKind:
    kinds = {
        ErrorKind.WRONG_PASSPHRASE: controller.FailureKind.WRONG_PASSPHRASE,
        ErrorKind.NOT_FOUND: controller.FailureKind.NETWORK_NOT_FOUND,
        ErrorKind.TIMEOUT: controller.FailureKind.HELPER_TIMEOUT,
        ErrorKind.SYNCHRONISED: controller.FailureKind.CLOCK_SYNCHRONISED,
        ErrorKind.UNAVAILABLE: controller.FailureKind.HELPER_UNAVAILABLE,
        ErrorKind.BUSY: controller.FailureKind.BUSY,
    }
    # invalid, failed and internal carry the helper's one-line reason for the user to read.
    return kinds.get(error.kind, controller.FailureKind.REFUSED)


def _failure_kind(error: Exception) -> controller.FailureKind:
    if isinstance(error, SystemHelperError):
        return _helper_failure_kind(error)
    if isinstance(error, ApiUnavailableError):  # before ApiError's other cases: it is a subclass
        return controller.FailureKind.UNKNOWN
    if isinstance(error, ValveError):
        return controller.FailureKind.VALVES_DOWN
    if isinstance(error, StoreBusyError):
        return controller.FailureKind.BUSY
    return controller.FailureKind.REFUSED


# The fast press feedback lightens every target with this one radius; next to the widget's own radius the
# difference is a few corner pixels, shown for the fraction of a second the finger is down.
PRESS_FEEDBACK_RADIUS = theme.RADIUS_BUTTON


@dataclass(frozen=True)
class FrameStatistics:
    """What drawing and showing the frames cost since the figures were last taken; all zero without a frame.

    `frames` are full redraws. `feedback_frames` only lightened or restored the pressed target on the frame already
    on the canvas; their time covers that and showing the frame."""
    frames: int = 0
    mean_draw_seconds: float = 0.0
    max_draw_seconds: float = 0.0
    mean_show_seconds: float = 0.0
    max_show_seconds: float = 0.0
    feedback_frames: int = 0
    mean_feedback_seconds: float = 0.0
    max_feedback_seconds: float = 0.0


class _Timings:
    """Count, running total and maximum of one kind of duration."""

    def __init__(self) -> None:
        self.count = 0
        self.total = 0.0
        self.maximum = 0.0

    def add(self, seconds: float) -> None:
        self.count += 1
        self.total += seconds
        self.maximum = max(self.maximum, seconds)

    @property
    def mean(self) -> float:
        return self.total / self.count if self.count else 0.0


def _without_press(ui: UiState) -> UiState:
    return dataclasses.replace(ui, pressed=None)


def _swallows_taps(action) -> bool:
    return action is not None and action.kind is ActionKind.NOTHING


class DisplaySession:
    def __init__(self, *, reader, send_command: Callable[[Command], object], show: Callable[[object], None],
                 draw_screen: Callable, canvas, catalogs: dict[str, Catalog],
                 now: Callable[[], datetime], monotonic: Callable[[], float],
                 decoder: TouchDecoder | None = None,
                 discard_pending_input: Callable[[], None] = lambda: None,
                 show_region: Callable[[object, int, int], None] = lambda region, left, top: None) -> None:
        self._reader = reader
        self._send_command = send_command
        # Reads and drops what the touch device queued while a slow command was running (app.py).
        self._discard_pending_input = discard_pending_input
        self._show = show
        # Writes one rectangle of the screen: the spray's steps between full frames (spray_animation).
        self._spray = SprayAnimation(canvas, show_region, monotonic)
        self._draw_screen = draw_screen
        self._canvas = canvas
        self._catalogs = catalogs
        self._now = now
        self._monotonic = monotonic
        # The caller passes a decoder that knows the bezel keys' codes (app.py); without one no key is decoded.
        self._decoder = TouchDecoder() if decoder is None else decoder
        self._recogniser = GestureRecogniser()
        self._translators: dict[str, Translator] = {}
        self._ui = UiState()
        self._data = DeviceData()
        self._layout = Layout()
        self._shown: tuple[UiState, DeviceData] | None = None
        self._last_poll: float | None = None
        self.has_shown_frame = False
        self._last_draw_failure: str | None = None  # the draw failure already logged
        # The pixels the press feedback covered, to put back on release: (rect, pixels) in the order lightened.
        self._pixels_under_press: list[tuple[Rect, object]] = []
        self._draw_timings = _Timings()
        self._show_timings = _Timings()
        self._feedback_timings = _Timings()

    def feed_touch(self, data: bytes) -> None:
        for event in self._decoder.feed(data):
            if isinstance(event, KeyPress):
                self._apply_result(controller.press_key(self._ui, event.key, self._data, self._monotonic()))
                continue
            for gesture in self._recogniser.feed(event, self._layout, self._ui.scroll_offsets):
                self._apply_gesture(gesture)

    def reset_touch(self) -> None:
        """The touch device is gone mid-press: its lift-up will never come, so drop the contact and the gesture and
        let go of the pressed button, which would stay lightened until the next touch."""
        self._decoder.reset()
        self._recogniser.reset()
        self._ui = controller.with_pressed(self._ui, None)

    def _apply_gesture(self, gesture) -> None:
        if isinstance(gesture, Pressed):
            self._ui = controller.with_pressed(self._ui, gesture.action)
        elif isinstance(gesture, Released):
            self._ui = controller.with_pressed(self._ui, None)
        elif isinstance(gesture, Tapped):
            self._apply_result(controller.act(self._ui, gesture.action, self._data, self._monotonic()))
        elif isinstance(gesture, Scrolled):
            self._ui = controller.scroll(self._ui, gesture.name, gesture.offset)

    def _apply_result(self, result: controller.Result) -> None:
        self._ui, commands = result
        if not commands:
            return
        is_slow = any(command.is_slow for command in commands)
        if is_slow:
            self.render_if_changed()  # nothing can be drawn while the helper works: show the busy frame first
        try:
            self._send_commands(commands)
        finally:
            if self._ui.busy is not None:  # whatever went wrong, the screen must not stay "busy" for good
                self._ui = controller.clear_busy(self._ui)
        if is_slow:
            # What was tapped during the wait was meant for a screen the user did not see.
            self._discard_pending_input()
            self.reset_touch()
        if any(command.kind in HELPER_COMMAND_KINDS for command in commands):
            self._ask_reader_to_poll_helper()
        self.refresh()  # show the result now instead of at the next poll

    def _send_commands(self, commands: tuple[Command, ...]) -> None:
        for command in commands:
            try:
                result = self._send_command(command)
            except COMMAND_FAILURES as error:
                # The remaining commands belonged to the one that failed; the daemon's state is unknown.
                self._ui = controller.after_command_failure(self._ui, ' '.join(str(error).split()),
                                                            self._monotonic(), _failure_kind(error), command=command)
                return
            self._ui = controller.after_command(self._ui, command, result, self._data, self._monotonic())
        self._ui = controller.after_commands_sent(self._ui)

    def _ask_reader_to_poll_helper(self) -> None:
        invalidate = getattr(self._reader, 'invalidate_helper', None)
        if invalidate is not None:
            invalidate()

    def refresh(self) -> None:
        # Whole minutes only: DeviceData holds `now`, and a changing second would make every poll look like a change.
        self._data = self._reader.read(self._now().replace(second=0, microsecond=0))
        self._last_poll = self._monotonic()

    def tick(self) -> None:
        now = self._monotonic()
        self._ui = controller.tick(self._ui, self._data, now)
        if self._last_poll is None or now - self._last_poll >= POLL_SECONDS:
            self.refresh()

    def render_if_changed(self) -> bool:
        """Draws and shows a frame when (ui, data) differ from the last one; returns whether a frame was shown.

        Without a new frame the spray, if the frame has one, moves on by rewriting only its rectangles."""
        if self._draw_and_show_if_changed():
            return True
        self._spray.advance()
        return False

    def _draw_and_show_if_changed(self) -> bool:
        state = (self._ui, self._data)
        if state == self._shown:
            return False
        if self._is_press_without_feedback(state):
            self._shown = state  # counts as shown, or the next loop turn would redraw the whole frame for it
            return False
        if self._show_press_feedback(state):
            return True
        self._pixels_under_press = []  # the full redraw below replaces the frame they belong to
        ui, data = state
        drawing_started = self._monotonic()
        try:
            layout = self._draw_screen(self._canvas, data, ui, self._translator(data.language))
        except Exception as error:
            # A broken screen must not take the display down; the state counts as shown so it is not retried
            # every loop turn, and no layout is kept so a touch cannot hit a target of the previous frame.
            # While a zone runs the data changes every second: the same failure is logged once, not every second.
            failure = f'{type(error).__name__}: {error}'
            if failure != self._last_draw_failure:
                self._last_draw_failure = failure
                _LOG.exception('drawing the %s screen failed', ui.screen.value)
            self._layout = Layout()
            self._spray.stop()
            self._shown = state
            return False
        self._last_draw_failure = None
        self._spray.start(layout.sprays)
        showing_started = self._monotonic()
        self._show(self._canvas.image)
        self._record_frame(showing_started - drawing_started, self._monotonic() - showing_started)
        self._layout = layout
        self._shown = state
        self.has_shown_frame = True
        return True

    def _is_press_without_feedback(self, state: tuple[UiState, DeviceData]) -> bool:
        """Only `pressed` changed, to or from a surface that merely swallows taps (a dialog's sheet): there is
        nothing to lighten or to take back."""
        if self._shown is None:
            return False
        shown_ui, shown_data = self._shown
        ui, data = state
        only_press_changed = data == shown_data and _without_press(ui) == _without_press(shown_ui)
        return only_press_changed and (_swallows_taps(ui.pressed) or _swallows_taps(shown_ui.pressed))

    def _show_press_feedback(self, state: tuple[UiState, DeviceData]) -> bool:
        """When only `pressed` changed, lightens (or restores) the pressed target on the frame still on the canvas
        instead of redrawing it: a full frame costs the device about a tenth of a second, a tap would pay it twice.
        Returns whether it showed such a frame; False leaves the work to a full redraw."""
        if self._shown is None:
            return False
        shown_ui, shown_data = self._shown
        ui, data = state
        if data != shown_data or _without_press(ui) != _without_press(shown_ui):
            return False
        started = self._monotonic()
        if shown_ui.pressed is None:
            # The layout's "last wins" rule makes the last target with the action the one on top: a dialog's
            # backdrop shares the Cancel action with the Cancel button, and only the button was pressed.
            rects = [target.rect for target in self._layout.targets if target.action == ui.pressed][-1:]
            if not rects:
                return False
            self._pixels_under_press = [(rect, self._canvas.copy_region(rect)) for rect in rects]
            for rect in rects:
                self._canvas.lighten(rect, PRESS_FEEDBACK_RADIUS, theme.PRESSED_BRIGHTNESS)
        elif ui.pressed is None and self._pixels_under_press:
            for rect, pixels in self._pixels_under_press:
                self._canvas.paste_region(rect, pixels)
            self._pixels_under_press = []
        else:
            return False
        self._show(self._canvas.image)
        self._feedback_timings.add(self._monotonic() - started)
        self._shown = state
        return True

    def _record_frame(self, draw_seconds: float, show_seconds: float) -> None:
        self._draw_timings.add(draw_seconds)
        self._show_timings.add(show_seconds)

    def take_frame_statistics(self) -> FrameStatistics:
        """The figures since the last call; the counters start again from zero."""
        draw, show, feedback = self._draw_timings, self._show_timings, self._feedback_timings
        self._draw_timings = _Timings()
        self._show_timings = _Timings()
        self._feedback_timings = _Timings()
        return FrameStatistics(draw.count, draw.mean, draw.maximum, show.mean, show.maximum,
                               feedback.count, feedback.mean, feedback.maximum)

    def _translator(self, language: str) -> Translator:
        if language not in self._translators:
            self._translators[language] = Translator(self._catalogs, language)
        return self._translators[language]
