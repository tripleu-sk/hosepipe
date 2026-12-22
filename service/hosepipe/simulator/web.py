"""The simulator's web server: runs inside the guest as root, shows the board and the daemon, drives the faults.

Started as `python3 -m hosepipe.simulator.web`. The HTTP interface is specified in docs/simulator.md.
"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from functools import partial
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable
from urllib.parse import parse_qs, urlsplit

from hosepipe.api_client import ApiClient, ApiError
from hosepipe.api_codec import program_to_json, zone_to_json
from hosepipe.simulator import board_state
from hosepipe.simulator.actions import ActionError, ActionResource, needed_resource, run_action
from hosepipe.simulator.device_control import ALLOWED_UNITS, DeviceControl, DeviceControlError
from hosepipe.simulator.display_capture import DisplayUnavailableError, capture_png, encode_bmp, read_raw_frame
from hosepipe.simulator.fake_wifi import air_listing
from hosepipe.simulator.frame_watch import FrameAnswer, FrameWatcher, TooManyWatchersError
from hosepipe.simulator.touch_panel import LazyWriter, TouchPanelError, VirtualTouchPanel, lazy_writer, open_uinput_device
from hosepipe.system_client import SystemClient, SystemHelperError
from hosepipe.system_daemon import (CONTROL_DIRECTORY_ENVIRONMENT_VARIABLE, DEFAULT_CONTROL_DIRECTORY,
                                    DEFAULT_INTERFACE, INTERFACE_ENVIRONMENT_VARIABLE)
from hosepipe.wpa_socket import COMPLETED_STATE, WpaError, WpaSocket, decode_ssid, parse_status

_LOG = logging.getLogger('hosepipe.simulator.web')

PORT_ENVIRONMENT_VARIABLE = 'HOSEPIPE_SIMULATOR_PORT'
DEFAULT_PORT = 8080
MAX_BODY_BYTES = 65536
PAGE_PATH = os.path.join(os.path.dirname(__file__), 'page.html')

# The only names the browser on the host can use; any other Host would be a DNS-rebinding page.
_ALLOWED_HOST = re.compile(r'(localhost|127\.0\.0\.1|\[::1\])(:\d{1,5})?', re.IGNORECASE)
_JSON_MEDIA_TYPE = 'application/json'

_STATE_PATH = '/api/state'
_ACTION_PATH = '/api/action'
_NEXT_FRAME_PATH = '/display/next'
_WIFI_PATH = '/api/wifi'
_HELPER_PATH = '/api/helper'
_GET_PATHS = ('/', _STATE_PATH, '/api/log', '/display.png', _NEXT_FRAME_PATH, _WIFI_PATH, _HELPER_PATH)
_KNOWN_PATHS = (*_GET_PATHS, _ACTION_PATH)


@dataclass(frozen=True)
class SimulatorContext:
    api: ApiClient
    api_lock: threading.Lock  # one ApiClient connection is not safe for concurrent requests
    panel_lock: threading.Lock  # one finger on the panel at a time; a touch never waits for the daemon
    device: DeviceControl
    touch_panel: VirtualTouchPanel
    board_file_path: str
    page_path: str
    capture_display: Callable[[], bytes]
    frame_watcher: FrameWatcher
    read_wifi: Callable[[], dict]
    read_helper: Callable[[], dict]
    now: Callable[[], datetime]


def _one_line(error: Exception) -> str:
    return ' '.join(str(error).split()) or type(error).__name__


_CLIENT_TIMEOUT_SECONDS = 30
# The page asks for each frame under a new address, loads it off screen and then shows it: the browser must
# be allowed to show what it just loaded without asking a second time.
_FRAME_CACHE_CONTROL = 'private, max-age=30'
# The response header that names a frame; the page sends it back as `after` to ask for the next one.
_FRAME_TOKEN_HEADER = 'X-Frame-Token'
# How long the state poll waits for an action (or another poll) that is talking to the daemon.
_STATE_LOCK_WAIT_SECONDS = 1.0
# Shorter than the 10 s the page waits for an action's answer.
_ACTION_LOCK_WAIT_SECONDS = 6.0
_BUSY_MESSAGES = {ActionResource.DAEMON: 'another request is still waiting for the irrigation daemon',
                  ActionResource.PANEL: 'another touch is still being delivered to the panel'}


class _Refusal(Exception):
    def __init__(self, status: HTTPStatus, message: str) -> None:
        super().__init__(message)
        self.status = status


class _Handler(BaseHTTPRequestHandler):
    server: _Server
    # A client that stops sending must not hold a thread for ever.
    timeout = _CLIENT_TIMEOUT_SECONDS

    def do_GET(self) -> None:
        self._serve(self._get)

    def do_POST(self) -> None:
        self._serve(self._post)

    do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = do_GET

    def log_message(self, format: str, *args: object) -> None:
        """The page polls every second; successful requests are not worth a line."""

    def log_error(self, format: str, *args: object) -> None:
        _LOG.warning(format, *args)

    # Request handling

    def _serve(self, route: Callable[[str], None]) -> None:
        try:
            self._require_local_host()
            route(self.path.partition('?')[0])
        except _Refusal as refusal:
            self._send_error(refusal.status, str(refusal))
        except Exception:  # noqa: BLE001 - one broken request must not take the server down
            _LOG.exception('unhandled error in %s %s', self.command, self.path)
            self._send_error(HTTPStatus.INTERNAL_SERVER_ERROR, 'internal error')

    def _require_local_host(self) -> None:
        if not _ALLOWED_HOST.fullmatch(self.headers.get('Host', '')):
            raise _Refusal(HTTPStatus.FORBIDDEN, 'Host is not localhost')

    def _get(self, path: str) -> None:
        if self.command != 'GET':
            raise _Refusal(HTTPStatus.METHOD_NOT_ALLOWED, f'{self.command} is not supported')
        routes = {'/': self._send_page, _STATE_PATH: self._send_state, '/api/log': self._send_log,
                  '/display.png': self._send_display, _NEXT_FRAME_PATH: self._send_next_frame,
                  _WIFI_PATH: self._send_wifi, _HELPER_PATH: self._send_helper}
        route = routes.get(path)
        if route is None:
            raise self._refusal_for_unknown(path)
        route()

    def _post(self, path: str) -> None:
        if path != _ACTION_PATH:
            raise self._refusal_for_unknown(path)
        self._require_same_origin_json()
        body = self._read_json_object()
        context = self.server.context
        # An action must not run long after the page gave up on it and told the user it failed.
        resource = needed_resource(body)
        lock = context.panel_lock if resource is ActionResource.PANEL else context.api_lock
        if not lock.acquire(timeout=_ACTION_LOCK_WAIT_SECONDS):
            self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {'ok': False, 'error': _BUSY_MESSAGES[resource]})
            return
        try:
            run_action(body, context.api, context.device, context.touch_panel, context.now())
        except ActionError as error:
            _LOG.warning('action %r failed (%d): %s', body.get('action'), error.status_code, error)
            self._send_json(error.status_code, {'ok': False, 'error': str(error)})
            return
        finally:
            lock.release()
        self._send_json(HTTPStatus.OK, {'ok': True})

    @staticmethod
    def _refusal_for_unknown(path: str) -> _Refusal:
        if path in _KNOWN_PATHS:
            return _Refusal(HTTPStatus.METHOD_NOT_ALLOWED, 'wrong method for this path')
        return _Refusal(HTTPStatus.NOT_FOUND, 'no such path')

    def _require_same_origin_json(self) -> None:
        media_type = self.headers.get('Content-Type', '').partition(';')[0].strip().lower()
        if media_type != _JSON_MEDIA_TYPE:
            raise _Refusal(HTTPStatus.FORBIDDEN, 'Content-Type must be application/json')
        origin = self.headers.get('Origin')
        if origin is not None and origin != f'http://{self.headers["Host"]}':
            raise _Refusal(HTTPStatus.FORBIDDEN, 'Origin does not match Host')

    def _read_json_object(self) -> dict:
        length_text = self.headers.get('Content-Length', '')
        if not length_text.isascii() or not length_text.isdigit():
            raise _Refusal(HTTPStatus.BAD_REQUEST, 'Content-Length is missing or not a number')
        length = int(length_text)
        if length > MAX_BODY_BYTES:
            raise _Refusal(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, f'the body may have {MAX_BODY_BYTES} bytes')
        try:
            body = json.loads(self.rfile.read(length))
        # JSONDecodeError and UnicodeDecodeError; RecursionError for deep nesting before Python 3.14.
        except (ValueError, RecursionError) as error:
            raise _Refusal(HTTPStatus.BAD_REQUEST, 'the body is not JSON') from error
        if not isinstance(body, dict):
            raise _Refusal(HTTPStatus.BAD_REQUEST, 'the body must be a JSON object')
        return body

    # Replies

    def _send_page(self) -> None:
        try:
            with open(self.server.context.page_path, 'rb') as file:
                page = file.read()
        except OSError as error:
            _LOG.error('cannot read the page: %s', error)
            raise _Refusal(HTTPStatus.INTERNAL_SERVER_ERROR, 'the page file cannot be read') from error
        self._send_bytes(HTTPStatus.OK, 'text/html; charset=utf-8', page)

    def _send_state(self) -> None:
        self._send_json(HTTPStatus.OK, build_state(self.server.context))

    def _send_log(self) -> None:
        try:
            journal = self.server.context.device.journal()
        except DeviceControlError as error:
            raise _Refusal(HTTPStatus.INTERNAL_SERVER_ERROR, _one_line(error)) from error
        self._send_bytes(HTTPStatus.OK, 'text/plain; charset=utf-8', journal.encode('utf-8'))

    def _send_wifi(self) -> None:
        self._send_json(HTTPStatus.OK, self.server.context.read_wifi())

    def _send_helper(self) -> None:
        try:
            result = self.server.context.read_helper()
        except SystemHelperError as error:
            raise _Refusal(HTTPStatus.SERVICE_UNAVAILABLE, _one_line(error)) from error
        self._send_json(HTTPStatus.OK, result)

    def _send_display(self) -> None:
        try:
            png = self.server.context.capture_display()
        except DisplayUnavailableError as error:
            raise _Refusal(HTTPStatus.SERVICE_UNAVAILABLE, _one_line(error)) from error
        self._send_bytes(HTTPStatus.OK, 'image/png', png, _FRAME_CACHE_CONTROL)

    def _send_next_frame(self) -> None:
        # Holds this request's thread for up to 25 s, and no lock: the page's other requests carry on meanwhile.
        after = parse_qs(urlsplit(self.path).query).get('after', [None])[0]
        try:
            answer = self.server.context.frame_watcher.wait_for_other_frame(after)
        except DisplayUnavailableError as error:
            raise _Refusal(HTTPStatus.SERVICE_UNAVAILABLE, _one_line(error)) from error
        except TooManyWatchersError as error:
            raise _Refusal(HTTPStatus.SERVICE_UNAVAILABLE, 'too many pages are watching the display') from error
        try:
            self._send_frame_answer(answer)
        except (BrokenPipeError, ConnectionResetError):
            # The page went away during the wait; there is nobody to send the frame or an error to.
            _LOG.debug('the page closed its connection before the frame was sent')
            self.close_connection = True

    def _send_frame_answer(self, answer: FrameAnswer) -> None:
        token_header = {_FRAME_TOKEN_HEADER: answer.token}
        if answer.image is None:
            self._send_bytes(HTTPStatus.NO_CONTENT, 'application/octet-stream', b'', headers=token_header)
            return
        self._send_bytes(HTTPStatus.OK, 'image/bmp', answer.image, headers=token_header)

    def _send_error(self, status: int, message: str) -> None:
        self._send_json(status, {'ok': False, 'error': message})

    def _send_json(self, status: int, payload: dict) -> None:
        self._send_bytes(status, 'application/json; charset=utf-8', json.dumps(payload).encode('utf-8'))

    def _send_bytes(self, status: int, content_type: str, content: bytes, cache_control: str = 'no-store',
                    headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(content)))
        self.send_header('Cache-Control', cache_control)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(content)


class _Server(ThreadingHTTPServer):
    context: SimulatorContext


# State

def _probe(description: str, read: Callable[[], object], fallback: object) -> object:
    """The page polls every second; a part that cannot be read must not blank the others."""
    try:
        return read()
    except DeviceControlError as error:
        _LOG.warning('cannot read %s: %s', description, error)
        return fallback


def _board_json(path: str) -> dict:
    try:
        state = board_state.read_board_state(path)
    except (ValueError, OSError) as error:
        _LOG.warning('board file unusable: %s', error)
        state = None
    if state is None:
        return {'available': False, 'outputs_enabled': False, 'latched': 0, 'energised_bits': [],
                'energised_zones': [], 'energised_unwired_bits': []}
    return {'available': True, 'outputs_enabled': state.outputs_enabled, 'latched': state.latched,
            'energised_bits': list(state.energised_bits), 'energised_zones': list(state.energised_zones),
            'energised_unwired_bits': list(state.energised_unwired_bits)}


def _daemon_json(context: SimulatorContext) -> dict:
    unreachable = {'reachable': False, 'status': None, 'zones': None, 'programs': None, 'settings': None}
    # The page polls every second: polls must not queue up behind a daemon that answers slowly or not at all.
    if not context.api_lock.acquire(timeout=_STATE_LOCK_WAIT_SECONDS):
        return {**unreachable, 'error': 'another request is still waiting for the irrigation daemon'}
    try:
        return {'reachable': True, 'error': None, 'status': context.api.status(),
                'zones': [zone_to_json(zone) for zone in context.api.zones()],
                'programs': [program_to_json(program) for program in context.api.programs()],
                'settings': context.api.settings()}
    except ApiError as error:
        return {**unreachable, 'error': _one_line(error)}
    finally:
        context.api_lock.release()


def build_state(context: SimulatorContext) -> dict:
    device = context.device
    return {
        'board': _board_json(context.board_file_path),
        'daemon': _daemon_json(context),
        'units': {unit: _probe(f'state of {unit}', lambda unit=unit: device.unit_state(unit), 'unknown')
                  for unit in ALLOWED_UNITS},
        'clock': {'now': context.now().isoformat(),
                  'synchronised_by_network': _probe('network time', device.network_time_active, False)},
        'network': {'up': _probe('network link', device.network_up, False)},
    }


def read_fake_wifi(wpa: WpaSocket) -> dict:
    """The pretend supplicant's state, asked through its control socket like the helper asks, plus the air."""
    try:
        fields = parse_status(wpa.request('STATUS'))
        error = None
    except WpaError as failure:
        fields, error = {}, _one_line(failure)
    connected = fields.get('wpa_state') == COMPLETED_STATE
    return {'available': error is None, 'error': error, 'wpa_state': fields.get('wpa_state'),
            'connected_ssid': decode_ssid(fields.get('ssid', '')) if connected else None,
            'networks': air_listing()}


