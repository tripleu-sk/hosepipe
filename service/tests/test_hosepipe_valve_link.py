"""The real client against the real valve daemon loop over simulated hardware: each side was written
and tested against a stand-in of the other, so this is where their agreement is proven."""
import itertools
import os
import shutil
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from hosepipe.contract import RunOutcome, ValveError, ValveState, Zone
from hosepipe.core import IrrigationCore
from hosepipe.store import open_store
from hosepipe.tracked_valves import CLOSE_RETRY_INTERVAL_SECONDS
from hosepipe.valve_client import SocketValves
from hosepipe.valve_service import ValveService
from hosepipe.valved import serve
from hosepipe.hardware.contract import ALL_OUTPUTS_OFF, ZONE_TO_BIT, Settings
from hosepipe.hardware.simulator import SimulatedRegisterLines
from hosepipe.hardware.valve_bank import ValveBank
from hosepipe.hardware.zone_controller import ZoneController

WAIT_SECONDS = 5.0
MAX_ZONE_SECONDS = 600
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
START_MONOTONIC = 5000.0


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class ValveLinkCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp(prefix='hp')  # short: Unix socket paths are limited to ~100 bytes
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.socket_path = os.path.join(self.directory, 'v.sock')
        self.lines = SimulatedRegisterLines()  # the valve outputs: they outlive any one daemon process
        self.clock = FakeClock()
        self.valves = SocketValves(self.socket_path, timeout_seconds=WAIT_SECONDS)
        self.addCleanup(self.valves.close)
        self.start_daemon()

    def start_daemon(self):
        """A new daemon process: its own bank, controller and service, which close every valve when it starts."""
        self.bank = ValveBank(self.lines)
        self.bank.start()
        controller = ZoneController(self.bank, Settings(max_zone_seconds=MAX_ZONE_SECONDS), self.clock)
        self.stop_event, ready = threading.Event(), threading.Event()
        self.thread = threading.Thread(
            target=serve, args=(ValveService(controller), self.socket_path, self.stop_event, ready.set), daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_daemon)
        self.assertTrue(ready.wait(WAIT_SECONDS), 'the daemon did not become ready')

    def stop_daemon(self):
        """Like a crash: the loop ends without closing anything; only the next start makes the outputs safe."""
        self.stop_event.set()
        self.thread.join(WAIT_SECONDS)
        self.assertFalse(self.thread.is_alive(), 'the daemon loop did not stop')


class ValveLinkTest(ValveLinkCase):
    def test_open_switch_state_and_close_reach_the_hardware(self):
        self.valves.open_zone(3, 120, 'r1')
        self.assertEqual(self.bank.open_zone_number, 3)
        self.assertEqual(self.valves.state(), ValveState(3, 120))
        self.valves.open_zone(7, 60, 'r2')
        self.assertEqual(self.bank.open_zone_number, 7)
        self.valves.close_zone('r3')
        self.assertIsNone(self.bank.open_zone_number)
        self.assertEqual(self.valves.state(), ValveState(0, 0))

    def test_a_retried_open_does_not_restart_the_run(self):
        self.valves.open_zone(1, 60, 'same')
        self.clock.now += 45
        self.valves.open_zone(1, 60, 'same')
        self.assertEqual(self.valves.state().remaining_seconds, 15)

    def test_the_client_gets_the_clamped_duration_and_refusals_as_valve_errors(self):
        self.assertEqual(self.valves.open_zone(2, MAX_ZONE_SECONDS * 10, 'long'), ValveState(2, MAX_ZONE_SECONDS))
        with self.assertRaises(ValveError) as caught:
            self.valves.open_zone(4, 60, 'long')  # the id of another request
        self.assertIn('already used', str(caught.exception))
        self.assertEqual(self.bank.open_zone_number, 2)

    def test_a_daemon_restart_closes_every_valve_and_the_client_reconnects(self):
        self.valves.open_zone(5, 300, 'before')
        self.assertEqual(self.lines.valve_outputs, 1 << ZONE_TO_BIT[5])
        self.stop_daemon()
        with self.assertRaises(ValveError):
            self.valves.state()
        self.start_daemon()
        self.assertEqual(self.lines.valve_outputs, ALL_OUTPUTS_OFF)
        self.assertEqual(self.valves.state(), ValveState(0, 0))


class CoreAcrossDaemonRestartTest(ValveLinkCase):
    """The real core over the real client and daemon loop: a restart in the middle of a run is noticed."""

    def setUp(self):
        super().setUp()
        self.store = open_store(os.path.join(self.directory, 'db'))
        self.addCleanup(self.store.close)
        ids = itertools.count()
        self.core = IrrigationCore(self.store, self.store, self.valves, ZoneInfo('UTC'), lambda: f'id{next(ids)}')
        self.monotonic = START_MONOTONIC
        self.core.start(NOW, self.monotonic)
        self.core.save_zone(Zone(1, used=True), NOW, self.monotonic)

    def tick_after(self, seconds):
        """Moves the core's clocks and the daemon's clock forward together, then ticks the core."""
        self.monotonic += seconds
        self.clock.now += seconds
        now = NOW + timedelta(seconds=self.monotonic - START_MONOTONIC)
        self.core.tick(now, self.monotonic)
        return now

    def test_a_restarted_daemon_ends_the_run_as_interrupted_within_the_check_interval(self):
        self.core.start_zone(1, 600, NOW, self.monotonic)
        self.tick_after(1)  # the core sees the run; its first look at the daemon comes one interval later
        self.assertEqual(self.lines.valve_outputs, 1 << ZONE_TO_BIT[1])
        self.stop_daemon()
        self.start_daemon()
        self.assertEqual(self.lines.valve_outputs, ALL_OUTPUTS_OFF)
        with self.assertLogs('hosepipe.core', 'WARNING') as logged:
            now = self.tick_after(CLOSE_RETRY_INTERVAL_SECONDS)
        self.assertIn('probably restarted', logged.output[0])
        self.assertIsNone(self.core.status(now, self.monotonic).active)
        [record] = self.store.runs_since(NOW)
        self.assertEqual((record.zone, record.outcome), (1, RunOutcome.INTERRUPTED))


if __name__ == '__main__':
    unittest.main()
