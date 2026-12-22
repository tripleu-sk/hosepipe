"""A Unix-socket server for line protocols: one request line in, one reply line out, many clients, one thread.

Shared by the valve daemon and the irrigation daemon. The handler decides what a line means; this module
only frames lines, keeps each client's partial input apart and makes sure one bad client never stops the loop.

Clients that sit idle (or trickle a line that never ends) must not hold every slot: a client that has sent no
complete line for idle_timeout_seconds is dropped, and a new client at the limit replaces the longest-idle one.
Our own clients reconnect on their next call, so being dropped while idle costs them nothing.

A client is answered at most one line per loop round, in its order; the rest of its lines wait in its buffer
for the next rounds. So 32 clients with dozens of buffered lines each cannot starve the tick hook, which
enforces the valve deadlines. Nothing more is read from a client while a complete line of it waits, so its
buffer stays bounded and a fast writer is slowed down by its own socket buffer.
"""
from __future__ import annotations

import logging
import os
import selectors
import socket
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Protocol

from hosepipe.line_protocol import LINE_END

SOCKET_MODE = 0o660
DEFAULT_TICK_INTERVAL_SECONDS = 0.25
LISTEN_BACKLOG = 8
# Only a few daemons and tools ever connect; a flood of clients must not eat the descriptors.
MAX_CLIENTS = 32
RECEIVE_BYTES = 4096
IDLE_TIMEOUT_SECONDS = 120.0

_LOG = logging.getLogger('hosepipe.line_server')


class LineHandler(Protocol):
    def handle_line(self, line: bytes) -> bytes:
        """Answer one request line (its line end included) with one reply line."""


