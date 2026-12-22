"""The MQTT bridge's connection settings on disk, for the system helper (root).

The helper reads /etc/hosepipe/mqtt.toml for the display, saves the connection keys the display edits and keeps
every other key as it is (see mqtt_link.CONNECTION_KEYS). It copies the pinned broker certificate next to it and
restarts the bridge. The password is only ever written to the file: it is never returned, logged or put into an
error message.
"""
from __future__ import annotations

import grp
import logging
import errno
import os
import stat
import subprocess
import tempfile
import tomllib
from typing import Callable

from hosepipe import mqtt_config, mqtt_link
from hosepipe.system_protocol import MqttSettings

BRIDGE_GROUP = 'hosepipe-mqtt'
BRIDGE_UNIT = 'hosepipe-mqtt.service'
SYSTEMCTL_PATH = '/usr/bin/systemctl'
RESTART_TIMEOUT_SECONDS = 10
# The file holds the password: the bridge's group reads it, nobody else. The certificate is public.
CONFIG_MODE = 0o640
CERTIFICATE_MODE = 0o644
MAX_ERROR_DETAIL_CHARACTERS = 200

_LOG = logging.getLogger('hosepipe.mqtt_settings_store')


class MqttSettingsError(Exception):
    """Reading or saving the settings failed. The message is one line for the display and holds no secret."""


def _typed(values: dict, key: str, kind: type, default):
    if key not in values:
        return default
    value = values[key]
    if not isinstance(value, kind):
        raise MqttSettingsError(f'"{key}" in the settings file has the wrong type')
    return value


def _broker_url_of(values: dict) -> str | None:
    """broker_url, or the older host/port/tls keys turned into one."""
    if mqtt_link.KEY_BROKER_URL in values:
        return _typed(values, mqtt_link.KEY_BROKER_URL, str, None)
    if 'host' not in values:
        return None
    port = values.get('port', mqtt_config.DEFAULT_PORT)
    if isinstance(port, bool) or not isinstance(port, int):
        raise MqttSettingsError('"port" in the settings file has the wrong type')
    return mqtt_link.BrokerAddress(_typed(values, 'tls', bool, True), _typed(values, 'host', str, None), port).url


def _fingerprint_of_values(values: dict) -> str | None:
    """The confirmed fingerprint in the form the protocol carries; a hand-written one (colons, capitals) is
    normalised, an unusable one counts as none, so it cannot block every later save from the display."""
    written = _typed(values, mqtt_link.KEY_CERTIFICATE_FINGERPRINT, str, None)
    if written is None:
        return None
    try:
        return mqtt_link.normalise_fingerprint(written)
    except ValueError:
        return None


