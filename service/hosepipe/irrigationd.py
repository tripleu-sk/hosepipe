"""hosepipe-irrigationd: the daemon edge around IrrigationCore.

run() wires store, valves, core and API socket and is testable without signals; main() only wires
signals and logging. All core and store calls happen in the one serving thread (sqlite connection and
valve socket are single-threaded); the only other thread is the weather worker, which never touches them.
"""
from __future__ import annotations

import logging
import os
import queue
import re
import signal
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Mapping
from zoneinfo import ZoneInfo

from hosepipe import api_protocol, line_server, valve_protocol
from hosepipe.api_service import ApiService
from hosepipe.contract import (
    DEFAULT_TIME_ZONE, INTERNET_WEATHER_SOURCE, SETTING_LATITUDE, SETTING_LONGITUDE, SETTING_TIME_ZONE, StoreError,
    ValidationError, Weather,
)
from hosepipe.core import IrrigationCore
from hosepipe.systemd_notify import notify_systemd
from hosepipe.store import open_store
from hosepipe.valve_client import SocketValves
from hosepipe.weather_source import WeatherPoller, WeatherSourceError, fetch_weather

DATABASE_ENVIRONMENT_VARIABLE = 'HOSEPIPE_DATABASE'
API_SOCKET_ENVIRONMENT_VARIABLE = 'HOSEPIPE_API_SOCKET'
VALVE_SOCKET_ENVIRONMENT_VARIABLE = 'HOSEPIPE_VALVE_SOCKET'
DEFAULT_DATABASE_PATH = '/var/lib/hosepipe/hosepipe.db'
# Exit code of a daemon that cannot start; systemd restarts it (Restart=always).
START_FAILURE_EXIT_CODE = 1
BOOT_ID_PATH = '/proc/sys/kernel/random/boot_id'
TICK_INTERVAL_SECONDS = 0.5  # the core wants a tick at least once a second; well under the unit's 30 s watchdog
WORKER_STOP_SECONDS = 2.0

_LOG = logging.getLogger('hosepipe.irrigationd')
# Stands in for the boot id where the kernel has none (macOS): unique per process, so every start looks new.
_PROCESS_BOOT_ID = uuid.uuid4().hex
# What the core's start guard accepts: no white space, at most 64 characters.
_USABLE_BOOT_ID = re.compile(r'\S{1,64}')

FetchWeather = Callable[[float, float, datetime], Weather]


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)  # the core converts to the device zone itself

    def monotonic(self) -> float:
        return time.monotonic()


@dataclass(frozen=True)
class WeatherResult:
    weather: Weather | None  # set on success
    error: str = ''  # set on failure


class WeatherWorker:
    """One background thread doing the blocking fetch, so the tick loop never waits on the network."""

    def __init__(self, fetch: FetchWeather) -> None:
        self._fetch = fetch
        self._requests: queue.SimpleQueue = queue.SimpleQueue()
        self.results: queue.SimpleQueue[WeatherResult] = queue.SimpleQueue()
        self._thread = threading.Thread(target=self._work, name='weather-worker', daemon=True)

    def start(self) -> None:
        self._thread.start()

    def request(self, latitude: float, longitude: float, now: datetime) -> None:
        self._requests.put((latitude, longitude, now))

    def stop(self) -> None:
        self._requests.put(None)
        if not self._thread.is_alive():
            return
        self._thread.join(WORKER_STOP_SECONDS)
        if self._thread.is_alive():
            # A daemon thread cannot block the exit; it ends with the process, so only say so.
            _LOG.warning('the weather worker is still fetching; leaving it to end with the process')

    def _work(self) -> None:
        while (request := self._requests.get()) is not None:
            self.results.put(self._fetch_once(*request))

    def _fetch_once(self, latitude: float, longitude: float, now: datetime) -> WeatherResult:
        try:
            return WeatherResult(self._fetch(latitude, longitude, now))
        except WeatherSourceError as error:
            return WeatherResult(None, str(error))
        except Exception as error:
            _LOG.exception('the weather fetch failed unexpectedly')
            return WeatherResult(None, f'unexpected {type(error).__name__}')


