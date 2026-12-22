"""The pure logic between a touch and its effect: an Action (or a bezel key) turns the UiState into a new
UiState plus the Commands to send. No I/O and no clock reads; the application loop passes the time in and sends
the commands. Every function returns the very same UiState object when nothing changed, because the loop skips a
redraw when it sees the same object."""
from __future__ import annotations

import dataclasses
import enum
import functools
import re
from datetime import datetime, timedelta
from typing import Callable

from hosepipe.api_codec import MAX_TEXT_LENGTH
from hosepipe.contract import (
    MAX_PROGRAMS,
    MAX_ZONE_MINUTES,
    MONDAY,
    SUNDAY,
    ZONE_COUNT,
    Program,
    WeatherRules,
    Zone,
)
from hosepipe.display import home_assistant_draft, theme
from hosepipe.display.time_zones import known_zone_names
from hosepipe.display.input_events import Key
from hosepipe.i18n import LANGUAGE_CODE_PATTERN
from hosepipe.mqtt_link import BrokerUrlError, LinkState
from hosepipe.system_protocol import WifiNetwork
from hosepipe.update_status import UpdatePhase
from hosepipe.display.ui import (
    EXTEND_SECONDS,
    DEFAULT_ZONE_SECONDS,
    MANUAL_DURATIONS,
    Action,
    ActionKind,
    Busy,
    Command,
    CommandKind,
    DeviceData,
    HOME_ASSISTANT_SCROLL_NAME,
    KEYBOARD_TEXT_LIMITS,
    Keyboard,
    KeyboardLayer,
    KeyboardPurpose,
    MAX_KEYBOARD_TEXT_LENGTH,
    MqttSave,
    MIN_PASSPHRASE_LENGTH,
    NEW_PROGRAM_START_MINUTE,
    PROGRAM_MINUTE_STEP,
    PROGRAM_ZONES_SCROLL_NAME,
    ProgramTab,
    RULE_FORECAST_RANGE_MM,
    RULE_FROST_RANGE_CELSIUS,
    RULE_RAIN_RANGE_MM,
    SECRET_PURPOSES,
    SETUP_SCREENS,
    Screen,
    TIME_ZONES_SCROLL_NAME,
    Toast,
    UiState,
    WIFI_SCROLL_NAME,
    zone_minutes_to_water,
)

MAX_BACK_STACK = 8
MAX_REASON_LENGTH = 80  # what the toast can show on one line
HOURS_PER_DAY = 24
MINUTES_PER_HOUR = 60
MIN_CLOCK_YEAR = 2026  # a hand-set clock earlier than this software is a mistake
MAX_CLOCK_YEAR = 2099

Commands = tuple[Command, ...]
Result = tuple[UiState, Commands]


# The attempt took up to 20 s and the person has been looking at the "working" screen, not at the keyboard: a
# failure shown for the usual 3.5 s is easy to miss.
_LONG_TOAST_KEYS = frozenset({'wifi.wrong', 'wifi.timeout', 'wifi.gone', 'ha.savedPlain'})


def _toast(key: str, now_monotonic: float, **values: object) -> Toast:
    seconds = theme.TOAST_WITH_UNDO_SECONDS if key in _LONG_TOAST_KEYS else theme.TOAST_SECONDS
    return Toast(key, tuple(values.items()), now_monotonic + seconds)


def _find_program(data: DeviceData, program_id: object) -> Program | None:
    return next((program for program in data.programs if program.id == program_id), None)


def _is_undo_toast(toast: Toast | None) -> bool:
    return toast is not None and toast.action == Action(ActionKind.UNDO_DELETE_PROGRAM)


def _set_toast(ui: UiState, toast: Toast | None) -> UiState:
    """The only place that replaces or removes a toast. The deleted program is what the Undo toast brings back, so it
    goes with that toast, whether it expires, another toast replaces it or the undo itself is tapped."""
    if _is_undo_toast(ui.toast) and not _is_undo_toast(toast):
        ui = dataclasses.replace(ui, deleted_program=None)
    return dataclasses.replace(ui, toast=toast)


def _with_toast(ui: UiState, key: str, now_monotonic: float, **values: object) -> UiState:
    return _set_toast(ui, _toast(key, now_monotonic, **values))


def _find_zone(data: DeviceData, zone_id: int) -> Zone | None:
    return next((zone for zone in data.zones if zone.id == zone_id), None)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _step_duration(seconds: int, direction: int) -> int:
    """The next manual duration in the direction (+1 or -1); a value off the list snaps to the nearest step that way."""
    if direction > 0:
        return next((step for step in MANUAL_DURATIONS if step > seconds), MANUAL_DURATIONS[-1])
    return next((step for step in reversed(MANUAL_DURATIONS) if step < seconds), MANUAL_DURATIONS[0])


def _home(ui: UiState) -> UiState:
    return dataclasses.replace(ui, screen=Screen.HOME, back_stack=())


def _push(ui: UiState, screen: Screen) -> UiState:
    return dataclasses.replace(ui, screen=screen, back_stack=(ui.back_stack + (ui.screen,))[-MAX_BACK_STACK:])


def _is_in_setup(data: DeviceData) -> bool:
    """The first-run setup runs while the device says it is not finished. Unreachable data says nothing: the
    screens are not drawn then, and every action that needs the device is refused anyway."""
    return data.reachable and not data.setup_done


