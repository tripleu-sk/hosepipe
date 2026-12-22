"""TLS and link-status helpers of the MQTT bridge.

- Two trust modes for the broker: the system's certificate store with the host name checked, or one pinned
  certificate (self-signed or not) that the user confirmed by its fingerprint on the display.
- What the broker offers can be read without sending it anything: a TLS handshake carries no login.
- LinkReporter and LinkTracker turn what happens on the connection into the status file the display shows.

Nothing here reads or writes the password; the status files hold no secrets.
"""
from __future__ import annotations

import enum
import logging
import os
import socket
import ssl
import tempfile
from typing import Callable

from hosepipe import mqtt_link
from hosepipe.mqtt_link import LinkState, LinkStatus

NETWORK_TIMEOUT_SECONDS = 5.0
OFFER_RETRY_SECONDS = 60.0
MINIMUM_TLS_VERSION = ssl.TLSVersion.TLSv1_2
# World-readable on purpose: the system helper and the display run as other users and only read these.
PUBLIC_FILE_MODE = 0o644
# CONNACK return codes (MQTT 3.1.1: 4 and 5) and reason codes (MQTT 5: 134 and 135) for a refused login.
LOGIN_REFUSED_REASON_VALUES = frozenset({4, 5, 134, 135})

_LOG = logging.getLogger('hosepipe.mqtt_tls')


class ProbeOutcome(enum.Enum):
    REACHABLE = 'reachable'
    UNREACHABLE = 'unreachable'  # name, network, port, timeout, or no TLS answer
    CERTIFICATE_REJECTED = 'certificate_rejected'  # the broker answered, but its certificate is not trusted


def system_context() -> ssl.SSLContext:
    """System certificate store; the certificate must be valid for the host name."""
    context = ssl.create_default_context()
    context.minimum_version = MINIMUM_TLS_VERSION
    return context


def pinned_context(pem_path: str) -> ssl.SSLContext:
    """Trusts exactly the certificate in `pem_path`, whatever its host name or issuer.

    It is its own trust anchor (PARTIAL_CHAIN), so OpenSSL still proves the broker holds that certificate's
    private key before paho sends the login.
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = MINIMUM_TLS_VERSION
    context.check_hostname = False
    context.verify_mode = ssl.CERT_REQUIRED
    context.load_verify_locations(cafile=pem_path)
    context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    return context


def fetch_offered_certificate(host: str, port: int, timeout: float = NETWORK_TIMEOUT_SECONDS) -> str:
    """The broker's certificate in PEM form. Only the handshake runs, with verification off: this is for
    showing the user a fingerprint, so nothing is sent that could carry a login. Raises OSError or ValueError."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = MINIMUM_TLS_VERSION
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with socket.create_connection((host, port), timeout=timeout) as connection:
        with context.wrap_socket(connection, server_hostname=host) as secured:
            der_certificate = secured.getpeercert(binary_form=True)
    if not der_certificate:
        raise ssl.SSLError('the broker offered no certificate')
    return ssl.DER_cert_to_PEM_cert(der_certificate)


def probe(host: str, port: int, context: ssl.SSLContext, timeout: float = NETWORK_TIMEOUT_SECONDS) -> ProbeOutcome:
    """Tries a handshake with `context`; paho's on_connect_fail gives no reason, this finds one."""
    try:
        with socket.create_connection((host, port), timeout=timeout) as connection:
            with context.wrap_socket(connection, server_hostname=host):
                return ProbeOutcome.REACHABLE
    except ssl.SSLCertVerificationError:
        return ProbeOutcome.CERTIFICATE_REJECTED
    except (OSError, ValueError):  # ssl.SSLError is an OSError; ValueError: a host name that cannot be encoded
        return ProbeOutcome.UNREACHABLE


def pin_confirmed(certificate_fingerprint: str | None, path: str = mqtt_link.PINNED_CERTIFICATE_PATH) -> bool:
    """Whether the file at `path` holds the certificate with the configured fingerprint."""
    if not certificate_fingerprint:
        return False
    try:
        with open(path, encoding='ascii') as certificate_file:
            return mqtt_link.pem_fingerprint(certificate_file.read()) == certificate_fingerprint
    except (OSError, ValueError):  # missing, unreadable, or not a certificate
        return False


