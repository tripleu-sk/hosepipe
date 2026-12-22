"""The Home Assistant link, as the MQTT bridge, the system helper and the display all see it.

- The broker address is one URL: mqtts://<host>[:<port>] (encrypted) or mqtt://<host>[:<port>] (plain).
- The broker's certificate is trusted either through the system's certificate store, or, for a self-signed
  certificate, by its SHA-256 fingerprint confirmed once on the display ("pinned").
- The bridge writes how the link is doing to STATUS_PATH; the system helper reads it for the display.
- The connection keys of mqtt.toml (CONNECTION_KEYS) are written by the system helper with render_toml.

Nothing here does I/O except the small file helpers at the end.
"""
from __future__ import annotations

import enum
import hashlib
import json
import string
import unicodedata
from dataclasses import dataclass
from urllib.parse import urlsplit

TLS_SCHEME = 'mqtts'
PLAIN_SCHEME = 'mqtt'
DEFAULT_TLS_PORT = 8883
DEFAULT_PLAIN_PORT = 1883
MAX_PORT = 65535
MAX_HOST_LENGTH = 253
MAX_URL_LENGTH = 300
MAX_LOGIN_CHARACTERS = 256
FINGERPRINT_HEX_LENGTH = 64
FINGERPRINT_GROUP = 4
RECOMMENDED_BROKER_URL = 'mqtts://homeassistant.local:8883'
STATUS_PATH = '/run/hosepipe-mqtt/status.json'
MAX_STATUS_BYTES = 4096
# Pinning: the certificate the broker offered while none was confirmed (or another than the confirmed one), written
# by the bridge; and the confirmed one, copied there by the system helper once the display confirmed its
# fingerprint. The bridge trusts exactly that certificate (as its own trust anchor, so OpenSSL checks the broker
# holds its key before any login is sent); its host name is not checked, which is what a self-signed one needs.
OFFERED_CERTIFICATE_PATH = '/run/hosepipe-mqtt/offered-certificate.pem'
PINNED_CERTIFICATE_PATH = '/etc/hosepipe/broker-certificate.pem'
MAX_CERTIFICATE_BYTES = 65536

# The keys of mqtt.toml that the display edits (through the system helper). Every other key of the file (topics,
# weather, minutes) is kept as it is when the helper saves.
KEY_ENABLED = 'enabled'
KEY_BROKER_URL = 'broker_url'
KEY_USERNAME = 'username'
KEY_PASSWORD = 'password'
KEY_PIN_CERTIFICATE = 'pin_certificate'
KEY_CERTIFICATE_FINGERPRINT = 'certificate_fingerprint'
CONNECTION_KEYS = (KEY_ENABLED, KEY_BROKER_URL, KEY_USERNAME, KEY_PASSWORD, KEY_PIN_CERTIFICATE,
                   KEY_CERTIFICATE_FINGERPRINT)
# The older form of the address, still read by the bridge; the helper replaces it with broker_url when it saves.
LEGACY_ADDRESS_KEYS = ('host', 'port', 'tls')


class BrokerUrlError(ValueError):
    """The text is not a broker URL this device can use. The message names the problem, never echoes secrets."""


@dataclass(frozen=True)
class BrokerAddress:
    tls: bool
    host: str
    port: int

    @property
    def url(self) -> str:
        scheme = TLS_SCHEME if self.tls else PLAIN_SCHEME
        host = f'[{self.host}]' if ':' in self.host else self.host  # an IPv6 address
        return f'{scheme}://{host}:{self.port}'


def default_port(tls: bool) -> int:
    return DEFAULT_TLS_PORT if tls else DEFAULT_PLAIN_PORT


def parse_broker_url(text: str) -> BrokerAddress:
    """mqtts://host[:port] or mqtt://host[:port]; a missing port is the scheme's standard one. Surrounding spaces
    are ignored, the scheme is case-insensitive. No login, path, query or fragment in the URL."""
    if not isinstance(text, str):
        raise BrokerUrlError('the broker address must be text')
    text = text.strip()
    if not text:
        raise BrokerUrlError('the broker address is empty')
    if len(text) > MAX_URL_LENGTH:
        raise BrokerUrlError(f'the broker address is longer than {MAX_URL_LENGTH} characters')
    if any(character.isspace() or unicodedata.category(character) == 'Cc' for character in text):
        raise BrokerUrlError('the broker address must not contain spaces or control characters')
    if '://' not in text:
        raise BrokerUrlError('the broker address needs mqtts:// or mqtt:// in front')
    parts = urlsplit(text)
    scheme = parts.scheme.lower()
    if scheme not in (TLS_SCHEME, PLAIN_SCHEME):
        raise BrokerUrlError('the broker address must start with mqtts:// or mqtt://')
    if parts.username is not None or parts.password is not None or '@' in parts.netloc:
        raise BrokerUrlError('the login goes into its own fields, not into the broker address')
    if parts.path not in ('', '/') or parts.query or parts.fragment:
        raise BrokerUrlError('the broker address must not have a path, query or fragment')
    host = parts.hostname
    if not host or len(host) > MAX_HOST_LENGTH:
        raise BrokerUrlError('the broker address has no host name or IP address')
    try:
        port = parts.port
    except ValueError:
        raise BrokerUrlError(f'the port must be a number from 1 to {MAX_PORT}') from None
    tls = scheme == TLS_SCHEME
    if port is None:
        port = default_port(tls)
    if not 1 <= port <= MAX_PORT:
        raise BrokerUrlError(f'the port must be a number from 1 to {MAX_PORT}')
    return BrokerAddress(tls=tls, host=host, port=port)


