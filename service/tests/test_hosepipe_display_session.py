import dataclasses
import enum
import inspect
import logging
import os
import struct
import unittest
from unittest import mock
from datetime import datetime, timezone

try:
    from PIL import Image, ImageChops
except ImportError:  # the development Python without Pillow: skip cleanly
    Image = None

from hosepipe.api_client import ApiError, ApiUnavailableError
from hosepipe.contract import StoreBusyError, StoreError, ValidationError, ValveError, Zone
from hosepipe.display import controller
from hosepipe.system_client import SystemHelperError, SystemHelperUnavailableError
from hosepipe.system_protocol import ErrorKind, WifiNetwork
from hosepipe.display import theme
from hosepipe.display.session import POLL_SECONDS, PRESS_FEEDBACK_RADIUS, DisplaySession, FrameStatistics
from hosepipe.display.input_events import BEZEL_KEY_CODES, Key
from hosepipe.display.touch_input import TouchDecoder, RAW_X_LEFT, RAW_X_RIGHT, RAW_Y_BOTTOM, RAW_Y_TOP, BTN_TOUCH, EV_ABS, EV_KEY, EV_SYN, ABS_MT_POSITION_X, ABS_MT_POSITION_Y
from hosepipe.display.ui import (
    Action, ActionKind, Command, CommandKind, DeviceData, Keyboard, KeyboardLayer, KeyboardPurpose, Layout, Rect,
    Busy, Screen, ScrollArea, Target, UiState,
)
from hosepipe.i18n import load_catalogs

if Image is not None:
    from hosepipe.display import chrome, widgets
    from hosepipe.display.canvas import DEFAULT_FONT_DIRECTORY, Canvas
    from hosepipe.display.spray_logo import PERIOD_SECONDS, PHASES, spray_overlay

FONT_DIRECTORY_CANDIDATES = (os.environ.get('HOSEPIPE_TEST_FONT_DIRECTORY', ''), DEFAULT_FONT_DIRECTORY
                             if Image is not None else '')


def find_font_directory():
    for directory in FONT_DIRECTORY_CANDIDATES:
        if directory and all(os.path.isfile(os.path.join(directory, name))
                             for name in ('DejaVuSans.ttf', 'DejaVuSans-Bold.ttf')):
            return directory
    return None


FONT_DIRECTORY = find_font_directory() if Image is not None else None
needs_pillow_and_fonts = unittest.skipIf(FONT_DIRECTORY is None, 'Pillow or the DejaVu Sans fonts are missing')

EVENT = struct.Struct('<IIHHi')
# Raw coordinates inside the calibrated panel: the middle of the screen and two points near its top.
CENTRE_RAW = (521, 321)
HIGH_RAW = (521, 100)
HIGHER_RAW = (521, 60)
ZONES_KEY_CODE = 0x100
BACK_KEY_CODE = 0x101
STOP_ACTION = Action(ActionKind.STOP)
ZONES_ACTION = Action(ActionKind.OPEN_TOP_SCREEN, Screen.ZONES)
HOME_ACTION = Action(ActionKind.OPEN_TOP_SCREEN, Screen.HOME)  # tapped on home it changes nothing
FULL_SCREEN = Rect(0, 0, theme.SCREEN_WIDTH, theme.SCREEN_HEIGHT)


def raw_event(event_type: int, code: int, value: int) -> bytes:
    return EVENT.pack(0, 0, event_type, code, value)


def touch_down(raw: tuple[int, int]) -> bytes:
    return (raw_event(EV_KEY, BTN_TOUCH, 1) + raw_event(EV_ABS, ABS_MT_POSITION_X, raw[0])
            + raw_event(EV_ABS, ABS_MT_POSITION_Y, raw[1]) + raw_event(EV_SYN, 0, 0))


def touch_move(raw: tuple[int, int]) -> bytes:
    return (raw_event(EV_ABS, ABS_MT_POSITION_X, raw[0]) + raw_event(EV_ABS, ABS_MT_POSITION_Y, raw[1])
            + raw_event(EV_SYN, 0, 0))


def touch_up() -> bytes:
    return raw_event(EV_KEY, BTN_TOUCH, 0) + raw_event(EV_SYN, 0, 0)


class FakeCanvas:
    """Records the press feedback the session paints on the frame it already showed."""

    image = 'frame'

    def __init__(self):
        self.calls = []

    def lighten(self, rect, radius, amount):
        self.calls.append(('lighten', rect, radius, amount))

    def copy_region(self, rect):
        self.calls.append(('copy', rect))
        return ('pixels of', rect)

    def paste_region(self, rect, pixels):
        self.calls.append(('paste', rect, pixels))


class FakeReader:
    def __init__(self):
        self.data = DeviceData(reachable=True, now=datetime(2026, 12, 10, tzinfo=timezone.utc))
        self.read_times = []

    def read(self, now):
        self.read_times.append(now)
        return self.data


NEW_FAILURE_KIND_NAMES = ('WRONG_PASSPHRASE', 'NETWORK_NOT_FOUND', 'HELPER_TIMEOUT', 'CLOCK_SYNCHRONISED',
                          'HELPER_UNAVAILABLE')


