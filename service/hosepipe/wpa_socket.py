"""Talking to wpa_supplicant through its control interface, and reading its replies.

The control interface is a Unix DATAGRAM socket (<control directory>/<interface>, here /run/wpa_supplicant/wlan0).
Going through it instead of the wpa_cli program keeps a passphrase out of any command line, where every local
user could read it in /proc. Nothing here logs or raises a command's text for the same reason: the text of a
SET_NETWORK command holds the key, so errors name only the command's first word.

The parsers are pure functions over the documented reply formats.
"""
from __future__ import annotations

import hashlib
import itertools
import os
import re
import socket
from dataclasses import dataclass
from pathlib import Path

REQUEST_TIMEOUT_SECONDS = 5.0
MAX_REPLY_BYTES = 65536  # a scan of a crowded place is tens of kilobytes
PSK_ITERATIONS = 4096  # fixed by WPA-PSK
PSK_BYTES = 32
OK_REPLY = 'OK'
COMPLETED_STATE = 'COMPLETED'
SECURED_FLAGS = ('WPA', 'RSN', 'WEP', 'SAE')
CURRENT_FLAG = '[CURRENT]'
SCAN_RESULT_COLUMNS = 5  # bssid, frequency, signal level, flags, ssid
NETWORK_COLUMNS = 3  # network id, ssid, bssid; a fourth, flags, is absent or empty for an enabled idle network


class WpaError(Exception):
    """A wpa_supplicant request failed. The text never holds a command's arguments."""


class WpaUnavailableError(WpaError):
    """There is no wpa_supplicant to talk to (no Wi-Fi stick, or it is not running)."""


def command_name(command: str) -> str:
    return command.split(' ', 1)[0]


class WpaSocket:
    """One request per fresh datagram socket, so a late reply to a timed-out request can never be read as the
    answer to the next one. The client socket lives in `own_directory` (the daemon's runtime directory) and is
    removed again after every request."""

    _counter = itertools.count()

    def __init__(self, control_path: str, own_directory: str,
                 timeout_seconds: float = REQUEST_TIMEOUT_SECONDS) -> None:
        self._control_path = control_path
        self._own_directory = own_directory
        self._timeout_seconds = timeout_seconds

    def request(self, command: str) -> str:
        own_path = Path(self._own_directory) / f'wpa-{os.getpid()}-{next(self._counter)}'
        client = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            client.settimeout(self._timeout_seconds)
            client.bind(str(own_path))
            return self._exchange(client, command)
        except OSError as error:
            # Not the command's text: it may hold the key.
            raise WpaError(f'{command_name(command)}: {error.strerror or error}') from None
        finally:
            client.close()
            own_path.unlink(missing_ok=True)

    def request_ok(self, command: str) -> None:
        reply = self.request(command)
        if reply != OK_REPLY:
            raise WpaError(f'{command_name(command)} was refused: {reply[:40]!r}')

    def _exchange(self, client: socket.socket, command: str) -> str:
        try:
            client.sendto(command.encode('utf-8'), self._control_path)
        except (FileNotFoundError, ConnectionRefusedError, NotADirectoryError) as error:
            raise WpaUnavailableError(f'wpa_supplicant is not reachable at {self._control_path}') from error
        try:
            reply = client.recv(MAX_REPLY_BYTES)
        except TimeoutError:
            raise WpaError(f'{command_name(command)}: wpa_supplicant did not answer in time') from None
        # Only newlines go: a trailing tab is the empty last column of the final row, and an SSID may end in spaces.
        return reply.decode('utf-8', errors='replace').rstrip('\r\n')


def ssid_hex(ssid: str) -> str:
    """The unquoted hex form wpa_supplicant accepts: no quote or newline in the SSID can change the command."""
    return ssid.encode('utf-8').hex()


def psk_hex(passphrase: str, ssid: str) -> str:
    """The raw 256-bit key of WPA-PSK (unquoted 64 hex digits), so the passphrase itself is never sent and never
    has to be quoted."""
    return hashlib.pbkdf2_hmac('sha1', passphrase.encode('ascii'), ssid.encode('utf-8'),
                               PSK_ITERATIONS, PSK_BYTES).hex()


_ESCAPE = re.compile(rb'\\(x[0-9a-fA-F]{2}|.)', re.DOTALL)
_SIMPLE_ESCAPES = {b'\\': b'\\', b'"': b'"', b'n': b'\n', b'r': b'\r', b't': b'\t', b'e': b'\x1b'}


def _unescape(match: re.Match) -> bytes:
    token = match.group(1)
    if token[:1] == b'x' and len(token) == 3:
        return bytes([int(token[1:], 16)])
    return _SIMPLE_ESCAPES.get(token, match.group(0))


def decode_ssid(text: str) -> str | None:
    """An SSID as wpa_supplicant prints it (bytes escaped as \\xNN); None when the bytes are not UTF-8."""
    raw = _ESCAPE.sub(_unescape, text.encode('utf-8'))
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        return None


def parse_status(text: str) -> dict[str, str]:
    """STATUS: key=value lines (wpa_state, ssid, ip_address, id)."""
    pairs = (line.split('=', 1) for line in text.splitlines() if '=' in line)
    return {key: value for key, value in pairs}


@dataclass(frozen=True)
class ScanEntry:
    ssid: str
    signal_dbm: int
    secured: bool


def parse_scan_results(text: str) -> list[ScanEntry]:
    """SCAN_RESULTS: a header line, then tab-separated bssid, frequency, signal level, flags, ssid.
    Lines that do not fit, and SSIDs that are not UTF-8, are left out."""
    entries = []
    for line in text.splitlines()[1:]:
        columns = line.split('\t')
        if len(columns) < SCAN_RESULT_COLUMNS:
            continue
        ssid = decode_ssid(columns[4])
        try:
            signal_dbm = int(columns[2])
        except ValueError:
            continue
        if ssid is None:
            continue
        entries.append(ScanEntry(ssid, signal_dbm, any(flag in columns[3] for flag in SECURED_FLAGS)))
    return entries


@dataclass(frozen=True)
class StoredNetwork:
    network_id: str
    ssid: str
    current: bool


def parse_networks(text: str) -> list[StoredNetwork]:
    """LIST_NETWORKS: a header line, then tab-separated network id, ssid, bssid, flags ([CURRENT] ...)."""
    networks = []
    for line in text.splitlines()[1:]:
        columns = line.split('\t')
        if len(columns) < NETWORK_COLUMNS or not columns[0].isdigit():
            continue
        flags = columns[3] if len(columns) > NETWORK_COLUMNS else ''
        networks.append(StoredNetwork(columns[0], decode_ssid(columns[1]) or '', CURRENT_FLAG in flags))
    return networks


def parse_signal_poll(text: str) -> int | None:
    """SIGNAL_POLL: the RSSI line, in dBm."""
    value = parse_status(text).get('RSSI')
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None