def _open_top_screen(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    if not isinstance(action.value, Screen):
        return ui, ()
    return dataclasses.replace(ui, screen=action.value, back_stack=()), ()


def _open_help(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    if ui.screen is Screen.HELP:
        return ui, ()  # help about the help screen would only make Back land on the same tips
    return _push(ui, Screen.HELP), ()


def _open_zone(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    zone_id = action.value
    if not _is_int(zone_id) or not 1 <= zone_id <= ZONE_COUNT:
        return ui, ()
    if ui.screen is Screen.ZONE and ui.zone_id == zone_id:
        return ui, ()  # already shown: pushing it would only make Back land on the same zone
    opened = dataclasses.replace(
        ui,
        screen=Screen.ZONE,
        back_stack=(ui.back_stack + (ui.screen,))[-MAX_BACK_STACK:],
        zone_id=zone_id,
        zone_seconds=DEFAULT_ZONE_SECONDS,
    )
    return opened, ()


def _back(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    if not ui.back_stack:
        if _is_in_setup(data):
            return ui, ()  # the first page of the setup: there is no Home to go to yet
        return _home(ui), ()
    return dataclasses.replace(ui, screen=ui.back_stack[-1], back_stack=ui.back_stack[:-1]), ()


def _change_zone_duration(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    if action.value not in (1, -1) or not _is_int(action.value):
        return ui, ()
    return dataclasses.replace(ui, zone_seconds=_step_duration(ui.zone_seconds, action.value)), ()


def _set_zone_duration(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    if not _is_int(action.value) or action.value not in MANUAL_DURATIONS:
        return ui, ()
    return dataclasses.replace(ui, zone_seconds=action.value), ()


def _toggle_zone_used(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    zone = _find_zone(data, ui.zone_id)
    if zone is None:
        return ui, ()
    toggled = dataclasses.replace(zone, used=not zone.used)
    # No STOP for a running zone: the daemon's save_zone skips that zone's active step and drops its queued
    # steps, and the rest of the program goes on. A STOP would abort the whole run.
    command = Command(CommandKind.SAVE_ZONE, zone_id=zone.id, zone=toggled)
    toast_key = 'toast.zoneOn' if toggled.used else 'toast.zoneOff'
    return _with_toast(ui, toast_key, now_monotonic, n=zone.id), (command,)


def _start_zone(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    zone = _find_zone(data, ui.zone_id)
    if zone is None or not zone.used:
        return _with_toast(ui, 'toast.zoneUnused', now_monotonic, n=ui.zone_id), ()
    command = Command(CommandKind.START_ZONE, zone_id=zone.id, seconds=ui.zone_seconds)
    return _home(ui), (command,)


def _stop(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    return _with_toast(_home(ui), 'toast.stopped', now_monotonic), (Command(CommandKind.STOP),)


def _skip_step(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    if data.active is None:
        return ui, ()
    return ui, (Command(CommandKind.SKIP_STEP),)


def _extend(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    if data.active is None:
        return ui, ()
    return ui, (Command(CommandKind.EXTEND, seconds=EXTEND_SECONDS),)


def _open_program(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    program_id = action.value
    if not _is_int(program_id) or _find_program(data, program_id) is None:
        return ui, ()
    if ui.screen is Screen.PROGRAM and ui.program_id == program_id:
        return ui, ()  # already shown: pushing it would only make Back land on the same program
    offsets = {name: offset for name, offset in ui.scroll_offsets.items() if name != PROGRAM_ZONES_SCROLL_NAME}
    opened = dataclasses.replace(
        ui,
        screen=Screen.PROGRAM,
        back_stack=(ui.back_stack + (ui.screen,))[-MAX_BACK_STACK:],
        program_id=program_id,
        program_tab=ProgramTab.WHEN,
        scroll_offsets=offsets,
    )
    return opened, ()


def _new_program(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    if len(data.programs) >= MAX_PROGRAMS:
        return _with_toast(ui, 'prog.full', now_monotonic), ()
    program = Program(
        id=0,
        name=None,
        enabled=False,
        start_minute=NEW_PROGRAM_START_MINUTE,
        weekdays=frozenset(range(MONDAY, SUNDAY + 1)),
        zone_minutes=(),
        rules=WeatherRules(),
    )
    return _with_toast(ui, 'prog.newToast', now_monotonic), (Command(CommandKind.SAVE_PROGRAM, program=program),)


def _save(program: Program) -> Commands:
    return (Command(CommandKind.SAVE_PROGRAM, program=program),)


def _toggle_program_enabled(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    program = _find_program(data, action.value)
    if program is None:
        return ui, ()
    return ui, _save(dataclasses.replace(program, enabled=not program.enabled))


def _edit_program(ui: UiState, data: DeviceData, change: Callable[[Program], Program]) -> Result:
    """Saves the changed program of the editor at once; no command when the change leaves it as it was."""
    program = _find_program(data, ui.program_id)
    if program is None:
        return ui, ()
    changed = change(program)
    if changed == program:
        return ui, ()
    return ui, _save(changed)


def _select_program_tab(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    if not isinstance(action.value, ProgramTab) or _find_program(data, ui.program_id) is None:
        return ui, ()
    return dataclasses.replace(ui, program_tab=action.value), ()


def _change_program_hour(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    if not _is_int(action.value):
        return ui, ()

    def change(program: Program) -> Program:
        hour, minute = divmod(program.start_minute, MINUTES_PER_HOUR)
        return dataclasses.replace(
            program, start_minute=(hour + action.value) % HOURS_PER_DAY * MINUTES_PER_HOUR + minute
        )

    return _edit_program(ui, data, change)


def _change_program_minute(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    if not _is_int(action.value):
        return ui, ()

    def change(program: Program) -> Program:
        hour, minute = divmod(program.start_minute, MINUTES_PER_HOUR)
        # Wraps inside the hour: a minute dial that carried into the hour would move the start by surprise.
        return dataclasses.replace(
            program, start_minute=hour * MINUTES_PER_HOUR + (minute + action.value) % MINUTES_PER_HOUR
        )

    return _edit_program(ui, data, change)


def _toggle_program_day(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    day = action.value
    if not _is_int(day) or not MONDAY <= day <= SUNDAY:
        return ui, ()
    return _edit_program(
        ui, data, lambda program: dataclasses.replace(program, weekdays=program.weekdays ^ {day})
    )


def _is_zone_minutes_value(value: object) -> bool:
    return isinstance(value, tuple) and len(value) == 2 and all(_is_int(item) for item in value)


def _change_program_zone_minutes(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    if not _is_zone_minutes_value(action.value):
        return ui, ()
    zone_id, step = action.value
    zone = _find_zone(data, zone_id)
    is_used = zone is not None and zone.used

    def change(program: Program) -> Program:
        minutes_by_zone = dict(program.zone_minutes)
        current = minutes_by_zone.get(zone_id, 0)
        changed = max(0, min(MAX_ZONE_MINUTES, current + step))
        if changed > current and not is_used:
            return program  # the editor lists only zones in use; one that is not may only be taken out
        minutes_by_zone[zone_id] = changed
        zone_minutes = tuple(sorted((id_, minutes) for id_, minutes in minutes_by_zone.items() if minutes > 0))
        return dataclasses.replace(program, zone_minutes=zone_minutes)

    return _edit_program(ui, data, change)


def _stepped_rule_value(current: float, step: int, lowest: float, highest: float) -> float:
    """The daemon accepts values outside the editor's range and another client may store them; a tap never moves
    such a value away from the way it points, and the first tap towards the range lands on its edge."""
    if step < 0 and current < lowest or step > 0 and current > highest:
        return current
    if step > 0 and current < lowest:
        return lowest
    if step < 0 and current > highest:
        return highest
    return max(lowest, min(highest, current + step))  # an off-grid value inside the range moves by the step


def _change_rule(field_name: str, limits: tuple[float, float], ui: UiState, action: Action, data: DeviceData,
                 now_monotonic: float) -> Result:
    if not _is_int(action.value):
        return ui, ()
    lowest, highest = limits

    def change(program: Program) -> Program:
        # The contract keeps rules as floats.
        moved = float(_stepped_rule_value(getattr(program.rules, field_name), action.value, lowest, highest))
        return dataclasses.replace(program, rules=dataclasses.replace(program.rules, **{field_name: moved}))

    return _edit_program(ui, data, change)


def _toggle_rule_scale(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    return _edit_program(
        ui,
        data,
        lambda program: dataclasses.replace(
            program, rules=dataclasses.replace(program.rules, scale_dose=not program.rules.scale_dose)
        ),
    )


def _run_program(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    program = _find_program(data, ui.program_id)
    if program is None:
        return ui, ()
    if not zone_minutes_to_water(program, data):
        return _with_toast(ui, 'prog.noZone', now_monotonic), ()
    return _home(ui), (Command(CommandKind.RUN_PROGRAM, program_id=program.id),)


def _ask_delete_program(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    if _find_program(data, ui.program_id) is None:
        return ui, ()
    return dataclasses.replace(ui, confirm_delete_program_id=ui.program_id), ()


def _cancel_delete_program(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    return dataclasses.replace(ui, confirm_delete_program_id=None), ()


def _confirm_delete_program(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    if ui.confirm_delete_program_id is None:
        return ui, ()
    program = _find_program(data, ui.confirm_delete_program_id)
    if program is None:
        return _cancel_delete_program(ui, action, data, now_monotonic)
    undo = Action(ActionKind.UNDO_DELETE_PROGRAM)
    toast = Toast('prog.deleted', (), now_monotonic + theme.TOAST_WITH_UNDO_SECONDS, undo)
    deleted = dataclasses.replace(
        ui,
        screen=Screen.PROGRAMS,
        back_stack=(),
        confirm_delete_program_id=None,
        deleted_program=program,
    )
    return _set_toast(deleted, toast), (Command(CommandKind.DELETE_PROGRAM, program_id=program.id),)


def _undo_delete_program(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    if ui.deleted_program is None:
        return ui, ()
    # The device hands out a new id; the old one may be taken by now.
    restored = dataclasses.replace(ui.deleted_program, id=0)
    return dataclasses.replace(_set_toast(ui, None), deleted_program=None), _save(restored)


# Settings pages

def _is_language_code(value: object) -> bool:
    # Shape only: which languages exist is the device's to say, and this module reads no files. The shape is the
    # rule the locale loader applies to its file names.
    return isinstance(value, str) and LANGUAGE_CODE_PATTERN.fullmatch(value) is not None


def _is_known_time_zone(value: object) -> bool:
    return isinstance(value, str) and value in known_zone_names()


def _without_scroll(ui: UiState, name: str) -> UiState:
    if name not in ui.scroll_offsets:
        return ui
    return dataclasses.replace(ui, scroll_offsets={key: offset for key, offset in ui.scroll_offsets.items()
                                                   if key != name})


_PAGES_BY_SCREEN = {
    Screen.SETTINGS: (Screen.LANGUAGE, Screen.TIME_ZONE, Screen.NETWORK, Screen.CLOCK, Screen.HOME_ASSISTANT),
    Screen.NETWORK: (Screen.WIFI,),
}


def _open_wifi_list(ui: UiState, data: DeviceData, now_monotonic: float) -> Result:
    """Shows the list of networks and starts looking for them, if the system helper is there to look."""
    emptied = _without_scroll(dataclasses.replace(ui, wifi_networks=(), has_scanned_wifi=False), WIFI_SCROLL_NAME)
    if data.wifi is None:
        return _with_toast(emptied, 'toast.helperDown', now_monotonic), ()
    return dataclasses.replace(emptied, busy=Busy.SCANNING), (Command(CommandKind.SCAN_WIFI),)


def _open_home_assistant(ui: UiState, data: DeviceData, now_monotonic: float) -> Result:
    """Shows the page and asks the system helper for the stored settings, if it is there to ask."""
    emptied = _without_scroll(dataclasses.replace(ui, home_assistant_stored=None, home_assistant=None),
                              HOME_ASSISTANT_SCROLL_NAME)
    if data.home_assistant is None:
        return _with_toast(emptied, 'ha.down', now_monotonic), ()
    return emptied, (Command(CommandKind.LOAD_HOME_ASSISTANT),)


def _open_time_zone_list(ui: UiState) -> UiState:
    return _without_scroll(dataclasses.replace(ui, zone_query=''), TIME_ZONES_SCROLL_NAME)


def _open_screen(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    if action.value not in _PAGES_BY_SCREEN.get(ui.screen, ()):
        return ui, ()
    opened = _push(ui, action.value)
    if action.value is Screen.TIME_ZONE:
        return _open_time_zone_list(opened), ()
    if action.value is Screen.WIFI:
        return _open_wifi_list(opened, data, now_monotonic)
    if action.value is Screen.HOME_ASSISTANT:
        return _open_home_assistant(opened, data, now_monotonic)
    return opened, ()


def _save_setting_and_leave(ui: UiState, action: Action, name: str, is_offered: Callable[[object], bool],
                            leave: Callable[[], Result]) -> Result:
    if not is_offered(action.value):
        return ui, ()
    # The screen follows the device: no local copy of the setting is kept.
    command = Command(CommandKind.SAVE_SETTINGS, settings=((name, action.value),))
    left_ui, following_commands = leave()
    return left_ui, (command,) + following_commands


def _select_language(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    def leave() -> Result:
        if _is_in_setup(data):
            return _open_time_zone_list(_push(ui, Screen.TIME_ZONE)), ()
        return _back(ui, action, data, now_monotonic)

    return _save_setting_and_leave(ui, action, 'language', _is_language_code, leave)


def _select_time_zone(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    def leave() -> Result:
        if _is_in_setup(data):
            return _open_wifi_list(_push(ui, Screen.WIFI), data, now_monotonic)
        return _back(ui, action, data, now_monotonic)

    new_ui, commands = _save_setting_and_leave(ui, action, 'time_zone', _is_known_time_zone, leave)
    return dataclasses.replace(new_ui, zone_query=''), commands


def _clear_zone_query(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    return _without_scroll(dataclasses.replace(ui, zone_query=''), TIME_ZONES_SCROLL_NAME), ()


# Keyboard

def _open_keyboard(ui: UiState, purpose: KeyboardPurpose, text: str) -> Result:
    # No toast stays: the keyboard's hint line would show its text, and an Undo link cannot be tapped there.
    return dataclasses.replace(_set_toast(ui, None), keyboard=Keyboard(purpose, text)), ()


def _edit_zone_name(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    zone = _find_zone(data, ui.zone_id)
    if zone is None:
        return ui, ()
    return _open_keyboard(ui, KeyboardPurpose.ZONE_NAME, zone.name or '')


def _edit_program_name(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    program = _find_program(data, ui.program_id)
    if program is None:
        return ui, ()
    return _open_keyboard(ui, KeyboardPurpose.PROGRAM_NAME, program.name or '')


def _edit_zone_query(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    return _open_keyboard(ui, KeyboardPurpose.ZONE_SEARCH, ui.zone_query)


def _with_keyboard(ui: UiState, **changes: object) -> UiState:
    return dataclasses.replace(ui, keyboard=dataclasses.replace(ui.keyboard, **changes))


def _key_character(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    character = action.value
    if not isinstance(character, str) or len(character) != 1:
        return ui, ()
    keyboard = ui.keyboard
    text = keyboard.text
    limit = KEYBOARD_TEXT_LIMITS.get(keyboard.purpose, MAX_KEYBOARD_TEXT_LENGTH)
    if len(text) < limit:
        shifted = character.upper() if keyboard.shift else character
        # 'ß'.upper() is 'SS': two characters for one key would break the length limit and the key's meaning.
        text += shifted if len(shifted) == 1 else character
    return _with_keyboard(ui, text=text, shift=False), ()


def _key_shift(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    return _with_keyboard(ui, shift=not ui.keyboard.shift), ()


def _key_delete(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    return _with_keyboard(ui, text=ui.keyboard.text[:-1]), ()


def _key_layer(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    if not isinstance(action.value, KeyboardLayer):
        return ui, ()
    return _with_keyboard(ui, layer=action.value), ()


def _key_cancel(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    return dataclasses.replace(ui, keyboard=None), ()


def _key_show_text(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    if ui.keyboard.purpose not in SECRET_PURPOSES:
        return ui, ()
    return _with_keyboard(ui, is_text_shown=not ui.keyboard.is_text_shown), ()


def _is_plain_passphrase(text: str) -> bool:
    # The accent layer types characters a WPA passphrase cannot hold; the helper would only refuse them later.
    return text.isascii() and text.isprintable()


def _confirm_passphrase(ui: UiState, data: DeviceData, now_monotonic: float) -> Result:
    # Not stripped: spaces are legal in a passphrase. Not kept either: the keyboard goes with the command, and a
    # failed connect opens a new, empty one (see after_command_failure).
    text = ui.keyboard.text
    if not data.reachable:
        return _with_toast(ui, 'toast.unreachable', now_monotonic), ()
    if len(text) < MIN_PASSPHRASE_LENGTH:
        return _with_toast(ui, 'wifi.short', now_monotonic), ()
    if not _is_plain_passphrase(text):
        return _with_toast(ui, 'wifi.ascii', now_monotonic), ()
    connecting = dataclasses.replace(_set_toast(ui, None), keyboard=None, busy=Busy.CONNECTING)
    return connecting, (Command(CommandKind.CONNECT_WIFI, ssid=ui.wifi_ssid, passphrase=text),)


def _is_usable_name(name: str) -> bool:
    # The device's own rule (api_codec._optional_text): 1..MAX_TEXT_LENGTH printable characters, already stripped.
    return 1 <= len(name) <= MAX_TEXT_LENGTH and name.isprintable()


def _renamed(ui: UiState, data: DeviceData, name: str | None) -> Commands:
    """The command that gives the zone or program of the keyboard `name`; none when it has that name already or is
    gone."""
    if ui.keyboard.purpose is KeyboardPurpose.ZONE_NAME:
        zone = _find_zone(data, ui.zone_id)
        if zone is None or zone.name == name:
            return ()
        return (Command(CommandKind.SAVE_ZONE, zone_id=zone.id, zone=dataclasses.replace(zone, name=name)),)
    program = _find_program(data, ui.program_id)
    if program is None or program.name == name:
        return ()
    return _save(dataclasses.replace(program, name=name))


def _key_ok(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    if ui.keyboard.purpose is KeyboardPurpose.WIFI_PASSPHRASE:
        return _confirm_passphrase(ui, data, now_monotonic)
    if ui.keyboard.purpose in _HOME_ASSISTANT_FIELDS:
        return _confirm_home_assistant_field(ui)
    text = ui.keyboard.text.strip()
    closed = dataclasses.replace(ui, keyboard=None)
    if ui.keyboard.purpose is KeyboardPurpose.ZONE_SEARCH:
        return _without_scroll(dataclasses.replace(closed, zone_query=text), TIME_ZONES_SCROLL_NAME), ()
    if not data.reachable:
        # The keyboard stays open: the typing is not thrown away.
        return _with_toast(ui, 'toast.unreachable', now_monotonic), ()
    if text and not _is_usable_name(text):
        return _with_toast(ui, 'kb.badName', now_monotonic), ()
    commands = _renamed(ui, data, text or None)
    if not commands:
        return closed, ()
    return dataclasses.replace(closed, unsaved_keyboard=ui.keyboard), commands


# Home Assistant

_HOME_ASSISTANT_FIELDS = {KeyboardPurpose.HOME_ASSISTANT_URL: 'broker_url',
                          KeyboardPurpose.HOME_ASSISTANT_USERNAME: 'username',
                          KeyboardPurpose.HOME_ASSISTANT_PASSWORD: 'password'}


def _confirm_home_assistant_field(ui: UiState) -> Result:
    # Kept as typed (no strip): the helper takes the login as it is. The address is checked when it is saved.
    field_name = _HOME_ASSISTANT_FIELDS[ui.keyboard.purpose]
    text = ui.keyboard.text
    if field_name == 'password' and not text and ui.home_assistant.password is None:
        # The field opens empty over a stored password (it is never sent here): OK on nothing keeps that password.
        return dataclasses.replace(ui, keyboard=None), ()
    draft = dataclasses.replace(ui.home_assistant, **{field_name: text})
    return dataclasses.replace(ui, keyboard=None, home_assistant=draft), ()


def _edit_home_assistant_field(purpose: KeyboardPurpose, ui: UiState, action: Action, data: DeviceData,
                               now_monotonic: float) -> Result:
    draft = ui.home_assistant
    if draft is None:
        return ui, ()
    current = getattr(draft, _HOME_ASSISTANT_FIELDS[purpose])
    opened, _ = _open_keyboard(ui, purpose, current or '')
    if purpose is KeyboardPurpose.HOME_ASSISTANT_PASSWORD:
        return _with_keyboard(opened, is_text_shown=False), ()
    return opened, ()


def _change_home_assistant(ui: UiState, **changes: object) -> Result:
    if ui.home_assistant is None:
        return ui, ()
    return dataclasses.replace(ui, home_assistant=dataclasses.replace(ui.home_assistant, **changes)), ()


def _toggle_home_assistant(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    if ui.home_assistant is None:
        return ui, ()
    return _change_home_assistant(ui, enabled=not ui.home_assistant.enabled)


def _toggle_pin_certificate(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    if ui.home_assistant is None:
        return ui, ()
    return _change_home_assistant(ui, pin_certificate=not ui.home_assistant.pin_certificate)


def _saving_home_assistant(ui: UiState, save: MqttSave, toast_key: str, now_monotonic: float) -> Result:
    return _with_toast(ui, toast_key, now_monotonic), (Command(CommandKind.SAVE_HOME_ASSISTANT, mqtt=save),)


def _save_home_assistant(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    if ui.home_assistant is None or ui.home_assistant_stored is None:
        return ui, ()
    try:
        save = home_assistant_draft.save_from(ui.home_assistant, ui.home_assistant_stored)
    except BrokerUrlError:
        return _with_toast(ui, 'ha.badUrl', now_monotonic), ()
    # A plain address sends the password unencrypted; the person is told, the choice is theirs.
    is_plain = not save.broker_url.startswith('mqtts://')
    return _saving_home_assistant(ui, save, 'ha.savedPlain' if is_plain else 'ha.saved', now_monotonic)


def _trust_certificate(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    stored = ui.home_assistant_stored
    offered = home_assistant_draft.offer_to_confirm(data.home_assistant, stored)
    # The tap must be for the fingerprint on the screen: a newer offer needs a new look.
    if offered is None or offered != action.value:
        return ui, ()
    save = home_assistant_draft.trust_from(stored, offered)
    return _saving_home_assistant(ui, save, 'ha.saved', now_monotonic)


# Wi-Fi

def _start_scan(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    return dataclasses.replace(ui, busy=Busy.SCANNING), (Command(CommandKind.SCAN_WIFI),)


def _find_network(ui: UiState, ssid: object) -> WifiNetwork | None:
    return next((network for network in ui.wifi_networks if network.ssid == ssid), None)


def _pick_wifi(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    network = _find_network(ui, action.value) if isinstance(action.value, str) else None
    if network is None:
        return ui, ()
    picked = dataclasses.replace(ui, wifi_ssid=network.ssid)
    if network.secured:
        opened, _ = _open_keyboard(picked, KeyboardPurpose.WIFI_PASSPHRASE, '')
        return _with_keyboard(opened, is_text_shown=False), ()
    command = Command(CommandKind.CONNECT_WIFI, ssid=network.ssid, passphrase=None)
    return dataclasses.replace(picked, busy=Busy.CONNECTING), (command,)


def _ask_forget_wifi(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    if not _is_wifi_connected(data):
        return ui, ()
    return dataclasses.replace(ui, confirm_forget_wifi=True), ()


def _cancel_forget_wifi(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    return dataclasses.replace(ui, confirm_forget_wifi=False), ()


def _confirm_forget_wifi(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    if not ui.confirm_forget_wifi:
        return ui, ()
    return dataclasses.replace(ui, confirm_forget_wifi=False), (Command(CommandKind.FORGET_WIFI),)


# Update

def _staged_version(data: DeviceData) -> str | None:
    status = data.update
    return status.version if status is not None and status.phase is UpdatePhase.STAGED else None


def _apply_update(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    """Install only what is staged, while nothing waters and the setup is over: the device reboots into it.
    The request file is the only thing the display sends; the root service decides again when it runs."""
    if _staged_version(data) is None or data.active is not None or not data.setup_done:
        return ui, ()
    return ui, (Command(CommandKind.APPLY_UPDATE),)


def _postpone_update(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    version = _staged_version(data)
    if version is None:
        return ui, ()
    return dataclasses.replace(ui, update_postponed_version=version), ()


def _open_update(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    return dataclasses.replace(ui, update_postponed_version=None), ()


def _dismiss_update_result(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    if not isinstance(action.value, str):
        return ui, ()
    return dataclasses.replace(ui, update_result_dismissed=action.value), ()


def _is_wifi_connected(data: DeviceData) -> bool:
    return data.wifi is not None and data.wifi.connected


# First-run setup

def _skip_wifi(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    return _push(ui, Screen.CLOCK), ()


def _continue_setup(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    return _push(ui, Screen.SETUP_DONE), ()


def _finish_setup(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    return _home(ui), (Command(CommandKind.SAVE_SETTINGS, settings=(('setup_done', True),)),)


def _restart_setup(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    restarted = dataclasses.replace(ui, screen=Screen.LANGUAGE, back_stack=())
    return restarted, (Command(CommandKind.SAVE_SETTINGS, settings=(('setup_done', False),)),)


# Clock

class _ClockField(enum.Enum):
    HOUR = 'hour'
    MINUTE = 'minute'
    DAY = 'day'
    MONTH = 'month'
    YEAR = 'year'


def _days_in_month(year: int, month: int) -> int:
    first_of_next = datetime(year + month // 12, month % 12 + 1, 1)
    return (first_of_next - timedelta(days=1)).day


def _shifted_wall_clock(now: datetime, field_name: _ClockField, step: int) -> datetime | None:
    """`now` with one field moved by `step` and the seconds dropped, or None when the year would leave its range.
    The arithmetic is on the local wall-clock fields; fold=0 lets a time that a daylight-saving change repeats or
    skips resolve the same way every time."""
    wall = now.replace(tzinfo=None, second=0, microsecond=0)
    if field_name is _ClockField.HOUR:
        wall += timedelta(hours=step)
    elif field_name is _ClockField.MINUTE:
        wall += timedelta(minutes=step)
    elif field_name is _ClockField.DAY:
        wall += timedelta(days=step)
    else:
        months = wall.year * 12 + wall.month - 1 + (step if field_name is _ClockField.MONTH else step * 12)
        year, month = divmod(months, 12)
        if not MIN_CLOCK_YEAR <= year <= MAX_CLOCK_YEAR:
            return None
        wall = wall.replace(year=year, month=month + 1, day=1) + timedelta(
            days=min(wall.day, _days_in_month(year, month + 1)) - 1)
    if not MIN_CLOCK_YEAR <= wall.year <= MAX_CLOCK_YEAR:
        return None
    return wall.replace(tzinfo=now.tzinfo, fold=0)


def _change_clock(field_name: _ClockField, ui: UiState, action: Action, data: DeviceData,
                  now_monotonic: float) -> Result:
    if not _is_int(action.value) or action.value not in (-1, 1):
        return ui, ()
    if data.is_clock_synchronised:
        return _with_toast(ui, 'clock.synced', now_monotonic), ()
    if data.now is None:
        return ui, ()
    changed = _shifted_wall_clock(data.now, field_name, action.value)
    if changed is None:
        return ui, ()
    return ui, (Command(CommandKind.SET_CLOCK, epoch_seconds=int(changed.timestamp())),)


def _open_network(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    """The Wi-Fi icon in the header: the same as tapping Settings in the rail, then its Network row."""
    if _is_in_setup(data) or ui.screen in (Screen.NETWORK, Screen.WIFI):
        return ui, ()
    settings, first_commands = _open_top_screen(ui, Action(ActionKind.OPEN_TOP_SCREEN, Screen.SETTINGS), data, now_monotonic)
    network, second_commands = _open_screen(settings, Action(ActionKind.OPEN_SCREEN, Screen.NETWORK), data, now_monotonic)
    return network, first_commands + second_commands


_Handler = Callable[[UiState, Action, DeviceData, float], Result]

_HANDLERS: dict[ActionKind, _Handler] = {
    ActionKind.OPEN_TOP_SCREEN: _open_top_screen,
    ActionKind.OPEN_NETWORK: _open_network,
    ActionKind.OPEN_HELP: _open_help,
    ActionKind.BACK: _back,
    ActionKind.OPEN_ZONE: _open_zone,
    ActionKind.STOP: _stop,
    ActionKind.SKIP_STEP: _skip_step,
    ActionKind.EXTEND: _extend,
    ActionKind.CHANGE_ZONE_DURATION: _change_zone_duration,
    ActionKind.SET_ZONE_DURATION: _set_zone_duration,
    ActionKind.TOGGLE_ZONE_USED: _toggle_zone_used,
    ActionKind.START_ZONE: _start_zone,
    ActionKind.OPEN_PROGRAM: _open_program,
    ActionKind.NEW_PROGRAM: _new_program,
    ActionKind.TOGGLE_PROGRAM_ENABLED: _toggle_program_enabled,
    ActionKind.SELECT_PROGRAM_TAB: _select_program_tab,
    ActionKind.CHANGE_PROGRAM_HOUR: _change_program_hour,
    ActionKind.CHANGE_PROGRAM_MINUTE: _change_program_minute,
    ActionKind.TOGGLE_PROGRAM_DAY: _toggle_program_day,
    ActionKind.CHANGE_PROGRAM_ZONE_MINUTES: _change_program_zone_minutes,
    ActionKind.CHANGE_RULE_RAIN: functools.partial(_change_rule, 'skip_rain_mm', RULE_RAIN_RANGE_MM),
    ActionKind.CHANGE_RULE_FORECAST: functools.partial(_change_rule, 'skip_forecast_mm', RULE_FORECAST_RANGE_MM),
    ActionKind.CHANGE_RULE_FROST: functools.partial(_change_rule, 'skip_below_celsius', RULE_FROST_RANGE_CELSIUS),
    ActionKind.TOGGLE_RULE_SCALE: _toggle_rule_scale,
    ActionKind.RUN_PROGRAM: _run_program,
    ActionKind.ASK_DELETE_PROGRAM: _ask_delete_program,
    ActionKind.CANCEL_DELETE_PROGRAM: _cancel_delete_program,
    ActionKind.CONFIRM_DELETE_PROGRAM: _confirm_delete_program,
    ActionKind.UNDO_DELETE_PROGRAM: _undo_delete_program,
    ActionKind.OPEN_SCREEN: _open_screen,
    ActionKind.SELECT_LANGUAGE: _select_language,
    ActionKind.SELECT_TIME_ZONE: _select_time_zone,
    ActionKind.CLEAR_ZONE_QUERY: _clear_zone_query,
    ActionKind.EDIT_ZONE_NAME: _edit_zone_name,
    ActionKind.EDIT_PROGRAM_NAME: _edit_program_name,
    ActionKind.EDIT_ZONE_QUERY: _edit_zone_query,
    ActionKind.KEY_CHARACTER: _key_character,
    ActionKind.KEY_SHIFT: _key_shift,
    ActionKind.KEY_DELETE: _key_delete,
    ActionKind.KEY_LAYER: _key_layer,
    ActionKind.KEY_OK: _key_ok,
    ActionKind.KEY_CANCEL: _key_cancel,
    ActionKind.KEY_SHOW_TEXT: _key_show_text,
    ActionKind.EDIT_HOME_ASSISTANT_URL: functools.partial(_edit_home_assistant_field,
                                                          KeyboardPurpose.HOME_ASSISTANT_URL),
    ActionKind.EDIT_HOME_ASSISTANT_USERNAME: functools.partial(_edit_home_assistant_field,
                                                               KeyboardPurpose.HOME_ASSISTANT_USERNAME),
    ActionKind.EDIT_HOME_ASSISTANT_PASSWORD: functools.partial(_edit_home_assistant_field,
                                                               KeyboardPurpose.HOME_ASSISTANT_PASSWORD),
    ActionKind.TOGGLE_HOME_ASSISTANT: _toggle_home_assistant,
    ActionKind.TOGGLE_PIN_CERTIFICATE: _toggle_pin_certificate,
    ActionKind.SAVE_HOME_ASSISTANT: _save_home_assistant,
    ActionKind.TRUST_CERTIFICATE: _trust_certificate,
    ActionKind.SCAN_WIFI: _start_scan,
    ActionKind.PICK_WIFI: _pick_wifi,
    ActionKind.ASK_FORGET_WIFI: _ask_forget_wifi,
    ActionKind.CANCEL_FORGET_WIFI: _cancel_forget_wifi,
    ActionKind.CONFIRM_FORGET_WIFI: _confirm_forget_wifi,
    ActionKind.SKIP_WIFI: _skip_wifi,
    ActionKind.CHANGE_CLOCK_HOUR: functools.partial(_change_clock, _ClockField.HOUR),
    ActionKind.CHANGE_CLOCK_MINUTE: functools.partial(_change_clock, _ClockField.MINUTE),
    ActionKind.CHANGE_CLOCK_DAY: functools.partial(_change_clock, _ClockField.DAY),
    ActionKind.CHANGE_CLOCK_MONTH: functools.partial(_change_clock, _ClockField.MONTH),
    ActionKind.CHANGE_CLOCK_YEAR: functools.partial(_change_clock, _ClockField.YEAR),
    ActionKind.CONTINUE_SETUP: _continue_setup,
    ActionKind.FINISH_SETUP: _finish_setup,
    ActionKind.RESTART_SETUP: _restart_setup,
    ActionKind.OPEN_UPDATE: _open_update,
    ActionKind.APPLY_UPDATE: _apply_update,
    ActionKind.POSTPONE_UPDATE: _postpone_update,
    ActionKind.DISMISS_UPDATE_RESULT: _dismiss_update_result,
}

# Actions that ask the daemon for something; they cannot work while it does not answer.
_COMMAND_ACTIONS = frozenset(
    {
        ActionKind.STOP,
        ActionKind.SKIP_STEP,
        ActionKind.EXTEND,
        ActionKind.TOGGLE_ZONE_USED,
        ActionKind.START_ZONE,
        ActionKind.NEW_PROGRAM,
        ActionKind.TOGGLE_PROGRAM_ENABLED,
        ActionKind.CHANGE_PROGRAM_HOUR,
        ActionKind.CHANGE_PROGRAM_MINUTE,
        ActionKind.TOGGLE_PROGRAM_DAY,
        ActionKind.CHANGE_PROGRAM_ZONE_MINUTES,
        ActionKind.CHANGE_RULE_RAIN,
        ActionKind.CHANGE_RULE_FORECAST,
        ActionKind.CHANGE_RULE_FROST,
        ActionKind.TOGGLE_RULE_SCALE,
        ActionKind.RUN_PROGRAM,
        ActionKind.CONFIRM_DELETE_PROGRAM,
        ActionKind.UNDO_DELETE_PROGRAM,
        ActionKind.SELECT_LANGUAGE,
        ActionKind.SELECT_TIME_ZONE,
        # Wi-Fi and clock actions talk to the system helper, not the daemon, but the screens for them are not
        # drawn while the daemon does not answer either, so the one rule "nothing while unreachable" covers them.
        ActionKind.SCAN_WIFI,
        ActionKind.PICK_WIFI,
        ActionKind.CONFIRM_FORGET_WIFI,
        ActionKind.SAVE_HOME_ASSISTANT,
        ActionKind.TRUST_CERTIFICATE,
        ActionKind.CHANGE_CLOCK_HOUR,
        ActionKind.CHANGE_CLOCK_MINUTE,
        ActionKind.CHANGE_CLOCK_DAY,
        ActionKind.CHANGE_CLOCK_MONTH,
        ActionKind.CHANGE_CLOCK_YEAR,
        ActionKind.FINISH_SETUP,
        ActionKind.RESTART_SETUP,
        ActionKind.APPLY_UPDATE,  # without the daemon nobody knows whether something waters
    }
)

_CLOCK_ACTIONS = frozenset(
    {
        ActionKind.CHANGE_CLOCK_HOUR,
        ActionKind.CHANGE_CLOCK_MINUTE,
        ActionKind.CHANGE_CLOCK_DAY,
        ActionKind.CHANGE_CLOCK_MONTH,
        ActionKind.CHANGE_CLOCK_YEAR,
    }
)

# Steps that exist only inside the first-run setup, and the one that exists only after it.
_SETUP_ONLY_ACTIONS = frozenset({ActionKind.SKIP_WIFI, ActionKind.CONTINUE_SETUP})


# Actions on the zone being shown; a tap captured from an older frame must not act on another zone.
_ZONE_BOUND_ACTIONS = frozenset(
    {
        ActionKind.TOGGLE_ZONE_USED,
        ActionKind.START_ZONE,
        ActionKind.CHANGE_ZONE_DURATION,
        ActionKind.SET_ZONE_DURATION,
    }
)


# Actions on the program being edited; a tap captured from an older frame must not act on another screen.
_EDITOR_ACTIONS = frozenset(
    {
        ActionKind.SELECT_PROGRAM_TAB,
        ActionKind.CHANGE_PROGRAM_HOUR,
        ActionKind.CHANGE_PROGRAM_MINUTE,
        ActionKind.TOGGLE_PROGRAM_DAY,
        ActionKind.CHANGE_PROGRAM_ZONE_MINUTES,
        ActionKind.CHANGE_RULE_RAIN,
        ActionKind.CHANGE_RULE_FORECAST,
        ActionKind.CHANGE_RULE_FROST,
        ActionKind.TOGGLE_RULE_SCALE,
        ActionKind.RUN_PROGRAM,
        ActionKind.ASK_DELETE_PROGRAM,
    }
)

# A confirmation is modal: nothing else may act while it lies over the screen.
_DELETE_DIALOG_ACTIONS = frozenset({ActionKind.CANCEL_DELETE_PROGRAM, ActionKind.CONFIRM_DELETE_PROGRAM})
_FORGET_DIALOG_ACTIONS = frozenset({ActionKind.CANCEL_FORGET_WIFI, ActionKind.CONFIRM_FORGET_WIFI})
# The update's dialogs are drawn over those confirmations, so their buttons must work through them.
_UPDATE_DIALOG_ACTIONS = frozenset({ActionKind.APPLY_UPDATE, ActionKind.POSTPONE_UPDATE,
                                    ActionKind.DISMISS_UPDATE_RESULT})

# The keyboard covers the whole screen: while it is open only its keys act, and they act only then.
_KEY_ACTIONS = frozenset(
    {
        ActionKind.KEY_CHARACTER,
        ActionKind.KEY_SHIFT,
        ActionKind.KEY_DELETE,
        ActionKind.KEY_LAYER,
        ActionKind.KEY_OK,
        ActionKind.KEY_CANCEL,
        ActionKind.KEY_SHOW_TEXT,
    }
)

_HOME_ASSISTANT_ACTIONS = frozenset(
    {
        ActionKind.EDIT_HOME_ASSISTANT_URL,
        ActionKind.EDIT_HOME_ASSISTANT_USERNAME,
        ActionKind.EDIT_HOME_ASSISTANT_PASSWORD,
        ActionKind.TOGGLE_HOME_ASSISTANT,
        ActionKind.TOGGLE_PIN_CERTIFICATE,
        ActionKind.SAVE_HOME_ASSISTANT,
        ActionKind.TRUST_CERTIFICATE,
    }
)

_TIME_ZONE_ACTIONS = frozenset(
    {ActionKind.SELECT_TIME_ZONE, ActionKind.CLEAR_ZONE_QUERY, ActionKind.EDIT_ZONE_QUERY}
)


def _is_off_screen(ui: UiState, kind: ActionKind) -> bool:
    if kind in _ZONE_BOUND_ACTIONS:
        return ui.screen is not Screen.ZONE
    if kind in _EDITOR_ACTIONS:
        return ui.screen is not Screen.PROGRAM
    if kind is ActionKind.NEW_PROGRAM:
        return ui.screen is not Screen.PROGRAMS
    if kind is ActionKind.TOGGLE_PROGRAM_ENABLED:
        return ui.screen not in (Screen.PROGRAMS, Screen.PROGRAM)
    if kind is ActionKind.EDIT_ZONE_NAME:
        return ui.screen is not Screen.ZONE
    if kind is ActionKind.EDIT_PROGRAM_NAME:
        return ui.screen is not Screen.PROGRAM
    if kind is ActionKind.SELECT_LANGUAGE:
        return ui.screen is not Screen.LANGUAGE
    if kind in _TIME_ZONE_ACTIONS:
        return ui.screen is not Screen.TIME_ZONE
    if kind in _HOME_ASSISTANT_ACTIONS:
        return ui.screen is not Screen.HOME_ASSISTANT
    if kind in (ActionKind.SCAN_WIFI, ActionKind.PICK_WIFI, ActionKind.SKIP_WIFI):
        return ui.screen is not Screen.WIFI
    if kind in (ActionKind.ASK_FORGET_WIFI, ActionKind.CONFIRM_FORGET_WIFI):
        return ui.screen is not Screen.NETWORK
    if kind in _CLOCK_ACTIONS or kind is ActionKind.CONTINUE_SETUP:
        return ui.screen is not Screen.CLOCK
    if kind is ActionKind.FINISH_SETUP:
        return ui.screen is not Screen.SETUP_DONE
    if kind in (ActionKind.RESTART_SETUP, ActionKind.OPEN_UPDATE):
        return ui.screen is not Screen.SETTINGS
    return False


def _is_out_of_setup_phase(kind: ActionKind, data: DeviceData) -> bool:
    if kind in _SETUP_ONLY_ACTIONS:
        return not _is_in_setup(data)
    if kind is ActionKind.RESTART_SETUP:
        return not data.setup_done
    if kind in (ActionKind.OPEN_TOP_SCREEN, ActionKind.OPEN_HELP):
        return _is_in_setup(data)  # no rail, no Home key and no help until the setup is finished
    return False


def act(ui: UiState, action: Action, data: DeviceData, now_monotonic: float) -> Result:
    handler = _HANDLERS.get(action.kind)
    if handler is None:
        return ui, ()
    if ui.busy is not None:
        return ui, ()  # the screen says "working"; the result of the command ends it
    is_update_dialog_action = action.kind in _UPDATE_DIALOG_ACTIONS
    if (ui.confirm_delete_program_id is not None and action.kind not in _DELETE_DIALOG_ACTIONS
            and not is_update_dialog_action):
        return ui, ()
    if ui.confirm_forget_wifi and action.kind not in _FORGET_DIALOG_ACTIONS and not is_update_dialog_action:
        return ui, ()
    if (ui.keyboard is not None) != (action.kind in _KEY_ACTIONS):
        return ui, ()
    if _is_off_screen(ui, action.kind) or _is_out_of_setup_phase(action.kind, data):
        return ui, ()
    if action.kind in _COMMAND_ACTIONS and not data.reachable:
        return _with_toast(ui, 'toast.unreachable', now_monotonic), ()
    new_ui, commands = handler(ui, action, data, now_monotonic)
    return (ui if new_ui == ui else new_ui), commands


def press_key(ui: UiState, key: Key, data: DeviceData, now_monotonic: float) -> Result:
    if ui.confirm_delete_program_id is not None:
        # Back closes the dialog instead of leaving the screen behind it; the other keys wait.
        if key is Key.BACK:
            return act(ui, Action(ActionKind.CANCEL_DELETE_PROGRAM), data, now_monotonic)
        return ui, ()
    if ui.confirm_forget_wifi:
        return act(ui, Action(ActionKind.CANCEL_FORGET_WIFI), data, now_monotonic) if key is Key.BACK else (ui, ())
    if ui.keyboard is not None:
        return act(ui, Action(ActionKind.KEY_CANCEL), data, now_monotonic) if key is Key.BACK else (ui, ())
    actions = {
        Key.HELP: Action(ActionKind.OPEN_HELP),
        Key.HOME: Action(ActionKind.OPEN_TOP_SCREEN, Screen.HOME),
        Key.ZONES: Action(ActionKind.OPEN_TOP_SCREEN, Screen.ZONES),
        Key.SETTINGS: Action(ActionKind.OPEN_TOP_SCREEN, Screen.SETTINGS),
        Key.BACK: Action(ActionKind.BACK),
    }
    return act(ui, actions[key], data, now_monotonic)


def scroll(ui: UiState, name: str, offset: int) -> UiState:
    offset = max(0, offset)
    if ui.scroll_offsets.get(name) == offset:
        return ui
    return dataclasses.replace(ui, scroll_offsets={**ui.scroll_offsets, name: offset})


def with_pressed(ui: UiState, action: Action | None) -> UiState:
    if ui.pressed == action:
        return ui
    return dataclasses.replace(ui, pressed=action)


def _one_line(text: str) -> str:
    # The canvas cannot draw a newline or other control characters.
    collapsed = re.sub(r'[\x00-\x1f\x7f\s]+', ' ', text).strip()
    return collapsed[:MAX_REASON_LENGTH]


class FailureKind(enum.Enum):
    """Why a command failed, for the causes a user can act on; everything else is shown with the daemon's reason."""
    REFUSED = 'refused'
    VALVES_DOWN = 'valves_down'
    BUSY = 'busy'
    UNKNOWN = 'unknown'  # no answer: the daemon may or may not have carried the command out
    # From the system helper:
    WRONG_PASSPHRASE = 'wrong_passphrase'
    NETWORK_NOT_FOUND = 'network_not_found'
    HELPER_TIMEOUT = 'helper_timeout'  # joining took too long: a weak signal or a wrong password
    CLOCK_SYNCHRONISED = 'clock_synchronised'
    HELPER_UNAVAILABLE = 'helper_unavailable'


_FAILURE_TOAST_KEYS = {FailureKind.VALVES_DOWN: 'toast.valvesDown', FailureKind.BUSY: 'toast.busy',
                       FailureKind.UNKNOWN: 'toast.unknown', FailureKind.WRONG_PASSPHRASE: 'wifi.wrong',
                       FailureKind.NETWORK_NOT_FOUND: 'wifi.gone', FailureKind.HELPER_TIMEOUT: 'wifi.timeout',
                       FailureKind.CLOCK_SYNCHRONISED: 'clock.synced',
                       FailureKind.HELPER_UNAVAILABLE: 'toast.helperDown'}

# After these the passphrase may be what is wrong, so the user types it again.
_RETYPE_PASSPHRASE_FAILURES = frozenset({FailureKind.WRONG_PASSPHRASE, FailureKind.HELPER_TIMEOUT})


def _with_unsaved_keyboard_reopened(ui: UiState) -> UiState:
    if ui.unsaved_keyboard is None:
        return ui
    return dataclasses.replace(ui, keyboard=ui.unsaved_keyboard, unsaved_keyboard=None)


def after_commands_sent(ui: UiState) -> UiState:
    """The device took the commands: the typed text is saved, so the copy kept for a failure goes."""
    if ui.unsaved_keyboard is None:
        return ui
    return dataclasses.replace(ui, unsaved_keyboard=None)


def after_command(ui: UiState, command: Command, result: object, data: DeviceData,
                  now_monotonic: float) -> UiState:
    """Called by the session after each command that was carried out; `result` is what the command returned
    (the networks found, for SCAN_WIFI). The session guarantees that every command it started ends in this or in
    after_command_failure, or else calls clear_busy."""
    if command.kind is CommandKind.SCAN_WIFI:
        return dataclasses.replace(ui, wifi_networks=tuple(result), has_scanned_wifi=True, busy=None)
    if command.kind is CommandKind.CONNECT_WIFI:
        return _after_connect(ui, command, data, now_monotonic)
    if command.kind is CommandKind.FORGET_WIFI:
        return dataclasses.replace(ui, wifi_ssid='')
    if command.kind is CommandKind.LOAD_HOME_ASSISTANT:
        return dataclasses.replace(ui, home_assistant_stored=result,
                                   home_assistant=home_assistant_draft.draft_from(result))
    if command.kind is CommandKind.SAVE_HOME_ASSISTANT:
        return _after_home_assistant_saved(ui, command.mqtt)
    return ui


def _after_home_assistant_saved(ui: UiState, save: MqttSave) -> UiState:
    if ui.home_assistant_stored is None:
        return ui
    stored = home_assistant_draft.stored_after(ui.home_assistant_stored, save)
    # The typed password goes: it is the helper's now, and the draft starts again from what is stored.
    return dataclasses.replace(ui, home_assistant_stored=stored, home_assistant=home_assistant_draft.draft_from(stored))


def _after_connect(ui: UiState, command: Command, data: DeviceData, now_monotonic: float) -> UiState:
    connected = _with_toast(dataclasses.replace(ui, busy=None), 'wifi.ok', now_monotonic, ssid=command.ssid)
    if _is_in_setup(data):
        return _push(connected, Screen.SETUP_DONE)
    if connected.back_stack and connected.back_stack[-1] is Screen.NETWORK:
        return _back(connected, Action(ActionKind.BACK), data, now_monotonic)[0]
    return dataclasses.replace(connected, screen=Screen.NETWORK, back_stack=())


def clear_busy(ui: UiState) -> UiState:
    """For the session's finally-path: a command that ended in neither callback must not leave the screen stuck."""
    if ui.busy is None:
        return ui
    return dataclasses.replace(ui, busy=None)


def _is_passphrase_to_retype(command: Command | None, kind: FailureKind) -> bool:
    # An open network has no passphrase to get wrong.
    return (command is not None and command.kind is CommandKind.CONNECT_WIFI and command.passphrase is not None
            and kind in _RETYPE_PASSPHRASE_FAILURES)


def after_command_failure(ui: UiState, error_text: str, now_monotonic: float,
                          kind: FailureKind = FailureKind.REFUSED, command: Command | None = None) -> UiState:
    ui = _with_unsaved_keyboard_reopened(clear_busy(ui))
    if _is_passphrase_to_retype(command, kind):
        # Empty: the sent passphrase is not kept anywhere.
        ui = dataclasses.replace(ui, keyboard=Keyboard(KeyboardPurpose.WIFI_PASSPHRASE, is_text_shown=False))
    toast_key = _FAILURE_TOAST_KEYS.get(kind)
    if toast_key is None:  # the daemon's English sentence is diagnostic; keep it for what the user cannot fix
        return _with_toast(ui, 'toast.failed', now_monotonic, reason=_one_line(error_text))
    return _with_toast(ui, toast_key, now_monotonic)


def _screen_in_use(ui: UiState) -> Screen:
    """The screen the user works on: under Help, the one its tips are about, where Back returns."""
    if ui.screen is Screen.HELP and ui.back_stack:
        return ui.back_stack[-1]
    return ui.screen


def _zone_vanished(ui: UiState, data: DeviceData) -> bool:
    if _screen_in_use(ui) is not Screen.ZONE or not data.reachable or not data.zones:
        return False
    return _find_zone(data, ui.zone_id) is None


def _program_vanished(ui: UiState, data: DeviceData) -> bool:
    if _screen_in_use(ui) is not Screen.PROGRAM or not data.reachable:
        return False
    return _find_program(data, ui.program_id) is None


def _is_delete_dialog_stranded(ui: UiState, data: DeviceData) -> bool:
    """The dialog is modal, so one the screens no longer draw (no answer from the device, program gone) would leave
    every key and tap dead."""
    if ui.confirm_delete_program_id is None:
        return False
    return not data.reachable or _find_program(data, ui.confirm_delete_program_id) is None


def _is_forget_dialog_stranded(ui: UiState, data: DeviceData) -> bool:
    """Modal like the delete dialog: one the Network page no longer offers would leave every key and tap dead."""
    return ui.confirm_forget_wifi and (not data.reachable or not _is_wifi_connected(data))


def _is_keyboard_target_vanished(ui: UiState, keyboard: Keyboard | None, data: DeviceData) -> bool:
    if keyboard is None or not data.reachable:
        return False
    if keyboard.purpose is KeyboardPurpose.ZONE_NAME:
        return bool(data.zones) and _find_zone(data, ui.zone_id) is None
    if keyboard.purpose is KeyboardPurpose.PROGRAM_NAME:
        return _find_program(data, ui.program_id) is None
    return False


def _is_outside_setup(ui: UiState, data: DeviceData) -> bool:
    return _is_in_setup(data) and ui.screen not in SETUP_SCREENS


def tick(ui: UiState, data: DeviceData, now_monotonic: float) -> UiState:
    new_ui = ui
    if _is_outside_setup(new_ui, data):
        new_ui = dataclasses.replace(new_ui, screen=Screen.LANGUAGE, back_stack=(), keyboard=None,
                                     unsaved_keyboard=None, confirm_delete_program_id=None,
                                     confirm_forget_wifi=False)
    if _is_keyboard_target_vanished(new_ui, new_ui.keyboard, data):
        new_ui = dataclasses.replace(new_ui, keyboard=None)
    if _is_keyboard_target_vanished(new_ui, new_ui.unsaved_keyboard, data):
        new_ui = dataclasses.replace(new_ui, unsaved_keyboard=None)
    if ui.toast is not None and now_monotonic >= ui.toast.expires_at:
        new_ui = _set_toast(new_ui, None)
    if _is_delete_dialog_stranded(new_ui, data):
        new_ui = dataclasses.replace(new_ui, confirm_delete_program_id=None)
    if _is_forget_dialog_stranded(new_ui, data):
        new_ui = dataclasses.replace(new_ui, confirm_forget_wifi=False)
    if new_ui.home_assistant is not None and _screen_in_use(new_ui) is not Screen.HOME_ASSISTANT:
        new_ui = dataclasses.replace(new_ui, home_assistant_stored=None, home_assistant=None)  # no password lingers
    if _program_vanished(new_ui, data):
        new_ui = dataclasses.replace(new_ui, screen=Screen.PROGRAMS, back_stack=())
    if _zone_vanished(new_ui, data):
        new_ui = _home(new_ui)
    return new_ui