class WeatherLink:
    """Called from the tick: collects finished fetches and asks the worker for the next one when it is due."""

    def __init__(self, worker: WeatherWorker, poller: WeatherPoller, core: IrrigationCore, store) -> None:
        self._worker = worker
        self._poller = poller
        self._core = core
        self._store = store
        self._request_in_flight = False
        self._outage_reported = False
        self._reported_bad_location: tuple[str | None, str | None] | None = None

    def tick(self, now: datetime, now_monotonic: float) -> None:
        self._collect(now, now_monotonic)
        if self._request_in_flight or not self._poller.due(now_monotonic):
            return
        location = self._location()
        if location is not None:
            self._worker.request(*location, now)
            self._request_in_flight = True

    def _collect(self, now: datetime, now_monotonic: float) -> None:
        while True:
            try:
                result = self._worker.results.get_nowait()
            except queue.Empty:
                return
            self._request_in_flight = False
            if result.weather is None:
                self._record_failure(result.error, now_monotonic)
            else:
                self._record_success(result.weather, now, now_monotonic)

    def _record_success(self, weather: Weather, now: datetime, now_monotonic: float) -> None:
        try:
            self._core.set_weather(weather, source=INTERNET_WEATHER_SOURCE, now=now)
        except ValidationError as error:
            # A reading dated ahead of our clock: one of the clocks is wrong, so it counts as a failed fetch.
            self._record_failure(str(error), now_monotonic)
            return
        self._poller.record_success(now_monotonic)
        if self._outage_reported:
            _LOG.info('the weather source answers again')
            self._outage_reported = False

    def _record_failure(self, error: str, now_monotonic: float) -> None:
        self._poller.record_failure(now_monotonic)
        if not self._outage_reported:
            _LOG.warning('weather unavailable, retrying with growing delays: %s', error)
            self._outage_reported = True

    def _location(self) -> tuple[float, float] | None:
        """The configured coordinates, None while they are missing or unusable (no fetch then)."""
        try:
            raw = (self._store.setting(SETTING_LATITUDE), self._store.setting(SETTING_LONGITUDE))
        except StoreError as error:
            _LOG.warning('cannot read the location for the weather: %s', error)
            return None
        if None in raw:
            return None
        try:
            return float(raw[0]), float(raw[1])
        except ValueError:
            if raw != self._reported_bad_location:  # the tick runs twice a second: say it once per value
                _LOG.warning('location %r is not a pair of numbers; no weather is fetched', raw)
                self._reported_bad_location = raw
            return None


def _read_time_zone(store) -> ZoneInfo:
    name = store.setting(SETTING_TIME_ZONE) or DEFAULT_TIME_ZONE
    try:
        return ZoneInfo(name)
    except (KeyError, ValueError, OSError):
        _LOG.warning('unknown time zone %r in the settings, using %s', name, DEFAULT_TIME_ZONE)
        return ZoneInfo(DEFAULT_TIME_ZONE)


def read_boot_id(path: str = BOOT_ID_PATH) -> str:
    """The kernel's id of this boot, so the core can tell a daemon restart from a reboot."""
    try:
        with open(path, encoding='ascii') as boot_id_file:
            boot_id = boot_id_file.read().strip()
    except (OSError, UnicodeDecodeError) as error:
        _LOG.debug('%s cannot be read (%s); the start guard will not survive a restart', path, error)
        return _PROCESS_BOOT_ID
    if not _USABLE_BOOT_ID.fullmatch(boot_id):
        # The core refuses such an id and the daemon would never start: watering by the clock matters
        # more than the guard surviving a restart, so fall back to an id of this process.
        _LOG.warning('%s holds no usable boot id; the start guard will not survive a restart', path)
        return _PROCESS_BOOT_ID
    return boot_id


