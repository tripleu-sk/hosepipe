"""The display process: `python3 -m hosepipe.display.app`.

Wires the real framebuffer, touch panel, irrigation API, clock and signals around a DisplaySession. Pillow is
imported only inside `main`, so the parts that need no drawing can be imported and tested without it.
"""
from __future__ import annotations

import logging
import os
import select
import signal
import sys
import threading
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timezone

from hosepipe import api_protocol, system_protocol, update_status
from hosepipe.api_client import ApiClient
from hosepipe.display import touch_input
from hosepipe.display.data import DeviceReader
from hosepipe.display.input_events import BEZEL_KEY_CODES
from hosepipe.display.session import DisplaySession, FrameStatistics, UpdateRequestError
from hosepipe.display.theme import SCREEN_HEIGHT, SCREEN_WIDTH
from hosepipe.display.ui import Command, CommandKind
from hosepipe.i18n import load_catalogs
from hosepipe.system_client import SystemClient
from hosepipe.systemd_notify import notify_systemd

FRAMEBUFFER_ENVIRONMENT_VARIABLE = 'HOSEPIPE_FRAMEBUFFER'
API_SOCKET_ENVIRONMENT_VARIABLE = 'HOSEPIPE_API_SOCKET'
SYSTEM_SOCKET_ENVIRONMENT_VARIABLE = 'HOSEPIPE_SYSTEM_SOCKET'
DEFAULT_FRAMEBUFFER = '/dev/fb0'
# The daemon's worst case for one command is 2 s of valve client plus 2 s of database wait on one serving thread, so a
# command waits longer than that, or a slow success would look like a failure and be tapped again. Reads are polled
# twice a second and keep a short timeout: a hung daemon must not freeze the screen for long.
READ_TIMEOUT_SECONDS = 2.0
COMMAND_TIMEOUT_SECONDS = 6.0
LOOP_SECONDS = 0.1
# Systemd's watchdog is 30 s; a ping opens a new datagram socket, so it is sent about once a second, not every turn.
WATCHDOG_PING_SECONDS = 1.0
TOUCH_RESCAN_SECONDS = 2.0
NO_SCREEN_EXIT_CODE = 1
FONTS_MISSING_EXIT_CODE = 1
FRAME_STATISTICS_SECONDS = 60.0
MILLISECONDS_PER_SECOND = 1000

_LOG = logging.getLogger('hosepipe.display')


def api_socket_path(environment: Mapping[str, str]) -> str:
    return environment.get(API_SOCKET_ENVIRONMENT_VARIABLE, api_protocol.SOCKET_PATH)


def system_socket_path(environment: Mapping[str, str]) -> str:
    return environment.get(SYSTEM_SOCKET_ENVIRONMENT_VARIABLE, system_protocol.SOCKET_PATH)


def create_apply_request() -> None:
    """Asks the root update service to install the staged update: the request file's existence is the request.
    Created if missing, left alone if a request is already waiting; never followed through a symlink."""
    try:
        update_status.create_apply_request(update_status.APPLY_REQUEST_FILE)
    except OSError as error:
        _LOG.error('cannot create the update request %s: %s', update_status.APPLY_REQUEST_FILE, error)
        raise UpdateRequestError(f'cannot request the update: {error.strerror or error}') from error


def send_command(api: ApiClient, system: SystemClient, command: Command,
                 request_update: Callable[[], None] = create_apply_request) -> object:
    """Passes one command of the controller to the irrigation daemon or, for Wi-Fi, the clock and Home Assistant,
    to the system helper, or, for an update, to the root update service through its request file; returns the networks found for a scan, the stored Home Assistant settings for a load and
    None otherwise. Raises one of session.COMMAND_FAILURES when it is refused or cannot be carried out (ApiError,
    ValidationError, ValveError, StoreError, SystemHelperError)."""
    if command.kind is CommandKind.SCAN_WIFI:
        return tuple(system.wifi_scan())
    if command.kind is CommandKind.CONNECT_WIFI:
        system.wifi_connect(command.ssid, command.passphrase)
    elif command.kind is CommandKind.FORGET_WIFI:
        system.wifi_forget()
    elif command.kind is CommandKind.SET_CLOCK:
        system.set_clock(command.epoch_seconds)
    elif command.kind is CommandKind.LOAD_HOME_ASSISTANT:
        return system.mqtt_settings()
    elif command.kind is CommandKind.SAVE_HOME_ASSISTANT:
        save = command.mqtt
        system.save_mqtt(save.enabled, save.broker_url, save.username, save.password, save.pin_certificate,
                         save.certificate_fingerprint)
    elif command.kind is CommandKind.APPLY_UPDATE:
        request_update()
    elif command.kind is CommandKind.START_ZONE:
        api.start_zone(command.zone_id, command.seconds)
    elif command.kind is CommandKind.STOP:
        api.stop()
    elif command.kind is CommandKind.SKIP_STEP:
        api.skip_step()
    elif command.kind is CommandKind.EXTEND:
        api.extend(command.seconds)
    elif command.kind is CommandKind.SAVE_ZONE:
        api.save_zone(command.zone)
    elif command.kind is CommandKind.SAVE_PROGRAM:
        api.save_program(command.program)
    elif command.kind is CommandKind.DELETE_PROGRAM:
        api.delete_program(command.program_id)
    elif command.kind is CommandKind.RUN_PROGRAM:
        api.run_program(command.program_id)
    elif command.kind is CommandKind.SAVE_SETTINGS:
        api.save_settings(**dict(command.settings))
    else:
        raise ValueError(f'unknown command kind: {command.kind}')
    return None