def provide_missing_controller_names(test_case):
    """The controller grows after_command, clear_busy and the `command` argument in a parallel unit; until that
    is merged these stand-ins let this unit's tests run against the base. Real functions are never replaced."""
    def patch_missing(name, value):
        if not hasattr(controller, name):
            patcher = mock.patch.object(controller, name, value, create=True)
            patcher.start()
            test_case.addCleanup(patcher.stop)

    patch_missing('after_command', lambda ui, command, result, data, now_monotonic: ui)
    patch_missing('clear_busy', lambda ui: dataclasses.replace(ui, busy=None))
    if 'command' not in inspect.signature(controller.after_command_failure).parameters:
        original = controller.after_command_failure
        patcher = mock.patch.object(
            controller, 'after_command_failure',
            lambda ui, error_text, now_monotonic, kind=controller.FailureKind.REFUSED, command=None:
            original(ui, error_text, now_monotonic, kind))
        patcher.start()
        test_case.addCleanup(patcher.stop)


class Fixture(unittest.TestCase):
    def setUp(self):
        provide_missing_controller_names(self)
        self.reader = FakeReader()
        self.events = []
        self.send_result = None
        self.sent = []
        self.failure = None
        self.shown = []
        self.drawn = []
        self.draw_error = None
        self.layout = Layout(targets=(Target(FULL_SCREEN, STOP_ACTION),))
        self.clock = datetime(2026, 12, 10, 8, 30, 42, 123456, tzinfo=timezone.utc)
        self.monotonic = 100.0
        self.canvas = FakeCanvas()
        self.session = DisplaySession(
            reader=self.reader, send_command=self.send_command, show=self.shown.append, draw_screen=self.draw_screen,
            canvas=self.canvas, catalogs=load_catalogs(), now=lambda: self.clock, monotonic=lambda: self.monotonic,
            decoder=TouchDecoder(key_codes={ZONES_KEY_CODE: Key.ZONES, BACK_KEY_CODE: Key.BACK}),
            discard_pending_input=lambda: self.events.append('discard'),
        )

    def send_command(self, command):
        self.events.append('send')
        if self.failure is not None:
            raise self.failure
        self.sent.append(command)
        return self.send_result

    def draw_screen(self, canvas, data, ui, translator):
        if self.draw_error is not None:
            raise self.draw_error
        self.events.append('draw')
        self.drawn.append((data, ui, translator))
        return self.layout

    def tap(self):
        self.session.feed_touch(touch_down(CENTRE_RAW) + touch_up())


class RenderTest(Fixture):
    def test_first_render_draws_once_and_unchanged_state_does_not_draw_again(self):
        self.assertTrue(self.session.render_if_changed())
        self.assertFalse(self.session.render_if_changed())
        self.assertEqual(self.shown, ['frame'])

    def test_a_poll_returning_equal_data_causes_no_redraw(self):
        self.session.refresh()
        self.session.render_if_changed()
        self.monotonic += 1
        self.clock = self.clock.replace(second=59)
        self.session.tick()
        self.assertFalse(self.session.render_if_changed())

    def test_reader_gets_now_truncated_to_the_minute(self):
        self.session.refresh()
        self.assertEqual(self.reader.read_times, [datetime(2026, 12, 10, 8, 30, tzinfo=timezone.utc)])

    def test_tick_polls_only_when_the_poll_period_has_passed(self):
        self.session.tick()
        self.monotonic += POLL_SECONDS / 2
        self.session.tick()
        self.assertEqual(len(self.reader.read_times), 1)
        self.monotonic += POLL_SECONDS
        self.session.tick()
        self.assertEqual(len(self.reader.read_times), 2)

    def test_language_change_picks_the_other_translator(self):
        self.session.render_if_changed()
        self.reader.data = dataclasses.replace(self.reader.data, language='sk')
        self.session.refresh()
        self.session.render_if_changed()
        self.assertEqual([translator.language for _, _, translator in self.drawn], ['en', 'sk'])

    def test_unknown_language_still_draws(self):
        self.reader.data = dataclasses.replace(self.reader.data, language='xx')
        self.session.refresh()
        self.assertTrue(self.session.render_if_changed())


class FrameStatisticsTest(Fixture):
    def render_taking(self, draw_seconds, show_seconds):
        """Renders a changed frame whose drawing and showing take the given fake time."""
        self.draw_seconds, self.show_seconds = draw_seconds, show_seconds
        self.session._show = lambda image: setattr(self, 'monotonic', self.monotonic + show_seconds)
        self.session._draw_screen = self.slow_draw
        self.session._shown = None
        self.session.render_if_changed()

    def slow_draw(self, canvas, data, ui, translator):
        self.monotonic += self.draw_seconds
        return self.layout

    def test_figures_cover_the_frames_since_the_last_call(self):
        self.render_taking(0.25, 0.0625)
        self.render_taking(0.5, 0.125)
        self.assertEqual(self.session.take_frame_statistics(),
                         FrameStatistics(2, 0.375, 0.5, 0.09375, 0.125))

    def test_taking_the_figures_starts_the_count_again(self):
        self.render_taking(0.25, 0.0625)
        self.session.take_frame_statistics()
        self.assertEqual(self.session.take_frame_statistics(), FrameStatistics())
        self.render_taking(0.125, 0.0625)
        self.assertEqual(self.session.take_frame_statistics(), FrameStatistics(1, 0.125, 0.125, 0.0625, 0.0625))

    def test_a_failed_draw_is_no_frame(self):
        self.draw_error = RuntimeError('broken')
        with self.assertLogs('hosepipe.display', 'ERROR'):
            self.session.render_if_changed()
        self.assertEqual(self.session.take_frame_statistics().frames, 0)


