#!/usr/bin/env python3
"""Developer tool: how long each display screen takes to draw, and with --profile where the time goes.

Usage: profile_display.py [--fonts <directory with DejaVuSans.ttf and DejaVuSans-Bold.ttf>] [--repeat N] [--profile]
Every screen is drawn N times on one canvas, as the display draws frame after frame, and its mean is printed.
The numbers are for comparing two versions on the same machine; the device is many times slower.
"""
from __future__ import annotations

import argparse
import cProfile
import dataclasses
import pstats
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'service'))

from hosepipe.contract import Program, Weather, Zone  # noqa: E402
from hosepipe.display.canvas import Canvas  # noqa: E402
from hosepipe.display.screens import draw_screen  # noqa: E402
from hosepipe.display.ui import (ActiveRun, Busy, DeviceData, Keyboard, KeyboardLayer,  # noqa: E402
                                 KeyboardPurpose, LastRun, ProgramTab, Screen, UiState, UpcomingStart)
from hosepipe.i18n import Translator, load_catalogs  # noqa: E402
from hosepipe.system_protocol import WifiNetwork, WifiStatus  # noqa: E402
from hosepipe.update_status import UpdatePhase, UpdateStatus  # noqa: E402

DEFAULT_REPEAT = 20
PROFILE_LINES = 25
MILLISECONDS_PER_SECOND = 1000
NOW = datetime(2026, 12, 10, 13, 5, tzinfo=timezone.utc)
ZONE_NAMES = {1: 'Roses', 2: 'Front lawn', 3: 'Vegetable garden', 4: 'Hedge', 5: 'Back lawn', 6: 'Greenhouse',
              7: 'Orchard', 8: 'Flower beds'}  # eight of the twelve zones are in use
ZONES_SCROLL_NAME = 'zones'
LANGUAGE = 'en'
EDITED_PROGRAM_ID = 2
KEYBOARD_TEXT = 'Paradajky pri plote'
WIFI = WifiStatus(connected=True, ssid='Garden', signal_dbm=-55, address='192.168.1.20')
WIFI_STATUS = WifiStatus(True, 'Home-5G', -52, '192.168.1.23')
WIFI_NETWORKS = (WifiNetwork('Home-5G', -50, True, True), WifiNetwork('Cafe Central', -62, True, False),
                 WifiNetwork('FreeAir', -71, False, False), WifiNetwork('Neighbour', -82, True, False))
PASSPHRASE = 'Heslo12345ab'
UPDATE_VERSION = '2026.12.2'


@dataclass(frozen=True)
class Scene:
    name: str
    data: DeviceData
    ui: UiState


def device_data() -> DeviceData:
    """A busy evening: program 2 waters its second zone of five, two more programs exist, a week of history."""
    zones = tuple(Zone(zone_id, used=zone_id in ZONE_NAMES, name=ZONE_NAMES.get(zone_id)) for zone_id in range(1, 13))
    programs = (
        Program(1, 'Morning', True, 6 * 60, frozenset(range(7)), ((1, 10), (2, 15), (5, 15))),
        Program(2, 'Vegetables', True, 18 * 60, frozenset((0, 2, 4)), ((3, 12), (4, 8), (6, 10), (7, 20), (8, 5))),
        Program(3, None, False, 21 * 60, frozenset((5,)), ((2, 5),)),
    )
    active = ActiveRun(zone=4, program_id=2, remaining_seconds=245, total_seconds=480, position=2, step_count=5,
                       queued_zones=(6, 7, 8))
    week = tuple((date(2026, 12, 4) + timedelta(days=index), minutes)
                 for index, minutes in enumerate((35, 0, 42, 40, 0, 15, 20)))
    last_runs = {zone_id: LastRun(NOW - timedelta(days=zone_id % 3, hours=2), (10 + zone_id) * 60) for zone_id in ZONE_NAMES}
    return DeviceData(reachable=True, now=NOW, language=LANGUAGE, setup_done=True, zones=zones, programs=programs,
                      active=active, upcoming=UpcomingStart(1, NOW + timedelta(hours=17), 80, None, True),
                      weather=Weather(12.5, 1.2, 0.4, NOW), daily_minutes=week, last_runs=last_runs)


def editor_ui(tab: ProgramTab) -> UiState:
    return UiState(screen=Screen.PROGRAM, back_stack=(Screen.PROGRAMS,), program_id=EDITED_PROGRAM_ID, program_tab=tab)


def keyboard_ui(layer: KeyboardLayer) -> UiState:
    # Shift is on in the accent layer only, so the frames cover both the plain and the upper-case glyphs.
    keyboard = Keyboard(KeyboardPurpose.ZONE_NAME, KEYBOARD_TEXT, layer, shift=layer is KeyboardLayer.ACCENTS)
    return UiState(keyboard=keyboard)


def passphrase_ui() -> UiState:
    keyboard = Keyboard(KeyboardPurpose.WIFI_PASSPHRASE, PASSPHRASE, is_text_shown=False)
    return UiState(keyboard=keyboard, wifi_ssid=WIFI_STATUS.ssid)


def updating(data: DeviceData, phase: UpdatePhase, **fields) -> DeviceData:
    return dataclasses.replace(data, software_version='2026.12.1', update=UpdateStatus(phase, UPDATE_VERSION, **fields))