def _read_bridge_file(path: str, limit: int) -> bytes:
    """Reads at most `limit` + 1 bytes of a file in the bridge's runtime directory. The bridge's user owns that
    directory, so a compromised bridge could plant a symlink (to make root read another file) or a FIFO (which
    would block this single-threaded helper for good): neither is followed or read."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError(errno.EINVAL, 'not a regular file', path)
        return os.read(descriptor, limit + 1)
    finally:
        os.close(descriptor)


def _write_atomically(path: str, content: bytes, mode: int, required_group_id: int | None = None) -> None:
    """Temp file next to the target, so os.replace is atomic and a power cut leaves the old file or the new one.
    The group is checked before the replace: a wrong one must not take over a file the bridge can still read."""
    directory = os.path.dirname(path)
    descriptor, temporary_path = tempfile.mkstemp(dir=directory, prefix='.', suffix='.tmp')
    try:
        with os.fdopen(descriptor, 'wb') as temporary:
            os.fchmod(temporary.fileno(), mode)
            temporary.write(content)
            temporary.flush()
            os.fsync(temporary.fileno())
            if required_group_id is not None and os.fstat(temporary.fileno()).st_gid != required_group_id:
                raise MqttSettingsError(
                    f'the file would not belong to the group {BRIDGE_GROUP}, so the bridge could not read it; '
                    f'{directory} must be set-group-id and owned by group {BRIDGE_GROUP}')
        os.replace(temporary_path, path)
    except BaseException:
        if os.path.exists(temporary_path):
            os.unlink(temporary_path)
        raise
    directory_descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory_descriptor)
    finally:
        os.close(directory_descriptor)


class MqttSettingsStore:
    def __init__(self, config_path: str = mqtt_config.DEFAULT_CONFIG_PATH, status_path: str = mqtt_link.STATUS_PATH,
                 offered_certificate_path: str = mqtt_link.OFFERED_CERTIFICATE_PATH,
                 pinned_certificate_path: str = mqtt_link.PINNED_CERTIFICATE_PATH,
                 bridge_group_id: int | None = None) -> None:
        self._config_path = config_path
        self._status_path = status_path
        self._offered_path = offered_certificate_path
        self._pinned_path = pinned_certificate_path
        self._bridge_group_id = bridge_group_id  # None: look the group up when saving

    def _read_values(self) -> dict | None:
        try:
            with open(self._config_path, 'rb') as config_file:
                return tomllib.load(config_file)
        except FileNotFoundError:
            return None
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
            # No exception text: a parse error can quote the line, and the line can be the password.
            raise MqttSettingsError(f'cannot read {self._config_path}') from None

    def read_settings(self) -> MqttSettings:
        values = self._read_values()
        if values is None:
            return MqttSettings(False, False, None, '', False, False, None)
        return MqttSettings(
            configured=True,
            enabled=_typed(values, mqtt_link.KEY_ENABLED, bool, True),
            broker_url=_broker_url_of(values),
            username=_typed(values, mqtt_link.KEY_USERNAME, str, ''),
            has_password=bool(_typed(values, mqtt_link.KEY_PASSWORD, str, '')),
            pin_certificate=_typed(values, mqtt_link.KEY_PIN_CERTIFICATE, bool, False),
            certificate_fingerprint=_fingerprint_of_values(values),
        )

    def read_status(self, settings: MqttSettings) -> mqtt_link.LinkStatus:
        if not settings.configured:
            return mqtt_link.LinkStatus(mqtt_link.LinkState.NOT_CONFIGURED)
        try:
            return mqtt_link.decode_status(_read_bridge_file(self._status_path, mqtt_link.MAX_STATUS_BYTES))
        except (OSError, ValueError):
            # No status yet (the bridge is starting) or an unreadable one: the bridge will write a new one.
            state = mqtt_link.LinkState.CONNECTING if settings.enabled else mqtt_link.LinkState.DISABLED
            return mqtt_link.LinkStatus(state, settings.broker_url)

    def read_status_safely(self) -> mqtt_link.LinkStatus:
        """The status for the display: a broken mqtt.toml is a CONFIG_ERROR status, not a failed request, so the
        display does not take the whole helper (Wi-Fi, clock) for down."""
        try:
            return self.read_status(self.read_settings())
        except MqttSettingsError:
            return mqtt_link.LinkStatus(mqtt_link.LinkState.CONFIG_ERROR)

    def save_settings(self, enabled: bool, broker_url: str, username: str, password: str | None,
                      pin_certificate: bool, certificate_fingerprint: str | None) -> None:
        try:
            existing = self._read_values() or {}
        except MqttSettingsError:
            # A file the bridge cannot use either (a hand edit gone wrong): the display's save replaces it, or the
            # page could never repair it. Its other keys are lost; they were unreadable anyway.
            _LOG.warning('the MQTT settings file is unreadable; saving replaces it')
            existing = {}
        try:
            normalised_url = mqtt_link.parse_broker_url(broker_url).url
        except mqtt_link.BrokerUrlError as error:
            raise MqttSettingsError(str(error)) from None
        if password is None:
            password = _typed(existing, mqtt_link.KEY_PASSWORD, str, '')
        if password and not username:
            # The bridge refuses such a file (exit 78) and would stay off: refuse the save instead.
            raise MqttSettingsError('a password needs a username')
        connection = {mqtt_link.KEY_ENABLED: enabled, mqtt_link.KEY_BROKER_URL: normalised_url,
                      mqtt_link.KEY_USERNAME: username, mqtt_link.KEY_PASSWORD: password,
                      mqtt_link.KEY_PIN_CERTIFICATE: pin_certificate}
        if certificate_fingerprint is not None:
            connection[mqtt_link.KEY_CERTIFICATE_FINGERPRINT] = certificate_fingerprint
        kept = {key: value for key, value in existing.items()
                if key not in mqtt_link.CONNECTION_KEYS and key not in mqtt_link.LEGACY_ADDRESS_KEYS}
        # The certificate first: the bridge must never see a fingerprint without its certificate.
        self._sync_pinned_certificate(pin_certificate, certificate_fingerprint)
        try:
            content = mqtt_link.render_toml({**connection, **kept}).encode('utf-8')
        except ValueError:
            raise MqttSettingsError('a value in the existing settings cannot be kept') from None
        try:
            _write_atomically(self._config_path, content, CONFIG_MODE, self._required_group_id())
        except OSError as error:
            raise MqttSettingsError(f'cannot write {self._config_path}: {error.strerror}') from None
        _LOG.info('MQTT settings saved (enabled=%s, broker %s)', enabled, normalised_url)

    def _required_group_id(self) -> int:
        if self._bridge_group_id is not None:
            return self._bridge_group_id
        try:
            return grp.getgrnam(BRIDGE_GROUP).gr_gid
        except KeyError:
            raise MqttSettingsError(f'the group {BRIDGE_GROUP} does not exist') from None

    def _sync_pinned_certificate(self, pin_certificate: bool, fingerprint: str | None) -> None:
        try:
            if not pin_certificate or fingerprint is None:
                self._remove_pinned_certificate()
            else:
                self._pin(mqtt_link.normalise_fingerprint(fingerprint))
        except OSError as error:
            raise MqttSettingsError(f'cannot update {self._pinned_path}: {error.strerror}') from None
        except ValueError as error:
            raise MqttSettingsError(str(error)) from None

    def _remove_pinned_certificate(self) -> None:
        try:
            os.unlink(self._pinned_path)
        except FileNotFoundError:
            pass

    def _pin(self, fingerprint: str) -> None:
        if self._fingerprint_of(self._pinned_path) == fingerprint:
            return
        offered = self._read_offered_certificate()
        if mqtt_link.pem_fingerprint(offered) != fingerprint:
            raise MqttSettingsError("the broker's certificate changed meanwhile; look at it again")
        _write_atomically(self._pinned_path, offered.encode('ascii'), CERTIFICATE_MODE)

    def _fingerprint_of(self, path: str) -> str | None:
        try:
            return mqtt_link.pem_fingerprint(
                _read_bridge_file(path, mqtt_link.MAX_CERTIFICATE_BYTES).decode('ascii'))
        except (OSError, ValueError):
            return None

    def _read_offered_certificate(self) -> str:
        try:
            data = _read_bridge_file(self._offered_path, mqtt_link.MAX_CERTIFICATE_BYTES)
            if len(data) > mqtt_link.MAX_CERTIFICATE_BYTES:
                raise ValueError('too long')
            return data.decode('ascii')
        except (OSError, ValueError):
            raise MqttSettingsError("the broker's certificate is not available; look at it again") from None

    def restart_bridge(self, run: Callable = subprocess.run) -> None:
        """--no-block: the display need not wait for the bridge to stop. The device has no D-Bus; systemctl as root
        talks to the private socket of PID 1."""
        try:
            completed = run([SYSTEMCTL_PATH, '--no-block', 'restart', BRIDGE_UNIT], capture_output=True, text=True,
                            timeout=RESTART_TIMEOUT_SECONDS, check=False)
        except (OSError, subprocess.SubprocessError) as error:
            raise MqttSettingsError(f'cannot restart the bridge: {type(error).__name__}') from None
        if completed.returncode != 0:
            detail = ' '.join((completed.stderr or '').split())[:MAX_ERROR_DETAIL_CHARACTERS]
            raise MqttSettingsError(f'cannot restart the bridge: {detail or f"exit status {completed.returncode}"}')