class TouchTest(Fixture):
    def test_tap_sends_the_command_then_refreshes(self):
        self.session.refresh()
        self.session.render_if_changed()
        reads_before = len(self.reader.read_times)
        self.tap()
        self.assertEqual(self.sent, [Command(CommandKind.STOP)])
        self.assertEqual(len(self.reader.read_times), reads_before + 1)

    def test_failing_command_shows_the_failure_toast_and_stops_the_rest(self):
        self.session.refresh()
        self.session.render_if_changed()
        self.failure = ApiError('valves\nnot answering')
        self.session.feed_touch(touch_down(CENTRE_RAW) + touch_up())
        self.session.render_if_changed()
        ui = self.drawn[-1][1]
        self.assertEqual(self.sent, [])
        self.assertEqual(ui.toast.key, 'toast.failed')
        self.assertEqual(ui.toast.values, (('reason', 'valves not answering'),))

    def confirm_zone_name(self):
        keyboard = Keyboard(KeyboardPurpose.ZONE_NAME, 'Rose', KeyboardLayer.NUMBERS)
        self.reader.data = DeviceData(reachable=True, zones=(Zone(1, True, None, None),))
        self.session.refresh()
        self.session._ui = UiState(screen=Screen.ZONE, zone_id=1, keyboard=keyboard)
        self.session._apply_result(controller.act(self.session._ui, Action(ActionKind.KEY_OK),
                                                  self.session._data, self.monotonic))
        return keyboard

    def test_a_failed_name_save_brings_the_keyboard_back(self):
        self.failure = ApiUnavailableError('gone')
        keyboard = self.confirm_zone_name()
        self.assertEqual((self.session._ui.keyboard, self.session._ui.unsaved_keyboard), (keyboard, None))

    def test_a_sent_name_save_leaves_the_keyboard_closed(self):
        self.confirm_zone_name()
        self.assertEqual((self.session._ui.keyboard, self.session._ui.unsaved_keyboard), (None, None))
        self.assertEqual(len(self.sent), 1)

    def fail_two_commands_with(self, error):
        self.session.refresh()
        reads_before = len(self.reader.read_times)
        self.failure = error
        stop_then_skip = (Command(CommandKind.STOP), Command(CommandKind.SKIP_STEP))
        self.session._apply_result((UiState(), stop_then_skip))
        self.assertEqual(self.sent, [])  # the second command is not tried after the first failed
        self.assertEqual(len(self.reader.read_times), reads_before + 1)
        return self.session._ui.toast

    def test_every_other_failure_the_client_raises_shows_the_daemons_reason(self):
        for error in (ApiError('refused'), ValidationError('refused'), StoreError('refused')):
            with self.subTest(error=type(error).__name__):
                self.setUp()
                toast = self.fail_two_commands_with(error)
                self.assertEqual((toast.key, toast.values), ('toast.failed', (('reason', 'refused'),)))

    def test_a_dead_valve_daemon_and_a_busy_store_get_their_own_toasts(self):
        for error, key in ((ValveError('x'), 'toast.valvesDown'), (StoreBusyError('x'), 'toast.busy')):
            with self.subTest(error=type(error).__name__):
                self.setUp()
                self.assertEqual(self.fail_two_commands_with(error).key, key)

    def test_a_command_without_an_answer_says_the_outcome_is_unknown_and_still_refreshes(self):
        toast = self.fail_two_commands_with(ApiUnavailableError('timed out'))
        self.assertEqual((toast.key, toast.values), ('toast.unknown', ()))

    def test_losing_the_touch_device_mid_press_lets_go_of_the_button_and_drops_the_gesture(self):
        self.session.refresh()
        self.session.render_if_changed()
        self.session.feed_touch(touch_down(CENTRE_RAW))
        self.assertEqual(self.session._ui.pressed, STOP_ACTION)
        self.session.reset_touch()
        self.assertIsNone(self.session._ui.pressed)
        self.session.feed_touch(touch_up())  # a lift-up that arrives from nowhere must not tap
        self.assertEqual(self.sent, [])

    def test_a_programming_error_is_not_swallowed(self):
        self.session.refresh()
        self.failure = KeyError('bug')
        with self.assertRaises(KeyError):
            self.session._apply_result((UiState(), (Command(CommandKind.STOP),)))

    def test_press_and_release_show_feedback_frames_without_redrawing(self):
        self.layout = Layout(targets=(Target(FULL_SCREEN, HOME_ACTION),))
        self.session.refresh()
        self.session.render_if_changed()
        self.session.feed_touch(touch_down(CENTRE_RAW))
        self.assertTrue(self.session.render_if_changed())
        self.session.feed_touch(touch_up())
        self.assertTrue(self.session.render_if_changed())
        self.assertEqual(len(self.drawn), 1)
        self.assertEqual(self.shown, ['frame'] * 3)
        pixels = ('pixels of', FULL_SCREEN)
        self.assertEqual(self.canvas.calls, [
            ('copy', FULL_SCREEN),
            ('lighten', FULL_SCREEN, PRESS_FEEDBACK_RADIUS, theme.PRESSED_BRIGHTNESS),
            ('paste', FULL_SCREEN, pixels),
        ])

    def test_drag_in_a_scroll_area_updates_the_offset(self):
        area = ScrollArea('list', Rect(0, 0, theme.SCREEN_WIDTH, 100), content_height=1000)
        self.layout = Layout(scroll_areas=(area,))
        self.session.refresh()
        self.session.render_if_changed()
        self.session.feed_touch(touch_down(HIGH_RAW) + touch_move(HIGHER_RAW))
        self.assertTrue(self.session.render_if_changed())
        self.assertGreater(self.drawn[-1][1].scroll_offsets['list'], 0)

    def test_bezel_key_opens_its_screen(self):
        self.session.refresh()
        self.session.render_if_changed()
        self.session.feed_touch(raw_event(EV_KEY, ZONES_KEY_CODE, 1))
        self.assertTrue(self.session.render_if_changed())
        self.assertIs(self.drawn[-1][1].screen, Screen.ZONES)

    def test_the_applications_key_codes_navigate_and_a_release_does_nothing(self):
        session = DisplaySession(
            reader=self.reader, send_command=self.send_command, show=self.shown.append, draw_screen=self.draw_screen,
            canvas=self.canvas, catalogs=load_catalogs(), now=lambda: self.clock, monotonic=lambda: self.monotonic,
            decoder=TouchDecoder(key_codes=BEZEL_KEY_CODES))
        session.refresh()
        session.render_if_changed()
        zones_code = next(code for code, key in BEZEL_KEY_CODES.items() if key is Key.ZONES)
        session.feed_touch(raw_event(EV_KEY, zones_code, 0))
        self.assertFalse(session.render_if_changed())
        session.feed_touch(raw_event(EV_KEY, zones_code, 1))
        self.assertTrue(session.render_if_changed())
        self.assertIs(self.drawn[-1][1].screen, Screen.ZONES)


