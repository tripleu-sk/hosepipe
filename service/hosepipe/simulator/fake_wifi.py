"""A pretend wpa_supplicant for the simulator's guest, which has no Wi-Fi card.

Started as `python3 -m hosepipe.simulator.fake_wifi`. It listens on the control interface the real
`hosepipe-system` helper talks to (a Unix DATAGRAM socket at <control directory>/<interface>) and answers in the
dialect hosepipe.wpa_socket parses, so the helper, its unit and the transactional connect in wifi_control run
unchanged. What is pretend is the supplicant and the air: a fixed list of networks (AIR) and a connection that
takes a few seconds.

FakeSupplicant is the pure state machine (time comes in as an argument); FakeWifiServer is the thin socket around
it. Saved networks (SAVE_CONFIG) live in a JSON file, so they survive a restart of this service and a power cut.
"""
from __future__ import annotations

import json
import logging
import os
import re
import signal
import socket
import tempfile
import threading
import time
from dataclasses import dataclass
from typing import Callable

from hosepipe.system_daemon import (CONTROL_DIRECTORY_ENVIRONMENT_VARIABLE, DEFAULT_CONTROL_DIRECTORY,
                                    DEFAULT_INTERFACE, INTERFACE_ENVIRONMENT_VARIABLE)
from hosepipe.systemd_notify import notify_systemd
from hosepipe.wpa_socket import MAX_REPLY_BYTES, psk_hex

__all__ = ['AIR', 'AirNetwork', 'FakeSupplicant', 'FakeWifiServer', 'air_listing', 'main']

STATE_PATH_ENVIRONMENT_VARIABLE = 'HOSEPIPE_FAKE_WIFI_STATE'
DEFAULT_STATE_PATH = '/var/lib/hosepipe-fake-wifi/state.json'
ADDRESS = '10.0.2.15'  # what QEMU's user-mode network hands out
ASSOCIATING_SECONDS = 1.0
HANDSHAKE_SECONDS = 1.0
ADDRESS_DELAY_SECONDS = 1.0  # COMPLETED comes before DHCP has given an address
REJECTED_SECONDS = 1.0  # DISCONNECTED shows this long after a rejected key, then SCANNING
MAX_SSID_BYTES = 32
PSK_HEX_DIGITS = 64
SCAN_JITTER_DBM = 1  # every scan reports slightly different levels, as a real one does
FIRST_PRINTABLE = 0x20
LAST_PRINTABLE = 0x7E
SERVER_POLL_SECONDS = 1.0  # how often the serve loop looks at its stop flag

CURRENT_FLAG = '[CURRENT]'
DISABLED_FLAG = '[DISABLED]'
OK = 'OK'
FAIL = 'FAIL'
SCAN_HEADER = 'bssid / frequency / signal level / flags / ssid'
LIST_HEADER = 'network id / ssid / bssid / flags'
_HEX = re.compile(r'(?:[0-9a-fA-F]{2})+')

_LOG = logging.getLogger('hosepipe.simulator.fake_wifi')


@dataclass(frozen=True)
class AirNetwork:
    ssid: str
    signal_dbm: int
    frequency_mhz: int
    bssid: str  # from the locally administered range (second digit 2)
    passphrase: str | None  # None: an open network, or a secured one whose passphrase nobody knows

    secured: bool = True

    @property
    def flags(self) -> str:
        return '[WPA2-PSK-CCMP][ESS]' if self.secured else '[ESS]'


# Susedia is secured with a passphrase nobody knows, so a connection to it always fails.
AIR = (
    AirNetwork('Garden', -52, 2437, '02:00:5e:10:00:01', 'hosepipe1'),
    AirNetwork('House 5G', -61, 5180, '02:00:5e:10:00:02', 'correct horse'),
    AirNetwork('Susedia', -79, 2412, '02:00:5e:10:00:03', None),
    AirNetwork('Cafe open', -70, 2462, '02:00:5e:10:00:04', None, secured=False),
    AirNetwork('Ďaleká sieť ☂', -88, 2447, '02:00:5e:10:00:05', 'dazdnik88'),
)