class TouchDevice:
    """The touch panel that may not exist yet when the display starts, and may vanish later.

    While none is open it looks for one every `rescan_seconds`; a failed read closes it and the search starts
    again. Each change (found, lost) is logged once, never each attempt. All device access is injected.
    """

    def __init__(self, *, find_path: Callable[[], str], open_device: Callable[[str], int],
                 read_device: Callable[[int], bytes], close_device: Callable[[int], None],
                 monotonic: Callable[[], float], rescan_seconds: float = TOUCH_RESCAN_SECONDS) -> None:
        self._find_path = find_path
        self._open_device = open_device
        self._read_device = read_device
        self._close_device = close_device
        self._monotonic = monotonic
        self._rescan_seconds = rescan_seconds
        self._file_descriptor: int | None = None
        self._next_search_at = 0.0
        self._absence_logged = False

    @property
    def file_descriptor(self) -> int | None:
        return self._file_descriptor

    def open_if_due(self) -> None:
        if self._file_descriptor is not None or self._monotonic() < self._next_search_at:
            return
        self._next_search_at = self._monotonic() + self._rescan_seconds
        try:
            path = self._find_path()
            self._file_descriptor = self._open_device(path)
        except (LookupError, OSError) as error:
            if not self._absence_logged:
                self._absence_logged = True
                _LOG.warning('no touch device yet, looking again every %.0f s: %s', self._rescan_seconds, error)
            return
        self._absence_logged = False
        _LOG.info('touch device found: %s', path)

    def read(self) -> bytes:
        """The bytes waiting on the device; b'' when none or when the device was lost (it is closed then)."""
        if self._file_descriptor is None:
            return b''
        try:
            return self._read_device(self._file_descriptor)
        except OSError as error:
            _LOG.warning('touch device lost: %s', error)
            self.close()
            self._absence_logged = True  # the loss is logged; the first failed search needs no second line
            return b''

    def close(self) -> None:
        if self._file_descriptor is None:
            return
        file_descriptor, self._file_descriptor = self._file_descriptor, None
        try:
            self._close_device(file_descriptor)
        except OSError as error:
            _LOG.warning('closing the touch device failed: %s', error)


def _ping_systemd(message: str) -> None:
    try:
        notify_systemd(message)
    except OSError as error:
        # A failed ping only risks a restart by systemd; the screen is more useful than a dead process.
        _LOG.warning('cannot send %s to systemd: %s', message, error)


def _wait_and_read(touch: TouchDevice, stop_event: threading.Event) -> bytes:
    file_descriptor = touch.file_descriptor
    if file_descriptor is None:
        stop_event.wait(LOOP_SECONDS)
        return b''
    readable, _, _ = select.select([file_descriptor], [], [], LOOP_SECONDS)
    return touch.read() if readable else b''


class FrameStatisticsReporter:
    """Logs what the frames cost once per period, so the cost is known on the simulator and on the board."""

    def __init__(self, take_statistics: Callable[[], FrameStatistics], monotonic: Callable[[], float],
                 period_seconds: float = FRAME_STATISTICS_SECONDS) -> None:
        self._take_statistics = take_statistics
        self._monotonic = monotonic
        self._period_seconds = period_seconds
        self._next_report_at = monotonic() + period_seconds

    def report_if_due(self) -> None:
        if self._monotonic() < self._next_report_at:
            return
        self._next_report_at = self._monotonic() + self._period_seconds
        statistics = self._take_statistics()
        if statistics.frames == 0 and statistics.feedback_frames == 0:
            return
        _LOG.info('frames: %d, draw mean %.0f ms max %.0f ms, show mean %.0f ms max %.0f ms; '
                  'press feedback frames: %d, mean %.0f ms max %.0f ms', statistics.frames,
                  statistics.mean_draw_seconds * MILLISECONDS_PER_SECOND,
                  statistics.max_draw_seconds * MILLISECONDS_PER_SECOND,
                  statistics.mean_show_seconds * MILLISECONDS_PER_SECOND,
                  statistics.max_show_seconds * MILLISECONDS_PER_SECOND,
                  statistics.feedback_frames,
                  statistics.mean_feedback_seconds * MILLISECONDS_PER_SECOND,
                  statistics.max_feedback_seconds * MILLISECONDS_PER_SECOND)