def scenes() -> tuple[Scene, ...]:
    running = device_data()
    idle = dataclasses.replace(running, active=None)
    in_setup = dataclasses.replace(idle, setup_done=False)
    online = dataclasses.replace(running, setup_done=True, wifi=WIFI_STATUS)
    wifi_list = UiState(screen=Screen.WIFI, wifi_networks=WIFI_NETWORKS, has_scanned_wifi=True)
    connecting = UiState(screen=Screen.WIFI, busy=Busy.CONNECTING, wifi_ssid='Cafe Central')
    return (
        Scene('home idle, upcoming', idle, UiState()),
        Scene('home running', running, UiState()),
        Scene('zones offset 0', running, UiState(screen=Screen.ZONES, scroll_offsets={ZONES_SCROLL_NAME: 0})),
        Scene('zones offset 40', running, UiState(screen=Screen.ZONES, scroll_offsets={ZONES_SCROLL_NAME: 40})),
        Scene('zone idle', running, UiState(screen=Screen.ZONE, back_stack=(Screen.ZONES,), zone_id=1)),
        Scene('zone running', running, UiState(screen=Screen.ZONE, back_stack=(Screen.ZONES,), zone_id=4)),
        Scene('programs', running, UiState(screen=Screen.PROGRAMS)),
        *(Scene(f'program editor {tab.value}', running, editor_ui(tab)) for tab in ProgramTab),
        Scene('weather', running, UiState(screen=Screen.WEATHER)),
        Scene('settings', dataclasses.replace(running, wifi=WIFI), UiState(screen=Screen.SETTINGS)),
        Scene('clock by hand', in_setup, UiState(screen=Screen.CLOCK, back_stack=(Screen.WIFI,))),
        Scene('clock synchronised', dataclasses.replace(running, is_clock_synchronised=True),
              UiState(screen=Screen.CLOCK, back_stack=(Screen.SETTINGS,))),
        Scene('setup done', dataclasses.replace(in_setup, wifi=WIFI),
              UiState(screen=Screen.SETUP_DONE, back_stack=(Screen.WIFI,))),
        Scene('language in the setup', in_setup, UiState(screen=Screen.LANGUAGE)),
        Scene('unreachable', DeviceData(setup_done=True), UiState()),
        *(Scene(f'keyboard {layer.value}', running, keyboard_ui(layer)) for layer in KeyboardLayer),
        Scene('network connected', online, UiState(screen=Screen.NETWORK)),
        Scene('wifi list', online, wifi_list),
        Scene('wifi working connecting', online, connecting),
        Scene('keyboard passphrase hidden', online, passphrase_ui()),
        Scene('update writing', updating(running, UpdatePhase.WRITING, percent=42, seconds_left=125), UiState()),
        Scene('update staged', updating(idle, UpdatePhase.STAGED), UiState()),
        Scene('update staged while watering', updating(running, UpdatePhase.STAGED, message='watering'), UiState()),
        Scene('update applying while unreachable',
              DeviceData(setup_done=True, update=UpdateStatus(UpdatePhase.APPLYING, UPDATE_VERSION)), UiState()),
        Scene('update verifying', updating(running, UpdatePhase.VERIFYING, seconds_left=48), UiState()),
        Scene('update confirmed', updating(running, UpdatePhase.CONFIRMED), UiState()),
        Scene('update rolled back', updating(running, UpdatePhase.ROLLED_BACK), UiState()),
    )


def draw_scene(canvas: Canvas, scene: Scene, translator: Translator) -> None:
    draw_screen(canvas, scene.data, scene.ui, translator)


def mean_seconds(canvas: Canvas, scene: Scene, translator: Translator, repeat: int) -> float:
    started = time.perf_counter()
    for _ in range(repeat):
        draw_scene(canvas, scene, translator)
    return (time.perf_counter() - started) / repeat


def print_profile(canvas: Canvas, translator: Translator, repeat: int) -> None:
    profiler = cProfile.Profile()
    profiler.enable()
    for scene in scenes():
        for _ in range(repeat):
            draw_scene(canvas, scene, translator)
    profiler.disable()
    pstats.Stats(profiler).sort_stats(pstats.SortKey.CUMULATIVE).print_stats(PROFILE_LINES)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--fonts', default=None, help='directory with the DejaVu Sans fonts')
    parser.add_argument('--repeat', type=int, default=DEFAULT_REPEAT, help='frames per screen')
    parser.add_argument('--profile', action='store_true', help='also print the cProfile top functions')
    arguments = parser.parse_args()
    if arguments.repeat < 1:
        parser.error('--repeat must be at least 1')
    canvas = Canvas(font_directory=arguments.fonts)
    translator = Translator(load_catalogs(), LANGUAGE)
    total = 0.0
    for scene in scenes():
        seconds = mean_seconds(canvas, scene, translator, arguments.repeat)
        total += seconds
        print(f'{scene.name:<22} {seconds * MILLISECONDS_PER_SECOND:8.2f} ms')
    print(f'{"mean of the screens":<22} {total / len(scenes()) * MILLISECONDS_PER_SECOND:8.2f} ms')
    if arguments.profile:
        print_profile(canvas, translator, arguments.repeat)


if __name__ == '__main__':
    main()