class PressFeedbackTest(Fixture):
    def setUp(self):
        super().setUp()
        self.session.refresh()

    def press(self):
        self.session.feed_touch(touch_down(CENTRE_RAW))
        return self.session.render_if_changed()

    def test_only_the_topmost_target_with_the_pressed_action_is_lightened(self):
        top, bottom = Rect(0, 0, 100, 100), Rect(0, 150, 100, 100)
        self.layout = Layout(targets=(Target(top, HOME_ACTION), Target(Rect(200, 0, 50, 50), ZONES_ACTION),
                                      Target(bottom, HOME_ACTION), Target(FULL_SCREEN, HOME_ACTION)))
        self.session.render_if_changed()
        self.press()
        lightened = [call[1] for call in self.canvas.calls if call[0] == 'lighten']
        self.assertEqual(lightened, [FULL_SCREEN])  # the last target is the one on top

    def test_release_pastes_back_what_the_press_covered(self):
        inner = Rect(10, 10, 20, 20)
        self.layout = Layout(targets=(Target(FULL_SCREEN, HOME_ACTION), Target(inner, HOME_ACTION)))
        self.session.render_if_changed()
        self.press()
        self.session.feed_touch(touch_up())
        self.session.render_if_changed()
        pasted = [call[1] for call in self.canvas.calls if call[0] == 'paste']
        self.assertEqual(pasted, [inner])

    def test_a_press_on_a_surface_that_swallows_taps_shows_nothing_and_does_not_redraw(self):
        nothing = Action(ActionKind.NOTHING)
        self.layout = Layout(targets=(Target(FULL_SCREEN, nothing),))
        self.session.render_if_changed()
        self.assertFalse(self.press())
        self.session.feed_touch(touch_up())
        self.assertFalse(self.session.render_if_changed())
        self.assertEqual(len(self.drawn), 1)
        self.assertEqual(self.canvas.calls, [])
        self.assertEqual(len(self.shown), 1)

    def test_a_release_that_changes_the_screen_redraws_once(self):
        self.layout = Layout(targets=(Target(FULL_SCREEN, ZONES_ACTION),))
        self.session.render_if_changed()
        self.press()
        self.session.feed_touch(touch_up())
        self.assertTrue(self.session.render_if_changed())
        self.assertEqual(len(self.drawn), 2)
        self.assertIs(self.drawn[-1][1].screen, Screen.ZONES)
        self.assertIsNone(self.drawn[-1][1].pressed)
        self.assertFalse(any(call[0] == 'paste' for call in self.canvas.calls))

    def test_a_press_matching_no_target_of_the_last_layout_redraws(self):
        self.session.render_if_changed()
        self.session._ui = dataclasses.replace(self.session._ui, pressed=ZONES_ACTION)
        self.assertTrue(self.session.render_if_changed())
        self.assertEqual(self.drawn[-1][1].pressed, ZONES_ACTION)
        self.assertEqual(self.canvas.calls, [])

    def test_a_press_drawn_in_full_is_released_in_full(self):
        self.layout = Layout(targets=(Target(FULL_SCREEN, HOME_ACTION),))
        self.session.render_if_changed()
        self.session.feed_touch(touch_down(CENTRE_RAW))
        self.reader.data = dataclasses.replace(self.reader.data, language='sk')
        self.session.refresh()
        self.session.render_if_changed()  # the press arrived together with new data
        self.session.feed_touch(touch_up())
        self.assertTrue(self.session.render_if_changed())
        self.assertEqual([ui.pressed for _, ui, _ in self.drawn], [None, HOME_ACTION, None])
        self.assertEqual(self.canvas.calls, [])

    def test_feedback_frames_are_counted_apart_from_full_frames(self):
        self.layout = Layout(targets=(Target(FULL_SCREEN, HOME_ACTION),))
        self.session.render_if_changed()
        self.monotonic += 1
        self.session._show = lambda image: setattr(self, 'monotonic', self.monotonic + 0.25)
        self.press()
        self.session.feed_touch(touch_up())
        self.session.render_if_changed()
        statistics = self.session.take_frame_statistics()
        self.assertEqual((statistics.frames, statistics.feedback_frames), (1, 2))
        self.assertEqual((statistics.mean_feedback_seconds, statistics.max_feedback_seconds), (0.25, 0.25))