def _build_core(store, valves: SocketValves, boot_id: str) -> IrrigationCore:
    # settings and boot_id make the clock-step guard survive a restart of this daemon.
    return IrrigationCore(store, store, valves, _read_time_zone(store), lambda: uuid.uuid4().hex,
                          settings=store, boot_id=boot_id)


def _ping_watchdog(environment: Mapping[str, str]) -> None:
    try:
        notify_systemd('WATCHDOG=1', dict(environment))
    except OSError as error:
        # A failed ping only risks a restart by systemd; dying here would interrupt a running zone now.
        _LOG.warning('cannot ping the service watchdog: %s', error)


def _announce_ready(environment: Mapping[str, str], on_ready: Callable[[], None] | None) -> None:
    try:
        notify_systemd('READY=1', dict(environment))
    except OSError as error:
        _LOG.warning('cannot tell systemd that the daemon is ready: %s', error)
    if on_ready is not None:
        on_ready()


def _tick_safely(core: IrrigationCore, weather_link: WeatherLink, clock) -> None:
    now, now_monotonic = clock.now(), clock.monotonic()
    try:
        core.tick(now, now_monotonic)
        weather_link.tick(now, now_monotonic)
    except Exception:
        # The core is built never to raise here; if it does, the loop must outlive it (it closes the valve at stop).
        _LOG.exception('tick failed')


def _stop_core(core: IrrigationCore, clock) -> None:
    try:
        core.stop(clock.now(), clock.monotonic())
    except Exception:
        _LOG.exception('closing the valve at shutdown failed; the valve daemon deadline remains the backstop')


def run(environment: Mapping[str, str], stop_event: threading.Event, on_ready: Callable[[], None] | None = None,
        fetch: FetchWeather = fetch_weather, clock=None,
        tick_interval_seconds: float = TICK_INTERVAL_SECONDS) -> int:
    """Serves the API until stop_event is set; returns the process exit code."""
    clock = clock or SystemClock()
    database_path = environment.get(DATABASE_ENVIRONMENT_VARIABLE, DEFAULT_DATABASE_PATH)
    try:
        store = open_store(database_path)
    except StoreError as error:
        # Never water without a store: exiting makes systemd restart us, and the missing socket shows it.
        _LOG.error('cannot open the database, not starting: %s', error)
        return START_FAILURE_EXIT_CODE
    try:
        return _serve(environment, stop_event, on_ready, fetch, clock, tick_interval_seconds, store)
    finally:
        store.close()


def _serve(environment, stop_event, on_ready, fetch, clock, tick_interval_seconds, store) -> int:
    valves = SocketValves(environment.get(VALVE_SOCKET_ENVIRONMENT_VARIABLE, valve_protocol.SOCKET_PATH))
    worker = WeatherWorker(fetch)
    try:
        core = _build_core(store, valves, read_boot_id())
        weather_link = WeatherLink(worker, WeatherPoller(), core, store)
    except StoreError as error:
        _LOG.error('cannot read the settings, not starting: %s', error)
        valves.close()
        return START_FAILURE_EXIT_CODE
    core.start(clock.now(), clock.monotonic())
    worker.start()

    def tick() -> None:
        _tick_safely(core, weather_link, clock)
        _ping_watchdog(environment)

    try:
        line_server.serve(
            ApiService(core, store, clock), environment.get(API_SOCKET_ENVIRONMENT_VARIABLE, api_protocol.SOCKET_PATH),
            stop_event, api_protocol.MAX_LINE_BYTES, on_ready=lambda: _announce_ready(environment, on_ready),
            on_tick=tick, tick_interval_seconds=tick_interval_seconds)
    except OSError as error:
        _LOG.error('the API socket failed: %s', error)
        return START_FAILURE_EXIT_CODE
    finally:
        worker.stop()
        _stop_core(core, clock)
        valves.close()
    return 0


def main() -> int:
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(name)s: %(message)s')
    stop_event = threading.Event()
    for signal_number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signal_number, lambda _number, _frame: stop_event.set())
    return run(os.environ, stop_event)


if __name__ == '__main__':
    raise SystemExit(main())
