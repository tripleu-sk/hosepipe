"""hosepipe-valved: the only process that drives the valve outputs, served over a Unix socket.

serve() is the socket loop around a ready ValveService and is testable without hardware;
main() wires hardware and signals. The run deadline belongs to this daemon (service.tick), never to a client.
"""
from __future__ import annotations

import logging
import os
import signal
import threading
from typing import Callable

from hosepipe import line_server, valve_protocol
from hosepipe.contract import MAX_ZONE_MINUTES, SECONDS_PER_MINUTE
from hosepipe.hardware.contract import Settings
from hosepipe.hardware.gpio_lines import LineDriver
from hosepipe.hardware.key_light import KeyLight
from hosepipe.valve_service import ValveService
from hosepipe.systemd_notify import notify_systemd

SOCKET_PATH_ENVIRONMENT_VARIABLE = 'HOSEPIPE_VALVE_SOCKET'
LOOP_INTERVAL_SECONDS = 0.25  # well under the unit's 10 s watchdog, and the resolution of valve deadlines
# The core's own limit: the daemon clamps to it only as a last line of defence, the core never asks for more.
MAX_ZONE_SECONDS = MAX_ZONE_MINUTES * SECONDS_PER_MINUTE

_LOG = logging.getLogger('hosepipe.valved')


def _ping_watchdog() -> None:
    try:
        notify_systemd('WATCHDOG=1')
    except OSError as error:
        # A failed ping only risks a restart by systemd; dying here would interrupt a running zone now.
        _LOG.warning('cannot ping the service watchdog: %s', error)


def serve(service: ValveService, socket_path: str, stop_event: threading.Event,
          on_ready: Callable[[], None] | None = None, after_tick: Callable[[], None] | None = None) -> None:
    """Serves until stop_event is set; removes the socket file on the way out. after_tick runs every round."""

    def tick() -> None:
        service.tick()
        if after_tick:
            after_tick()
        _ping_watchdog()

    line_server.serve(service, socket_path, stop_event, valve_protocol.MAX_LINE_BYTES,
                      on_ready=on_ready, on_tick=tick, tick_interval_seconds=LOOP_INTERVAL_SECONDS)


def follow_valves(controller, key_light: KeyLight) -> Callable[[], None]:
    """The key light shows whether a zone is open; checked every round, so every way a zone closes is covered."""
    return lambda: key_light.show(controller.current_run is not None)


def _build_hardware(settings: Settings, new_line_driver: Callable[[], LineDriver] | None):
    from hosepipe.hardware.gpio_lines import BitBangRegisterLines, GpiodLineDriver
    from hosepipe.hardware.valve_bank import ValveBank
    from hosepipe.hardware.zone_controller import ZoneController

    bank = ValveBank(BitBangRegisterLines((new_line_driver or GpiodLineDriver)()))
    try:
        bank.start()  # valves are closed from here on
        return bank, ZoneController(bank, settings)
    except Exception:
        bank.shutdown()
        raise


def main(new_line_driver: Callable[[], LineDriver] | None = None) -> None:
    """new_line_driver replaces the libgpiod driver; the simulator passes its shift-register model."""
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(name)s: %(message)s')
    stop_event = threading.Event()
    for signal_number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signal_number, lambda _number, _frame: stop_event.set())
    bank, controller = _build_hardware(Settings(max_zone_seconds=MAX_ZONE_SECONDS), new_line_driver)
    socket_path = os.environ.get(SOCKET_PATH_ENVIRONMENT_VARIABLE, valve_protocol.SOCKET_PATH)
    key_light = KeyLight()
    try:
        serve(ValveService(controller), socket_path, stop_event, lambda: notify_systemd('READY=1'),
              follow_valves(controller, key_light))
    finally:
        try:
            controller.close_zone()
            key_light.show(False)
        finally:
            bank.shutdown()


if __name__ == '__main__':
    main()