@needs_pillow_and_fonts
class PressFeedbackPixelTest(Fixture):
    """With the real canvas and real widgets: the frame after press and release is the frame before the press."""

    BUTTON = Rect(140, 106, 200, 60)  # around the middle of the screen, where CENTRE_RAW lands

    def setUp(self):
        super().setUp()
        self.frames = []
        self.session = DisplaySession(
            reader=self.reader, send_command=self.send_command, show=lambda image: self.frames.append(image.tobytes()),
            draw_screen=self.draw_button, canvas=Canvas(font_directory=FONT_DIRECTORY), catalogs=load_catalogs(),
            now=lambda: self.clock, monotonic=lambda: self.monotonic)
        self.session.refresh()

    def draw_button(self, canvas, data, ui, translator):
        self.drawn.append(ui)
        chrome.begin_frame(canvas)
        target = widgets.button(canvas, self.BUTTON, 'Home', HOME_ACTION, ui.pressed, widgets.ButtonStyle.STOP,
                                icon='home')
        return Layout(targets=(target,))

    def test_press_then_release_restores_the_frame_exactly_with_one_draw(self):
        self.session.render_if_changed()
        self.session.feed_touch(touch_down(CENTRE_RAW))
        self.assertTrue(self.session.render_if_changed())
        self.session.feed_touch(touch_up())
        self.assertTrue(self.session.render_if_changed())
        before, pressed, after = self.frames
        self.assertNotEqual(pressed, before)
        self.assertEqual(after, before)
        self.assertEqual(len(self.drawn), 1)


