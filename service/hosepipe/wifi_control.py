"""Wi-Fi operations on top of wpa_supplicant's control interface.

Connecting is transactional: the network in use stays stored until the new one has an address. A failed attempt
is rolled back, so a mistyped passphrase on the touch screen never leaves the appliance offline.

No message or log line here holds a passphrase or the text of a SET_NETWORK command.
"""
from __future__ import annotations

import logging
from typing import Callable, Protocol

from hosepipe import wpa_socket
from hosepipe.system_protocol import (MAX_SCAN_NETWORKS, ErrorKind, WifiNetwork, WifiStatus,
                                      is_displayable_ssid)
from hosepipe.wpa_socket import (COMPLETED_STATE, ScanEntry, StoredNetwork, WpaError, parse_networks,
                                 parse_scan_results, parse_signal_poll, parse_status, psk_hex, ssid_hex)

SCAN_WAIT_SECONDS = 8.0
SCAN_POLL_SECONDS = 1.0
CONNECT_WAIT_SECONDS = 20.0
CONNECT_POLL_SECONDS = 0.5
BUSY_REPLY = 'FAIL-BUSY'
HANDSHAKE_STATE = '4WAY_HANDSHAKE'
ASSOCIATING_STATE = 'ASSOCIATING'
DISCONNECTED_STATE = 'DISCONNECTED'
# ASSOCIATING -> DISCONNECTED this many times without a handshake finishing is how a rejected key shows up
# when the failure events cannot be read.
REPEATED_REJECTIONS = 2

_LOG = logging.getLogger('hosepipe.wifi_control')


class WifiError(Exception):
    """A Wi-Fi request failed in a way the display can tell the person about."""

    def __init__(self, kind: ErrorKind, message: str) -> None:
        super().__init__(message)
        self.kind = kind


class WpaPort(Protocol):
    def request(self, command: str) -> str: ...

    def request_ok(self, command: str) -> None: ...


def build_networks(entries: list[ScanEntry], known_ssids: set[str]) -> list[WifiNetwork]:
    """One entry per SSID (its strongest), strongest first; hidden (empty) and undrawable SSIDs left out."""
    strongest: dict[str, ScanEntry] = {}
    for entry in entries:
        if entry.ssid and is_displayable_ssid(entry.ssid) and (entry.ssid not in strongest or entry.signal_dbm > strongest[entry.ssid].signal_dbm):
            strongest[entry.ssid] = entry
    ranked = sorted(strongest.values(), key=lambda entry: entry.signal_dbm, reverse=True)
    return [WifiNetwork(entry.ssid, entry.signal_dbm, entry.secured, entry.ssid in known_ssids)
            for entry in ranked[:MAX_SCAN_NETWORKS]]


class _Attempt:
    """What was seen while waiting for one connection, to tell a rejected key from a weak signal."""

    def __init__(self) -> None:
        self.saw_handshake = False
        self.rejections = 0
        self._previous_state = ''

    def observe(self, state: str) -> None:
        if state == HANDSHAKE_STATE:
            self.saw_handshake = True
        if self._previous_state == ASSOCIATING_STATE and state == DISCONNECTED_STATE:
            self.rejections += 1
        self._previous_state = state

    def probably_wrong_passphrase(self) -> bool:
        # A heuristic: wpa_supplicant's events would say so, but reading them needs an attached socket and a
        # reader loop. A handshake that never completes, or repeated association failures, is what a wrong key
        # looks like; a weak signal usually fails earlier and shows neither.
        return self.saw_handshake or self.rejections >= REPEATED_REJECTIONS


