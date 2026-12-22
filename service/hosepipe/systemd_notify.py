"""Tells systemd that a daemon is ready (READY=1) or still alive (WATCHDOG=1), without the systemd package."""
from __future__ import annotations

import os
import socket
from collections.abc import Mapping

NOTIFY_SOCKET_VARIABLE = 'NOTIFY_SOCKET'


def notify_systemd(message: str, environment: Mapping[str, str] | None = None) -> None:
    """Sends `message` to the socket systemd named; does nothing when the daemon was not started by systemd.

    Raises OSError when the socket cannot be reached: the caller decides whether that matters.
    """
    socket_path = (os.environ if environment is None else environment).get(NOTIFY_SOCKET_VARIABLE)
    if not socket_path:
        return
    # A leading '@' denotes a Linux abstract socket, which is addressed with a NUL byte.
    address = '\0' + socket_path[1:] if socket_path.startswith('@') else socket_path
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notify_socket:
        notify_socket.sendto(message.encode(), address)
