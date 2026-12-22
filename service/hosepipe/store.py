"""SQLite storage of the irrigation core: zones, programs, occurrence claims and the run history.

The database lives on an SD card that can lose power at any moment, so every write is one explicit
transaction, committed with synchronous=FULL in WAL mode before the call returns.

Another process (a backup, a person with the sqlite3 tool) can hold the write lock for a while. A call that
cannot get it within BUSY_TIMEOUT_SECONDS raises StoreBusyError and leaves no transaction open: nothing is
damaged and the call may be repeated.
"""
from __future__ import annotations

import contextlib
import math
import os
import re
import sqlite3
from collections.abc import Callable, Iterator
from datetime import datetime, timezone

from hosepipe.contract import (
    MAX_PROGRAMS, MAX_ZONE_MINUTES, MINUTES_PER_DAY, MONDAY, SUNDAY, ZONE_COUNT,
    Occurrence, Program, RunOutcome, RunRecord, StoreBusyError, StoreError, ValidationError, WeatherRules, Zone,
)

MAX_TEXT_LENGTH = 64
MIN_PLANNED_SECONDS = 1
QUICK_CHECK_OK = 'ok'
SQLITE_MAX_INTEGER = 2**63 - 1  # larger Python ints make sqlite3 raise OverflowError
MAX_SETTING_KEY_LENGTH = 64
MAX_SETTING_VALUE_LENGTH = 256
_SETTING_KEY_PATTERN = re.compile(r'[a-z0-9_]+')  # digits: one key per program id
# How long a call waits for a lock held by another connection. Short, because the core's tick loop and the
# API wait with it; the caller repeats a busy call instead of waiting longer.
BUSY_TIMEOUT_SECONDS = 2.0
_BUSY_RESULT_CODES = (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
_PRIMARY_RESULT_CODE_MASK = 0xFF  # an extended result code keeps its primary code in the low byte
_BUSY_MESSAGES = ('database is locked', 'database table is locked', 'database is busy')
# Only the irrigation daemon's user reads and writes it: the history shows when someone is at home, and a member
# of the service group (the MQTT bridge) must neither read it nor lock its -shm file and so stall the daemon.
DATABASE_FILE_MODE = 0o600
# Names SQLite does not take as a file path: an in-memory database, a temporary one, a URI.
MEMORY_DATABASE_NAME = ':memory:'
TEMPORARY_DATABASE_NAME = ''
URI_PREFIX = 'file:'

_CREATE_SCHEMA_V1 = (
    '''CREATE TABLE zone (
        id INTEGER PRIMARY KEY CHECK (id BETWEEN 1 AND %d),
        used INTEGER NOT NULL,
        name TEXT,
        photo TEXT
    )''' % ZONE_COUNT,
    '''CREATE TABLE program (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT,
        enabled INTEGER NOT NULL,
        start_minute INTEGER NOT NULL,  -- local minute of day, not an instant
        weekdays INTEGER NOT NULL,  -- bit mask, bit0 = Monday
        skip_rain_mm REAL NOT NULL,
        skip_forecast_mm REAL NOT NULL,
        skip_below_celsius REAL NOT NULL,
        scale_dose INTEGER NOT NULL
    )''',
    '''CREATE TABLE program_zone (
        program_id INTEGER NOT NULL REFERENCES program(id) ON DELETE CASCADE,
        zone_id INTEGER NOT NULL,
        minutes INTEGER NOT NULL,
        PRIMARY KEY (program_id, zone_id)
    )''',
    # No foreign key to program: a claim must outlive a deleted program, or a re-created id could rerun.
    '''CREATE TABLE occurrence_claim (
        program_id INTEGER NOT NULL,
        local_date TEXT NOT NULL,  -- ISO calendar day in the device's local time
        claimed_at INTEGER NOT NULL,  -- instant: whole seconds since the Unix epoch, UTC
        PRIMARY KEY (program_id, local_date)
    )''',
    # program_id has no foreign key either: the history is kept after the program is deleted.
    '''CREATE TABLE run (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        zone INTEGER NOT NULL,
        program_id INTEGER,
        started_at INTEGER NOT NULL,  -- instant: whole seconds since the Unix epoch, UTC
        ended_at INTEGER,  -- instant: whole seconds since the Unix epoch, UTC; NULL while running
        planned_seconds INTEGER NOT NULL,
        outcome TEXT  -- RunOutcome.value; NULL while running
    )''',
    'CREATE INDEX run_started_at ON run(started_at, id)',
)


def _migrate_to_version_1(connection: sqlite3.Connection) -> None:
    for statement in _CREATE_SCHEMA_V1:
        connection.execute(statement)
    connection.executemany(
        'INSERT INTO zone (id, used) VALUES (?, 0)', [(zone_id,) for zone_id in range(1, ZONE_COUNT + 1)]
    )


def _migrate_to_version_2(connection: sqlite3.Connection) -> None:
    connection.execute('CREATE TABLE setting (key TEXT PRIMARY KEY, value TEXT NOT NULL)')


# Index i holds the step that upgrades a database from version i to i + 1.
_MIGRATIONS: tuple[Callable[[sqlite3.Connection], None], ...] = (_migrate_to_version_1, _migrate_to_version_2)
SCHEMA_VERSION = len(_MIGRATIONS)


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _require_int(value: object, field: str, low: int, high: int | None = None) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValidationError(f'{field} must be an integer')
    if high is None:
        high = SQLITE_MAX_INTEGER
    if value < low or value > high:
        bound = f'between {low} and {high}'
        raise ValidationError(f'{field} must be {bound}')
    return value


def _require_bool(value: object, field: str) -> bool:
    if not isinstance(value, bool):
        raise ValidationError(f'{field} must be true or false')
    return value


def _require_threshold(value: object, field: str, minimum: float | None) -> float:
    if not _is_number(value) or not math.isfinite(value):
        raise ValidationError(f'{field} must be a finite number')
    if minimum is not None and value < minimum:
        raise ValidationError(f'{field} must be at least {minimum}')
    return float(value)


def _clean_text(value: object, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValidationError(f'{field} must be text or None')
    stripped = value.strip()
    if not stripped or len(stripped) > MAX_TEXT_LENGTH:
        raise ValidationError(f'{field} must be 1 to {MAX_TEXT_LENGTH} characters')
    return stripped


def _to_epoch(instant: datetime, field: str) -> int:
    if not isinstance(instant, datetime) or instant.utcoffset() is None:
        raise ValidationError(f'{field} must be a timezone-aware datetime')
    return math.floor(instant.timestamp())


def _from_epoch(seconds: int | None) -> datetime | None:
    return None if seconds is None else datetime.fromtimestamp(seconds, timezone.utc)


def _weekdays_to_mask(weekdays: frozenset[int]) -> int:
    mask = 0
    for weekday in weekdays:
        mask |= 1 << _require_int(weekday, 'weekdays', MONDAY, SUNDAY)
    return mask


def _mask_to_weekdays(mask: int) -> frozenset[int]:
    return frozenset(weekday for weekday in range(MONDAY, SUNDAY + 1) if mask & (1 << weekday))


def _sorted_zone_minutes(zone_minutes: object) -> list[tuple[int, int]]:
    if not isinstance(zone_minutes, (tuple, list)):
        raise ValidationError('zone_minutes must be a sequence of (zone, minutes) pairs')
    entries = []
    for entry in zone_minutes:
        if not isinstance(entry, (tuple, list)) or len(entry) != 2:
            raise ValidationError('zone_minutes entries must be (zone, minutes) pairs')
        zone_id, minutes = entry
        entries.append((
            _require_int(zone_id, 'zone_minutes zone', 1, ZONE_COUNT),
            _require_int(minutes, 'zone_minutes minutes', 1, MAX_ZONE_MINUTES),
        ))
    entries.sort()
    zone_ids = [zone_id for zone_id, _ in entries]
    if len(set(zone_ids)) != len(zone_ids):
        raise ValidationError('zone_minutes must not repeat a zone')
    return entries


def _program_values(program: Program) -> tuple:
    rules = program.rules
    return (
        _clean_text(program.name, 'name'),
        int(_require_bool(program.enabled, 'enabled')),
        _require_int(program.start_minute, 'start_minute', 0, MINUTES_PER_DAY - 1),
        _weekdays_to_mask(program.weekdays),
        _require_threshold(rules.skip_rain_mm, 'skip_rain_mm', 0),
        _require_threshold(rules.skip_forecast_mm, 'skip_forecast_mm', 0),
        _require_threshold(rules.skip_below_celsius, 'skip_below_celsius', None),
        int(_require_bool(rules.scale_dose, 'scale_dose')),
    )


def _run_record(row: tuple) -> RunRecord:
    run_id, zone, program_id, started_at, ended_at, planned_seconds, outcome = row
    try:
        parsed_outcome = None if outcome is None else RunOutcome(outcome)
    except ValueError as error:
        raise StoreError(f'run {run_id} has an unknown outcome {outcome!r}') from error
    return RunRecord(
        run_id, zone, program_id, _from_epoch(started_at), _from_epoch(ended_at), planned_seconds,
        parsed_outcome,
    )


def _optional_program_id(program_id: object) -> int | None:
    return None if program_id is None else _require_int(program_id, 'program_id', 0)


def _is_busy(error: sqlite3.DatabaseError) -> bool:
    if not isinstance(error, sqlite3.OperationalError):
        return False
    result_code = getattr(error, 'sqlite_errorcode', None)
    if result_code is not None:
        return result_code & _PRIMARY_RESULT_CODE_MASK in _BUSY_RESULT_CODES
    return any(message in str(error) for message in _BUSY_MESSAGES)


def _store_error(path: str, error: Exception) -> StoreError:
    """The StoreError to raise for `error`: StoreBusyError when another connection held the lock."""
    if isinstance(error, sqlite3.DatabaseError) and _is_busy(error):
        return StoreBusyError(f'database {path} is busy (locked by another process), try again: {error}')
    return StoreError(f'database {path}: {error}')


def _require_setting_key(key: object) -> None:
    if not isinstance(key, str) or not 0 < len(key) <= MAX_SETTING_KEY_LENGTH or not _SETTING_KEY_PATTERN.fullmatch(key):
        raise ValidationError(f'setting key must be 1 to {MAX_SETTING_KEY_LENGTH} characters of a-z, 0-9 and _')


def _require_setting(key: object, value: object) -> None:
    _require_setting_key(key)
    if not isinstance(value, str) or len(value) > MAX_SETTING_VALUE_LENGTH:
        raise ValidationError(f'setting value must be text of at most {MAX_SETTING_VALUE_LENGTH} characters')


class Store:
    """The catalog (zones, programs) and the journal (claims, runs) in one SQLite file."""

    def __init__(self, connection: sqlite3.Connection, path: str):
        self._connection = connection
        self._path = path

    def close(self) -> None:
        with self._translated_errors():
            self._connection.close()

    @contextlib.contextmanager
    def _translated_errors(self) -> Iterator[None]:
        try:
            yield
        except sqlite3.DatabaseError as error:
            raise _store_error(self._path, error) from error

    @contextlib.contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._translated_errors():
            self._connection.execute('BEGIN IMMEDIATE')
            try:
                yield self._connection
            except BaseException:
                self._roll_back_if_open()
                raise
            try:
                self._connection.commit()
            except BaseException:
                # A commit can fail busy too; the transaction must not stay open and hold the write lock.
                self._roll_back_if_open()
                raise

    def _roll_back_if_open(self) -> None:
        if self._connection.in_transaction:
            self._connection.rollback()

    def _query(self, sql: str, parameters: tuple = ()) -> list[tuple]:
        with self._translated_errors():
            return self._connection.execute(sql, parameters).fetchall()

    # CatalogStore

    def zones(self) -> list[Zone]:
        rows = self._query('SELECT id, used, name, photo FROM zone ORDER BY id')
        return [Zone(zone_id, bool(used), name, photo) for zone_id, used, name, photo in rows]

    def save_zone(self, zone: Zone) -> None:
        zone_id = _require_int(zone.id, 'zone id', 1, ZONE_COUNT)
        used = _require_bool(zone.used, 'used')
        name, photo = _clean_text(zone.name, 'name'), _clean_text(zone.photo, 'photo')
        with self._transaction() as connection:
            connection.execute(
                'UPDATE zone SET used = ?, name = ?, photo = ? WHERE id = ?', (int(used), name, photo, zone_id)
            )

    def programs(self) -> list[Program]:
        zone_rows = self._query('SELECT program_id, zone_id, minutes FROM program_zone ORDER BY program_id, zone_id')
        zone_minutes: dict[int, list[tuple[int, int]]] = {}
        for program_id, zone_id, minutes in zone_rows:
            zone_minutes.setdefault(program_id, []).append((zone_id, minutes))
        rows = self._query(
            'SELECT id, name, enabled, start_minute, weekdays, skip_rain_mm, skip_forecast_mm, '
            'skip_below_celsius, scale_dose FROM program ORDER BY id'
        )
        return [
            Program(
                row[0], row[1], bool(row[2]), row[3], _mask_to_weekdays(row[4]),
                tuple(zone_minutes.get(row[0], ())), WeatherRules(row[5], row[6], row[7], bool(row[8])),
            )
            for row in rows
        ]

    def save_program(self, program: Program) -> Program:
        program_id = _require_int(program.id, 'program id', 0)
        values = _program_values(program)
        zone_minutes = _sorted_zone_minutes(program.zone_minutes)
        with self._transaction() as connection:
            if program_id == 0:
                program_id = self._insert_program(connection, values)
            else:
                self._update_program(connection, program_id, values)
            connection.executemany(
                'INSERT INTO program_zone (program_id, zone_id, minutes) VALUES (?, ?, ?)',
                [(program_id, zone_id, minutes) for zone_id, minutes in zone_minutes],
            )
        return Program(
            program_id, values[0], bool(values[1]), values[2], program.weekdays, tuple(zone_minutes),
            WeatherRules(values[4], values[5], values[6], bool(values[7])),
        )

    @staticmethod
    def _insert_program(connection: sqlite3.Connection, values: tuple) -> int:
        # Counted inside the write transaction, so two clients cannot both add the last allowed program.
        program_count = connection.execute('SELECT COUNT(*) FROM program').fetchone()[0]
        if program_count >= MAX_PROGRAMS:
            raise ValidationError(f'at most {MAX_PROGRAMS} programs')
        cursor = connection.execute(
            'INSERT INTO program (name, enabled, start_minute, weekdays, skip_rain_mm, skip_forecast_mm, '
            'skip_below_celsius, scale_dose) VALUES (?, ?, ?, ?, ?, ?, ?, ?)', values
        )
        return cursor.lastrowid

    @staticmethod
    def _update_program(connection: sqlite3.Connection, program_id: int, values: tuple) -> None:
        cursor = connection.execute(
            'UPDATE program SET name = ?, enabled = ?, start_minute = ?, weekdays = ?, skip_rain_mm = ?, '
            'skip_forecast_mm = ?, skip_below_celsius = ?, scale_dose = ? WHERE id = ?', (*values, program_id)
        )
        if cursor.rowcount == 0:
            raise ValidationError(f'program id {program_id} does not exist')
        connection.execute('DELETE FROM program_zone WHERE program_id = ?', (program_id,))

    def delete_program(self, program_id: int) -> None:
        _require_int(program_id, 'program id', 0)
        with self._transaction() as connection:
            connection.execute('DELETE FROM program WHERE id = ?', (program_id,))

    # Journal

    def claim(self, occurrence: Occurrence) -> bool:
        program_id = _require_int(occurrence.program_id, 'program_id', 0)
        claimed_at = _to_epoch(occurrence.starts_at, 'starts_at')
        with self._transaction() as connection:
            cursor = connection.execute(
                'INSERT INTO occurrence_claim (program_id, local_date, claimed_at) VALUES (?, ?, ?) '
                'ON CONFLICT DO NOTHING',
                (program_id, occurrence.local_date.isoformat(), claimed_at),
            )
            return cursor.rowcount == 1

    def start_run(self, zone: int, program_id: int | None, started_at: datetime, planned_seconds: int) -> int:
        _require_int(zone, 'zone', 1, ZONE_COUNT)
        _require_int(planned_seconds, 'planned_seconds', MIN_PLANNED_SECONDS)
        program_id = _optional_program_id(program_id)
        started = _to_epoch(started_at, 'started_at')
        with self._transaction() as connection:
            cursor = connection.execute(
                'INSERT INTO run (zone, program_id, started_at, planned_seconds) VALUES (?, ?, ?, ?)',
                (zone, program_id, started, planned_seconds),
            )
            return cursor.lastrowid

    def finish_run(self, run_id: int, ended_at: datetime, outcome: RunOutcome) -> None:
        _require_int(run_id, 'run id', 0)
        if not isinstance(outcome, RunOutcome):
            raise ValidationError('outcome must be a RunOutcome')
        ended = _to_epoch(ended_at, 'ended_at')
        with self._transaction() as connection:
            cursor = connection.execute(
                'UPDATE run SET ended_at = ?, outcome = ? WHERE id = ? AND ended_at IS NULL',
                (ended, outcome.value, run_id),
            )
            if cursor.rowcount == 0:
                raise ValidationError(f'run {run_id} does not exist or is already finished')

    def extend_run(self, run_id: int, planned_seconds: int) -> None:
        _require_int(run_id, 'run id', 0)
        _require_int(planned_seconds, 'planned_seconds', MIN_PLANNED_SECONDS)
        with self._transaction() as connection:
            cursor = connection.execute(
                'UPDATE run SET planned_seconds = ? WHERE id = ? AND ended_at IS NULL AND planned_seconds <= ?',
                (planned_seconds, run_id, planned_seconds),
            )
            if cursor.rowcount == 0:
                raise ValidationError(
                    f'run {run_id} does not exist, is already finished or is planned longer than {planned_seconds} s'
                )

    def interrupt_open_runs(self, ended_at: datetime) -> int:
        ended = _to_epoch(ended_at, 'ended_at')
        with self._transaction() as connection:
            # The run cannot have watered past its planned end (the valve daemon's deadline), so an outage
            # that outlasted it must not be counted as watering.
            cursor = connection.execute(
                'UPDATE run SET ended_at = MIN(?, started_at + planned_seconds), outcome = ? WHERE ended_at IS NULL',
                (ended, RunOutcome.INTERRUPTED.value),
            )
            return cursor.rowcount

    def runs_since(self, instant: datetime) -> list[RunRecord]:
        rows = self._query(
            'SELECT id, zone, program_id, started_at, ended_at, planned_seconds, outcome FROM run '
            'WHERE started_at >= ? ORDER BY started_at, id',
            (_to_epoch(instant, 'instant'),),
        )
        return [_run_record(row) for row in rows]

    # SettingsStore

    def setting(self, key: str) -> str | None:
        _require_setting(key, '')
        rows = self._query('SELECT value FROM setting WHERE key = ?', (key,))
        return rows[0][0] if rows else None

    def save_setting(self, key: str, value: str) -> None:
        _require_setting(key, value)
        with self._transaction() as connection:
            connection.execute(
                'INSERT INTO setting (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value',
                (key, value),
            )

    def delete_setting(self, key: str) -> None:
        _require_setting_key(key)
        with self._transaction() as connection:
            connection.execute('DELETE FROM setting WHERE key = ?', (key,))

    def setting_keys(self, prefix: str) -> list[str]:
        if prefix != '':
            _require_setting_key(prefix)
        # Compared with substr, not LIKE: '_' is a LIKE wildcard.
        rows = self._query(
            'SELECT key FROM setting WHERE substr(key, 1, ?) = ? ORDER BY key', (len(prefix), prefix)
        )
        return [row[0] for row in rows]


def _configure(connection: sqlite3.Connection) -> None:
    connection.execute('PRAGMA journal_mode=WAL')
    connection.execute('PRAGMA synchronous=FULL')
    connection.execute('PRAGMA foreign_keys=ON')


def _check_integrity(connection: sqlite3.Connection) -> None:
    verdict = connection.execute('PRAGMA quick_check').fetchone()[0]
    if verdict != QUICK_CHECK_OK:
        raise sqlite3.DatabaseError(f'quick_check failed: {verdict}')


def _upgrade_schema(connection: sqlite3.Connection) -> None:
    version = connection.execute('PRAGMA user_version').fetchone()[0]
    if version > SCHEMA_VERSION:
        raise StoreError(f'schema version {version} is newer than the supported {SCHEMA_VERSION}')
    for step_index in range(version, SCHEMA_VERSION):
        connection.execute('BEGIN IMMEDIATE')
        try:
            _MIGRATIONS[step_index](connection)
            connection.execute(f'PRAGMA user_version = {step_index + 1}')
        except BaseException:
            connection.rollback()
            raise
        connection.commit()


def _create_file_if_missing(path: str) -> None:
    """Create an empty database file with DATABASE_FILE_MODE; an existing file keeps its mode.

    SQLite would create it with 0o644 minus the umask; creating it first keeps it private whatever the umask.
    SQLite gives its -wal and -shm files the mode of the database file.
    """
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, DATABASE_FILE_MODE)
    except FileExistsError:
        return
    except OSError as error:
        raise StoreError(f'database {path}: cannot create the file: {error}') from error
    os.close(descriptor)


def _is_special_name(path: str) -> bool:
    return path in (MEMORY_DATABASE_NAME, TEMPORARY_DATABASE_NAME) or path.startswith(URI_PREFIX)


def open_store(path: str, busy_timeout_seconds: float = BUSY_TIMEOUT_SECONDS) -> Store:
    """Open or create the database at `path`; the parent directory must exist. A new file gets DATABASE_FILE_MODE.

    The special SQLite names (':memory:', '' and URIs starting with 'file:') go to SQLite untouched.
    """
    if not _is_special_name(path):
        _create_file_if_missing(path)
    connection = None
    try:
        # isolation_level=None: no implicit transactions, so every BEGIN/COMMIT here is explicit.
        connection = sqlite3.connect(
            path, isolation_level=None, timeout=busy_timeout_seconds, uri=path.startswith(URI_PREFIX)
        )
        _check_integrity(connection)
        _configure(connection)
        _upgrade_schema(connection)
    except sqlite3.DatabaseError as error:
        if connection is not None:
            connection.close()
        raise _store_error(path, error) from error
    except StoreError as error:
        connection.close()
        raise StoreError(f'database {path}: {error}') from error
    return Store(connection, path)