def read_helper() -> dict:
    """What the real system helper answers to the two status requests the display makes."""
    client = SystemClient()  # one per call: a client is not safe for concurrent requests
    try:
        return {'wifi': asdict(client.wifi_status()), 'clock': asdict(client.clock_status())}
    finally:
        client.close()


def _now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def build_server(address: tuple[str, int], api: ApiClient, device: DeviceControl, touch_panel: VirtualTouchPanel,
                 board_file_path: str, page_path: str, capture_display: Callable[[], bytes],
                 frame_watcher: FrameWatcher, read_wifi: Callable[[], dict], read_helper: Callable[[], dict],
                 now: Callable[[], datetime] = _now_utc) -> ThreadingHTTPServer:
    server = _Server(address, _Handler)
    server.context = SimulatorContext(api, threading.Lock(), threading.Lock(), device, touch_panel, board_file_path, page_path,
                                       capture_display, frame_watcher, read_wifi, read_helper, now)
    return server


def open_touch_device_at_start(writer: LazyWriter) -> None:
    """Creates the virtual touch device now, so the display application finds it before the first click.

    Without /dev/uinput the web server still starts: the writer keeps trying on every touch.
    """
    try:
        writer.open_now()
    except TouchPanelError as error:
        _LOG.warning('the virtual touch panel is not available yet, it will be created on the first touch: %s',
                     error)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(name)s %(levelname)s %(message)s')
    port = int(os.environ.get(PORT_ENVIRONMENT_VARIABLE, DEFAULT_PORT))
    board_file_path = os.environ.get(board_state.BOARD_FILE_ENVIRONMENT_VARIABLE, board_state.DEFAULT_BOARD_FILE)
    # All interfaces: QEMU's port forward arrives on the guest's network interface, not on loopback. The guest
    # is a throw-away machine, and the Host check keeps other web pages from driving it.
    # The display application looks for the touch device every 2 s, so it is created now and not on the first
    # click; a guest without /dev/uinput still serves the page and falls back to creating it on the first touch.
    touch_writer = lazy_writer(open_uinput_device)
    open_touch_device_at_start(touch_writer)
    touch_panel = VirtualTouchPanel(touch_writer)
    control_path = os.path.join(os.environ.get(CONTROL_DIRECTORY_ENVIRONMENT_VARIABLE, DEFAULT_CONTROL_DIRECTORY),
                                os.environ.get(INTERFACE_ENVIRONMENT_VARIABLE, DEFAULT_INTERFACE))
    wpa = WpaSocket(control_path, tempfile.gettempdir())
    server = build_server(('0.0.0.0', port), ApiClient(), DeviceControl(), touch_panel, board_file_path, PAGE_PATH,
                          capture_png, FrameWatcher(read_raw_frame, encode_bmp, time.sleep, time.monotonic),
                          partial(read_fake_wifi, wpa), read_helper)
    _LOG.info('simulator web server on port %d', port)
    server.serve_forever()


if __name__ == '__main__':
    main()
