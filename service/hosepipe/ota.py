"""hosepipe-ota: receives, stages, installs and settles a system update (layout and formats: docs/ota.md, Contract).

`write` streams a new system into the inactive slot and `stage` marks it ready; the old system keeps running.
`apply` (started by a request from the display or Home Assistant) installs the staged system: it saves the database
and tells U-Boot to try the new slot once. `rollback` runs before the irrigation daemon: when the old system booted
again, the tried one failed, so the database copy made before the update goes back. `confirm` runs after the
services ran a while: when the tried system is the one booted and all four services are active, it becomes the
system to boot (SLOT.TXT). Every command keeps the status file (hosepipe.update_status) current.
"""
from __future__ import annotations

import contextlib
import fcntl
import gzip
import hashlib
import logging
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import BinaryIO, Callable, ContextManager, Iterator

from hosepipe import release, update_status
from hosepipe.api_client import ApiClient, ApiError
from hosepipe.update_status import UpdatePhase, UpdateStatus

OTA_DIRECTORY = '/data/ota'
PENDING_FILE = OTA_DIRECTORY + '/pending'
STAGED_FILE = OTA_DIRECTORY + '/staged'
DATABASE_COPY_FILE = OTA_DIRECTORY + '/hosepipe.db.before-update'
RESULT_FILE = OTA_DIRECTORY + '/result'
DATABASE_FILE = '/var/lib/hosepipe/hosepipe.db'
LOCK_FILE = '/run/hosepipe-ota/lock'
INCOMING_DIRECTORY = '/run/hosepipe-ota/incoming'
BOOT_FILE_NAMES = ('zImage', 'uInitrd', 'am335x-rainmachine.dtb')
SUMS_FILE_NAME = 'SHA256SUMS'
NEW_SUFFIX = '.new'
BOOT_DEVICE = '/dev/mmcblk0p1'
BOOT_MOUNT_POINT = '/run/hosepipe-ota/boot'
SLOT_FILE_NAME = 'SLOT.TXT'
NEW_SLOT_FILE_NAME = 'SLOT.NEW'
HEALTHY_SERVICES = ('hosepipe-valved', 'hosepipe-irrigationd', 'hosepipe-system', 'hosepipe-display')
PENDING_FIELDS = ('from', 'to', 'version')
STAGED_FIELDS = ('to', 'version')
IRRIGATION_DAEMON = 'hosepipe-irrigationd'
ROOT_IMAGE_BYTES = 1048576000  # the root partition: 1000 MiB; the image build writes exactly this much
WRITE_CHUNK_BYTES = 1024 * 1024
STATUS_INTERVAL_SECONDS = 1.0
ESTIMATE_AFTER_SECONDS = 5  # the average rate of the first seconds says too little about the time left
CONFIRM_DELAY_SECONDS = 90  # the services must have run this long before the tried system counts as good
CONFIRM_STEP_SECONDS = 5
SLOT_FILE_RETRY_SECONDS = 5
SLOT_FILE_ATTEMPTS = 2
# rollback and confirm run at boot, and apply is started by a path unit: they wait for a command that holds the lock.
# apply must not refuse: it would leave the request file, and the path unit would start it again until systemd's
# start limit disables installs.
WAIT_FOR_LOCK = fcntl.LOCK_EX
FAIL_IF_LOCKED = fcntl.LOCK_EX | fcntl.LOCK_NB  # write and stage come from scripts/ota.sh: they refuse instead
SHA256_PATTERN = re.compile(r'[0-9a-fA-F]{64}')
RELEASE_PATTERN = re.compile(r'[A-Za-z0-9._+-]+')
DATABASE_COPY_MODE = 0o600  # used only when there is no database file to take the mode from

_LOG = logging.getLogger('hosepipe.ota')


class PendingError(ValueError):
    """The pending or staged file is not what hosepipe.ota writes."""


class OtaError(RuntimeError):
    """A command refused or failed; the message says why (it goes to stderr, where scripts/ota.sh shows it)."""


class Action(Enum):
    NOTHING = 'nothing'
    CONFIRM = 'confirm'
    ROLL_BACK = 'roll back'


@dataclass(frozen=True)
class Pending:
    from_slot: str
    to_slot: str
    version: str


@dataclass(frozen=True)
class Staged:
    to_slot: str
    version: str