def run_loop(session: DisplaySession, touch: TouchDevice, stop_event: threading.Event,
             blank_screen: Callable[[], None], notify: Callable[[str], None] = _ping_systemd,
             monotonic: Callable[[], float] = time.monotonic) -> None:
    """Runs until `stop_event` is set, then blanks the screen. READY=1 goes out once, after the first frame was shown:
    the unit counts as started only when there is something on the screen."""
    ready_announced = False
    next_watchdog_ping_at = monotonic()
    reporter = FrameStatisticsReporter(session.take_frame_statistics, monotonic)
    try:
        while not stop_event.is_set():
            touch.open_if_due()
            had_device = touch.file_descriptor is not None
            chunk = _wait_and_read(touch, stop_event)
            if had_device and touch.file_descriptor is None:
                session.reset_touch()  # the read lost the device: a press in progress will never be released
            if chunk:
                session.feed_touch(chunk)
            session.tick()
            session.render_if_changed()
            reporter.report_if_due()
            if not ready_announced and session.has_shown_frame:
                notify('READY=1')
                ready_announced = True
            if monotonic() >= next_watchdog_ping_at:
                notify('WATCHDOG=1')
                next_watchdog_ping_at = monotonic() + WATCHDOG_PING_SECONDS
    finally:
        # A frozen status on a dark panel looks alive: leave it black.
        blank_screen()


def main() -> int:
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(name)s: %(message)s')
    # Pillow-dependent modules are imported here, so the rest of this file loads without Pillow.
    from PIL import Image
    from hosepipe.display.canvas import Canvas, FontsMissingError
    from hosepipe.display.framebuffer import Framebuffer
    from hosepipe.display.screens import draw_screen

    canvas = Canvas()
    try:
        canvas.require_fonts()
    except FontsMissingError as error:
        # Without fonts no frame can be drawn, the unit would never reach READY and systemd would kill it every 90 s.
        _LOG.error('%s', error)
        return FONTS_MISSING_EXIT_CODE
    framebuffer_path = os.environ.get(FRAMEBUFFER_ENVIRONMENT_VARIABLE, DEFAULT_FRAMEBUFFER)
    try:
        framebuffer = Framebuffer(framebuffer_path)
    except OSError as error:
        # Without a screen there is nothing to do; systemd restarts the unit and the screen may be there by then.
        _LOG.error('cannot open the framebuffer %s: %s', framebuffer_path, error)
        return NO_SCREEN_EXIT_CODE
    stop_event = threading.Event()
    for signal_number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signal_number, lambda _number, _frame: stop_event.set())
    reading_api = ApiClient(api_socket_path(os.environ), READ_TIMEOUT_SECONDS)
    commanding_api = ApiClient(api_socket_path(os.environ), COMMAND_TIMEOUT_SECONDS)
    # Created without connecting: the helper may start after the display, and each call connects by itself.
    system = SystemClient(system_socket_path(os.environ))
    touch = TouchDevice(find_path=touch_input.find_touch_device, open_device=touch_input.open_nonblocking,
                        read_device=touch_input.read_available, close_device=os.close, monotonic=time.monotonic)
    session = DisplaySession(
        reader=DeviceReader(reading_api, system, time.monotonic),
        send_command=lambda command: send_command(commanding_api, system, command),
        show=framebuffer.show, show_region=framebuffer.show_region, draw_screen=draw_screen, canvas=canvas,
        catalogs=load_catalogs(),
        now=lambda: datetime.now(timezone.utc), monotonic=time.monotonic,
        decoder=touch_input.TouchDecoder(key_zones=touch_input.BEZEL_KEY_ZONES, key_codes=BEZEL_KEY_CODES),
        discard_pending_input=touch.read,
    )
    def blank_screen() -> None:
        try:
            framebuffer.show(Image.new('RGB', (SCREEN_WIDTH, SCREEN_HEIGHT)))
        except OSError as error:
            _LOG.warning('cannot blank the screen: %s', error)

    # The boot progress bar may still draw on the screen: it stops when told, before the first frame.
    from hosepipe.display.splash import announce_takeover
    announce_takeover()
    try:
        run_loop(session, touch, stop_event, blank_screen)
    finally:
        touch.close()
        reading_api.close()
        commanding_api.close()
        system.close()
        framebuffer.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