def escape_ssid(ssid: bytes) -> str:
    """An SSID as wpa_supplicant prints it: quote, backslash and every byte outside printable ASCII escaped."""
    printable = []
    for byte in ssid:
        if byte in (ord('\\'), ord('"')):
            printable.append('\\' + chr(byte))
        elif FIRST_PRINTABLE <= byte <= LAST_PRINTABLE:
            printable.append(chr(byte))
        else:
            printable.append(f'\\x{byte:02x}')
    return ''.join(printable)


def air_listing() -> list[dict]:
    """What the simulator page shows: the networks in the air and the passphrase to type for each."""
    return [{'ssid': network.ssid, 'signal_dbm': network.signal_dbm, 'secured': network.secured,
             'passphrase': network.passphrase} for network in AIR]


@dataclass
class _Network:
    ssid: bytes | None = None
    psk: str | None = None
    open: bool = False
    enabled: bool = False


@dataclass(frozen=True)
class _Attempt:
    network_id: int
    started_at: float


def _scan_jitter(scan_count: int, index: int) -> int:
    return (scan_count + index * 2) % (2 * SCAN_JITTER_DBM + 1) - SCAN_JITTER_DBM


class FakeSupplicant:
    """handle(command, now) answers one control-interface command; `now` is a monotonic time in seconds."""

    def __init__(self, state_path: str, now: Callable[[], float]) -> None:
        self._state_path = state_path
        self._networks: dict[int, _Network] = {}
        self._next_id = 0
        self._attempt: _Attempt | None = None
        self._scan_count = 0
        self._commands = {
            'PING': lambda arguments, now: 'PONG', 'SCAN': self._scan, 'SCAN_RESULTS': self._scan_results,
            'LIST_NETWORKS': self._list_networks, 'ADD_NETWORK': self._add_network,
            'SET_NETWORK': self._set_network, 'SELECT_NETWORK': self._select_network,
            'ENABLE_NETWORK': self._enable_network, 'DISABLE_NETWORK': self._disable_network,
            'REMOVE_NETWORK': self._remove_network, 'SAVE_CONFIG': self._save_config, 'STATUS': self._status,
            'SIGNAL_POLL': self._signal_poll, 'RECONFIGURE': self._reconfigure,
        }
        self._load_saved_networks()
        self._connect_to_first_enabled(now())

    def handle(self, command: str, now: float) -> str:
        words = command.split()
        handler = self._commands.get(words[0]) if words else None
        if handler is None:
            return 'UNKNOWN COMMAND'
        return handler(words[1:], now)

    # Scanning

    def _scan(self, arguments: list[str], now: float) -> str:
        self._scan_count += 1
        return OK

    def _scan_results(self, arguments: list[str], now: float) -> str:
        rows = [SCAN_HEADER]
        for index, network in enumerate(AIR):
            signal_dbm = network.signal_dbm + _scan_jitter(self._scan_count, index)
            rows.append('\t'.join([network.bssid, str(network.frequency_mhz), str(signal_dbm), network.flags,
                                   escape_ssid(network.ssid.encode('utf-8'))]))
        return '\n'.join(rows)

    # Stored networks

    def _list_networks(self, arguments: list[str], now: float) -> str:
        rows = [LIST_HEADER]
        for network_id, network in self._networks.items():
            flags = ''.join([CURRENT_FLAG if self._is_completed(network_id, now) else '',
                             DISABLED_FLAG if not network.enabled else ''])
            rows.append('\t'.join([str(network_id), escape_ssid(network.ssid or b''), 'any', flags]))
        return '\n'.join(rows)

    def _add_network(self, arguments: list[str], now: float) -> str:
        network_id = self._next_id
        self._next_id += 1
        self._networks[network_id] = _Network()
        return str(network_id)

    def _set_network(self, arguments: list[str], now: float) -> str:
        if len(arguments) != 3:
            return FAIL
        network = self._find(arguments[0])
        field, value = arguments[1], arguments[2]
        if network is None:
            return FAIL
        if field == 'ssid' and _HEX.fullmatch(value) and len(value) <= 2 * MAX_SSID_BYTES:
            network.ssid = bytes.fromhex(value)
        elif field == 'psk' and re.fullmatch(f'[0-9a-fA-F]{{{PSK_HEX_DIGITS}}}', value):
            network.psk, network.open = value.lower(), False
        elif field == 'key_mgmt' and value == 'NONE':
            network.psk, network.open = None, True
        else:
            return FAIL
        return OK

    def _select_network(self, arguments: list[str], now: float) -> str:
        network_id = self._id_of(arguments)
        if network_id is None:
            return FAIL
        for other_id, other in self._networks.items():
            other.enabled = other_id == network_id
        self._attempt = _Attempt(network_id, now)
        return OK

    def _enable_network(self, arguments: list[str], now: float) -> str:
        network_id = self._id_of(arguments)
        if network_id is None:
            return FAIL
        self._networks[network_id].enabled = True
        if self._attempt is None:
            self._attempt = _Attempt(network_id, now)
        return OK

    def _disable_network(self, arguments: list[str], now: float) -> str:
        network_id = self._id_of(arguments)
        if network_id is None:
            return FAIL
        self._networks[network_id].enabled = False
        self._drop_attempt_for(network_id)
        return OK

    def _remove_network(self, arguments: list[str], now: float) -> str:
        if arguments == ['all']:
            self._networks.clear()
            self._attempt = None
            return OK
        network_id = self._id_of(arguments)
        if network_id is None:
            return FAIL
        del self._networks[network_id]
        self._drop_attempt_for(network_id)
        return OK

    def _find(self, text: str) -> _Network | None:
        return self._networks.get(int(text)) if text.isascii() and text.isdigit() else None

    def _id_of(self, arguments: list[str]) -> int | None:
        if len(arguments) != 1 or self._find(arguments[0]) is None:
            return None
        return int(arguments[0])

    def _drop_attempt_for(self, network_id: int) -> None:
        if self._attempt is not None and self._attempt.network_id == network_id:
            self._attempt = None

    # Saving

    def _save_config(self, arguments: list[str], now: float) -> str:
        try:
            self._write_state()
        except OSError as error:
            _LOG.warning('cannot save %s: %s', self._state_path, error)
            return FAIL
        return OK

    def _reconfigure(self, arguments: list[str], now: float) -> str:
        self._load_saved_networks()
        self._connect_to_first_enabled(now)
        return OK

    def _write_state(self) -> None:
        document = {'next_id': self._next_id,
                    'networks': [{'id': network_id, 'ssid': (network.ssid or b'').hex(), 'psk': network.psk,
                                  'open': network.open, 'enabled': network.enabled}
                                 for network_id, network in self._networks.items()]}
        directory = os.path.dirname(self._state_path) or '.'
        descriptor, temporary_path = tempfile.mkstemp(dir=directory, prefix='.state-')
        try:
            with os.fdopen(descriptor, 'w', encoding='utf-8') as file:
                json.dump(document, file)
                file.flush()
                os.fsync(file.fileno())  # a power cut in the simulator must keep what SAVE_CONFIG promised
            os.replace(temporary_path, self._state_path)
        except BaseException:
            if os.path.exists(temporary_path):
                os.unlink(temporary_path)
            raise
        self._sync_directory(directory)

    @staticmethod
    def _sync_directory(directory: str) -> None:
        descriptor = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def _load_saved_networks(self) -> None:
        self._networks = {}
        self._attempt = None
        try:
            with open(self._state_path, encoding='utf-8') as file:
                document = json.load(file)
            saved = {int(entry['id']): _Network(bytes.fromhex(entry['ssid']) or None, entry['psk'],
                                                bool(entry['open']), bool(entry['enabled']))
                     for entry in document['networks']}
            self._next_id = max(self._next_id, int(document['next_id']))
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError, TypeError) as error:
            _LOG.warning('ignoring the unreadable state file %s: %s', self._state_path, error)
            return
        self._networks = saved

    def _connect_to_first_enabled(self, now: float) -> None:
        enabled = [network_id for network_id, network in self._networks.items() if network.enabled]
        if enabled:
            self._attempt = _Attempt(enabled[0], now)

    # Connecting

    def _air_network(self, network_id: int) -> AirNetwork | None:
        ssid = self._networks[network_id].ssid
        return next((air for air in AIR if air.ssid.encode('utf-8') == ssid), None)

    def _key_is_accepted(self, network: _Network, air: AirNetwork) -> bool:
        if not air.secured:
            return network.open
        if air.passphrase is None:
            return False  # nobody knows it
        return network.psk == psk_hex(air.passphrase, air.ssid)

    def _wpa_state(self, now: float) -> str:
        """The state of the current attempt, from the time since it started."""
        if self._attempt is None:
            return 'DISCONNECTED'
        air = self._air_network(self._attempt.network_id)
        if air is None:
            return 'SCANNING'  # the network is not in the air: it is looked for for ever
        elapsed = now - self._attempt.started_at
        if elapsed < ASSOCIATING_SECONDS:
            return 'ASSOCIATING'
        handshake_seconds = HANDSHAKE_SECONDS if air.secured else 0.0
        if elapsed < ASSOCIATING_SECONDS + handshake_seconds:
            return '4WAY_HANDSHAKE'
        if self._key_is_accepted(self._networks[self._attempt.network_id], air):
            return 'COMPLETED'
        if elapsed < ASSOCIATING_SECONDS + handshake_seconds + REJECTED_SECONDS:
            return 'DISCONNECTED'
        return 'SCANNING'

    def _is_completed(self, network_id: int, now: float) -> bool:
        return (self._attempt is not None and self._attempt.network_id == network_id
                and self._wpa_state(now) == 'COMPLETED')

    def _status(self, arguments: list[str], now: float) -> str:
        state = self._wpa_state(now)
        lines = [f'wpa_state={state}']
        if state != 'COMPLETED':
            return '\n'.join(lines) + '\n'
        network_id = self._attempt.network_id
        air = self._air_network(network_id)
        lines = [f'bssid={air.bssid}', f'freq={air.frequency_mhz}', f'ssid={escape_ssid(air.ssid.encode("utf-8"))}',
                 f'id={network_id}', 'mode=station', *lines]
        if now - self._attempt.started_at >= self._address_after(air):
            lines.append(f'ip_address={ADDRESS}')
        return '\n'.join(lines) + '\n'

    @staticmethod
    def _address_after(air: AirNetwork) -> float:
        handshake_seconds = HANDSHAKE_SECONDS if air.secured else 0.0
        return ASSOCIATING_SECONDS + handshake_seconds + ADDRESS_DELAY_SECONDS

    def _signal_poll(self, arguments: list[str], now: float) -> str:
        if self._attempt is None or not self._is_completed(self._attempt.network_id, now):
            return FAIL
        air = self._air_network(self._attempt.network_id)
        return f'RSSI={air.signal_dbm}\nFREQUENCY={air.frequency_mhz}\n'


