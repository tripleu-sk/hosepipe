#!/usr/bin/env python3
"""End-to-end check of the appliance in the simulator: drives the page's HTTP interface and reads the valve outputs.

Start the simulator first (scripts/simulator.sh), then: scripts/simulator_smoke.py [http://localhost:8080]
Exits 0 when every step held, 1 with the failed step otherwise. It takes about five minutes: it waits for a
scheduled start and for a reboot after a power cut.
"""
from __future__ import annotations

import http.client
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta

BOOT_TIMEOUT_SECONDS = 300
REACTION_TIMEOUT_SECONDS = 30
SCHEDULE_TIMEOUT_SECONDS = 200
POLL_SECONDS = 0.5
REQUEST_TIMEOUT_SECONDS = 10
SECONDS_BETWEEN_STARTS = 3
SECONDS_PER_DAY = 24 * 60 * 60
ALL_WEEKDAYS = list(range(7))
# The state reports a display that failed to start, and the system helper with the pretend Wi-Fi it talks to.
UNITS = ('hosepipe-valved', 'hosepipe-irrigationd', 'hosepipe-display', 'hosepipe-system', 'hosepipe-fake-wifi')


class StepFailed(AssertionError):
    pass


class Simulator:
    def __init__(self, base_url: str) -> None:
        self._base_url = base_url.rstrip('/')

    def state(self) -> dict:
        with urllib.request.urlopen(f'{self._base_url}/api/state', timeout=REQUEST_TIMEOUT_SECONDS) as reply:
            return json.load(reply)

    def state_or_none(self) -> dict | None:
        try:
            return self.state()
        except (OSError, ValueError, http.client.HTTPException):
            return None

    def helper(self) -> dict:
        with urllib.request.urlopen(f'{self._base_url}/api/helper', timeout=REQUEST_TIMEOUT_SECONDS) as reply:
            return json.load(reply)

    def act(self, action: str, **arguments: object) -> None:
        body = json.dumps({'action': action, **arguments}).encode()
        request = urllib.request.Request(f'{self._base_url}/api/action', data=body,
                                         headers={'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as reply:
                json.load(reply)
        except urllib.error.HTTPError as error:
            raise StepFailed(f'action {action} refused: {error.code} {error.read().decode(errors="replace")}') from error

    def wait_for(self, description: str, condition, timeout_seconds: float = REACTION_TIMEOUT_SECONDS) -> dict:
        """Polls until condition(state) holds. Every state seen on the way must obey the one-valve rule."""
        deadline = time.monotonic() + timeout_seconds
        last_state = None
        while time.monotonic() < deadline:
            last_state = self.state_or_none()
            if last_state is not None:
                require_board_is_sane(last_state)
                if condition(last_state):
                    print(f'  ok: {description}')
                    return last_state
            time.sleep(POLL_SECONDS)
        raise StepFailed(f'not reached in {timeout_seconds:.0f} s: {description}; last state: {json.dumps(last_state)}')


def require_board_is_sane(state: dict) -> None:
    board = state['board']
    if len(board['energised_bits']) > 1 or board['energised_unwired_bits']:
        raise StepFailed(f'the valve outputs broke the one-valve rule: {board}')


def is_ready(state: dict) -> bool:
    return (all(state['units'].get(unit) == 'active' for unit in UNITS) and state['daemon']['reachable']
            and state['board']['available'] and state['daemon']['status']['valves_reachable'])


def is_idle(state: dict) -> bool:
    return is_ready(state) and not state['board']['energised_bits'] and state['daemon']['status']['active'] is None


def waters(zone: int):
    def condition(state: dict) -> bool:
        active = state['daemon']['status']['active'] if state['daemon']['reachable'] else None
        return state['board']['energised_zones'] == [zone] and active is not None and active['zone'] == zone
    return condition


def mark_zones_used(simulator: Simulator) -> None:
    print('zones 1 to 6 marked as wired (a fresh device waters none)')
    for zone in range(1, 7):
        simulator.act('save_zone', zone={'id': zone, 'used': True, 'name': None, 'photo': None})


def start_zone(simulator: Simulator, zone: int) -> None:
    # The core refuses a start within 2 s of the previous accepted one.
    time.sleep(SECONDS_BETWEEN_STARTS)
    simulator.act('start_zone', zone=zone, minutes=1)


def system_helper_answers(simulator: Simulator) -> None:
    print('system helper')
    try:
        answer = simulator.helper()
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise StepFailed(f'the system helper does not answer: {error}') from error
    # A fresh simulator has no saved network: the check leaves that start state alone and connects to nothing.
    if answer['wifi']['connected'] is not False or 'synchronised' not in answer['clock']:
        raise StepFailed(f'unexpected answer of the system helper: {answer}')
    print('  ok: the helper answers for Wi-Fi and the clock through the pretend supplicant')


def manual_watering(simulator: Simulator) -> None:
    print('manual watering')
    start_zone(simulator, 3)
    simulator.wait_for('zone 3 is the only energised output', waters(3))
    simulator.act('stop')
    simulator.wait_for('stop closes the valve', is_idle)


def crash_of_each_daemon(simulator: Simulator) -> None:
    for zone, unit in ((2, 'hosepipe-irrigationd'), (4, 'hosepipe-valved')):
        print(f'crash of {unit} while zone {zone} waters')
        start_zone(simulator, zone)
        simulator.wait_for(f'zone {zone} waters', waters(zone))
        simulator.act('kill_unit', unit=unit)
        simulator.wait_for('the valve is closed and the units are back', is_idle)


def power_cut(simulator: Simulator) -> None:
    print('power cut while zone 6 waters')
    simulator.act('save_zone', zone={'id': 6, 'used': True, 'name': 'Smoke test', 'photo': None})
    start_zone(simulator, 6)
    simulator.wait_for('zone 6 waters', waters(6))
    try:
        simulator.act('power_cut')
    except (OSError, http.client.HTTPException):
        pass  # the machine is gone before it can answer: that is the point
    deadline = time.monotonic() + REACTION_TIMEOUT_SECONDS
    while simulator.state_or_none() is not None:
        if time.monotonic() > deadline:
            raise StepFailed('the machine still answers after the power cut')
        time.sleep(POLL_SECONDS)
    print('  ok: the machine is down')
    state = simulator.wait_for('it boots again with every valve closed', is_idle, BOOT_TIMEOUT_SECONDS)
    zone = next(zone for zone in state['daemon']['zones'] if zone['id'] == 6)
    if zone['name'] != 'Smoke test' or not zone['used']:
        raise StepFailed(f'the zone saved before the power cut is gone: {zone}')
    print('  ok: the zone saved before the power cut is still there')


def scheduled_start_and_clock_step(simulator: Simulator) -> None:
    print('scheduled start')
    now = datetime.fromisoformat(simulator.state()['clock']['now'])
    # At least a full minute ahead, so the start cannot fall inside the minute that is already running.
    start = (now + timedelta(minutes=2)).replace(second=0)
    simulator.act('save_program', program={
        'id': 0, 'name': 'Smoke test', 'enabled': True, 'start_minute': start.hour * 60 + start.minute,
        'weekdays': ALL_WEEKDAYS, 'zones': [{'zone': 1, 'minutes': 1}]})
    state = simulator.wait_for('the program opens zone 1 at its time', waters(1), SCHEDULE_TIMEOUT_SECONDS)
    program_id = state['daemon']['status']['active']['program_id']
    if program_id is None:
        raise StepFailed('zone 1 waters, but not as a program')
    simulator.act('stop')
    simulator.wait_for('stop closes the valve', is_idle)

    print('wall clock stepped a day ahead (a wrong time server)')
    seconds_to_tomorrows_start = SECONDS_PER_DAY - (datetime.fromisoformat(simulator.state()['clock']['now'])
                                                    - start).total_seconds() - 20
    simulator.act('shift_clock', seconds=int(seconds_to_tomorrows_start))

    def refused_as_clock_jump(state: dict) -> bool:
        if state['board']['energised_bits']:
            raise StepFailed('the program ran again after the clock was stepped a day ahead')
        result = state['daemon']['status']['last_decisions'].get(str(program_id))
        return result is not None and result['outcome'] == 'clock_jump'
    simulator.wait_for('the replayed start is refused and reported as a clock jump', refused_as_clock_jump, 90)


def main(arguments: list[str]) -> int:
    simulator = Simulator(arguments[1] if len(arguments) > 1 else 'http://localhost:8080')
    try:
        print('boot')
        simulator.wait_for('all units run, every valve is closed', is_idle, BOOT_TIMEOUT_SECONDS)
        system_helper_answers(simulator)
        mark_zones_used(simulator)
        manual_watering(simulator)
        crash_of_each_daemon(simulator)
        power_cut(simulator)
        scheduled_start_and_clock_step(simulator)
    except StepFailed as failure:
        print(f'FAILED: {failure}', file=sys.stderr)
        return 1
    print('PASSED')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