@needs_pillow_and_fonts
class SprayTest(Fixture):
    """The session paints the spray over a finished frame and keeps only its rectangles moving."""

    SPRAY = Rect(20, 30, 40, 30)
    OUTSIDE = (200, 100)
    STEP = PERIOD_SECONDS / PHASES

    def setUp(self):
        super().setUp()
        self.regions = []
        self.region_error = None
        self.pixels = Image.new('RGB', (theme.SCREEN_WIDTH, theme.SCREEN_HEIGHT), theme.CARD)
        self.pixel_canvas = mock.Mock(image=self.pixels)
        self.pixel_canvas.copy_region.side_effect = lambda rect: self.pixels.crop(
            (rect.x, rect.y, rect.right, rect.bottom))
        self.pixel_canvas.paste_region.side_effect = lambda rect, region: self.pixels.paste(region, (rect.x, rect.y))
        self.session = DisplaySession(
            reader=self.reader, send_command=self.send_command, show=lambda image: self.shown.append(image.copy()),
            show_region=self.show_region, draw_screen=self.draw_screen, canvas=self.pixel_canvas,
            catalogs=load_catalogs(), now=lambda: self.clock, monotonic=lambda: self.monotonic)
        self.layout = Layout(sprays=(self.SPRAY,))
        self.session.refresh()

    def show_region(self, region, left, top):
        if self.region_error is not None:
            raise self.region_error
        self.regions.append((region.copy(), left, top))

    def region_of(self, image, rect=SPRAY):
        return image.crop((rect.x, rect.y, rect.right, rect.bottom))

    def expected_region(self, phase):
        background = Image.new('RGB', (self.SPRAY.width, self.SPRAY.height), theme.CARD)
        overlay = spray_overlay(self.SPRAY.width, self.SPRAY.height, phase)
        background.paste(overlay, (0, 0), overlay)
        return background

    def test_the_frame_is_shown_with_the_spray_over_it(self):
        self.session.render_if_changed()
        frame = self.shown[0]
        self.assertEqual(self.region_of(frame).tobytes(), self.expected_region(0).tobytes())
        self.assertNotEqual(self.region_of(frame).tobytes(),
                            Image.new('RGB', (self.SPRAY.width, self.SPRAY.height), theme.CARD).tobytes())
        self.assertEqual(frame.getpixel(self.OUTSIDE), theme.CARD)

    def test_a_new_phase_rewrites_only_the_spray_rectangle(self):
        self.session.render_if_changed()
        self.monotonic += self.STEP
        self.assertFalse(self.session.render_if_changed())
        region, left, top = self.regions[0]
        self.assertEqual((left, top, len(self.regions)), (self.SPRAY.x, self.SPRAY.y, 1))
        self.assertEqual(region.tobytes(), self.expected_region(1).tobytes())
        self.assertEqual(len(self.shown), 1)  # no full frame

    def test_the_canvas_follows_the_screen(self):
        self.session.render_if_changed()
        self.monotonic += self.STEP
        self.session.render_if_changed()
        self.assertEqual(self.region_of(self.pixels).tobytes(), self.expected_region(1).tobytes())

    def test_an_unchanged_phase_writes_nothing(self):
        self.session.render_if_changed()
        self.monotonic += self.STEP / 2
        self.session.render_if_changed()
        self.assertEqual(self.regions, [])

    def test_the_update_does_not_draw_the_screen(self):
        self.session.render_if_changed()
        drawn = len(self.drawn)
        self.monotonic += self.STEP
        self.session.render_if_changed()
        self.assertEqual((len(self.drawn), len(self.regions)), (drawn, 1))

    def test_without_sprays_nothing_is_copied_or_written(self):
        self.layout = Layout()
        self.session.render_if_changed()
        self.monotonic += 5
        self.session.render_if_changed()
        self.assertEqual(self.regions, [])
        self.pixel_canvas.copy_region.assert_not_called()

    def test_a_full_redraw_takes_the_background_again(self):
        self.session.render_if_changed()
        self.monotonic += self.STEP
        self.session.render_if_changed()
        self.pixels.paste(theme.TEXT, (0, 0, theme.SCREEN_WIDTH, theme.SCREEN_HEIGHT))  # the new frame's pixels
        self.reader.data = dataclasses.replace(self.reader.data, language='sk')
        self.session.refresh()
        self.session.render_if_changed()
        self.monotonic += self.STEP
        self.session.render_if_changed()
        background = Image.new('RGB', (self.SPRAY.width, self.SPRAY.height), theme.TEXT)
        overlay = spray_overlay(self.SPRAY.width, self.SPRAY.height, 2)
        background.paste(overlay, (0, 0), overlay)
        self.assertEqual(self.regions[-1][0].tobytes(), background.tobytes())

    def test_a_frame_without_sprays_ends_the_animation(self):
        self.session.render_if_changed()
        self.layout = Layout()
        self.reader.data = dataclasses.replace(self.reader.data, language='sk')
        self.session.refresh()
        self.session.render_if_changed()
        self.monotonic += self.STEP
        self.session.render_if_changed()
        self.assertEqual(self.regions, [])

    def test_a_failing_region_write_is_logged_once_and_does_not_stop_the_loop(self):
        self.region_error = OSError('no space')
        self.session.render_if_changed()
        with self.assertLogs('hosepipe.display', level='ERROR') as logs:
            for _ in range(3):
                self.monotonic += self.STEP
                self.session.render_if_changed()
        self.assertEqual(len(logs.records), 1)
        self.region_error = None
        self.monotonic += self.STEP
        self.session.render_if_changed()
        self.assertEqual(len(self.regions), 1)

    def test_region_writes_do_not_count_as_frames(self):
        self.session.render_if_changed()
        self.monotonic += self.STEP
        self.session.render_if_changed()
        self.assertEqual(self.session.take_frame_statistics().frames, 1)


class DrawFailureTest(Fixture):
    def test_failing_draw_is_logged_once_not_retried_and_leaves_no_targets(self):
        self.session.refresh()
        self.session.render_if_changed()  # a frame with a target is shown
        self.reader.data = dataclasses.replace(self.reader.data, language='sk')
        self.session.refresh()
        self.draw_error = RuntimeError('broken screen')
        with self.assertLogs('hosepipe.display', level='ERROR') as logs:
            self.assertFalse(self.session.render_if_changed())
        self.assertEqual(len(logs.records), 1)
        self.assertIsNotNone(logs.records[0].exc_info)
        self.assertFalse(self.session.render_if_changed())  # not retried
        self.tap()
        self.assertEqual(self.sent, [])  # no stale target

    def distinct_states(self, count):
        for minutes in range(count):
            self.reader.data = dataclasses.replace(self.reader.data, now=self.reader.data.now.replace(minute=minutes))
            self.session.refresh()
            self.session.render_if_changed()

    def test_the_same_failure_on_every_new_state_is_logged_once(self):
        self.draw_error = RuntimeError('broken screen')
        with self.assertLogs('hosepipe.display', level='ERROR') as logs:
            self.distinct_states(5)
        self.assertEqual(len(logs.records), 1)

    def test_a_different_failure_text_is_logged_again(self):
        self.draw_error = RuntimeError('broken screen')
        with self.assertLogs('hosepipe.display', level='ERROR') as logs:
            self.distinct_states(2)
            self.draw_error = RuntimeError('another break')
            self.reader.data = dataclasses.replace(self.reader.data, language='sk')
            self.session.refresh()
            self.session.render_if_changed()
        self.assertEqual(len(logs.records), 2)

    def test_a_failure_after_a_successful_draw_is_logged_again(self):
        self.draw_error = RuntimeError('broken screen')
        with self.assertLogs('hosepipe.display', level='ERROR') as logs:
            self.distinct_states(2)
            self.draw_error = None
            self.reader.data = dataclasses.replace(self.reader.data, language='sk')
            self.session.refresh()
            self.assertTrue(self.session.render_if_changed())
            self.draw_error = RuntimeError('broken screen')
            self.reader.data = dataclasses.replace(self.reader.data, language='cs')
            self.session.refresh()
            self.session.render_if_changed()
        self.assertEqual(len(logs.records), 2)

    def test_a_later_state_change_draws_again(self):
        self.draw_error = RuntimeError('broken screen')
        with self.assertLogs('hosepipe.display', level='ERROR'):
            self.session.render_if_changed()
        self.draw_error = None
        self.reader.data = dataclasses.replace(self.reader.data, language='sk')
        self.session.refresh()
        self.assertTrue(self.session.render_if_changed())