def _write_atomically(path: str, data: bytes) -> bool:
    """A reader sees the old file or the new one, never half of it. Failures are logged, not raised: the
    display losing its status line must not stop the bridge."""
    temporary = None
    try:
        descriptor, temporary = tempfile.mkstemp(dir=os.path.dirname(path), prefix='.tmp-')
        with os.fdopen(descriptor, 'wb') as temporary_file:
            os.fchmod(temporary_file.fileno(), PUBLIC_FILE_MODE)
            temporary_file.write(data)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        os.replace(temporary, path)
    except OSError as error:
        _LOG.warning('cannot write %s: %s', path, error)
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass  # already gone, or the directory is unusable: nothing left to clean
        return False
    return True


def write_status(status: LinkStatus, path: str = mqtt_link.STATUS_PATH) -> bool:
    return _write_atomically(path, mqtt_link.encode_status(status))


def write_offered_certificate(pem: str, path: str = mqtt_link.OFFERED_CERTIFICATE_PATH) -> bool:
    return _write_atomically(path, pem.encode('ascii'))


class LinkReporter:
    """Writes the status when it differs from the one written last; a failed write is tried again next time."""

    def __init__(self, broker_url: str | None, write: Callable[[LinkStatus], bool]) -> None:
        self._broker_url = broker_url
        self._write = write
        self._last: LinkStatus | None = None

    def report(self, state: LinkState, offered_fingerprint: str | None = None) -> None:
        status = LinkStatus(state, self._broker_url, offered_fingerprint)
        if status == self._last:
            return
        if self._write(status):
            self._last = status


def offer_certificate(config, reporter: LinkReporter) -> None:
    """Shows the user what the broker offers: the certificate goes to OFFERED_CERTIFICATE_PATH and its
    fingerprint into the status. Without a configured fingerprint it is new (UNCONFIRMED), otherwise it is the
    one that does not match (CHANGED)."""
    try:
        pem = fetch_offered_certificate(config.host, config.port)
        fingerprint = mqtt_link.pem_fingerprint(pem)
    except (OSError, ValueError) as error:
        _LOG.warning('cannot read the broker certificate: %s', error)
        reporter.report(LinkState.UNREACHABLE)
        return
    write_offered_certificate(pem)
    state = LinkState.CERTIFICATE_CHANGED if config.certificate_fingerprint else LinkState.CERTIFICATE_UNCONFIRMED
    reporter.report(state, fingerprint)


class LinkTracker:
    """Translates what happens on the broker connection into link states. Used from the main loop only.

    `context` is the one paho connects with (None for a plain connection), so a probe judges the same way.
    """

    def __init__(self, config, reporter: LinkReporter, context: ssl.SSLContext | None) -> None:
        self._config = config
        self._reporter = reporter
        self._context = context
        self._was_connected = False

    def connected(self) -> None:
        self._was_connected = True
        self._reporter.report(LinkState.CONNECTED)

    def refused(self, reason_value: int | None) -> None:
        refused_login = reason_value in LOGIN_REFUSED_REASON_VALUES
        self._reporter.report(LinkState.LOGIN_REFUSED if refused_login else LinkState.UNREACHABLE)

    def disconnected(self) -> None:
        # Only a link that was up is "connecting" again; after a refusal paho disconnects too, and the
        # refusal is the more useful thing to show.
        if self._was_connected:
            self._was_connected = False
            self._reporter.report(LinkState.CONNECTING)

    def connect_failed(self) -> None:
        if self._context is None:
            self._reporter.report(LinkState.UNREACHABLE)
            return
        outcome = probe(self._config.host, self._config.port, self._context)
        if outcome is not ProbeOutcome.CERTIFICATE_REJECTED:
            self._reporter.report(LinkState.UNREACHABLE)
        elif self._config.pin_certificate:
            offer_certificate(self._config, self._reporter)
        else:
            self._reporter.report(LinkState.CERTIFICATE_INVALID)