class WifiControl:
    def __init__(self, wpa: WpaPort, sleep: Callable[[float], None], monotonic: Callable[[], float]) -> None:
        self._wpa = wpa
        self._sleep = sleep
        self._monotonic = monotonic

    def status(self) -> WifiStatus:
        fields = parse_status(self._wpa.request('STATUS'))
        ssid = fields.get('ssid') and wpa_socket.decode_ssid(fields['ssid'])
        if fields.get('wpa_state') != COMPLETED_STATE or not ssid:
            return WifiStatus(False, None, None, None)
        return WifiStatus(True, ssid, self._signal_dbm(), fields.get('ip_address') or None)

    def scan(self) -> list[WifiNetwork]:
        """Starts a scan and returns what it found, strongest first.

        wpa_supplicant keeps the results of the previous scan until the new one is done, and the finish event
        cannot be read here: results count as new when they differ from those before the scan. If nothing
        differs within the wait (a quiet, stable place), the last results are returned as they are.
        """
        before = self._wpa.request('SCAN_RESULTS')
        # FAIL-BUSY: a scan is already running, its results are what is waited for. Any other refusal is real.
        reply = self._wpa.request('SCAN')
        if reply != wpa_socket.OK_REPLY and reply != BUSY_REPLY:
            raise WifiError(ErrorKind.FAILED, 'wpa_supplicant refused to scan')
        latest = self._poll_scan_results(before)
        return build_networks(parse_scan_results(latest), self._known_ssids())

    def connect(self, ssid: str, passphrase: str | None) -> None:
        """Connects to `ssid` (an open network when passphrase is None); raises WifiError.

        The other stored networks are removed only once the new one works and is saved.
        """
        self._refuse_unseen(ssid)
        previous = next((network for network in self._stored() if network.current), None)
        new_id = self._add_network()
        try:
            self._configure(new_id, ssid, passphrase)
            self._wpa.request_ok(f'SELECT_NETWORK {new_id}')  # this disables the others
            self._await_connection(new_id, ssid, passphrase is not None)
        except BaseException:
            self._roll_back(new_id, previous)
            raise
        self._commit(new_id)

    def forget(self) -> None:
        """Removes every stored network (the appliance keeps one) and saves, which disconnects."""
        stored = self._stored()
        if not stored:
            return  # nothing changed: a SAVE_CONFIG would only wear the flash
        for network in stored:
            self._wpa.request_ok(f'REMOVE_NETWORK {network.network_id}')
        self._save()

    def _signal_dbm(self) -> int | None:
        try:
            return parse_signal_poll(self._wpa.request('SIGNAL_POLL'))
        except WpaError as error:
            _LOG.info('no signal level: %s', error)
            return None

    def _stored(self) -> list[StoredNetwork]:
        return parse_networks(self._wpa.request('LIST_NETWORKS'))

    def _known_ssids(self) -> set[str]:
        return {network.ssid for network in self._stored()}

    def _poll_scan_results(self, before: str) -> str:
        deadline = self._monotonic() + SCAN_WAIT_SECONDS
        latest = before
        while self._monotonic() < deadline:
            self._sleep(SCAN_POLL_SECONDS)
            reply = self._wpa.request('SCAN_RESULTS')
            if reply.startswith('FAIL'):
                continue  # busy: asked again after the next pause
            latest = reply
            if parse_scan_results(latest) and latest != before:
                break
        return latest

    def _refuse_unseen(self, ssid: str) -> None:
        # Only a scan that found something can say the network is not there; with no results at all the
        # attempt is simply made.
        seen = parse_scan_results(self._wpa.request('SCAN_RESULTS'))
        if seen and ssid not in {entry.ssid for entry in seen}:
            raise WifiError(ErrorKind.NOT_FOUND, 'the network was not found in the last scan')

    def _add_network(self) -> str:
        new_id = self._wpa.request('ADD_NETWORK')
        if not new_id.isdigit():
            raise WifiError(ErrorKind.FAILED, 'wpa_supplicant could not add a network')
        return new_id

    def _configure(self, network_id: str, ssid: str, passphrase: str | None) -> None:
        self._wpa.request_ok(f'SET_NETWORK {network_id} ssid {ssid_hex(ssid)}')
        if passphrase is None:
            self._wpa.request_ok(f'SET_NETWORK {network_id} key_mgmt NONE')
        else:
            self._wpa.request_ok(f'SET_NETWORK {network_id} psk {psk_hex(passphrase, ssid)}')

    def _await_connection(self, network_id: str, ssid: str, secured: bool) -> None:
        """Polls STATUS until the new network is COMPLETED with an address: DHCP is done by systemd-networkd, so
        the address shows the link is usable."""
        attempt = _Attempt()
        deadline = self._monotonic() + CONNECT_WAIT_SECONDS
        while True:
            fields = parse_status(self._wpa.request('STATUS'))
            state = fields.get('wpa_state', '')
            attempt.observe(state)
            if state == COMPLETED_STATE and fields.get('id', network_id) == network_id \
                    and wpa_socket.decode_ssid(fields.get('ssid', '')) == ssid and fields.get('ip_address'):
                return
            if self._monotonic() >= deadline:
                break
            self._sleep(CONNECT_POLL_SECONDS)
        if secured and attempt.probably_wrong_passphrase():
            raise WifiError(ErrorKind.WRONG_PASSPHRASE, 'could not connect: probably the passphrase is wrong')
        raise WifiError(ErrorKind.TIMEOUT, 'could not connect: wrong passphrase or weak signal')

    def _commit(self, new_id: str) -> None:
        """The connection works. Saved first with the old network still stored, so a failure here leaves a
        working connection and the old way back; the old networks go only after that."""
        self._wpa.request_ok(f'ENABLE_NETWORK {new_id}')
        self._save()
        for network in self._stored():
            if network.network_id != new_id:
                self._wpa.request_ok(f'REMOVE_NETWORK {network.network_id}')
        self._save()

    def _save(self) -> None:
        try:
            self._wpa.request_ok('SAVE_CONFIG')
        except WpaError as error:
            _LOG.warning('SAVE_CONFIG failed: %s', error)
            raise WifiError(ErrorKind.FAILED,
                            'connected, but the network could not be saved and will not survive a restart') from error

    def _roll_back(self, new_id: str, previous: StoredNetwork | None) -> None:
        """Brings the old connection back. Every step is tried; a failing one is logged, never raised over the
        error that made the rollback necessary."""
        steps = [f'REMOVE_NETWORK {new_id}']
        if previous is not None:
            steps += [f'SELECT_NETWORK {previous.network_id}', f'ENABLE_NETWORK {previous.network_id}']
        for step in steps:
            try:
                self._wpa.request_ok(step)
            except Exception as error:  # noqa: BLE001 - see above
                _LOG.error('rollback step %s failed: %s', wpa_socket.command_name(step), error)
