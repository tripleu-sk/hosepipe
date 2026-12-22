"""hosepipe-system: the one root process through which the unprivileged display may change the Wi-Fi network
and the clock. Nothing else is offered: see system_protocol for the six operations.

Who may call: the socket belongs to the group hosepipe-system (first line); on top of that every connection's
peer credentials are checked and only root and the display's user are served (second line).

The serve loop runs a request on its one thread, so a 20 s connect would stop the watchdog pings. The waits
inside the Wi-Fi work therefore go through sleep_and_ping, which feeds the watchdog on every pause; the longest
stretch without a ping is one wpa_supplicant request (5 s at most), well under the unit's WatchdogSec.
"""
from __future__ import annotations

import logging
import os
import pwd
import signal
import socket
import struct
import threading
import time
from datetime import UTC, datetime
from typing import Callable

from hosepipe import line_server, system_protocol
from hosepipe.clock_control import ClockControl, run_without_shell
from hosepipe.system_service import SystemService
from hosepipe.systemd_notify import notify_systemd
from hosepipe.wifi_control import WifiControl
from hosepipe.wpa_socket import WpaSocket

SOCKET_PATH_ENVIRONMENT_VARIABLE = 'HOSEPIPE_SYSTEM_SOCKET'
INTERFACE_ENVIRONMENT_VARIABLE = 'HOSEPIPE_WIFI_INTERFACE'
CONTROL_DIRECTORY_ENVIRONMENT_VARIABLE = 'HOSEPIPE_WPA_CONTROL_DIRECTORY'
DEFAULT_INTERFACE = 'wlan0'
DEFAULT_CONTROL_DIRECTORY = '/run/wpa_supplicant'
DISPLAY_USER = 'hosepipe-display'
ROOT_UID = 0
LOOP_INTERVAL_SECONDS = 1.0
REFUSAL_LOG_INTERVAL_SECONDS = 60.0
PEER_CREDENTIALS_FORMAT = 'iII'  # struct ucred: pid, uid, gid

_LOG = logging.getLogger('hosepipe.system_daemon')


def peer_uid(connection: socket.socket) -> int:
    """The uid of the process on the other end, as the kernel recorded it at connect (Linux SO_PEERCRED)."""
    credentials = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize(PEER_CREDENTIALS_FORMAT))
    return struct.unpack(PEER_CREDENTIALS_FORMAT, credentials)[1]


class PeerGate:
    """accept_peer for line_server: serves only the given uids and warns about a refused uid once a minute."""

    def __init__(self, allowed_uids: frozenset[int], uid_of: Callable[[socket.socket], int] = peer_uid,
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        self._allowed_uids = allowed_uids
        self._uid_of = uid_of
        self._monotonic = monotonic
        self._last_warning_at: dict[int, float] = {}

    def __call__(self, connection: socket.socket) -> bool:
        uid = self._uid_of(connection)
        if uid in self._allowed_uids:
            return True
        now = self._monotonic()
        last = self._last_warning_at.get(uid)
        if last is None or now - last >= REFUSAL_LOG_INTERVAL_SECONDS:
            self._last_warning_at[uid] = now
            _LOG.warning('refused a connection from uid %d', uid)
        return False


def allowed_uids(display_user: str = DISPLAY_USER) -> frozenset[int]:
    try:
        return frozenset({ROOT_UID, pwd.getpwnam(display_user).pw_uid})
    except KeyError:
        _LOG.warning('user %s does not exist: only root is served', display_user)
        return frozenset({ROOT_UID})


def _ping_watchdog() -> None:
    try:
        notify_systemd('WATCHDOG=1')
    except OSError as error:
        # A failed ping only risks a restart by systemd; dying here would interrupt a request half-way.
        _LOG.warning('cannot ping the service watchdog: %s', error)


def sleep_and_ping(seconds: float) -> None:
    time.sleep(seconds)
    _ping_watchdog()


def build_service(socket_path: str, environment: dict[str, str]) -> SystemService:
    interface = environment.get(INTERFACE_ENVIRONMENT_VARIABLE, DEFAULT_INTERFACE)
    control_directory = environment.get(CONTROL_DIRECTORY_ENVIRONMENT_VARIABLE, DEFAULT_CONTROL_DIRECTORY)
    # No check that wpa_supplicant exists: the stick may come later, and each Wi-Fi request then answers
    # "unavailable" until it does. The clock needs none of it.
    wpa = WpaSocket(os.path.join(control_directory, interface), os.path.dirname(socket_path))
    wifi = WifiControl(wpa, sleep_and_ping, time.monotonic)
    clock = ClockControl(run_without_shell, lambda: datetime.now(UTC))
    return SystemService(wifi, clock, time.monotonic)


def serve(service: SystemService, socket_path: str, stop_event: threading.Event,
          accept_peer: Callable[[socket.socket], bool], on_ready: Callable[[], None] | None = None) -> None:
    line_server.serve(service, socket_path, stop_event, system_protocol.MAX_LINE_BYTES, on_ready=on_ready,
                      on_tick=_ping_watchdog, tick_interval_seconds=LOOP_INTERVAL_SECONDS, accept_peer=accept_peer)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(name)s: %(message)s')
    stop_event = threading.Event()
    for signal_number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signal_number, lambda _number, _frame: stop_event.set())
    socket_path = os.environ.get(SOCKET_PATH_ENVIRONMENT_VARIABLE, system_protocol.SOCKET_PATH)
    serve(build_service(socket_path, dict(os.environ)), socket_path, stop_event, PeerGate(allowed_uids()),
          lambda: notify_systemd('READY=1'))


if __name__ == '__main__':
    main()