def slot_device(slot: str) -> str:
    return f'/dev/mmcblk0p{release.SLOT_PARTITION[slot]}'


@dataclass(frozen=True)
class OtaPaths:
    pending: Path = Path(PENDING_FILE)
    staged: Path = Path(STAGED_FILE)
    status_file: Path = Path(update_status.STATUS_FILE)
    apply_request: Path = Path(update_status.APPLY_REQUEST_FILE)
    slot_device: Callable[[str], str] = slot_device
    database_copy: Path = Path(DATABASE_COPY_FILE)
    result: Path = Path(RESULT_FILE)
    database: Path = Path(DATABASE_FILE)
    boot_device: str = BOOT_DEVICE
    boot_mount_point: Path = Path(BOOT_MOUNT_POINT)
    lock: Path = Path(LOCK_FILE)
    incoming: Path = Path(INCOMING_DIRECTORY)


def _parse_fields(file_text: str, field_names: tuple[str, ...], file_name: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in file_text.splitlines():
        if not line.strip():
            continue
        name, separator, value = line.partition('=')
        name, value = name.strip(), value.strip()
        if not separator or name not in field_names:
            raise PendingError(f'unknown line in {file_name}: {line!r}')
        values[name] = value
    missing = [name for name in field_names if not values.get(name)]
    if missing:
        raise PendingError(f'{file_name} lacks ' + ', '.join(missing))
    for name in ('from', 'to'):
        if name in values and values[name] not in release.SLOTS:
            raise PendingError(f'{file_name} has an unknown slot in {name}={values[name]}')
    return values


def parse_pending(file_text: str) -> Pending:
    values = _parse_fields(file_text, PENDING_FIELDS, 'pending')
    return Pending(values['from'], values['to'], values['version'])


def parse_staged(file_text: str) -> Staged:
    values = _parse_fields(file_text, STAGED_FIELDS, 'staged')
    return Staged(values['to'], values['version'])


def render_slot_file(slot: str, try_slot: str | None = None) -> str:
    return f'slot={slot}\n' + (f'try={try_slot}\n' if try_slot else '')


def decide_action(pending: Pending | None, booted: str | None) -> Action:
    if pending is None:
        return Action.NOTHING
    if pending.to_slot == booted:
        return Action.CONFIRM
    if pending.from_slot == booted:
        return Action.ROLL_BACK
    _LOG.warning('pending update from %s to %s does not match the booted slot %s: leaving it alone',
                 pending.from_slot, pending.to_slot, booted)
    return Action.NOTHING


def _fsync_directory(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write_atomically(path: Path, text: str) -> None:
    """New file next to the old one, then a rename: a power cut leaves the old or the new content, never half."""
    descriptor, temporary_name = tempfile.mkstemp(dir=path.parent, prefix=path.name + '.')
    try:
        with os.fdopen(descriptor, 'w') as temporary:
            temporary.write(text)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_name, path)
    except BaseException:
        Path(temporary_name).unlink(missing_ok=True)
        raise
    _fsync_directory(path.parent)


def _remove(path: Path) -> None:
    path.unlink(missing_ok=True)
    _fsync_directory(path.parent)


def _remove_entry(path: Path) -> None:
    """Remove a file, a link (never followed) or a real directory with its content."""
    if stat.S_ISDIR(os.lstat(path).st_mode):
        shutil.rmtree(path)
    else:
        os.unlink(path)


@contextlib.contextmanager
def command_lock(paths: OtaPaths, operation: int) -> Iterator[None]:
    """The exclusive lock of docs/ota.md, held until the command ends (or dies: the kernel drops it).

    `operation` is WAIT_FOR_LOCK or FAIL_IF_LOCKED.
    """
    paths.lock.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(paths.lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(descriptor, operation)
        except BlockingIOError:
            raise OtaError('another update command is running: try again when it has finished') from None
        yield
    finally:
        os.close(descriptor)


def _write_result(paths: OtaPaths, outcome: str, pending: Pending) -> None:
    _write_atomically(paths.result, f'{outcome} {pending.version}\n')


def read_pending(paths: OtaPaths) -> Pending | None:
    try:
        text = paths.pending.read_text()
    except FileNotFoundError:
        return None
    return parse_pending(text)


def restore_database(paths: OtaPaths) -> None:
    """Rename the copy over the database (same file system: no copying, no free space), keeping owner and mode."""
    if paths.database.exists():
        reference = paths.database.stat()
        mode = reference.st_mode & 0o777
    else:
        reference = paths.database.parent.stat()  # the state directory belongs to the service user
        mode = DATABASE_COPY_MODE
    os.chown(paths.database_copy, reference.st_uid, reference.st_gid)
    os.chmod(paths.database_copy, mode)
    # The journal files of the failed system belong to the database it wrote, not to the restored one.
    for suffix in ('-wal', '-shm'):
        Path(str(paths.database) + suffix).unlink(missing_ok=True)
    os.replace(paths.database_copy, paths.database)
    _fsync_directory(paths.database.parent)


Publish = Callable[[OtaPaths, UpdateStatus], None]


def write_status(paths: OtaPaths, status: UpdateStatus) -> None:
    """New file next to the old one, then a rename, so a reader never sees half a status.

    Never raises: the status is informational and must not stop an update step (or, worse, a rollback).
    """
    try:
        paths.status_file.parent.mkdir(parents=True, exist_ok=True)  # tmpfiles normally made it
        descriptor, temporary_name = tempfile.mkstemp(dir=paths.status_file.parent, prefix=paths.status_file.name + '.')
        try:
            with os.fdopen(descriptor, 'w') as temporary:
                temporary.write(update_status.render_status(status))
            os.chmod(temporary_name, 0o644)  # the display and the bridge read it
            os.replace(temporary_name, paths.status_file)
        except BaseException:
            Path(temporary_name).unlink(missing_ok=True)
            raise
    except OSError:
        _LOG.warning('cannot write the update status %s', status.phase.value, exc_info=True)


def read_staged(paths: OtaPaths, booted: str | None) -> Staged | None:
    """The staged update; None when there is none, or when it is unusable (broken file, or the system that runs)."""
    try:
        staged = parse_staged(paths.staged.read_text())
    except FileNotFoundError:
        return None
    except PendingError:
        _LOG.warning('ignoring the unreadable %s', paths.staged, exc_info=True)
        return None
    if staged.to_slot == booted:
        _LOG.warning('ignoring %s: it names the system that runs', paths.staged)
        return None
    return staged


def boot_status(paths: OtaPaths, booted: str | None) -> UpdateStatus:
    """The status the file starts with at every boot (it lives in memory)."""
    try:
        pending = read_pending(paths)
    except PendingError:
        _LOG.warning('the pending file is unreadable, the status ignores it', exc_info=True)
        pending = None
    action = decide_action(pending, booted)
    if pending is not None and action is Action.ROLL_BACK:
        return UpdateStatus(UpdatePhase.ROLLED_BACK, pending.version)
    if pending is not None and action is Action.CONFIRM:
        return UpdateStatus(UpdatePhase.VERIFYING, pending.version, seconds_left=CONFIRM_DELAY_SECONDS)
    staged = read_staged(paths, booted)
    if staged is not None:
        return UpdateStatus(UpdatePhase.STAGED, staged.version)
    return update_status.IDLE


def rollback(paths: OtaPaths, booted: str | None, publish: Publish = write_status) -> None:
    publish(paths, boot_status(paths, booted))
    pending = read_pending(paths)
    if pending is None or decide_action(pending, booted) is not Action.ROLL_BACK:
        return
    if paths.database_copy.exists():
        try:
            restore_database(paths)
        except OSError:
            _LOG.exception('cannot put %s back: the database stays as it is', paths.database_copy)
    else:
        _LOG.error('rolling back %s but %s is missing: the database stays as it is', pending.version, paths.database_copy)
    _write_result(paths, 'rolled-back', pending)
    _remove(paths.pending)
    _remove(paths.database_copy)
    _LOG.info('rolled back %s', pending.version)


def systemctl_is_active(service: str) -> bool:
    return subprocess.run(['systemctl', 'is-active', '--quiet', service], check=False).returncode == 0


def request_reboot() -> None:
    # Not `systemctl reboot`: the login manager is masked and that call would hang waiting for it.
    subprocess.run(['systemctl', 'start', '--no-block', 'reboot.target'], check=True)


@contextlib.contextmanager
def mounted_boot_partition(paths: OtaPaths) -> Iterator[Path]:
    paths.boot_mount_point.mkdir(parents=True, exist_ok=True)
    subprocess.run(['mount', '-t', 'vfat', '-o', 'rw,nosuid,nodev,noexec', paths.boot_device,
                    str(paths.boot_mount_point)], check=True)
    try:
        yield paths.boot_mount_point
    finally:
        subprocess.run(['umount', str(paths.boot_mount_point)], check=True)


def write_slot_file(directory: Path, slot: str, try_slot: str | None = None) -> None:
    """SLOT.NEW, then a rename to SLOT.TXT (docs/ota.md): a power cut never leaves a half-written SLOT.TXT."""
    new_file = directory / NEW_SLOT_FILE_NAME
    with new_file.open('w') as handle:
        handle.write(render_slot_file(slot, try_slot))
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(new_file, directory / SLOT_FILE_NAME)
    _fsync_directory(directory)


def count_down(paths: OtaPaths, version: str, sleep: Callable[[float], None], publish: Publish) -> None:
    """Wait out CONFIRM_DELAY_SECONDS in steps, so the status shows the seconds left."""
    seconds_left = CONFIRM_DELAY_SECONDS
    while seconds_left > 0:
        publish(paths, UpdateStatus(UpdatePhase.VERIFYING, version, seconds_left=seconds_left))
        step = min(CONFIRM_STEP_SECONDS, seconds_left)
        sleep(step)
        seconds_left -= step


def daemon_is_healthy() -> bool:
    """The irrigation daemon answers with a working store and no close waiting to be retried."""
    try:
        status = ApiClient().status()
    except ApiError:
        _LOG.warning('the irrigation daemon does not answer: unhealthy', exc_info=True)
        return False
    return status.get('store_failed') is False and status.get('close_pending') is False


def _write_confirmed_slot(paths: OtaPaths, booted: str, mount_boot: Callable[[OtaPaths], ContextManager[Path]],
                          sleep: Callable[[float], None]) -> bool:
    """Whether SLOT.TXT now names the booted slot; a failed attempt is repeated once (a card may need a moment)."""
    for attempt in range(1, SLOT_FILE_ATTEMPTS + 1):
        try:
            with mount_boot(paths) as boot_directory:
                write_slot_file(boot_directory, booted)
            return True
        except (OSError, subprocess.CalledProcessError):
            _LOG.exception('writing %s failed (attempt %d of %d)', SLOT_FILE_NAME, attempt, SLOT_FILE_ATTEMPTS)
            if attempt < SLOT_FILE_ATTEMPTS:
                sleep(SLOT_FILE_RETRY_SECONDS)
    return False


def confirm(paths: OtaPaths, booted: str | None,
            is_active: Callable[[str], bool] = systemctl_is_active,
            daemon_healthy: Callable[[], bool] = daemon_is_healthy,
            mount_boot: Callable[[OtaPaths], ContextManager[Path]] = mounted_boot_partition,
            reboot: Callable[[], None] = request_reboot,
            sleep: Callable[[float], None] = time.sleep,
            publish: Publish = write_status) -> None:
    pending = read_pending(paths)
    if pending is None or booted is None or decide_action(pending, booted) is not Action.CONFIRM:
        return
    count_down(paths, pending.version, sleep, publish)
    inactive = [service for service in HEALTHY_SERVICES if not is_active(service)]
    # U-Boot already rewrote SLOT.TXT to the old slot, so a reboot from here falls back to it.
    if inactive:
        _LOG.error('tried system %s is not healthy, not active: %s', pending.version, ', '.join(inactive))
    elif not daemon_healthy():
        _LOG.error('tried system %s is not healthy: the irrigation daemon reports a failure', pending.version)
    elif not _write_confirmed_slot(paths, booted, mount_boot, sleep):
        _LOG.error('tried system %s cannot be confirmed: %s is not writable', pending.version, SLOT_FILE_NAME)
    else:
        _write_result(paths, 'confirmed', pending)
        _remove(paths.pending)
        _remove(paths.database_copy)
        publish(paths, UpdateStatus(UpdatePhase.CONFIRMED, pending.version))
        _LOG.info('confirmed %s on slot %s', pending.version, booted)
        return
    _write_result(paths, 'unhealthy', pending)
    reboot()


def _check_target(slot: str, booted: str | None, version: str) -> None:
    """Refuse anything but writing a valid release into the slot that does not run."""
    if slot not in release.SLOTS:
        raise OtaError(f'{slot!r} is not a slot')
    if booted is None:
        raise OtaError('the booted slot is unknown: refusing to pick a slot to write')
    if slot == booted:
        raise OtaError(f'slot {slot} is the one that runs')
    if not RELEASE_PATTERN.fullmatch(version):
        raise OtaError(f'{version!r} is not a release name')


def _refuse_during_trial(paths: OtaPaths) -> None:
    if paths.pending.exists():
        raise OtaError('an update is on trial: the inactive system is the fallback, wait for it to settle')


def _drop_staged_for(paths: OtaPaths, slot: str) -> bool:
    """Forget a staged update that names `slot` (or is unreadable), so a half-written slot is never offered."""
    try:
        staged = parse_staged(paths.staged.read_text())
    except FileNotFoundError:
        return False
    except PendingError:
        staged = None
    if staged is not None and staged.to_slot != slot:
        return False
    _remove(paths.staged)
    return True


def _write_all(descriptor: int, chunk: bytes) -> None:
    view = memoryview(chunk)
    while view:
        view = view[os.write(descriptor, view):]


def _seconds_left(written: int, seconds_elapsed: float) -> int | None:
    if seconds_elapsed < ESTIMATE_AFTER_SECONDS or written == 0:
        return None
    return round((ROOT_IMAGE_BYTES - written) * seconds_elapsed / written)


def _stream_image(paths: OtaPaths, slot: str, version: str, source: BinaryIO, publish: Publish,
                  monotonic: Callable[[], float]) -> tuple[int, str]:
    """Decompress `source` into the slot's partition; returns the bytes written and their sha256."""
    digest = hashlib.sha256()
    written = 0
    started = monotonic()
    last_report: float | None = None
    descriptor = os.open(paths.slot_device(slot), os.O_WRONLY)  # never O_TRUNC or O_CREAT: it is a device
    try:
        with gzip.GzipFile(fileobj=source) as image:
            while chunk := image.read(WRITE_CHUNK_BYTES):
                if written + len(chunk) > ROOT_IMAGE_BYTES:
                    raise OtaError(f'the image holds more than {ROOT_IMAGE_BYTES} bytes')
                _write_all(descriptor, chunk)
                digest.update(chunk)
                written += len(chunk)
                now = monotonic()
                if last_report is None or now - last_report >= STATUS_INTERVAL_SECONDS:
                    last_report = now
                    publish(paths, UpdateStatus(UpdatePhase.WRITING, version, written * 100 // ROOT_IMAGE_BYTES,
                                                _seconds_left(written, now - started)))
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    return written, digest.hexdigest()


def write_image(paths: OtaPaths, booted: str | None, slot: str, sha256: str, version: str, source: BinaryIO,
                publish: Publish = write_status, monotonic: Callable[[], float] = time.monotonic) -> None:
    _check_target(slot, booted, version)
    if not SHA256_PATTERN.fullmatch(sha256):
        raise OtaError(f'{sha256!r} is not a sha256')
    _refuse_during_trial(paths)
    if _drop_staged_for(paths, slot):
        publish(paths, update_status.IDLE)
    try:
        written, actual = _stream_image(paths, slot, version, source, publish, monotonic)
        if written != ROOT_IMAGE_BYTES:
            raise OtaError(f'the image holds {written} bytes, expected {ROOT_IMAGE_BYTES}')
        if actual != sha256.lower():
            raise OtaError(f'the written system has sha256 {actual}, expected {sha256.lower()}')
    except BaseException:
        publish(paths, update_status.IDLE)
        raise
    publish(paths, update_status.IDLE)  # not STAGED yet: the boot files are still to come (`stage`)


def _sha256_of_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as source:
        while chunk := source.read(WRITE_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def _verify_incoming(paths: OtaPaths) -> None:
    """Every boot file in `incoming` matches its line of SHA256SUMS; nothing else is trusted."""
    try:
        sums_text = (paths.incoming / SUMS_FILE_NAME).read_text()
    except FileNotFoundError:
        raise OtaError(f'{paths.incoming / SUMS_FILE_NAME} is missing') from None
    expected: dict[str, str] = {}
    for line in sums_text.splitlines():
        digest, _, name = line.strip().partition(' ')
        expected[name.strip().lstrip('*')] = digest.lower()
    for name in BOOT_FILE_NAMES:
        file = paths.incoming / name
        if file.is_symlink() or not file.is_file():
            raise OtaError(f'{file} is missing')
        if not SHA256_PATTERN.fullmatch(expected.get(name, '')):
            raise OtaError(f'{SUMS_FILE_NAME} has no sha256 for {name}')
        if _sha256_of_file(file) != expected[name]:
            raise OtaError(f'{name} does not match its sha256 in {SUMS_FILE_NAME}')


def _copy_durably(source: Path, target: Path) -> None:
    with source.open('rb') as reader, target.open('wb') as writer:
        shutil.copyfileobj(reader, writer)
        writer.flush()
        os.fsync(writer.fileno())


def _copy_boot_files(paths: OtaPaths, slot: str, mount_boot: Callable[[OtaPaths], ContextManager[Path]]) -> None:
    """Temporary names first, then renames: a half-copied file never carries a name U-Boot loads."""
    with mount_boot(paths) as boot_directory:
        slot_directory = boot_directory / slot
        slot_directory.mkdir(exist_ok=True)
        try:
            for name in BOOT_FILE_NAMES:
                _copy_durably(paths.incoming / name, slot_directory / (name + NEW_SUFFIX))
            for name in BOOT_FILE_NAMES:
                os.replace(slot_directory / (name + NEW_SUFFIX), slot_directory / name)
        except BaseException:
            for name in BOOT_FILE_NAMES:
                (slot_directory / (name + NEW_SUFFIX)).unlink(missing_ok=True)
            raise
        _fsync_directory(slot_directory)


def stage(paths: OtaPaths, booted: str | None, slot: str, version: str, publish: Publish = write_status,
          mount_boot: Callable[[OtaPaths], ContextManager[Path]] = mounted_boot_partition) -> None:
    _check_target(slot, booted, version)
    _refuse_during_trial(paths)
    _verify_incoming(paths)
    _copy_boot_files(paths, slot, mount_boot)
    for entry in paths.incoming.iterdir():
        _remove_entry(entry)
    paths.staged.parent.mkdir(mode=0o700, exist_ok=True)
    _write_atomically(paths.staged, f'to={slot}\nversion={version}\n')
    publish(paths, UpdateStatus(UpdatePhase.STAGED, version))


def is_watering() -> bool:
    """Whether a zone runs now. An unanswering daemon counts as not watering: the old system's may be down."""
    try:
        return ApiClient().status().get('active') is not None
    except ApiError:
        _LOG.warning('the irrigation daemon does not answer: treating it as not watering', exc_info=True)
        return False


def stop_irrigation_daemon() -> None:
    subprocess.run(['systemctl', 'stop', IRRIGATION_DAEMON], check=True)


def start_irrigation_daemon() -> None:
    subprocess.run(['systemctl', 'start', IRRIGATION_DAEMON], check=True)


def backup_database(paths: OtaPaths) -> None:
    """SQLite's online backup: a consistent copy, also with a write-ahead log, under a temporary name first."""
    temporary = paths.database_copy.with_name(paths.database_copy.name + '.new')
    temporary.unlink(missing_ok=True)
    try:
        # mode=rw: a missing database is an error here, not a new empty file.
        with contextlib.closing(sqlite3.connect(paths.database.as_uri() + '?mode=rw', uri=True)) as source, \
                contextlib.closing(sqlite3.connect(temporary)) as copy:
            source.backup(copy)
        os.chmod(temporary, DATABASE_COPY_MODE)
        os.replace(temporary, paths.database_copy)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    _fsync_directory(paths.database_copy.parent)


@dataclass
class _ApplyProgress:
    """What apply changed so far, so a failure can undo exactly that."""
    pending_written: bool = False
    slot_file_touched: bool = False
    staged_removed: bool = False


def _undo_apply(paths: OtaPaths, booted: str, staged: Staged, progress: _ApplyProgress,
                mount_boot: Callable[[OtaPaths], ContextManager[Path]]) -> None:
    """Each undo step runs even when an earlier one fails: the old system must end up booting and watering."""
    def attempt(description: str, step: Callable[[], None]) -> None:
        try:
            step()
        except Exception:
            _LOG.exception('undoing the update: %s failed', description)

    def restore_slot_file() -> None:
        with mount_boot(paths) as boot_directory:
            write_slot_file(boot_directory, booted)

    if progress.pending_written:
        attempt('removing pending', lambda: _remove(paths.pending))
    if progress.slot_file_touched:
        attempt('restoring SLOT.TXT', restore_slot_file)
    if progress.staged_removed:
        attempt('restoring staged', lambda: _write_atomically(paths.staged, f'to={staged.to_slot}\nversion={staged.version}\n'))


def _consume_request(paths: OtaPaths) -> bool:
    """Remove the request; False when it was not a regular file (a link or directory could point anywhere)."""
    try:
        mode = os.lstat(paths.apply_request).st_mode
    except FileNotFoundError:
        return True
    _remove_entry(paths.apply_request)
    if stat.S_ISREG(mode):
        return True
    _LOG.error('refusing the install request: %s is not a regular file (removed)', paths.apply_request)
    return False


def apply(paths: OtaPaths, booted: str | None,
          watering: Callable[[], bool] = is_watering,
          stop_daemon: Callable[[], None] = stop_irrigation_daemon,
          start_daemon: Callable[[], None] = start_irrigation_daemon,
          back_up: Callable[[OtaPaths], None] = backup_database,
          mount_boot: Callable[[OtaPaths], ContextManager[Path]] = mounted_boot_partition,
          reboot: Callable[[], None] = request_reboot,
          publish: Publish = write_status) -> None:
    if not _consume_request(paths):  # first: whatever happens next, the request is answered once
        return
    staged = read_staged(paths, booted)
    if staged is None:
        publish(paths, UpdateStatus(UpdatePhase.IDLE, message=update_status.REFUSED_NOTHING_STAGED))
        return
    staged_status = UpdateStatus(UpdatePhase.STAGED, staged.version)
    if booted is None:
        publish(paths, staged_status)
        raise OtaError('the booted slot is unknown: refusing to install')
    if watering():
        publish(paths, UpdateStatus(UpdatePhase.STAGED, staged.version, message=update_status.REFUSED_WATERING))
        return
    publish(paths, UpdateStatus(UpdatePhase.APPLYING, staged.version))
    progress = _ApplyProgress()
    try:
        stop_daemon()
        back_up(paths)
        paths.result.unlink(missing_ok=True)  # the last update's outcome would be mistaken for this one's
        _write_atomically(paths.pending, f'from={booted}\nto={staged.to_slot}\nversion={staged.version}\n')
        progress.pending_written = True
        progress.slot_file_touched = True
        with mount_boot(paths) as boot_directory:
            write_slot_file(boot_directory, booted, staged.to_slot)
        _remove(paths.staged)
        progress.staged_removed = True
        reboot()
    except BaseException:
        _LOG.exception('installing %s failed: the old system keeps running', staged.version)
        _undo_apply(paths, booted, staged, progress, mount_boot)
        try:
            start_daemon()
        except Exception:
            _LOG.exception('the irrigation daemon did not start again')
        publish(paths, staged_status)
        raise


def read_booted_slot() -> str | None:
    return release.booted_slot(Path(release.KERNEL_COMMAND_LINE).read_text())


def main(arguments: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(name)s: %(message)s')
    # name -> (number of arguments, how to take the lock, function taking paths, booted slot and those arguments)
    commands: dict[str, tuple[int, int, Callable[..., None]]] = {
        'rollback': (0, WAIT_FOR_LOCK, rollback), 'confirm': (0, WAIT_FOR_LOCK, confirm),
        'apply': (0, WAIT_FOR_LOCK, apply), 'stage': (2, FAIL_IF_LOCKED, stage),
        'write': (3, FAIL_IF_LOCKED, lambda paths, booted, slot, sha256, version:
                  write_image(paths, booted, slot, sha256, version, sys.stdin.buffer))}
    if not arguments or arguments[0] not in commands or len(arguments) - 1 != commands[arguments[0]][0]:
        _LOG.error('usage: python3 -m hosepipe.ota rollback|confirm|apply|stage <slot> <release>'
                   '|write <slot> <sha256> <release>')
        return 2
    try:
        paths = OtaPaths()
        with command_lock(paths, commands[arguments[0]][1]):
            # The booted slot is read under the lock, so a refusal never rests on a stale answer.
            commands[arguments[0]][2](paths, read_booted_slot(), *arguments[1:])
    except OtaError as error:
        _LOG.error('%s: %s', arguments[0], error)
        return 1
    except Exception:
        _LOG.exception('%s failed', arguments[0])
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