def _open_listening_socket(socket_path: str, socket_mode: int) -> socket.socket:
    path = Path(socket_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # A socket file left by a crashed daemon would make bind fail; systemd keeps two daemons apart.
    path.unlink(missing_ok=True)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        listener.bind(socket_path)
        os.chmod(socket_path, socket_mode)
        listener.listen(LISTEN_BACKLOG)
        listener.setblocking(False)
    except Exception:
        listener.close()
        raise
    return listener


@dataclass
class _Client:
    last_line_at: float  # the monotonic clock at its connect or its last complete line
    buffer: bytearray = field(default_factory=bytearray)  # the partial line received so far


class _ClientConnections:
    """The connected clients and their partial input; one failure only ever drops that client."""

    def __init__(self, selector: selectors.BaseSelector, handler: LineHandler, max_line_bytes: int,
                 monotonic: Callable[[], float]) -> None:
        self._selector = selector
        self._handler = handler
        self._max_line_bytes = max_line_bytes
        self._monotonic = monotonic
        self._clients: dict[socket.socket, _Client] = {}

    def count(self) -> int:
        return len(self._clients)

    def add(self, connection: socket.socket) -> None:
        connection.setblocking(False)
        self._clients[connection] = _Client(self._monotonic())
        self._selector.register(connection, selectors.EVENT_READ)

    def drop_idle(self, idle_timeout_seconds: float) -> None:
        now = self._monotonic()
        for connection, client in list(self._clients.items()):
            if now - client.last_line_at >= idle_timeout_seconds:
                self.drop(connection)
                # Debug only: an idle client of ours is dropped every few minutes and simply reconnects.
                _LOG.debug('client dropped: no complete line for %s s', idle_timeout_seconds)

    def drop_longest_idle(self) -> None:
        if not self._clients:
            return
        connection = min(self._clients, key=lambda candidate: self._clients[candidate].last_line_at)
        self.drop(connection)

    def on_readable(self, connection: socket.socket) -> None:
        client = self._clients.get(connection)
        if client is None:
            return  # dropped earlier in the same round of events (replaced by a new client)
        if LINE_END in client.buffer:
            return  # its waiting lines are answered first, one per round
        try:
            received = connection.recv(RECEIVE_BYTES)
        except BlockingIOError:
            return
        except OSError as error:
            _LOG.info('client dropped on read: %s', error)
            self.drop(connection)
            return
        if not received:
            self.drop(connection)
            return
        client.buffer += received

    def has_waiting_lines(self) -> bool:
        return any(LINE_END in client.buffer for client in self._clients.values())

    def serve_one_line_each(self) -> None:
        """Answer at most one complete line of every client, or drop a client whose line grows too long."""
        for connection, client in list(self._clients.items()):
            self._serve_one_line(connection, client)

    def _serve_one_line(self, connection: socket.socket, client: _Client) -> None:
        buffer = client.buffer
        end = buffer.find(LINE_END)
        if end < 0:
            if len(buffer) > self._max_line_bytes:
                _LOG.warning('client dropped: no line end within %d bytes', self._max_line_bytes)
                self.drop(connection)
            return
        line = bytes(buffer[:end + 1])
        del buffer[:end + 1]
        client.last_line_at = self._monotonic()
        if len(line) > self._max_line_bytes:
            _LOG.warning('client dropped: line longer than %d bytes', self._max_line_bytes)
            self.drop(connection)
            return
        try:
            reply = self._handler.handle_line(line)
        except Exception:
            # A handler must never raise; if it does, one client loses its connection, not the daemon its loop.
            _LOG.exception('handler failed on a line; dropping that client')
            self.drop(connection)
            return
        self._reply(connection, reply)

    def _reply(self, connection: socket.socket, reply: bytes) -> None:
        try:
            connection.sendall(reply)
        except OSError as error:
            # Includes a full send buffer: a client that cannot take its reply is not reading.
            _LOG.info('client dropped on write: %s', error)
            self.drop(connection)

    def drop(self, connection: socket.socket) -> None:
        if self._clients.pop(connection, None) is None:
            return
        self._selector.unregister(connection)
        connection.close()

    def close_all(self) -> None:
        for connection in list(self._clients):
            self.drop(connection)


def _is_accepted(connection: socket.socket, accept_peer: Callable[[socket.socket], bool] | None) -> bool:
    if accept_peer is None:
        return True
    try:
        return accept_peer(connection)
    except Exception:
        # Fail closed: a check that cannot decide must not let the client in.
        _LOG.exception('the peer check failed; refusing the client')
        return False


def _accept_client(listener: socket.socket, clients: _ClientConnections, max_clients: int,
                   accept_peer: Callable[[socket.socket], bool] | None) -> None:
    try:
        connection, _address = listener.accept()
    except OSError as error:
        # Running out of descriptors must not stop the daemon: its tick work lives in this loop.
        _LOG.warning('cannot accept a client: %s', error)
        return
    if not _is_accepted(connection, accept_peer):
        # Before the client limit: a refused peer must not push a good client out.
        connection.close()
        return
    if clients.count() >= max_clients:
        # The newcomer may be the display a person is waiting for; the longest-idle client is the likeliest
        # to be stuck or hostile, and a well-behaved one reconnects on its next call.
        _LOG.warning('%d clients connected; dropping the longest idle one for a new client', max_clients)
        clients.drop_longest_idle()
    clients.add(connection)


def serve(handler: LineHandler, socket_path: str, stop_event: threading.Event, max_line_bytes: int,
          on_ready: Callable[[], None] | None = None, on_tick: Callable[[], None] | None = None,
          tick_interval_seconds: float = DEFAULT_TICK_INTERVAL_SECONDS, socket_mode: int = SOCKET_MODE,
          max_clients: int = MAX_CLIENTS, idle_timeout_seconds: float = IDLE_TIMEOUT_SECONDS,
          monotonic: Callable[[], float] = time.monotonic,
          accept_peer: Callable[[socket.socket], bool] | None = None) -> None:
    """Serves until stop_event is set; removes the socket file on the way out.

    `monotonic` measures how long a client has been idle (tests pass a clock they move).
    `accept_peer` looks at a new connection (its peer credentials, say) and says whether to serve it; a refused
    connection is closed without a reply. None serves everyone who can reach the socket.
    """
    listener = _open_listening_socket(socket_path, socket_mode)
    selector = selectors.DefaultSelector()
    clients = _ClientConnections(selector, handler, max_line_bytes, monotonic)
    try:
        selector.register(listener, selectors.EVENT_READ)
        if on_ready is not None:
            on_ready()
        while not stop_event.is_set():
            # Waiting lines are answered without waiting for new input.
            timeout_seconds = 0 if clients.has_waiting_lines() else tick_interval_seconds
            for key, _events in selector.select(timeout_seconds):
                if key.fileobj is listener:
                    _accept_client(listener, clients, max_clients, accept_peer)
                else:
                    clients.on_readable(key.fileobj)
            clients.serve_one_line_each()
            clients.drop_idle(idle_timeout_seconds)
            if on_tick is not None:
                on_tick()
    finally:
        clients.close_all()
        selector.close()
        listener.close()
        Path(socket_path).unlink(missing_ok=True)