def normalise_fingerprint(text: str) -> str:
    """64 lowercase hex digits from a fingerprint written with or without colons or spaces."""
    if not isinstance(text, str):
        raise ValueError('the certificate fingerprint must be text')
    compact = ''.join(character for character in text if character not in ': ').lower()
    if len(compact) != FINGERPRINT_HEX_LENGTH or any(character not in string.hexdigits for character in compact):
        raise ValueError(f'the certificate fingerprint must be {FINGERPRINT_HEX_LENGTH} hexadecimal digits (SHA-256)')
    return compact


def certificate_fingerprint(der_certificate: bytes) -> str:
    """The SHA-256 fingerprint of a certificate in DER form, as normalise_fingerprint writes it."""
    return hashlib.sha256(der_certificate).hexdigest()


def pem_fingerprint(pem_certificate: str) -> str:
    """The SHA-256 fingerprint of one certificate in PEM form; ValueError when it is not one."""
    import ssl  # only here: the display never needs it
    return certificate_fingerprint(ssl.PEM_cert_to_DER_cert(pem_certificate))


def fingerprint_groups(fingerprint: str) -> str:
    """For reading aloud on the display: 'ab12 cd34 …' in groups of four."""
    return ' '.join(fingerprint[index:index + FINGERPRINT_GROUP]
                    for index in range(0, len(fingerprint), FINGERPRINT_GROUP))


def is_valid_login_text(text: object) -> bool:
    """Username or password: up to MAX_LOGIN_CHARACTERS characters, no control characters."""
    return (isinstance(text, str) and len(text) <= MAX_LOGIN_CHARACTERS
            and not any(unicodedata.category(character) == 'Cc' for character in text))


class LinkState(enum.Enum):
    NOT_CONFIGURED = 'not_configured'  # no mqtt.toml: the bridge does not run
    DISABLED = 'disabled'  # mqtt.toml says enabled = false
    CONFIG_ERROR = 'config_error'  # mqtt.toml cannot be used; the bridge waits for a fixed file
    CONNECTING = 'connecting'
    CONNECTED = 'connected'
    UNREACHABLE = 'unreachable'  # no answer at the address (name, network, port)
    LOGIN_REFUSED = 'login_refused'  # the broker refused the username or password
    CERTIFICATE_INVALID = 'certificate_invalid'  # not trusted by the system store or not for this host name
    CERTIFICATE_UNCONFIRMED = 'certificate_unconfirmed'  # pinning chosen, nothing confirmed yet: see offered
    CERTIFICATE_CHANGED = 'certificate_changed'  # the broker shows another certificate than the confirmed one


@dataclass(frozen=True)
class LinkStatus:
    state: LinkState
    broker_url: str | None = None
    # The fingerprint the broker showed, for the display to confirm: set with CERTIFICATE_UNCONFIRMED and
    # CERTIFICATE_CHANGED only. Nothing was sent to that broker but the TLS handshake.
    offered_fingerprint: str | None = None


def encode_status(status: LinkStatus) -> bytes:
    return (json.dumps({'state': status.state.value, 'broker_url': status.broker_url,
                        'offered_fingerprint': status.offered_fingerprint}) + '\n').encode('utf-8')


def decode_status(data: bytes) -> LinkStatus:
    """Raises ValueError for anything that is not a status this module wrote."""
    if len(data) > MAX_STATUS_BYTES:
        raise ValueError('the status is too long')
    body = json.loads(data.decode('utf-8'))
    if not isinstance(body, dict):
        raise ValueError('the status must be an object')
    state = LinkState(body.get('state'))
    broker_url = body.get('broker_url')
    if broker_url is not None:
        # Also a check of the bridge's text: the display draws it, and the bridge is the network-facing process.
        broker_url = parse_broker_url(broker_url).url
    offered = body.get('offered_fingerprint')
    if offered is not None:
        offered = normalise_fingerprint(offered)
    return LinkStatus(state, broker_url, offered)


def render_toml(values: dict) -> str:
    """A flat TOML document from text, whole numbers and booleans, one key per line in the given order. Every
    value of mqtt.toml is one of those; nested tables do not occur. Text is written as a TOML basic string."""
    lines = []
    for key, value in values.items():
        if not isinstance(key, str) or not key or not all(character in string.ascii_letters + string.digits + '_-'
                                                         for character in key):
            raise ValueError('a key must be a bare TOML key')
        if isinstance(value, bool):
            rendered = 'true' if value else 'false'
        elif isinstance(value, int):
            rendered = str(value)
        elif isinstance(value, str):
            # JSON's escapes (\" \\ \n \t \uXXXX) are TOML basic-string escapes as well.
            rendered = json.dumps(value, ensure_ascii=False)
        else:
            raise ValueError(f'{key}: only text, whole numbers and booleans can be written')
        lines.append(f'{key} = {rendered}')
    return '\n'.join(lines) + '\n'
