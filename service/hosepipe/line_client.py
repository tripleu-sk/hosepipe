"""LineTransport: the client side of a line protocol, shared by SocketValves and ApiClient.

One persistent Unix-socket connection, opened on first use. Each exchange sends one request line and reads
exactly one reply line within one timeout. Every failure drops the connection, so the next exchange starts
on a fresh one and can never read a stale reply. Whether a request may be sent again is the client's choice:
ConnectionLost says the connection died before any byte of the reply arrived.
"""
from __future__ import annotations

import socket
import time
from typing import Callable, Protocol, TypeVar

from hosepipe.contract import ValidationError
from hosepipe.line_protocol import LINE_END, ProtocolError


class ConnectionLost(Exception):
    """The connection died before any byte of the reply arrived, so the request may be sent again."""


class Reply(Protocol):
    request_id: str


ReplyType = TypeVar('ReplyType', bound=Reply)


def _is_stale(connection: socket.socket) -> bool:
    """True when the server closed an idle connection, or left bytes on it nobody asked for."""
    connection.setblocking(False)
    try:
        connection.recv(1, socket.MSG_PEEK)
    except BlockingIOError:
        return False  # nothing to read: the normal state of an idle, healthy connection
    except OSError:
        return True
    return True


class LineTransport:
    """NOT thread-safe: use one instance from a single thread. It starts no threads of its own.

    `peer_name` names the server in error messages; `failure` is the exception raised for every fault except
    ConnectionLost (ValveError for the valve daemon, ApiUnavailableError for the irrigation daemon).
    """

    def __init__(self, socket_path: str, timeout_seconds: float, max_line_bytes: int, peer_name: str,
                 failure: type[Exception]) -> None:
        # bool is an int subclass and NaN compares false with everything, so both are spelled out.
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)) or not timeout_seconds > 0:
            raise ValidationError(f'timeout_seconds must be a positive number, got {timeout_seconds!r}')
        self._socket_path = socket_path
        self._timeout_seconds = timeout_seconds
        self._max_line_bytes = max_line_bytes
        self._peer_name = peer_name
        self._failure = failure
        self._connection: socket.socket | None = None

    def exchange(self, line: bytes, request_id: str, decode_reply: Callable[[bytes], ReplyType]) -> ReplyType:
        """Sends `line`, returns its decoded reply. Raises ConnectionLost or `failure`; both drop the connection."""
        try:
            connection = self._live_connection()
            self._send(connection, line)
            reply = self._decode(self._read_line(connection), decode_reply)
        except (ConnectionLost, self._failure):
            self.close()
            raise
        if reply.request_id != request_id:
            self.close()  # stale bytes of an earlier request must never be read as an answer
            raise self._failure(f'reply id {reply.request_id!r} does not match request id {request_id!r}')
        return reply

    def close(self) -> None:
        connection, self._connection = self._connection, None
        if connection is not None:
            connection.close()

    def _live_connection(self) -> socket.socket:
        # The servers drop idle clients; replacing a closed connection before sending keeps that invisible.
        if self._connection is not None and _is_stale(self._connection):
            self.close()
        return self._connection or self._connect()

    def _connect(self) -> socket.socket:
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.settimeout(self._timeout_seconds)
        try:
            connection.connect(self._socket_path)
        except TimeoutError as error:
            connection.close()
            raise self._failure(f'timed out connecting to the {self._peer_name}') from error
        except OSError as error:  # not running (refused, no socket file) or not reachable
            connection.close()
            raise self._failure(f'cannot connect to the {self._peer_name} at {self._socket_path}: {error}') from error
        self._connection = connection
        return connection

    def _send(self, connection: socket.socket, line: bytes) -> None:
        connection.settimeout(self._timeout_seconds)
        try:
            connection.sendall(line)
        except TimeoutError as error:
            raise self._failure(f'timed out sending to the {self._peer_name}') from error
        except OSError as error:
            raise ConnectionLost() from error

    def _read_line(self, connection: socket.socket) -> bytes:
        """Reads up to the first newline; the whole wait for it is bounded by one timeout."""
        deadline = time.monotonic() + self._timeout_seconds
        buffer = b''
        while LINE_END not in buffer:
            if len(buffer) > self._max_line_bytes:
                raise self._failure(f'reply from the {self._peer_name} is longer than {self._max_line_bytes} bytes')
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise self._failure(f'timed out waiting for the {self._peer_name} reply')
            connection.settimeout(remaining)
            try:
                chunk = connection.recv(self._max_line_bytes + 1)
            except TimeoutError as error:
                raise self._failure(f'timed out waiting for the {self._peer_name} reply') from error
            except OSError as error:
                self._raise_connection_ended(buffer, error)
            if not chunk:
                self._raise_connection_ended(buffer, None)
            buffer += chunk
        line, _, extra = buffer.partition(LINE_END)
        if extra or len(line) + len(LINE_END) > self._max_line_bytes:
            raise self._failure(f'reply from the {self._peer_name} is not exactly one line of allowed length')
        return line

    def _raise_connection_ended(self, received: bytes, cause: OSError | None) -> None:
        if not received:
            raise ConnectionLost() from cause
        raise self._failure(f'the {self._peer_name} closed the connection in the middle of a reply') from cause

    def _decode(self, line: bytes, decode_reply: Callable[[bytes], ReplyType]) -> ReplyType:
        try:
            return decode_reply(line)
        except ProtocolError as error:
            raise self._failure(f'unreadable reply from the {self._peer_name}: {error}') from error