class FakeWifiServer:
    """The control interface: one datagram in, one reply datagram out to the sender's bound address."""

    def __init__(self, supplicant: FakeSupplicant, control_path: str,
                 now: Callable[[], float] = time.monotonic) -> None:
        self._supplicant = supplicant
        self._control_path = control_path
        self._now = now
        self._socket = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self._socket.settimeout(SERVER_POLL_SECONDS)
        # A socket file left by a crash would make bind fail with "address in use".
        if os.path.exists(control_path):
            os.unlink(control_path)
        self._socket.bind(control_path)

    def serve_one(self) -> None:
        """Answers one datagram, or returns after SERVER_POLL_SECONDS without one."""
        try:
            command, sender = self._socket.recvfrom(MAX_REPLY_BYTES)
        except TimeoutError:
            return
        if not sender:
            _LOG.warning('a command came from a socket without an address, so it cannot be answered')
            return
        reply = self._supplicant.handle(command.decode('utf-8', errors='replace'), self._now())
        try:
            self._socket.sendto(reply.encode('utf-8'), sender)
        except OSError as error:
            _LOG.warning('cannot answer %s: %s', sender, error)

    def close(self) -> None:
        self._socket.close()
        if os.path.exists(self._control_path):
            os.unlink(self._control_path)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(name)s: %(message)s')
    stop_event = threading.Event()
    for signal_number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signal_number, lambda _number, _frame: stop_event.set())
    control_directory = os.environ.get(CONTROL_DIRECTORY_ENVIRONMENT_VARIABLE, DEFAULT_CONTROL_DIRECTORY)
    interface = os.environ.get(INTERFACE_ENVIRONMENT_VARIABLE, DEFAULT_INTERFACE)
    state_path = os.environ.get(STATE_PATH_ENVIRONMENT_VARIABLE, DEFAULT_STATE_PATH)
    server = FakeWifiServer(FakeSupplicant(state_path, time.monotonic), os.path.join(control_directory, interface))
    try:
        notify_systemd('READY=1')
        while not stop_event.is_set():
            server.serve_one()
    finally:
        server.close()


if __name__ == '__main__':
    main()