if __name__ == '__main__':
    unittest.main()


@needs_pillow_and_fonts
class DeleteDialogPressTest(Fixture):
    """The real delete dialog: its backdrop shares the Cancel action with the Cancel button."""

    def setUp(self):
        super().setUp()
        self.frames = []
        self.draws = 0
        self.canvas = Canvas(font_directory=FONT_DIRECTORY)
        self.session = DisplaySession(
            reader=self.reader, send_command=self.send_command, show=lambda image: self.frames.append(image.copy()),
            draw_screen=self.draw_dialog, canvas=self.canvas, catalogs=load_catalogs(),
            now=lambda: self.clock, monotonic=lambda: self.monotonic)
        self.session.refresh()
        self.dialog_targets = None

    def draw_dialog(self, canvas, data, ui, translator):
        self.draws += 1
        chrome.begin_frame(canvas)
        targets = chrome.delete_dialog(canvas, 'Morning', ui.pressed, translator)
        self.dialog_targets = targets
        return Layout(targets=targets)

    def press_at(self, point):
        # The raw coordinates of the pixel's middle, by the default calibration.
        raw_x = RAW_X_LEFT + (point[0] + 0.5) * (RAW_X_RIGHT - RAW_X_LEFT) / theme.SCREEN_WIDTH
        raw_y = RAW_Y_TOP + (point[1] + 0.5) * (RAW_Y_BOTTOM - RAW_Y_TOP) / theme.SCREEN_HEIGHT
        self.session.feed_touch(touch_down((round(raw_x), round(raw_y))))

    @staticmethod
    def changed_box(before, after):
        return ImageChops.difference(before.convert('RGB'), after.convert('RGB')).getbbox()

    def test_cancel_press_lightens_only_the_button(self):
        self.session.render_if_changed()
        cancel = self.dialog_targets[2].rect
        self.press_at((cancel.x + cancel.width // 2, cancel.y + cancel.height // 2))
        self.session.render_if_changed()
        before, pressed = self.frames
        box = self.changed_box(before, pressed)
        self.assertIsNotNone(box)
        left, top, right, bottom = box
        self.assertTrue(cancel.x <= left and cancel.y <= top and right <= cancel.x + cancel.width
                        and bottom <= cancel.y + cancel.height, (box, cancel))
        self.assertEqual(self.draws, 1)

    def test_sheet_press_changes_no_pixel_and_draws_nothing(self):
        self.session.render_if_changed()
        sheet = self.dialog_targets[1].rect
        self.press_at((sheet.x + 5, sheet.y + 5))
        self.assertFalse(self.session.render_if_changed())
        self.assertEqual(len(self.frames), 1)
        self.assertEqual(self.draws, 1)

    def test_release_restores_the_frame_exactly(self):
        self.session.render_if_changed()
        cancel = self.dialog_targets[2].rect
        self.press_at((cancel.x + 5, cancel.y + 5))
        self.session.render_if_changed()
        self.session.feed_touch(touch_up())
        self.session.render_if_changed()
        self.assertEqual(self.frames[-1].tobytes(), self.frames[0].tobytes())


@needs_pillow_and_fonts
class PressThenRedrawTest(PressFeedbackPixelTest):
    def test_a_full_redraw_between_press_and_release_leaves_no_stale_pixels(self):
        self.session.render_if_changed()
        self.session.feed_touch(touch_down(CENTRE_RAW))
        self.session.render_if_changed()  # lightened in place
        self.reader.data = dataclasses.replace(self.reader.data, language='sk')
        self.session.refresh()
        self.assertTrue(self.session.render_if_changed())  # a data change: full redraw, still pressed
        self.session.feed_touch(touch_up())
        self.assertTrue(self.session.render_if_changed())
        fresh = Canvas(font_directory=FONT_DIRECTORY)
        self.draw_button(fresh, self.reader.data, UiState(), None)
        self.assertEqual(self.frames[-1], fresh.image.tobytes())


SCAN = Command(CommandKind.SCAN_WIFI)
CONNECT = Command(CommandKind.CONNECT_WIFI, ssid='Home', passphrase='hunter2-secret')
SET_CLOCK = Command(CommandKind.SET_CLOCK, epoch_seconds=1800000000)
NETWORKS = (WifiNetwork('Home', -50, True, False),)


class HelperCommandTest(Fixture):
    def setUp(self):
        super().setUp()
        self.after_command_calls = []
        self.failures = []
        self.busy_cleared = 0
        self.invalidated = 0
        self.reader.invalidate_helper = self.invalidate_helper
        self.patch_controller('after_command', self.after_command)
        self.patch_controller('after_command_failure', self.after_command_failure)
        self.patch_controller('clear_busy', self.clear_busy)
        kinds = {name: name for name in ('REFUSED', 'VALVES_DOWN', 'BUSY', 'UNKNOWN') + NEW_FAILURE_KIND_NAMES}
        self.patch_controller('FailureKind', enum.Enum('FailureKind', kinds))

    def patch_controller(self, name, value):
        patcher = mock.patch.object(controller, name, value, create=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def invalidate_helper(self):
        self.invalidated += 1

    def after_command(self, ui, command, result, data, now_monotonic):
        self.after_command_calls.append((command, result))
        return ui

    def after_command_failure(self, ui, error_text, now_monotonic, kind=None, command=None):
        self.failures.append((error_text, kind.name, command))
        return ui

    def clear_busy(self, ui):
        self.busy_cleared += 1
        return dataclasses.replace(ui, busy=None)

    def apply(self, *commands, busy=None):
        self.session.refresh()
        self.session._apply_result((UiState(busy=busy), tuple(commands)))

    def test_after_command_gets_each_sent_command_with_its_result(self):
        self.send_result = NETWORKS
        self.apply(Command(CommandKind.STOP), SCAN)
        self.assertEqual(self.after_command_calls, [(Command(CommandKind.STOP), NETWORKS), (SCAN, NETWORKS)])

    def test_a_slow_command_is_drawn_before_it_is_sent_and_pending_input_dropped_after(self):
        self.apply(CONNECT, busy=Busy.CONNECTING)
        self.assertEqual(self.events, ['draw', 'send', 'discard'])
        self.assertIs(self.drawn[0][1].busy, Busy.CONNECTING)

    def test_a_fast_command_is_sent_without_drawing_first_and_keeps_the_input(self):
        self.apply(Command(CommandKind.STOP))
        self.assertEqual(self.events, ['send'])

    def test_dropping_the_input_also_lets_go_of_a_pressed_button(self):
        self.session.refresh()
        self.session.render_if_changed()
        self.session.feed_touch(touch_down(CENTRE_RAW))
        self.session._apply_result((self.session._ui, (SCAN,)))
        self.assertIsNone(self.session._ui.pressed)

    def test_every_helper_error_kind_maps_to_its_failure_kind(self):
        cases = ((ErrorKind.WRONG_PASSPHRASE, 'WRONG_PASSPHRASE'), (ErrorKind.NOT_FOUND, 'NETWORK_NOT_FOUND'),
                 (ErrorKind.TIMEOUT, 'HELPER_TIMEOUT'), (ErrorKind.SYNCHRONISED, 'CLOCK_SYNCHRONISED'),
                 (ErrorKind.UNAVAILABLE, 'HELPER_UNAVAILABLE'), (ErrorKind.INVALID, 'REFUSED'),
                 (ErrorKind.FAILED, 'REFUSED'), (ErrorKind.INTERNAL, 'REFUSED'), (ErrorKind.BUSY, 'BUSY'))
        for error_kind, expected in cases:
            with self.subTest(error_kind):
                self.failures.clear()
                self.failure = SystemHelperError(error_kind, 'one\nline')
                self.apply(CONNECT, SET_CLOCK)
                self.assertEqual(self.failures, [('one line', expected, CONNECT)])

    def test_an_unreachable_helper_is_unavailable(self):
        self.failure = SystemHelperUnavailableError('no socket')
        self.apply(SCAN)
        self.assertEqual(self.failures, [('no socket', 'HELPER_UNAVAILABLE', SCAN)])

    def test_the_passphrase_reaches_no_log_and_no_error_text(self):
        self.failure = SystemHelperError(ErrorKind.WRONG_PASSPHRASE, 'wrong passphrase')
        with self.assertLogs('hosepipe', 'DEBUG') as logged:
            logging.getLogger('hosepipe.display').debug('start')
            self.apply(CONNECT, busy=Busy.CONNECTING)
        everything = repr(self.failures) + repr(self.after_command_calls) + ' '.join(logged.output)
        self.assertNotIn('hunter2-secret', everything)

    def test_busy_is_cleared_after_a_failure_that_left_it_set(self):
        self.failure = SystemHelperError(ErrorKind.FAILED, 'x')
        self.apply(CONNECT, busy=Busy.CONNECTING)
        self.assertIsNone(self.session._ui.busy)

    def test_busy_is_cleared_when_an_unhandled_exception_propagates(self):
        self.failure = KeyError('bug')
        with self.assertRaises(KeyError):
            self.apply(CONNECT, busy=Busy.CONNECTING)
        self.assertIsNone(self.session._ui.busy)
        self.assertEqual(self.busy_cleared, 1)

    def test_busy_is_left_alone_when_none_is_set(self):
        self.apply(Command(CommandKind.STOP))
        self.assertEqual(self.busy_cleared, 0)

    def test_the_reader_is_told_to_poll_the_helper_after_a_helper_command_only(self):
        self.apply(Command(CommandKind.STOP))
        self.assertEqual(self.invalidated, 0)
        self.apply(SET_CLOCK)
        self.assertEqual(self.invalidated, 1)
