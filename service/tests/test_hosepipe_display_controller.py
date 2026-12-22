import dataclasses
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from hosepipe.contract import MAX_PROGRAMS, MAX_ZONE_MINUTES, ZONE_COUNT, Program, WeatherRules, Zone
from hosepipe.display import theme
from hosepipe.display.controller import (
    act,
    FailureKind,
    after_command,
    after_command_failure,
    after_commands_sent,
    clear_busy,
    press_key,
    scroll,
    tick,
    with_pressed,
)
from hosepipe.display.input_events import Key
from hosepipe.display.ui import (
    DEFAULT_ZONE_SECONDS,
    MANUAL_DURATIONS,
    EXTEND_SECONDS,
    ActiveRun,
    Action,
    ActionKind,
    Busy,
    Command,
    CommandKind,
    DeviceData,
    HomeAssistantDraft,
    Keyboard,
    KeyboardLayer,
    KeyboardPurpose,
    MAX_KEYBOARD_TEXT_LENGTH,
    MAX_PASSPHRASE_LENGTH,
    MqttSave,
    NEW_PROGRAM_START_MINUTE,
    ProgramTab,
    SETUP_SCREENS,
    Screen,
    TIME_ZONES_SCROLL_NAME,
    Toast,
    UiState,
)
from hosepipe.i18n import load_catalogs, placeholder_names
from hosepipe.mqtt_link import LinkState, LinkStatus
from hosepipe.system_protocol import MqttSettings, WifiNetwork, WifiStatus

NOW = 100.0


def make_data(*, reachable=True, used_ids=(1,), running_zone=None, programs=()) -> DeviceData:
    zones = tuple(
        Zone(zone_id, used=zone_id in used_ids, name=f'Zone {zone_id}', photo=f'{zone_id}.jpg')
        for zone_id in range(1, ZONE_COUNT + 1)
    )
    active = None
    if running_zone is not None:
        active = ActiveRun(running_zone, None, 60, 120, 1, 1, ())
    return DeviceData(reachable=reachable, zones=zones, active=active, programs=tuple(programs), setup_done=True)


def do(ui, kind, value=None, data=None):
    return act(ui, Action(kind, value), data or make_data(), NOW)


class NavigationTest(unittest.TestCase):
    def test_top_screen_sets_screen_and_clears_stack(self):
        ui = UiState(screen=Screen.ZONE, back_stack=(Screen.HOME, Screen.ZONES))
        new_ui, commands = do(ui, ActionKind.OPEN_TOP_SCREEN, Screen.WEATHER)
        self.assertEqual((new_ui.screen, new_ui.back_stack, commands), (Screen.WEATHER, (), ()))

    def test_open_network_from_home_shows_network_under_settings(self):
        new_ui, commands = do(UiState(), ActionKind.OPEN_NETWORK)
        self.assertEqual((new_ui.screen, new_ui.back_stack, commands), (Screen.NETWORK, (Screen.SETTINGS,), ()))
        self.assertEqual(do(new_ui, ActionKind.BACK)[0].screen, Screen.SETTINGS)

    def test_open_network_drops_the_old_back_stack(self):
        ui = UiState(screen=Screen.ZONE, back_stack=(Screen.HOME, Screen.ZONES))
        new_ui, commands = do(ui, ActionKind.OPEN_NETWORK)
        self.assertEqual((new_ui.screen, new_ui.back_stack, commands), (Screen.NETWORK, (Screen.SETTINGS,), ()))

    def test_open_network_during_setup_changes_nothing(self):
        ui = UiState()
        new_ui, commands = do(ui, ActionKind.OPEN_NETWORK, data=SETUP_DATA)
        self.assertEqual((new_ui, commands), (ui, ()))

    def test_open_network_on_network_or_wifi_changes_nothing(self):
        for screen in (Screen.NETWORK, Screen.WIFI):
            ui = UiState(screen=screen, back_stack=(Screen.SETTINGS,))
            new_ui, commands = do(ui, ActionKind.OPEN_NETWORK)
            self.assertEqual((new_ui, commands), (ui, ()))

    def test_open_zone_pushes_current_screen_and_resets_duration(self):
        ui = UiState(screen=Screen.ZONES, zone_seconds=2700)
        new_ui, commands = do(ui, ActionKind.OPEN_ZONE, 7)
        self.assertEqual(
            (new_ui.screen, new_ui.back_stack, new_ui.zone_id, new_ui.zone_seconds, commands),
            (Screen.ZONE, (Screen.ZONES,), 7, DEFAULT_ZONE_SECONDS, ()),
        )

    def test_open_zone_outside_range_is_ignored(self):
        ui = UiState(screen=Screen.ZONES)
        for zone_id in (0, -1, ZONE_COUNT + 1, None):
            new_ui, commands = do(ui, ActionKind.OPEN_ZONE, zone_id)
            self.assertIs(new_ui, ui)
            self.assertEqual(commands, ())

    def test_back_walks_the_stack_down_then_goes_home(self):
        ui = UiState(screen=Screen.ZONES)
        ui, _ = do(ui, ActionKind.OPEN_ZONE, 2)
        ui, _ = do(ui, ActionKind.OPEN_ZONE, 3)
        self.assertEqual(ui.back_stack, (Screen.ZONES, Screen.ZONE))
        ui, _ = do(ui, ActionKind.BACK)
        self.assertEqual((ui.screen, ui.back_stack), (Screen.ZONE, (Screen.ZONES,)))
        ui, _ = do(ui, ActionKind.BACK)
        self.assertEqual((ui.screen, ui.back_stack), (Screen.ZONES, ()))
        ui, _ = do(ui, ActionKind.BACK)
        self.assertEqual((ui.screen, ui.back_stack), (Screen.HOME, ()))

    def test_back_on_home_with_empty_stack_changes_nothing(self):
        ui = UiState()
        self.assertIs(do(ui, ActionKind.BACK)[0], ui)

    def test_open_zone_ignores_a_bool(self):
        ui = UiState(screen=Screen.ZONES)
        self.assertIs(do(ui, ActionKind.OPEN_ZONE, True)[0], ui)

    def test_back_stack_never_grows_beyond_eight_and_drops_the_oldest(self):
        ui = UiState(screen=Screen.ZONES, back_stack=(Screen.HOME,) + (Screen.SETTINGS,) * 7)
        new_ui, _ = do(ui, ActionKind.OPEN_ZONE, 3)
        self.assertEqual(new_ui.back_stack, (Screen.SETTINGS,) * 7 + (Screen.ZONES,))
        self.assertEqual(len(new_ui.back_stack), 8)

    def test_opening_the_zone_already_shown_does_not_push_again(self):
        ui = UiState(screen=Screen.ZONE, zone_id=4, back_stack=(Screen.ZONES,))
        self.assertIs(do(ui, ActionKind.OPEN_ZONE, 4)[0], ui)

    def test_navigation_works_while_unreachable(self):
        data = make_data(reachable=False)
        new_ui, commands = do(UiState(), ActionKind.OPEN_ZONE, 4, data)
        self.assertEqual((new_ui.screen, new_ui.toast, commands), (Screen.ZONE, None, ()))

    def test_unknown_action_kind_changes_nothing(self):
        ui = UiState()
        new_ui, commands = act(ui, Action('something_new'), make_data(), NOW)  # type: ignore[arg-type]
        self.assertIs(new_ui, ui)
        self.assertEqual(commands, ())


class ZoneDurationTest(unittest.TestCase):
    def stepped(self, seconds, direction):
        ui = UiState(screen=Screen.ZONE, zone_seconds=seconds)
        return do(ui, ActionKind.CHANGE_ZONE_DURATION, direction)[0].zone_seconds

    def test_the_list_runs_from_ten_seconds_to_an_hour(self):
        self.assertEqual((MANUAL_DURATIONS[0], MANUAL_DURATIONS[-1]), (10, 3600))

    def test_change_stops_at_both_ends(self):
        self.assertEqual(self.stepped(10, -1), 10)
        self.assertEqual(self.stepped(3600, 1), 3600)

    def test_change_crosses_between_seconds_and_minutes(self):
        self.assertEqual(self.stepped(50, 1), 60)
        self.assertEqual(self.stepped(60, -1), 50)
        self.assertEqual(self.stepped(600, 1), 660)

    def test_a_value_off_the_list_snaps_in_the_direction_of_the_step(self):
        self.assertEqual(self.stepped(25, 1), 30)
        self.assertEqual(self.stepped(25, -1), 20)
        self.assertEqual(self.stepped(75, 1), 120)
        self.assertEqual(self.stepped(75, -1), 60)

    def test_a_step_other_than_one_is_ignored(self):
        ui = UiState(screen=Screen.ZONE)
        self.assertIs(do(ui, ActionKind.CHANGE_ZONE_DURATION, 2)[0], ui)

    def test_set_takes_only_listed_durations(self):
        ui = UiState(screen=Screen.ZONE)
        self.assertEqual(do(ui, ActionKind.SET_ZONE_DURATION, 30)[0].zone_seconds, 30)
        self.assertEqual(do(ui, ActionKind.SET_ZONE_DURATION, 1800)[0].zone_seconds, 1800)
        for off_the_list in (0, 25, 3601, 90):
            self.assertIs(do(ui, ActionKind.SET_ZONE_DURATION, off_the_list)[0], ui)

    def test_set_to_current_value_keeps_identity(self):
        ui = UiState(screen=Screen.ZONE, zone_seconds=900)
        self.assertIs(do(ui, ActionKind.SET_ZONE_DURATION, 900)[0], ui)

    def test_start_sends_seconds_below_a_minute(self):
        ui = UiState(screen=Screen.ZONE, zone_id=1, zone_seconds=30)
        self.assertEqual(do(ui, ActionKind.START_ZONE)[1], (Command(CommandKind.START_ZONE, zone_id=1, seconds=30),))


class ZoneBoundActionTest(unittest.TestCase):
    def test_zone_actions_are_ignored_off_the_zone_screen(self):
        ui = UiState(screen=Screen.ZONES, zone_id=1)
        for kind, value in ((ActionKind.TOGGLE_ZONE_USED, None), (ActionKind.START_ZONE, None),
                            (ActionKind.CHANGE_ZONE_DURATION, 1), (ActionKind.SET_ZONE_DURATION, 300)):
            with self.subTest(kind=kind):
                new_ui, commands = do(ui, kind, value)
                self.assertIs(new_ui, ui)
                self.assertEqual(commands, ())

    def test_bool_is_not_a_minutes_value(self):
        ui = UiState(screen=Screen.ZONE, zone_seconds=600)
        self.assertIs(do(ui, ActionKind.CHANGE_ZONE_DURATION, True)[0], ui)
        self.assertIs(do(ui, ActionKind.SET_ZONE_DURATION, True)[0], ui)


class ToggleZoneUsedTest(unittest.TestCase):
    def test_switching_on_saves_zone_and_keeps_name_and_photo(self):
        ui = UiState(screen=Screen.ZONE, zone_id=2)
        new_ui, commands = do(ui, ActionKind.TOGGLE_ZONE_USED)
        self.assertEqual(
            commands,
            (Command(CommandKind.SAVE_ZONE, zone_id=2, zone=Zone(2, used=True, name='Zone 2', photo='2.jpg')),),
        )
        self.assertEqual(new_ui.toast, Toast('toast.zoneOn', (('n', 2),), NOW + theme.TOAST_SECONDS))

    def test_switching_off(self):
        ui = UiState(screen=Screen.ZONE, zone_id=1)
        new_ui, commands = do(ui, ActionKind.TOGGLE_ZONE_USED)
        self.assertEqual([command.kind for command in commands], [CommandKind.SAVE_ZONE])
        self.assertFalse(commands[0].zone.used)
        self.assertEqual(new_ui.toast.key, 'toast.zoneOff')

    def test_switching_off_the_running_zone_only_saves_it(self):
        # The daemon's save_zone skips the zone's active step and the rest of the program goes on.
        ui = UiState(screen=Screen.ZONE, zone_id=1)
        _, commands = do(ui, ActionKind.TOGGLE_ZONE_USED, data=make_data(running_zone=1))
        self.assertEqual([command.kind for command in commands], [CommandKind.SAVE_ZONE])

    def test_switching_on_while_another_zone_runs_does_not_stop(self):
        ui = UiState(screen=Screen.ZONE, zone_id=2)
        _, commands = do(ui, ActionKind.TOGGLE_ZONE_USED, data=make_data(running_zone=1))
        self.assertEqual([command.kind for command in commands], [CommandKind.SAVE_ZONE])

    def test_unknown_zone_is_ignored(self):
        ui = UiState(screen=Screen.ZONE, zone_id=1)
        data = dataclasses.replace(make_data(), zones=())
        new_ui, commands = do(ui, ActionKind.TOGGLE_ZONE_USED, data=data)
        self.assertIs(new_ui, ui)
        self.assertEqual(commands, ())


class StartStopTest(unittest.TestCase):
    def test_start_sends_command_and_goes_home(self):
        ui = UiState(screen=Screen.ZONE, back_stack=(Screen.ZONES,), zone_id=1, zone_seconds=25 * 60)
        new_ui, commands = do(ui, ActionKind.START_ZONE)
        self.assertEqual(commands, (Command(CommandKind.START_ZONE, zone_id=1, seconds=25 * 60),))
        self.assertEqual((new_ui.screen, new_ui.back_stack), (Screen.HOME, ()))

    def test_start_on_unused_zone_gives_toast_only(self):
        ui = UiState(screen=Screen.ZONE, zone_id=5)
        new_ui, commands = do(ui, ActionKind.START_ZONE)
        self.assertEqual(commands, ())
        self.assertEqual(new_ui.screen, Screen.ZONE)
        self.assertEqual(new_ui.toast.key, 'toast.zoneUnused')
        self.assertEqual(new_ui.toast.values, (('n', 5),))

    def test_stop_goes_home_with_toast(self):
        ui = UiState(screen=Screen.ZONE, back_stack=(Screen.ZONES,))
        new_ui, commands = do(ui, ActionKind.STOP)
        self.assertEqual(commands, (Command(CommandKind.STOP),))
        self.assertEqual((new_ui.screen, new_ui.back_stack, new_ui.toast.key), (Screen.HOME, (), 'toast.stopped'))

    def test_skip_and_extend_need_a_run_and_keep_the_screen(self):
        ui = UiState(screen=Screen.HOME)
        running = make_data(running_zone=1)
        self.assertEqual(do(ui, ActionKind.SKIP_STEP, data=running), (ui, (Command(CommandKind.SKIP_STEP),)))
        self.assertEqual(
            do(ui, ActionKind.EXTEND, data=running),
            (ui, (Command(CommandKind.EXTEND, seconds=EXTEND_SECONDS),)),
        )
        for kind in (ActionKind.SKIP_STEP, ActionKind.EXTEND):
            self.assertEqual(do(ui, kind), (ui, ()))


class UnreachableTest(unittest.TestCase):
    def test_every_command_action_gives_only_the_unreachable_toast(self):
        data = make_data(reachable=False)
        ui = UiState(screen=Screen.ZONE, zone_id=1)
        for kind in (
            ActionKind.STOP,
            ActionKind.SKIP_STEP,
            ActionKind.EXTEND,
            ActionKind.TOGGLE_ZONE_USED,
            ActionKind.START_ZONE,
        ):
            with self.subTest(kind=kind):
                new_ui, commands = do(ui, kind, data=data)
                self.assertEqual(commands, ())
                self.assertEqual(new_ui.screen, Screen.ZONE)
                self.assertEqual(new_ui.toast, Toast('toast.unreachable', (), NOW + theme.TOAST_SECONDS))


class BezelKeyTest(unittest.TestCase):
    def test_keys_navigate(self):
        ui = UiState(screen=Screen.ZONE, back_stack=(Screen.ZONES,))
        data = make_data()
        self.assertEqual(press_key(ui, Key.HOME, data, NOW)[0], UiState(screen=Screen.HOME))
        self.assertEqual(press_key(ui, Key.ZONES, data, NOW)[0].screen, Screen.ZONES)
        self.assertEqual(press_key(ui, Key.SETTINGS, data, NOW)[0].screen, Screen.SETTINGS)
        self.assertEqual(press_key(ui, Key.BACK, data, NOW)[0].screen, Screen.ZONES)
        self.assertEqual(press_key(ui, Key.ZONES, data, NOW)[0].back_stack, ())

    def test_help_opens_tips_over_the_screen_shown_and_back_returns_to_it(self):
        ui = UiState(screen=Screen.ZONE, back_stack=(Screen.ZONES,), zone_id=1)
        helped, commands = press_key(ui, Key.HELP, make_data(), NOW)
        self.assertEqual((helped.screen, helped.back_stack, commands), (Screen.HELP, (Screen.ZONES, Screen.ZONE), ()))
        self.assertEqual(press_key(helped, Key.BACK, make_data(), NOW)[0], ui)

    def test_help_on_the_help_screen_keeps_identity(self):
        ui = UiState(screen=Screen.HELP, back_stack=(Screen.HOME,))
        self.assertIs(press_key(ui, Key.HELP, make_data(), NOW)[0], ui)

    def test_help_waits_while_a_slow_request_runs(self):
        ui = UiState(screen=Screen.WIFI, back_stack=(Screen.SETTINGS,), busy=Busy.SCANNING)
        self.assertIs(press_key(ui, Key.HELP, make_data(), NOW)[0], ui)

    def test_key_for_the_screen_already_shown_keeps_identity(self):
        ui = UiState(screen=Screen.ZONES)
        self.assertIs(press_key(ui, Key.ZONES, make_data(), NOW)[0], ui)


class ScrollAndPressedTest(unittest.TestCase):
    def test_scroll_stores_offset_without_mutating_the_old_state(self):
        ui = UiState(scroll_offsets={'zones': 5})
        new_ui = scroll(ui, 'zones', 40)
        self.assertEqual(new_ui.scroll_offsets, {'zones': 40})
        self.assertEqual(ui.scroll_offsets, {'zones': 5})
        self.assertIsNot(new_ui.scroll_offsets, ui.scroll_offsets)

    def test_scroll_never_goes_negative_and_keeps_other_names(self):
        ui = UiState(scroll_offsets={'a': 3})
        self.assertEqual(scroll(ui, 'b', -20).scroll_offsets, {'a': 3, 'b': 0})

    def test_scroll_to_same_offset_keeps_identity(self):
        ui = UiState(scroll_offsets={'zones': 5})
        self.assertIs(scroll(ui, 'zones', 5), ui)

    def test_pressed_set_and_cleared(self):
        action = Action(ActionKind.BACK)
        ui = UiState()
        pressed = with_pressed(ui, action)
        self.assertEqual(pressed.pressed, action)
        self.assertIsNone(ui.pressed)
        self.assertIsNone(with_pressed(pressed, None).pressed)
        self.assertIs(with_pressed(ui, None), ui)
        self.assertIs(with_pressed(pressed, action), pressed)


class FailureAndTickTest(unittest.TestCase):
    def test_failure_toast_carries_the_reason(self):
        new_ui = after_command_failure(UiState(), 'valve busy', NOW)
        self.assertEqual(new_ui.toast, Toast('toast.failed', (('reason', 'valve busy'),), NOW + theme.TOAST_SECONDS))

    def test_failure_reason_is_reduced_to_one_short_line(self):
        reasons = {
            'newline': ('valve\nbusy', 'valve busy'),
            'control characters and runs': ('a\t\r\n\x07  b', 'a b'),
            'long': ('x' * 200, 'x' * 80),
        }
        for label, (given, expected) in reasons.items():
            with self.subTest(label):
                self.assertEqual(after_command_failure(UiState(), given, NOW).toast.values, (('reason', expected),))

    def test_toast_expires_exactly_at_its_time(self):
        ui = UiState(toast=Toast('toast.stopped', (), NOW))
        data = make_data()
        self.assertIs(tick(ui, data, NOW - 0.001), ui)
        self.assertIsNone(tick(ui, data, NOW).toast)

    def test_tick_without_changes_keeps_identity(self):
        ui = UiState(screen=Screen.ZONE, zone_id=3)
        self.assertIs(tick(ui, make_data(), NOW), ui)

    def test_zone_screen_returns_home_when_its_zone_disappears(self):
        ui = UiState(screen=Screen.ZONE, back_stack=(Screen.ZONES,), zone_id=3)
        data = dataclasses.replace(make_data(), zones=(Zone(1), Zone(2)))
        new_ui = tick(ui, data, NOW)
        self.assertEqual((new_ui.screen, new_ui.back_stack), (Screen.HOME, ()))

    def test_help_over_a_zone_that_disappears_returns_home(self):
        ui = UiState(screen=Screen.HELP, back_stack=(Screen.ZONES, Screen.ZONE), zone_id=3)
        data = dataclasses.replace(make_data(), zones=(Zone(1), Zone(2)))
        new_ui = tick(ui, data, NOW)
        self.assertEqual((new_ui.screen, new_ui.back_stack), (Screen.HOME, ()))

    def test_help_over_a_program_that_disappears_returns_to_the_programs(self):
        ui = UiState(screen=Screen.HELP, back_stack=(Screen.PROGRAMS, Screen.PROGRAM), program_id=4)
        new_ui = tick(ui, make_data(), NOW)
        self.assertEqual((new_ui.screen, new_ui.back_stack), (Screen.PROGRAMS, ()))

    def test_help_over_a_zone_that_still_exists_stays(self):
        ui = UiState(screen=Screen.HELP, back_stack=(Screen.ZONES, Screen.ZONE), zone_id=1)
        self.assertIs(tick(ui, make_data(), NOW), ui)

    def test_zone_screen_stays_when_data_is_unavailable(self):
        ui = UiState(screen=Screen.ZONE, zone_id=3)
        self.assertIs(tick(ui, DeviceData(), NOW), ui)
        self.assertIs(tick(ui, dataclasses.replace(make_data(), zones=()), NOW), ui)


PROGRAM_ID = 4
UNDO = Action(ActionKind.UNDO_DELETE_PROGRAM)


def make_program(**changes) -> Program:
    fields = dict(
        id=PROGRAM_ID, name='Lawn', enabled=True, start_minute=6 * 60 + 30, weekdays=frozenset({0, 2}),
        zone_minutes=((1, 10),), rules=WeatherRules(),
    )
    return Program(**{**fields, **changes})


def editor(program=None, **ui_changes):
    program = program or make_program()
    ui = UiState(screen=Screen.PROGRAM, program_id=program.id, **ui_changes)
    return ui, make_data(programs=(program,), used_ids=(1, 2, 3))


def saved(result):
    """The program of the single SAVE_PROGRAM command of a result."""
    _, commands = result
    assert len(commands) == 1 and commands[0].kind is CommandKind.SAVE_PROGRAM, commands
    return commands[0].program


class ProgramListTest(unittest.TestCase):
    def test_open_program_pushes_screen_and_resets_tab_and_zone_scroll(self):
        data = make_data(programs=(make_program(),))
        ui = UiState(screen=Screen.PROGRAMS, program_tab=ProgramTab.WEATHER,
                     scroll_offsets={'program/zones': 90, 'programs': 20})
        new_ui, commands = do(ui, ActionKind.OPEN_PROGRAM, PROGRAM_ID, data)
        self.assertEqual(
            (new_ui.screen, new_ui.back_stack, new_ui.program_id, new_ui.program_tab, commands),
            (Screen.PROGRAM, (Screen.PROGRAMS,), PROGRAM_ID, ProgramTab.WHEN, ()),
        )
        self.assertEqual(dict(new_ui.scroll_offsets), {'programs': 20})
        self.assertEqual(dict(ui.scroll_offsets), {'program/zones': 90, 'programs': 20})

    def test_open_program_ignores_unknown_or_malformed_ids_and_does_not_double_push(self):
        data = make_data(programs=(make_program(),))
        ui = UiState(screen=Screen.PROGRAMS)
        for value in (99, True, None, '4'):
            self.assertEqual(do(ui, ActionKind.OPEN_PROGRAM, value, data), (ui, ()))
        opened, _ = do(ui, ActionKind.OPEN_PROGRAM, PROGRAM_ID, data)
        self.assertIs(do(opened, ActionKind.OPEN_PROGRAM, PROGRAM_ID, data)[0], opened)

    def test_open_program_keeps_the_back_stack_capped(self):
        data = make_data(programs=(make_program(),))
        ui = UiState(screen=Screen.PROGRAMS, back_stack=(Screen.HOME,) * 8)
        self.assertEqual(len(do(ui, ActionKind.OPEN_PROGRAM, PROGRAM_ID, data)[0].back_stack), 8)

    def test_new_program_saves_a_disabled_daily_program_and_stays(self):
        ui = UiState(screen=Screen.PROGRAMS)
        new_ui, commands = do(ui, ActionKind.NEW_PROGRAM)
        self.assertEqual((new_ui.screen, new_ui.toast.key), (Screen.PROGRAMS, 'prog.newToast'))
        self.assertEqual(
            saved((new_ui, commands)),
            Program(0, None, False, NEW_PROGRAM_START_MINUTE, frozenset(range(7)), (), WeatherRules()),
        )

    def test_new_program_when_full_shows_a_toast_without_command(self):
        programs = tuple(make_program(id=number) for number in range(1, MAX_PROGRAMS + 1))
        new_ui, commands = do(UiState(screen=Screen.PROGRAMS), ActionKind.NEW_PROGRAM, data=make_data(programs=programs))
        self.assertEqual((new_ui.toast.key, commands), ('prog.full', ()))

    def test_new_program_only_on_the_list(self):
        ui = UiState(screen=Screen.HOME)
        self.assertEqual(do(ui, ActionKind.NEW_PROGRAM), (ui, ()))

    def test_toggle_enabled_flips_on_list_and_editor(self):
        data = make_data(programs=(make_program(),))
        for screen in (Screen.PROGRAMS, Screen.PROGRAM):
            result = do(UiState(screen=screen), ActionKind.TOGGLE_PROGRAM_ENABLED, PROGRAM_ID, data)
            self.assertFalse(saved(result).enabled)
        off = make_data(programs=(make_program(enabled=False),))
        self.assertTrue(saved(do(UiState(screen=Screen.PROGRAMS), ActionKind.TOGGLE_PROGRAM_ENABLED, PROGRAM_ID, off)).enabled)

    def test_toggle_enabled_ignores_unknown_id_and_other_screens(self):
        data = make_data(programs=(make_program(),))
        ui = UiState(screen=Screen.PROGRAMS)
        self.assertEqual(do(ui, ActionKind.TOGGLE_PROGRAM_ENABLED, 99, data), (ui, ()))
        self.assertEqual(do(UiState(), ActionKind.TOGGLE_PROGRAM_ENABLED, PROGRAM_ID, data), (UiState(), ()))


class ProgramTimeTest(unittest.TestCase):
    def start_after(self, start_minute, kind, value):
        ui, data = editor(make_program(start_minute=start_minute))
        return saved(do(ui, kind, value, data)).start_minute

    def test_hour_wraps_and_keeps_the_minute(self):
        self.assertEqual(self.start_after(23 * 60 + 15, ActionKind.CHANGE_PROGRAM_HOUR, 1), 15)
        self.assertEqual(self.start_after(15, ActionKind.CHANGE_PROGRAM_HOUR, -1), 23 * 60 + 15)
        self.assertEqual(self.start_after(6 * 60 + 30, ActionKind.CHANGE_PROGRAM_HOUR, 1), 7 * 60 + 30)

    def test_minute_wraps_inside_the_hour(self):
        hour = 7 * 60
        self.assertEqual(self.start_after(hour + 55, ActionKind.CHANGE_PROGRAM_MINUTE, 5), hour)
        self.assertEqual(self.start_after(hour, ActionKind.CHANGE_PROGRAM_MINUTE, -5), hour + 55)
        self.assertEqual(self.start_after(hour + 7, ActionKind.CHANGE_PROGRAM_MINUTE, 5), hour + 12)
        self.assertEqual(self.start_after(hour + 58, ActionKind.CHANGE_PROGRAM_MINUTE, 5), hour + 3)

    def test_non_integer_values_are_ignored(self):
        ui, data = editor()
        for kind in (ActionKind.CHANGE_PROGRAM_HOUR, ActionKind.CHANGE_PROGRAM_MINUTE, ActionKind.TOGGLE_PROGRAM_DAY):
            for value in (True, None, 1.0, (1, 1)):
                self.assertEqual(do(ui, kind, value, data), (ui, ()))

    def test_day_toggles_in_and_out_and_may_become_empty(self):
        ui, data = editor(make_program(weekdays=frozenset({2})))
        self.assertEqual(saved(do(ui, ActionKind.TOGGLE_PROGRAM_DAY, 3, data)).weekdays, frozenset({2, 3}))
        self.assertEqual(saved(do(ui, ActionKind.TOGGLE_PROGRAM_DAY, 2, data)).weekdays, frozenset())

    def test_day_outside_the_week_is_ignored(self):
        ui, data = editor()
        for value in (-1, 7):
            self.assertEqual(do(ui, ActionKind.TOGGLE_PROGRAM_DAY, value, data), (ui, ()))

    def test_tab_selection_changes_state_without_command(self):
        ui, data = editor()
        new_ui, commands = do(ui, ActionKind.SELECT_PROGRAM_TAB, ProgramTab.ZONES, data)
        self.assertEqual((new_ui.program_tab, commands), (ProgramTab.ZONES, ()))
        self.assertEqual(do(ui, ActionKind.SELECT_PROGRAM_TAB, 'zones', data), (ui, ()))


class ProgramZoneMinutesTest(unittest.TestCase):
    def test_increase_adds_a_zone_and_keeps_the_ids_sorted(self):
        ui, data = editor(make_program(zone_minutes=((1, 10), (3, 5))))
        program = saved(do(ui, ActionKind.CHANGE_PROGRAM_ZONE_MINUTES, (2, 1), data))
        self.assertEqual(program.zone_minutes, ((1, 10), (2, 1), (3, 5)))

    def test_decrease_to_zero_removes_the_zone(self):
        ui, data = editor(make_program(zone_minutes=((1, 1), (3, 5))))
        program = saved(do(ui, ActionKind.CHANGE_PROGRAM_ZONE_MINUTES, (1, -1), data))
        self.assertEqual(program.zone_minutes, ((3, 5),))

    def test_limits_give_no_command(self):
        ui, data = editor(make_program(zone_minutes=((1, MAX_ZONE_MINUTES),)))
        self.assertEqual(do(ui, ActionKind.CHANGE_PROGRAM_ZONE_MINUTES, (1, 1), data), (ui, ()))
        self.assertEqual(do(ui, ActionKind.CHANGE_PROGRAM_ZONE_MINUTES, (2, -1), data), (ui, ()))

    def test_unused_zone_cannot_be_added_but_may_be_decreased(self):
        ui, data = editor(make_program(zone_minutes=((7, 3),)))
        self.assertEqual(do(ui, ActionKind.CHANGE_PROGRAM_ZONE_MINUTES, (7, 1), data), (ui, ()))
        self.assertEqual(do(ui, ActionKind.CHANGE_PROGRAM_ZONE_MINUTES, (8, 1), data), (ui, ()))
        self.assertEqual(saved(do(ui, ActionKind.CHANGE_PROGRAM_ZONE_MINUTES, (7, -1), data)).zone_minutes, ((7, 2),))

    def test_malformed_values_are_ignored(self):
        ui, data = editor()
        for value in (None, 1, (1,), (1, 1, 1), (True, 1), (1, True), (1.0, 1), [1, 1], '11'):
            self.assertEqual(do(ui, ActionKind.CHANGE_PROGRAM_ZONE_MINUTES, value, data), (ui, ()))


class ProgramRulesTest(unittest.TestCase):
    def rules_after(self, kind, value, rules):
        ui, data = editor(make_program(rules=rules))
        return saved(do(ui, kind, value, data)).rules

    def test_each_rule_moves_by_one_and_stays_a_float(self):
        rules = WeatherRules(skip_rain_mm=5.0, skip_forecast_mm=6.0, skip_below_celsius=3.0)
        rain = self.rules_after(ActionKind.CHANGE_RULE_RAIN, 1, rules)
        self.assertEqual((rain.skip_rain_mm, type(rain.skip_rain_mm)), (6.0, float))
        self.assertEqual(self.rules_after(ActionKind.CHANGE_RULE_FORECAST, -1, rules).skip_forecast_mm, 5.0)
        self.assertEqual(self.rules_after(ActionKind.CHANGE_RULE_FROST, -1, rules).skip_below_celsius, 2.0)

    def test_limits_give_no_command_and_the_same_object(self):
        for kind, field, low, high in (
            (ActionKind.CHANGE_RULE_RAIN, 'skip_rain_mm', 1, 30),
            (ActionKind.CHANGE_RULE_FORECAST, 'skip_forecast_mm', 1, 30),
            (ActionKind.CHANGE_RULE_FROST, 'skip_below_celsius', -5, 10),
        ):
            for edge, step in ((low, -1), (high, 1)):
                with self.subTest(kind=kind, edge=edge):
                    ui, data = editor(make_program(rules=WeatherRules(**{field: float(edge)})))
                    self.assertEqual(do(ui, kind, step, data), (ui, ()))

    RULES = (
        (ActionKind.CHANGE_RULE_RAIN, 'skip_rain_mm', 1, 30),
        (ActionKind.CHANGE_RULE_FORECAST, 'skip_forecast_mm', 1, 30),
        (ActionKind.CHANGE_RULE_FROST, 'skip_below_celsius', -5, 10),
    )

    def value_after(self, kind, field, stored, step):
        ui, data = editor(make_program(rules=WeatherRules(**{field: float(stored)})))
        result = do(ui, kind, step, data)
        if not result[1]:
            self.assertIs(result[0], ui)
            return None  # no command
        return getattr(saved(result).rules, field)

    def test_value_off_the_grid_inside_the_range_moves_by_the_step(self):
        for kind, field, low, high in self.RULES:
            with self.subTest(kind=kind):
                self.assertEqual(self.value_after(kind, field, low + 1.5, 1), low + 2.5)
                self.assertEqual(self.value_after(kind, field, low + 1.5, -1), low + 0.5)
                self.assertEqual(self.value_after(kind, field, low + 0.5, -1), float(low))  # clamped at the edge
                self.assertEqual(self.value_after(kind, field, high - 0.5, 1), float(high))

    def test_value_below_the_range_never_moves_down_and_goes_up_to_the_minimum(self):
        for kind, field, low, high in self.RULES:
            with self.subTest(kind=kind):
                self.assertIsNone(self.value_after(kind, field, low - 0.5, -1))
                self.assertEqual(self.value_after(kind, field, low - 0.5, 1), float(low))

    def test_value_above_the_range_never_moves_up_and_goes_down_to_the_maximum(self):
        for kind, field, low, high in self.RULES:
            with self.subTest(kind=kind):
                self.assertIsNone(self.value_after(kind, field, high + 10, 1))
                self.assertEqual(self.value_after(kind, field, high + 10, -1), float(high))

    def test_scale_flips(self):
        self.assertFalse(self.rules_after(ActionKind.TOGGLE_RULE_SCALE, None, WeatherRules(scale_dose=True)).scale_dose)
        self.assertTrue(self.rules_after(ActionKind.TOGGLE_RULE_SCALE, None, WeatherRules(scale_dose=False)).scale_dose)

    def test_bool_and_non_integer_steps_are_ignored(self):
        ui, data = editor()
        for kind in (ActionKind.CHANGE_RULE_RAIN, ActionKind.CHANGE_RULE_FORECAST, ActionKind.CHANGE_RULE_FROST):
            for value in (True, None, 1.0, (1, 1)):
                self.assertEqual(do(ui, kind, value, data), (ui, ()))


class EditorGuardsTest(unittest.TestCase):
    EDITOR_CASES = (
        (ActionKind.SELECT_PROGRAM_TAB, ProgramTab.ZONES),
        (ActionKind.CHANGE_PROGRAM_HOUR, 1),
        (ActionKind.CHANGE_PROGRAM_MINUTE, 5),
        (ActionKind.TOGGLE_PROGRAM_DAY, 1),
        (ActionKind.CHANGE_PROGRAM_ZONE_MINUTES, (2, 1)),
        (ActionKind.CHANGE_RULE_RAIN, 1),
        (ActionKind.CHANGE_RULE_FORECAST, 1),
        (ActionKind.CHANGE_RULE_FROST, 1),
        (ActionKind.TOGGLE_RULE_SCALE, None),
        (ActionKind.RUN_PROGRAM, None),
        (ActionKind.ASK_DELETE_PROGRAM, None),
    )

    def test_editor_actions_are_ignored_off_the_editor_screen(self):
        _, data = editor()
        ui = UiState(screen=Screen.PROGRAMS, program_id=PROGRAM_ID)
        for kind, value in self.EDITOR_CASES:
            with self.subTest(kind=kind):
                self.assertEqual(do(ui, kind, value, data), (ui, ()))

    def test_editor_actions_are_ignored_for_a_missing_program(self):
        ui = UiState(screen=Screen.PROGRAM, program_id=PROGRAM_ID)
        for kind, value in self.EDITOR_CASES:
            with self.subTest(kind=kind):
                self.assertEqual(do(ui, kind, value, make_data(programs=(make_program(id=9),))), (ui, ()))

    def test_unreachable_device_blocks_every_command_with_a_toast(self):
        program = make_program()
        data = make_data(reachable=False, programs=(program,), used_ids=(1, 2))
        cases = (
            (Screen.PROGRAMS, ActionKind.NEW_PROGRAM, None),
            (Screen.PROGRAMS, ActionKind.TOGGLE_PROGRAM_ENABLED, PROGRAM_ID),
            (Screen.PROGRAM, ActionKind.CHANGE_PROGRAM_HOUR, 1),
            (Screen.PROGRAM, ActionKind.CHANGE_PROGRAM_MINUTE, 5),
            (Screen.PROGRAM, ActionKind.TOGGLE_PROGRAM_DAY, 1),
            (Screen.PROGRAM, ActionKind.CHANGE_PROGRAM_ZONE_MINUTES, (2, 1)),
            (Screen.PROGRAM, ActionKind.CHANGE_RULE_RAIN, 1),
            (Screen.PROGRAM, ActionKind.CHANGE_RULE_FORECAST, 1),
            (Screen.PROGRAM, ActionKind.CHANGE_RULE_FROST, 1),
            (Screen.PROGRAM, ActionKind.TOGGLE_RULE_SCALE, None),
            (Screen.PROGRAM, ActionKind.RUN_PROGRAM, None),
        )
        for screen, kind, value in cases:
            with self.subTest(kind=kind):
                ui = UiState(screen=screen, program_id=PROGRAM_ID)
                new_ui, commands = do(ui, kind, value, data)
                self.assertEqual((new_ui.toast.key, new_ui.screen, commands), ('toast.unreachable', screen, ()))

    def test_unreachable_device_blocks_confirm_and_undo(self):
        data = make_data(reachable=False)
        confirming = UiState(screen=Screen.PROGRAM, program_id=PROGRAM_ID, confirm_delete_program_id=PROGRAM_ID)
        undoing = UiState(screen=Screen.PROGRAMS, deleted_program=make_program())
        for ui, kind in ((confirming, ActionKind.CONFIRM_DELETE_PROGRAM), (undoing, ActionKind.UNDO_DELETE_PROGRAM)):
            new_ui, commands = do(ui, kind, data=data)
            self.assertEqual((new_ui.toast.key, commands), ('toast.unreachable', ()))
            self.assertEqual((new_ui.confirm_delete_program_id, new_ui.deleted_program),
                             (ui.confirm_delete_program_id, ui.deleted_program))


class RunProgramTest(unittest.TestCase):
    def test_run_goes_home_and_clears_the_stack(self):
        ui, data = editor(back_stack=(Screen.PROGRAMS,))
        new_ui, commands = do(ui, ActionKind.RUN_PROGRAM, data=data)
        self.assertEqual((new_ui.screen, new_ui.back_stack), (Screen.HOME, ()))
        self.assertEqual(commands, (Command(CommandKind.RUN_PROGRAM, program_id=PROGRAM_ID),))

    def test_run_needs_a_used_zone_with_minutes(self):
        for zone_minutes in ((), ((7, 10),)):
            with self.subTest(zone_minutes=zone_minutes):
                ui, data = editor(make_program(zone_minutes=zone_minutes))
                new_ui, commands = do(ui, ActionKind.RUN_PROGRAM, data=data)
                self.assertEqual((new_ui.screen, new_ui.toast.key, commands), (Screen.PROGRAM, 'prog.noZone', ()))


class DeleteProgramTest(unittest.TestCase):
    def test_ask_and_cancel_toggle_the_confirmation_without_command(self):
        ui, data = editor()
        asked, commands = do(ui, ActionKind.ASK_DELETE_PROGRAM, data=data)
        self.assertEqual((asked.confirm_delete_program_id, commands), (PROGRAM_ID, ()))
        cancelled, commands = do(asked, ActionKind.CANCEL_DELETE_PROGRAM, data=data)
        self.assertEqual((cancelled.confirm_delete_program_id, commands), (None, ()))

    def test_confirm_deletes_and_offers_undo(self):
        ui, data = editor(back_stack=(Screen.PROGRAMS,))
        asked, _ = do(ui, ActionKind.ASK_DELETE_PROGRAM, data=data)
        new_ui, commands = do(asked, ActionKind.CONFIRM_DELETE_PROGRAM, data=data)
        self.assertEqual(commands, (Command(CommandKind.DELETE_PROGRAM, program_id=PROGRAM_ID),))
        self.assertEqual(
            (new_ui.screen, new_ui.back_stack, new_ui.confirm_delete_program_id, new_ui.deleted_program),
            (Screen.PROGRAMS, (), None, make_program()),
        )
        self.assertEqual(new_ui.toast, Toast('prog.deleted', (), NOW + theme.TOAST_WITH_UNDO_SECONDS, UNDO))

    def test_confirm_without_a_question_does_nothing(self):
        ui, data = editor()
        self.assertEqual(do(ui, ActionKind.CONFIRM_DELETE_PROGRAM, data=data), (ui, ()))

    def test_confirm_for_a_vanished_program_only_clears_the_confirmation(self):
        ui, _ = editor(confirm_delete_program_id=PROGRAM_ID)
        new_ui, commands = do(ui, ActionKind.CONFIRM_DELETE_PROGRAM, data=make_data())
        self.assertEqual((new_ui, commands), (dataclasses.replace(ui, confirm_delete_program_id=None), ()))

    def test_delete_then_undo_restores_the_program_with_a_new_id(self):
        ui, data = editor()
        asked, _ = do(ui, ActionKind.ASK_DELETE_PROGRAM, data=data)
        deleted, _ = do(asked, ActionKind.CONFIRM_DELETE_PROGRAM, data=data)
        undone, commands = do(deleted, UNDO.kind)
        self.assertEqual(saved((undone, commands)), dataclasses.replace(make_program(), id=0))
        self.assertEqual((undone.deleted_program, undone.toast), (None, None))

    def test_undo_without_a_deleted_program_does_nothing(self):
        ui = UiState(screen=Screen.PROGRAMS)
        self.assertEqual(do(ui, ActionKind.UNDO_DELETE_PROGRAM), (ui, ()))

    def test_dialog_is_modal(self):
        ui, data = editor(confirm_delete_program_id=PROGRAM_ID)
        for kind, value in EditorGuardsTest.EDITOR_CASES + (
            (ActionKind.OPEN_TOP_SCREEN, Screen.HOME),
            (ActionKind.BACK, None),
            (ActionKind.TOGGLE_PROGRAM_ENABLED, PROGRAM_ID),
            (ActionKind.UNDO_DELETE_PROGRAM, None),
            (ActionKind.NOTHING, None),
        ):
            with self.subTest(kind=kind):
                self.assertEqual(do(ui, kind, value, data), (ui, ()))

    def test_back_key_cancels_the_dialog_and_other_keys_wait(self):
        ui, data = editor(back_stack=(Screen.PROGRAMS,), confirm_delete_program_id=PROGRAM_ID)
        new_ui, commands = press_key(ui, Key.BACK, data, NOW)
        self.assertEqual((new_ui.screen, new_ui.back_stack, new_ui.confirm_delete_program_id, commands),
                         (Screen.PROGRAM, (Screen.PROGRAMS,), None, ()))
        for key in (Key.HOME, Key.ZONES, Key.SETTINGS, Key.HELP):
            self.assertIs(press_key(ui, key, data, NOW)[0], ui)

    def test_back_leaves_the_editor_for_where_it_came_from(self):
        ui, data = editor(back_stack=(Screen.PROGRAMS,))
        self.assertEqual(do(ui, ActionKind.BACK, data=data)[0].screen, Screen.PROGRAMS)


class ProgramTickTest(unittest.TestCase):
    def deleted_state(self):
        ui, data = editor()
        asked, _ = do(ui, ActionKind.ASK_DELETE_PROGRAM, data=data)
        return do(asked, ActionKind.CONFIRM_DELETE_PROGRAM, data=data)[0]

    def test_expired_undo_toast_drops_the_deleted_program(self):
        ui = self.deleted_state()
        self.assertIs(tick(ui, make_data(), NOW + theme.TOAST_WITH_UNDO_SECONDS - 0.1), ui)
        new_ui = tick(ui, make_data(), NOW + theme.TOAST_WITH_UNDO_SECONDS)
        self.assertEqual((new_ui.toast, new_ui.deleted_program), (None, None))

    def test_another_toast_replacing_the_undo_toast_drops_the_deleted_program(self):
        ui = self.deleted_state()
        for label, result in (
            ('unreachable', do(ui, ActionKind.STOP, data=make_data(reachable=False))[0]),
            ('failure', after_command_failure(ui, 'x', NOW)),
        ):
            with self.subTest(label):
                self.assertEqual((result.toast.key == 'prog.deleted', result.deleted_program), (False, None))

    def test_a_new_undo_toast_keeps_its_deleted_program(self):
        ui, data = editor()
        asked, _ = do(ui, ActionKind.ASK_DELETE_PROGRAM, data=data)
        first = do(asked, ActionKind.CONFIRM_DELETE_PROGRAM, data=data)[0]
        again, _ = do(dataclasses.replace(first, screen=Screen.PROGRAM, program_id=PROGRAM_ID,
                                          confirm_delete_program_id=PROGRAM_ID),
                      ActionKind.CONFIRM_DELETE_PROGRAM, data=data)
        self.assertEqual(again.deleted_program, make_program())

    def test_expired_plain_toast_keeps_the_deleted_program(self):
        ui = dataclasses.replace(self.deleted_state(), toast=Toast('toast.stopped', (), NOW))
        self.assertEqual(tick(ui, make_data(), NOW).deleted_program, make_program())

    def test_editor_closes_when_its_program_disappears(self):
        ui = UiState(screen=Screen.PROGRAM, program_id=PROGRAM_ID, back_stack=(Screen.PROGRAMS,),
                     confirm_delete_program_id=PROGRAM_ID)
        new_ui = tick(ui, make_data(programs=(make_program(id=9),)), NOW)
        self.assertEqual((new_ui.screen, new_ui.back_stack, new_ui.confirm_delete_program_id),
                         (Screen.PROGRAMS, (), None))

    def test_editor_closes_when_no_program_is_left(self):
        ui = UiState(screen=Screen.PROGRAM, program_id=PROGRAM_ID, back_stack=(Screen.PROGRAMS,))
        new_ui = tick(ui, make_data(), NOW)
        self.assertEqual((new_ui.screen, new_ui.back_stack), (Screen.PROGRAMS, ()))

    def test_open_dialog_with_a_reachable_existing_program_is_kept(self):
        ui, data = editor(confirm_delete_program_id=PROGRAM_ID)
        self.assertIs(tick(ui, data, NOW), ui)

    def test_dialog_is_cleared_while_the_device_does_not_answer(self):
        ui, _ = editor(confirm_delete_program_id=PROGRAM_ID)
        new_ui = tick(ui, make_data(reachable=False), NOW)
        self.assertEqual((new_ui.screen, new_ui.confirm_delete_program_id), (Screen.PROGRAM, None))

    def test_dialog_is_cleared_when_no_program_is_left(self):
        ui, _ = editor(confirm_delete_program_id=PROGRAM_ID)
        new_ui = tick(ui, make_data(), NOW)
        self.assertEqual((new_ui.screen, new_ui.confirm_delete_program_id), (Screen.PROGRAMS, None))

    def test_editor_stays_when_the_device_is_unreachable(self):
        ui = UiState(screen=Screen.PROGRAM, program_id=PROGRAM_ID)
        self.assertIs(tick(ui, make_data(reachable=False, programs=(make_program(id=9),)), NOW), ui)
        self.assertIs(tick(ui, make_data(programs=(make_program(),)), NOW), ui)


class SettingsPagesTest(unittest.TestCase):
    def test_pages_open_from_settings_and_push_it(self):
        for page in (Screen.LANGUAGE, Screen.TIME_ZONE):
            with self.subTest(page=page):
                new_ui, commands = do(UiState(screen=Screen.SETTINGS), ActionKind.OPEN_SCREEN, page)
                self.assertEqual((new_ui.screen, new_ui.back_stack, commands), (page, (Screen.SETTINGS,), ()))

    def test_open_screen_guards(self):
        ui = UiState(screen=Screen.SETTINGS)
        for value in (Screen.HOME, Screen.SETTINGS, True, None, 'language', 1):
            with self.subTest(value=value):
                self.assertIs(do(ui, ActionKind.OPEN_SCREEN, value)[0], ui)
        elsewhere = UiState(screen=Screen.ZONES)
        self.assertIs(do(elsewhere, ActionKind.OPEN_SCREEN, Screen.LANGUAGE)[0], elsewhere)

    def test_opening_time_zones_resets_the_query_and_its_scroll(self):
        ui = UiState(screen=Screen.SETTINGS, zone_query='eur', scroll_offsets={TIME_ZONES_SCROLL_NAME: 90, 'x': 1})
        new_ui, _ = do(ui, ActionKind.OPEN_SCREEN, Screen.TIME_ZONE)
        self.assertEqual((new_ui.zone_query, dict(new_ui.scroll_offsets)), ('', {'x': 1}))

    def test_selecting_a_language_saves_it_and_goes_back_to_settings(self):
        ui = UiState(screen=Screen.LANGUAGE, back_stack=(Screen.SETTINGS,))
        new_ui, commands = do(ui, ActionKind.SELECT_LANGUAGE, 'sk')
        self.assertEqual((new_ui.screen, new_ui.back_stack), (Screen.SETTINGS, ()))
        self.assertEqual(commands, (Command(CommandKind.SAVE_SETTINGS, settings=(('language', 'sk'),)),))

    def test_selecting_a_time_zone_saves_it_clears_the_query_and_goes_back(self):
        ui = UiState(screen=Screen.TIME_ZONE, back_stack=(Screen.SETTINGS,), zone_query='brat')
        new_ui, commands = do(ui, ActionKind.SELECT_TIME_ZONE, 'Europe/Bratislava')
        self.assertEqual((new_ui.screen, new_ui.zone_query), (Screen.SETTINGS, ''))
        self.assertEqual(commands, (Command(CommandKind.SAVE_SETTINGS, settings=(('time_zone', 'Europe/Bratislava'),)),))

    def test_selection_guards(self):
        for kind, screen in ((ActionKind.SELECT_LANGUAGE, Screen.LANGUAGE),
                             (ActionKind.SELECT_TIME_ZONE, Screen.TIME_ZONE)):
            for value in (5, None, True, '', ('sk',)):
                with self.subTest(kind=kind, value=value):
                    ui = UiState(screen=screen)
                    self.assertEqual(do(ui, kind, value), (ui, ()))
            wrong_screen = UiState(screen=Screen.SETTINGS)
            self.assertEqual(do(wrong_screen, kind, 'sk'), (wrong_screen, ()))

    def test_values_the_screens_cannot_offer_are_ignored(self):
        cases = ((ActionKind.SELECT_LANGUAGE, Screen.LANGUAGE, ('SK', 'sk\n', 'english', 'x' * 17, 'sk_SK', 'Europe/Bratislava')),
                 (ActionKind.SELECT_TIME_ZONE, Screen.TIME_ZONE, ('Mars/Olympus', 'europe/bratislava', 'sk', 'UTC\n')))
        for kind, screen, values in cases:
            for value in values:
                with self.subTest(kind=kind, value=value):
                    ui = UiState(screen=screen, back_stack=(Screen.SETTINGS,))
                    self.assertEqual(do(ui, kind, value), (ui, ()))

    def test_codes_and_names_the_screens_offer_are_accepted(self):
        for kind, screen, value in ((ActionKind.SELECT_LANGUAGE, Screen.LANGUAGE, 'pt-BR'),
                                    (ActionKind.SELECT_TIME_ZONE, Screen.TIME_ZONE, 'America/Argentina/Buenos_Aires'),
                                    (ActionKind.SELECT_TIME_ZONE, Screen.TIME_ZONE, 'UTC')):
            with self.subTest(value=value):
                self.assertEqual(len(do(UiState(screen=screen), kind, value)[1]), 1)

    def test_selection_needs_the_device(self):
        ui = UiState(screen=Screen.LANGUAGE, back_stack=(Screen.SETTINGS,))
        new_ui, commands = do(ui, ActionKind.SELECT_LANGUAGE, 'sk', make_data(reachable=False))
        self.assertEqual((new_ui.screen, new_ui.toast.key, commands), (Screen.LANGUAGE, 'toast.unreachable', ()))

    def test_zone_query_lifecycle(self):
        ui = UiState(screen=Screen.TIME_ZONE, zone_query='eur', scroll_offsets={TIME_ZONES_SCROLL_NAME: 90})
        cleared, commands = do(ui, ActionKind.CLEAR_ZONE_QUERY)
        self.assertEqual((cleared.zone_query, dict(cleared.scroll_offsets), commands), ('', {}, ()))
        self.assertIs(do(cleared, ActionKind.CLEAR_ZONE_QUERY)[0], cleared)
        elsewhere = UiState(screen=Screen.SETTINGS, zone_query='eur')
        self.assertIs(do(elsewhere, ActionKind.CLEAR_ZONE_QUERY)[0], elsewhere)

    def test_back_returns_to_settings(self):
        ui, _ = do(UiState(screen=Screen.SETTINGS), ActionKind.OPEN_SCREEN, Screen.TIME_ZONE)
        self.assertEqual(press_key(ui, Key.BACK, make_data(), NOW)[0].screen, Screen.SETTINGS)


def zone_keyboard(text='', **keyboard_changes):
    ui = UiState(screen=Screen.ZONE, zone_id=1, keyboard=Keyboard(KeyboardPurpose.ZONE_NAME, text, **keyboard_changes))
    return ui


def type_text(ui, text, data=None):
    for character in text:
        ui, _ = do(ui, ActionKind.KEY_CHARACTER, character, data)
    return ui


class KeyboardOpeningTest(unittest.TestCase):
    def test_each_purpose_opens_with_its_current_text(self):
        program = make_program(name='Lawn')
        cases = [
            (UiState(screen=Screen.ZONE, zone_id=2), ActionKind.EDIT_ZONE_NAME, make_data(),
             Keyboard(KeyboardPurpose.ZONE_NAME, 'Zone 2')),
            (UiState(screen=Screen.PROGRAM, program_id=PROGRAM_ID), ActionKind.EDIT_PROGRAM_NAME,
             make_data(programs=(program,)), Keyboard(KeyboardPurpose.PROGRAM_NAME, 'Lawn')),
            (UiState(screen=Screen.TIME_ZONE, zone_query='eur'), ActionKind.EDIT_ZONE_QUERY, make_data(),
             Keyboard(KeyboardPurpose.ZONE_SEARCH, 'eur')),
        ]
        for ui, kind, data, expected in cases:
            with self.subTest(kind=kind):
                new_ui, commands = do(ui, kind, data=data)
                self.assertEqual((new_ui.keyboard, commands), (expected, ()))

    def test_an_unnamed_zone_or_program_starts_empty(self):
        data = make_data(programs=(make_program(name=None),))
        data = dataclasses.replace(data, zones=(Zone(1, True, None, None),))
        self.assertEqual(do(UiState(screen=Screen.ZONE), ActionKind.EDIT_ZONE_NAME, data=data)[0].keyboard.text, '')
        ui = UiState(screen=Screen.PROGRAM, program_id=PROGRAM_ID)
        self.assertEqual(do(ui, ActionKind.EDIT_PROGRAM_NAME, data=data)[0].keyboard.text, '')

    def test_opening_needs_the_right_screen_and_an_existing_target(self):
        for kind, ui in ((ActionKind.EDIT_ZONE_NAME, UiState(screen=Screen.ZONES)),
                         (ActionKind.EDIT_PROGRAM_NAME, UiState(screen=Screen.ZONE)),
                         (ActionKind.EDIT_ZONE_QUERY, UiState(screen=Screen.SETTINGS)),
                         (ActionKind.EDIT_PROGRAM_NAME, UiState(screen=Screen.PROGRAM, program_id=99))):
            with self.subTest(kind=kind, screen=ui.screen):
                self.assertEqual(do(ui, kind), (ui, ()))
        gone = UiState(screen=Screen.ZONE, zone_id=1)
        self.assertEqual(do(gone, ActionKind.EDIT_ZONE_NAME, data=DeviceData(reachable=True)), (gone, ()))

    def test_opening_removes_the_toast_and_an_undo_toast_takes_the_deleted_program_with_it(self):
        program = make_program(name='Lawn')
        undo_toast = Toast('prog.deleted', (), NOW + 7, UNDO)
        cases = [
            (UiState(screen=Screen.ZONE, zone_id=1), ActionKind.EDIT_ZONE_NAME),
            (UiState(screen=Screen.PROGRAM, program_id=PROGRAM_ID), ActionKind.EDIT_PROGRAM_NAME),
            (UiState(screen=Screen.TIME_ZONE), ActionKind.EDIT_ZONE_QUERY),
        ]
        for ui, kind in cases:
            for toast, deleted in ((Toast('toast.stopped', (), NOW + 3), None), (undo_toast, program)):
                with self.subTest(kind=kind, toast=toast.key):
                    shown = dataclasses.replace(ui, toast=toast, deleted_program=deleted)
                    new_ui, _ = do(shown, kind, data=make_data(programs=(program,)))
                    self.assertIsNotNone(new_ui.keyboard)
                    self.assertEqual((new_ui.toast, new_ui.deleted_program), (None, None))

    def test_an_open_keyboard_is_not_opened_again(self):
        ui = zone_keyboard('abc')
        self.assertEqual(do(ui, ActionKind.EDIT_ZONE_NAME), (ui, ()))


class KeyboardKeysTest(unittest.TestCase):
    def test_keys_are_ignored_without_a_keyboard(self):
        ui = UiState(screen=Screen.ZONE)
        for kind, value in ((ActionKind.KEY_CHARACTER, 'a'), (ActionKind.KEY_SHIFT, None),
                            (ActionKind.KEY_DELETE, None), (ActionKind.KEY_LAYER, KeyboardLayer.NUMBERS),
                            (ActionKind.KEY_OK, None), (ActionKind.KEY_CANCEL, None)):
            with self.subTest(kind=kind):
                self.assertEqual(do(ui, kind, value), (ui, ()))

    def test_characters_are_appended(self):
        self.assertEqual(type_text(zone_keyboard(), 'Ab1').keyboard.text, 'Ab1')

    def test_shift_applies_to_one_character_only(self):
        ui, _ = do(zone_keyboard(), ActionKind.KEY_SHIFT)
        self.assertTrue(ui.keyboard.shift)
        ui = type_text(ui, 'ab')
        self.assertEqual((ui.keyboard.text, ui.keyboard.shift), ('Ab', False))

    def test_shift_toggles(self):
        ui, _ = do(zone_keyboard(shift=True), ActionKind.KEY_SHIFT)
        self.assertFalse(ui.keyboard.shift)

    def test_a_character_that_grows_when_upper_cased_stays_as_it_is(self):
        ui = type_text(zone_keyboard(shift=True), '\u00df')
        self.assertEqual((ui.keyboard.text, ui.keyboard.shift), ('\u00df', False))

    def test_a_full_text_ignores_the_character_but_shift_still_switches_off(self):
        ui = zone_keyboard('x' * MAX_KEYBOARD_TEXT_LENGTH, shift=True)
        new_ui, _ = do(ui, ActionKind.KEY_CHARACTER, 'a')
        self.assertEqual((new_ui.keyboard.text, new_ui.keyboard.shift), (ui.keyboard.text, False))
        self.assertIs(do(new_ui, ActionKind.KEY_CHARACTER, 'a')[0], new_ui)

    def test_character_values_must_be_one_character_of_text(self):
        ui = zone_keyboard('a')
        for value in (1, None, '', 'ab', True, ('a',)):
            with self.subTest(value=value):
                self.assertIs(do(ui, ActionKind.KEY_CHARACTER, value)[0], ui)

    def test_delete_removes_the_last_character_and_nothing_on_empty(self):
        ui, _ = do(zone_keyboard('ab'), ActionKind.KEY_DELETE)
        self.assertEqual(ui.keyboard.text, 'a')
        empty = zone_keyboard('')
        self.assertIs(do(empty, ActionKind.KEY_DELETE)[0], empty)

    def test_layer_switch_keeps_text_and_shift(self):
        ui, _ = do(zone_keyboard('ab', shift=True), ActionKind.KEY_LAYER, KeyboardLayer.ACCENTS)
        self.assertEqual(ui.keyboard, Keyboard(KeyboardPurpose.ZONE_NAME, 'ab', KeyboardLayer.ACCENTS, True))
        for value in ('abc', None, 1):
            self.assertIs(do(ui, ActionKind.KEY_LAYER, value)[0], ui)

    def test_cancel_closes_and_changes_nothing_else(self):
        ui = zone_keyboard('abc')
        new_ui, commands = do(ui, ActionKind.KEY_CANCEL)
        self.assertEqual((new_ui, commands), (dataclasses.replace(ui, keyboard=None), ()))

    def test_every_other_action_is_ignored_while_the_keyboard_is_open(self):
        ui = zone_keyboard('abc')
        for kind, value in ((ActionKind.OPEN_TOP_SCREEN, Screen.HOME), (ActionKind.BACK, None),
                            (ActionKind.TOGGLE_ZONE_USED, None), (ActionKind.START_ZONE, None),
                            (ActionKind.EDIT_ZONE_NAME, None), (ActionKind.STOP, None)):
            with self.subTest(kind=kind):
                self.assertEqual(do(ui, kind, value), (ui, ()))

    def test_bezel_back_cancels_and_other_keys_wait(self):
        ui = zone_keyboard('abc')
        self.assertIsNone(press_key(ui, Key.BACK, make_data(), NOW)[0].keyboard)
        for key in (Key.HOME, Key.ZONES, Key.SETTINGS, Key.HELP):
            with self.subTest(key=key):
                self.assertEqual(press_key(ui, key, make_data(), NOW), (ui, ()))


class KeyboardConfirmTest(unittest.TestCase):
    def test_zone_name_round_trip(self):
        ui, _ = do(UiState(screen=Screen.ZONE, zone_id=1), ActionKind.EDIT_ZONE_NAME)
        ui = type_text(ui, '!')
        new_ui, commands = do(ui, ActionKind.KEY_OK)
        self.assertIsNone(new_ui.keyboard)
        zone = Zone(1, True, 'Zone 1!', '1.jpg')
        self.assertEqual(commands, (Command(CommandKind.SAVE_ZONE, zone_id=1, zone=zone),))

    def test_program_name_round_trip(self):
        data = make_data(programs=(make_program(name='Lawn'),))
        ui, _ = do(UiState(screen=Screen.PROGRAM, program_id=PROGRAM_ID), ActionKind.EDIT_PROGRAM_NAME, data=data)
        ui = type_text(ui, '2')
        new_ui, commands = do(ui, ActionKind.KEY_OK, data=data)
        self.assertIsNone(new_ui.keyboard)
        self.assertEqual(commands, (Command(CommandKind.SAVE_PROGRAM, program=make_program(name='Lawn2')),))

    def test_the_name_is_stripped(self):
        _, commands = do(zone_keyboard('  Rose  '), ActionKind.KEY_OK)
        self.assertEqual(commands[0].zone.name, 'Rose')

    def test_an_empty_name_returns_to_the_default(self):
        for text in ('', '   '):
            with self.subTest(text=text):
                _, commands = do(zone_keyboard(text), ActionKind.KEY_OK)
                self.assertIsNone(commands[0].zone.name)
        data = make_data(programs=(make_program(),))
        ui = UiState(screen=Screen.PROGRAM, program_id=PROGRAM_ID, keyboard=Keyboard(KeyboardPurpose.PROGRAM_NAME, ''))
        self.assertIsNone(do(ui, ActionKind.KEY_OK, data=data)[1][0].program.name)

    def test_an_unchanged_name_sends_nothing(self):
        new_ui, commands = do(zone_keyboard(' Zone 1 '), ActionKind.KEY_OK)
        self.assertEqual((new_ui.keyboard, commands), (None, ()))
        unnamed = dataclasses.replace(make_data(), zones=(Zone(1, True, None, None),))
        self.assertEqual(do(zone_keyboard(''), ActionKind.KEY_OK, data=unnamed)[1], ())

    def test_a_refused_name_keeps_the_keyboard_and_shows_a_toast(self):
        for text in ('bad\x00name', 'tab\there'):
            with self.subTest(text=text):
                ui = zone_keyboard(text)
                new_ui, commands = do(ui, ActionKind.KEY_OK)
                self.assertEqual((new_ui.keyboard, new_ui.toast.key, commands), (ui.keyboard, 'kb.badName', ()))

    def test_unreachable_device_keeps_the_keyboard_and_sends_nothing(self):
        ui = zone_keyboard('Rose')
        new_ui, commands = do(ui, ActionKind.KEY_OK, data=make_data(reachable=False))
        self.assertEqual((new_ui.keyboard, new_ui.toast.key, commands), (ui.keyboard, 'toast.unreachable', ()))

    def test_zone_search_applies_the_stripped_text_without_a_command_even_offline(self):
        ui = UiState(screen=Screen.TIME_ZONE, scroll_offsets={TIME_ZONES_SCROLL_NAME: 50},
                     keyboard=Keyboard(KeyboardPurpose.ZONE_SEARCH, ' eur '))
        new_ui, commands = do(ui, ActionKind.KEY_OK, data=make_data(reachable=False))
        self.assertEqual((new_ui.keyboard, new_ui.zone_query, dict(new_ui.scroll_offsets), commands),
                         (None, 'eur', {}, ()))

    def test_confirming_for_a_target_that_is_gone_closes_without_a_command(self):
        ui = UiState(screen=Screen.PROGRAM, program_id=99, keyboard=Keyboard(KeyboardPurpose.PROGRAM_NAME, 'x'))
        new_ui, commands = do(ui, ActionKind.KEY_OK)
        self.assertEqual((new_ui.keyboard, commands), (None, ()))


class UnsavedKeyboardTest(unittest.TestCase):
    def confirmed(self, purpose=KeyboardPurpose.ZONE_NAME):
        keyboard = Keyboard(purpose, 'Rose', KeyboardLayer.ACCENTS, shift=True)
        if purpose is KeyboardPurpose.ZONE_NAME:
            ui = UiState(screen=Screen.ZONE, zone_id=1, keyboard=keyboard)
            return keyboard, do(ui, ActionKind.KEY_OK)[0]
        ui = UiState(screen=Screen.PROGRAM, program_id=PROGRAM_ID, keyboard=keyboard)
        return keyboard, do(ui, ActionKind.KEY_OK, data=make_data(programs=(make_program(),)))[0]

    def test_a_failed_save_brings_the_typed_name_back(self):
        for purpose in (KeyboardPurpose.ZONE_NAME, KeyboardPurpose.PROGRAM_NAME):
            with self.subTest(purpose=purpose):
                keyboard, closed = self.confirmed(purpose)
                self.assertIsNone(closed.keyboard)
                self.assertEqual(closed.unsaved_keyboard, keyboard)
                reopened = after_command_failure(closed, 'timeout', NOW)
                self.assertEqual((reopened.keyboard, reopened.unsaved_keyboard), (keyboard, None))
                self.assertEqual(reopened.toast.key, 'toast.failed')

    def test_a_successful_send_forgets_the_keyboard(self):
        _, closed = self.confirmed()
        sent = after_commands_sent(closed)
        self.assertEqual((sent.keyboard, sent.unsaved_keyboard), (None, None))

    def test_a_failure_without_an_unsaved_keyboard_changes_only_the_toast(self):
        ui = UiState()
        failed = after_command_failure(ui, 'x', NOW)
        self.assertEqual(dataclasses.replace(failed, toast=None), ui)

    def test_after_commands_sent_keeps_identity_when_nothing_is_unsaved(self):
        ui = UiState()
        self.assertIs(after_commands_sent(ui), ui)

    def test_a_refused_or_unchanged_confirmation_leaves_nothing_unsaved(self):
        self.assertIsNone(do(zone_keyboard(' Zone 1 '), ActionKind.KEY_OK)[0].unsaved_keyboard)
        self.assertIsNone(do(zone_keyboard('bad\x00'), ActionKind.KEY_OK)[0].unsaved_keyboard)

    def test_cancel_and_opening_another_keyboard_leave_nothing_unsaved(self):
        self.assertIsNone(do(zone_keyboard('x'), ActionKind.KEY_CANCEL)[0].unsaved_keyboard)
        opened, _ = do(UiState(screen=Screen.ZONE, zone_id=1), ActionKind.EDIT_ZONE_NAME)
        self.assertIsNone(opened.unsaved_keyboard)

    def test_tick_drops_it_when_its_target_is_gone(self):
        _, closed = self.confirmed()
        no_zone = dataclasses.replace(make_data(), zones=(Zone(2, True, None, None),))
        self.assertIsNone(tick(closed, no_zone, NOW).unsaved_keyboard)
        self.assertIs(tick(closed, make_data(), NOW), closed)


class KeyboardTickTest(unittest.TestCase):
    def test_a_vanished_target_closes_the_keyboard(self):
        zone_ui = zone_keyboard('x')
        no_zone = dataclasses.replace(make_data(), zones=(Zone(2, True, None, None),))
        self.assertIsNone(tick(zone_ui, no_zone, NOW).keyboard)
        program_ui = UiState(screen=Screen.PROGRAM, program_id=PROGRAM_ID,
                             keyboard=Keyboard(KeyboardPurpose.PROGRAM_NAME, 'x'))
        self.assertIsNone(tick(program_ui, make_data(), NOW).keyboard)

    def test_an_existing_target_or_an_unreachable_device_keeps_it(self):
        zone_ui = zone_keyboard('x')
        self.assertIs(tick(zone_ui, make_data(), NOW), zone_ui)
        self.assertIs(tick(zone_ui, make_data(reachable=False), NOW), zone_ui)
        search = UiState(screen=Screen.TIME_ZONE, keyboard=Keyboard(KeyboardPurpose.ZONE_SEARCH, 'x'))
        self.assertIs(tick(search, make_data(), NOW), search)


class ToastTranslationTest(unittest.TestCase):
    def program_toasts(self):
        full = make_data(programs=tuple(make_program(id=number) for number in range(1, MAX_PROGRAMS + 1)))
        ui, data = editor(make_program(zone_minutes=()))
        asked, _ = do(ui, ActionKind.ASK_DELETE_PROGRAM, data=data)
        return [
            do(UiState(screen=Screen.PROGRAMS), ActionKind.NEW_PROGRAM, data=full)[0].toast,
            do(UiState(screen=Screen.PROGRAMS), ActionKind.NEW_PROGRAM)[0].toast,
            do(ui, ActionKind.RUN_PROGRAM, data=data)[0].toast,
            do(asked, ActionKind.CONFIRM_DELETE_PROGRAM, data=data)[0].toast,
        ]

    def test_every_toast_key_exists_everywhere_with_the_same_placeholders(self):
        data = make_data()
        ui = UiState(screen=Screen.ZONE, zone_id=1)
        toasts = [
            do(ui, ActionKind.TOGGLE_ZONE_USED)[0].toast,
            do(UiState(screen=Screen.ZONE, zone_id=2), ActionKind.TOGGLE_ZONE_USED)[0].toast,
            do(UiState(screen=Screen.ZONE, zone_id=5), ActionKind.START_ZONE)[0].toast,
            do(ui, ActionKind.STOP)[0].toast,
            do(ui, ActionKind.STOP, data=make_data(reachable=False))[0].toast,
            after_command_failure(ui, 'x', NOW).toast,
            do(zone_keyboard('bad\x00'), ActionKind.KEY_OK)[0].toast,
            do(zone_keyboard('x'), ActionKind.KEY_OK, data=make_data(reachable=False))[0].toast,
            *self.program_toasts(),
        ]
        self.assertEqual(
            {toast.key for toast in toasts},
            {'toast.zoneOn', 'toast.zoneOff', 'toast.zoneUnused', 'toast.stopped', 'toast.unreachable', 'toast.failed',
             'prog.full', 'prog.newToast', 'prog.noZone', 'prog.deleted', 'kb.badName'},
        )
        catalogs = load_catalogs()
        for toast in toasts:
            given = {name for name, _ in toast.values}
            for language in ('en', 'sk', 'cs'):
                with self.subTest(key=toast.key, language=language):
                    self.assertEqual(placeholder_names(catalogs[language][toast.key]), given)


# Network, clock and the first-run setup

PASSPHRASE = 'correct horse battery'
SECURED = WifiNetwork('Home', -50, True, False)
OPEN = WifiNetwork('Cafe', -60, False, False)
SETUP_DATA = dataclasses.replace(make_data(), setup_done=False, wifi=WifiStatus(False, None, None, None))
READY_DATA = dataclasses.replace(make_data(), wifi=WifiStatus(False, None, None, None))
CONNECTED_DATA = dataclasses.replace(make_data(), wifi=WifiStatus(True, 'Home', -50, '10.0.0.5'))
BRATISLAVA = ZoneInfo('Europe/Bratislava')


def wifi_ui(**changes) -> UiState:
    return UiState(screen=Screen.WIFI, back_stack=(Screen.SETTINGS, Screen.NETWORK), wifi_networks=(SECURED, OPEN),
                   has_scanned_wifi=True, **changes)


def passphrase_ui(text='') -> UiState:
    return wifi_ui(wifi_ssid='Home', keyboard=Keyboard(KeyboardPurpose.WIFI_PASSPHRASE, text, is_text_shown=False))


class SetupChainTest(unittest.TestCase):
    def test_tick_forces_the_setup_from_any_screen(self):
        for screen in set(Screen) - set(SETUP_SCREENS):
            with self.subTest(screen=screen):
                ui = UiState(screen=screen, back_stack=(Screen.HOME,), keyboard=Keyboard(KeyboardPurpose.ZONE_SEARCH),
                             confirm_delete_program_id=3)
                new_ui = tick(ui, SETUP_DATA, NOW)
                self.assertEqual((new_ui.screen, new_ui.back_stack, new_ui.keyboard, new_ui.confirm_delete_program_id),
                                 (Screen.LANGUAGE, (), None, None))

    def test_tick_leaves_the_setup_screens_and_a_finished_setup_alone(self):
        for screen in SETUP_SCREENS:
            ui = UiState(screen=screen)
            self.assertIs(tick(ui, SETUP_DATA, NOW), ui)
        ui = UiState(screen=Screen.SETTINGS)
        self.assertIs(tick(ui, READY_DATA, NOW), ui)
        self.assertIs(tick(ui, DeviceData(), NOW), ui)  # nothing is forced while the device does not answer

    def test_the_chain_forwards_with_wi_fi(self):
        ui = UiState(screen=Screen.LANGUAGE)
        ui, commands = do(ui, ActionKind.SELECT_LANGUAGE, 'sk', SETUP_DATA)
        self.assertEqual((ui.screen, ui.back_stack, commands),
                         (Screen.TIME_ZONE, (Screen.LANGUAGE,),
                          (Command(CommandKind.SAVE_SETTINGS, settings=(('language', 'sk'),)),)))
        ui, commands = do(ui, ActionKind.SELECT_TIME_ZONE, 'Europe/Bratislava', SETUP_DATA)
        self.assertEqual((ui.screen, ui.back_stack, ui.busy),
                         (Screen.WIFI, (Screen.LANGUAGE, Screen.TIME_ZONE), Busy.SCANNING))
        self.assertEqual(commands, (Command(CommandKind.SAVE_SETTINGS, settings=(('time_zone', 'Europe/Bratislava'),)),
                                    Command(CommandKind.SCAN_WIFI)))
        ui = after_command(ui, Command(CommandKind.SCAN_WIFI), [SECURED], SETUP_DATA, NOW)
        ui = after_command(dataclasses.replace(ui, busy=Busy.CONNECTING),
                           Command(CommandKind.CONNECT_WIFI, ssid='Home'), None, SETUP_DATA, NOW)
        self.assertEqual((ui.screen, ui.back_stack[-1]), (Screen.SETUP_DONE, Screen.WIFI))
        ui, commands = do(ui, ActionKind.FINISH_SETUP, data=SETUP_DATA)
        self.assertEqual((ui.screen, ui.back_stack), (Screen.HOME, ()))
        self.assertEqual(commands, (Command(CommandKind.SAVE_SETTINGS, settings=(('setup_done', True),)),))
        self.assertIs(commands[0].settings[0][1], True)

    def test_the_chain_forwards_without_wi_fi(self):
        ui = UiState(screen=Screen.WIFI, back_stack=(Screen.LANGUAGE, Screen.TIME_ZONE))
        ui, commands = do(ui, ActionKind.SKIP_WIFI, data=SETUP_DATA)
        self.assertEqual((ui.screen, ui.back_stack[-1], commands), (Screen.CLOCK, Screen.WIFI, ()))
        ui, commands = do(ui, ActionKind.CONTINUE_SETUP, data=SETUP_DATA)
        self.assertEqual((ui.screen, ui.back_stack[-1], commands), (Screen.SETUP_DONE, Screen.CLOCK, ()))

    def test_back_walks_the_chain_backwards_and_stops_at_the_language(self):
        ui = UiState(screen=Screen.SETUP_DONE,
                     back_stack=(Screen.LANGUAGE, Screen.TIME_ZONE, Screen.WIFI, Screen.CLOCK))
        for expected in (Screen.CLOCK, Screen.WIFI, Screen.TIME_ZONE, Screen.LANGUAGE):
            ui, commands = do(ui, ActionKind.BACK, data=SETUP_DATA)
            self.assertEqual((ui.screen, commands), (expected, ()))
        self.assertIs(do(ui, ActionKind.BACK, data=SETUP_DATA)[0], ui)
        self.assertIs(press_key(ui, Key.BACK, SETUP_DATA, NOW)[0], ui)

    def test_rail_and_bezel_keys_are_ignored_during_the_setup_except_back(self):
        ui = UiState(screen=Screen.TIME_ZONE, back_stack=(Screen.LANGUAGE,))
        for key in (Key.HOME, Key.ZONES, Key.SETTINGS, Key.HELP):
            self.assertEqual(press_key(ui, key, SETUP_DATA, NOW), (ui, ()))
        self.assertIs(do(ui, ActionKind.OPEN_TOP_SCREEN, Screen.HOME, SETUP_DATA)[0], ui)
        self.assertEqual(press_key(ui, Key.BACK, SETUP_DATA, NOW)[0].screen, Screen.LANGUAGE)

    def test_the_setup_steps_work_only_on_their_screen_and_phase(self):
        cases = [(ActionKind.SKIP_WIFI, Screen.CLOCK, SETUP_DATA), (ActionKind.SKIP_WIFI, Screen.WIFI, READY_DATA),
                 (ActionKind.CONTINUE_SETUP, Screen.WIFI, SETUP_DATA),
                 (ActionKind.CONTINUE_SETUP, Screen.CLOCK, READY_DATA),
                 (ActionKind.FINISH_SETUP, Screen.CLOCK, SETUP_DATA),
                 (ActionKind.RESTART_SETUP, Screen.NETWORK, READY_DATA),
                 (ActionKind.RESTART_SETUP, Screen.SETTINGS, SETUP_DATA)]
        for kind, screen, data in cases:
            with self.subTest(kind=kind, screen=screen):
                ui = UiState(screen=screen)
                self.assertEqual(do(ui, kind, data=data), (ui, ()))

    def test_restart_stores_false_and_opens_the_language_page(self):
        ui = UiState(screen=Screen.SETTINGS, back_stack=(Screen.HOME,))
        new_ui, commands = do(ui, ActionKind.RESTART_SETUP, data=READY_DATA)
        self.assertEqual((new_ui.screen, new_ui.back_stack), (Screen.LANGUAGE, ()))
        self.assertEqual(commands, (Command(CommandKind.SAVE_SETTINGS, settings=(('setup_done', False),)),))
        self.assertIs(commands[0].settings[0][1], False)

    def test_under_settings_the_time_zone_still_goes_back(self):
        ui = UiState(screen=Screen.TIME_ZONE, back_stack=(Screen.SETTINGS,))
        new_ui, commands = do(ui, ActionKind.SELECT_TIME_ZONE, 'Europe/Bratislava', READY_DATA)
        self.assertEqual((new_ui.screen, new_ui.busy, len(commands)), (Screen.SETTINGS, None, 1))

    def test_the_setup_steps_are_refused_while_the_device_does_not_answer(self):
        ui = UiState(screen=Screen.SETUP_DONE)
        new_ui, commands = do(ui, ActionKind.FINISH_SETUP, data=make_data(reachable=False))
        self.assertEqual((new_ui.screen, new_ui.toast.key, commands), (Screen.SETUP_DONE, 'toast.unreachable', ()))


class WifiListTest(unittest.TestCase):
    def test_opening_the_list_starts_a_scan_and_forgets_the_old_one(self):
        ui = UiState(screen=Screen.NETWORK, back_stack=(Screen.SETTINGS,), wifi_networks=(SECURED,),
                     has_scanned_wifi=True, scroll_offsets={'wifi': 50, 'other': 5})
        new_ui, commands = do(ui, ActionKind.OPEN_SCREEN, Screen.WIFI, READY_DATA)
        self.assertEqual((new_ui.screen, new_ui.wifi_networks, new_ui.has_scanned_wifi, new_ui.busy,
                          dict(new_ui.scroll_offsets), commands),
                         (Screen.WIFI, (), False, Busy.SCANNING, {'other': 5}, (Command(CommandKind.SCAN_WIFI),)))

    def test_opening_the_list_without_the_helper_says_so_and_scans_nothing(self):
        ui = UiState(screen=Screen.NETWORK)
        new_ui, commands = do(ui, ActionKind.OPEN_SCREEN, Screen.WIFI, make_data())
        self.assertEqual((new_ui.screen, new_ui.busy, new_ui.toast.key, commands),
                         (Screen.WIFI, None, 'toast.helperDown', ()))

    def test_settings_opens_network_and_clock_and_nothing_else_opens_them(self):
        for page in (Screen.NETWORK, Screen.CLOCK):
            new_ui, _ = do(UiState(screen=Screen.SETTINGS), ActionKind.OPEN_SCREEN, page, READY_DATA)
            self.assertEqual((new_ui.screen, new_ui.back_stack), (page, (Screen.SETTINGS,)))
        for screen in (Screen.HOME, Screen.NETWORK, Screen.ZONES):
            ui = UiState(screen=screen)
            self.assertIs(do(ui, ActionKind.OPEN_SCREEN, Screen.CLOCK, READY_DATA)[0], ui)
        ui = UiState(screen=Screen.SETTINGS)
        self.assertIs(do(ui, ActionKind.OPEN_SCREEN, Screen.WIFI, READY_DATA)[0], ui)

    def test_rescan_asks_the_helper_and_waits(self):
        new_ui, commands = do(wifi_ui(), ActionKind.SCAN_WIFI, data=READY_DATA)
        self.assertEqual((new_ui.busy, commands), (Busy.SCANNING, (Command(CommandKind.SCAN_WIFI),)))

    def test_a_protected_network_opens_a_hidden_empty_keyboard(self):
        new_ui, commands = do(wifi_ui(), ActionKind.PICK_WIFI, 'Home', READY_DATA)
        self.assertEqual((new_ui.wifi_ssid, new_ui.keyboard, commands),
                         ('Home', Keyboard(KeyboardPurpose.WIFI_PASSPHRASE, '', is_text_shown=False), ()))

    def test_an_open_network_connects_at_once(self):
        new_ui, commands = do(wifi_ui(), ActionKind.PICK_WIFI, 'Cafe', READY_DATA)
        self.assertEqual((new_ui.wifi_ssid, new_ui.busy, new_ui.keyboard), ('Cafe', Busy.CONNECTING, None))
        self.assertEqual(commands, (Command(CommandKind.CONNECT_WIFI, ssid='Cafe', passphrase=None),))

    def test_an_unknown_or_badly_typed_ssid_is_ignored(self):
        ui = wifi_ui()
        for value in ('Nowhere', None, 5, True, ('Home',)):
            self.assertEqual(do(ui, ActionKind.PICK_WIFI, value, READY_DATA), (ui, ()))

    def test_forget_needs_a_confirmation_before_the_helper_is_asked(self):
        ui = UiState(screen=Screen.NETWORK)
        asked, commands = do(ui, ActionKind.ASK_FORGET_WIFI, data=CONNECTED_DATA)
        self.assertEqual((asked.confirm_forget_wifi, commands), (True, ()))
        confirmed, commands = do(asked, ActionKind.CONFIRM_FORGET_WIFI, data=CONNECTED_DATA)
        self.assertEqual((confirmed.confirm_forget_wifi, commands), (False, (Command(CommandKind.FORGET_WIFI),)))
        cancelled, commands = do(asked, ActionKind.CANCEL_FORGET_WIFI, data=CONNECTED_DATA)
        self.assertEqual((cancelled, commands), (ui, ()))

    def test_the_confirmation_is_asked_only_on_the_network_page_with_a_connection(self):
        for ui, data in ((wifi_ui(), CONNECTED_DATA), (UiState(screen=Screen.NETWORK), READY_DATA),
                         (UiState(screen=Screen.NETWORK), make_data())):
            self.assertEqual(do(ui, ActionKind.ASK_FORGET_WIFI, data=data), (ui, ()))

    def test_confirming_without_a_question_does_nothing(self):
        ui = UiState(screen=Screen.NETWORK)
        self.assertEqual(do(ui, ActionKind.CONFIRM_FORGET_WIFI, data=CONNECTED_DATA), (ui, ()))

    def test_the_forget_confirmation_is_modal(self):
        ui = UiState(screen=Screen.NETWORK, confirm_forget_wifi=True)
        for kind, value in ((ActionKind.OPEN_SCREEN, Screen.WIFI), (ActionKind.BACK, None),
                            (ActionKind.OPEN_TOP_SCREEN, Screen.HOME), (ActionKind.ASK_FORGET_WIFI, None)):
            self.assertEqual(do(ui, kind, value, CONNECTED_DATA), (ui, ()))
        self.assertEqual(press_key(ui, Key.HOME, CONNECTED_DATA, NOW), (ui, ()))

    def test_the_back_key_cancels_the_forget_confirmation(self):
        ui = UiState(screen=Screen.NETWORK, back_stack=(Screen.SETTINGS,), confirm_forget_wifi=True)
        new_ui, commands = press_key(ui, Key.BACK, CONNECTED_DATA, NOW)
        self.assertEqual((new_ui.screen, new_ui.confirm_forget_wifi, commands), (Screen.NETWORK, False, ()))

    def test_a_stranded_forget_confirmation_is_cleared_by_the_tick(self):
        ui = UiState(screen=Screen.NETWORK, confirm_forget_wifi=True)
        self.assertIs(tick(ui, CONNECTED_DATA, NOW), ui)
        for data in (dataclasses.replace(CONNECTED_DATA, reachable=False), READY_DATA,
                     dataclasses.replace(CONNECTED_DATA, wifi=None)):
            self.assertFalse(tick(ui, data, NOW).confirm_forget_wifi)

    def test_the_forget_confirmation_is_refused_while_the_device_does_not_answer(self):
        ui = UiState(screen=Screen.NETWORK, confirm_forget_wifi=True)
        new_ui, commands = do(ui, ActionKind.CONFIRM_FORGET_WIFI, data=dataclasses.replace(CONNECTED_DATA, reachable=False))
        self.assertEqual((new_ui.toast.key, commands), ('toast.unreachable', ()))

    def test_every_wifi_action_is_ignored_on_the_wrong_screen(self):
        settings = dataclasses.replace(wifi_ui(), screen=Screen.SETTINGS)
        for kind, value in ((ActionKind.SCAN_WIFI, None), (ActionKind.PICK_WIFI, 'Home'), (ActionKind.SKIP_WIFI, None)):
            self.assertEqual(do(settings, kind, value, SETUP_DATA), (settings, ()))
        asking = (ActionKind.ASK_FORGET_WIFI, ActionKind.CONFIRM_FORGET_WIFI)
        for kind in asking:
            self.assertEqual(do(wifi_ui(), kind, data=CONNECTED_DATA), (wifi_ui(), ()))

    def test_wifi_actions_are_refused_while_the_device_does_not_answer(self):
        new_ui, commands = do(wifi_ui(), ActionKind.SCAN_WIFI, data=make_data(reachable=False))
        self.assertEqual((new_ui.toast.key, new_ui.busy, commands), ('toast.unreachable', None, ()))


class PassphraseKeyboardTest(unittest.TestCase):
    def test_the_limit_is_63_and_other_keyboards_keep_theirs(self):
        ui = type_text(passphrase_ui(), 'a' * (MAX_PASSPHRASE_LENGTH + 5), READY_DATA)
        self.assertEqual(len(ui.keyboard.text), MAX_PASSPHRASE_LENGTH)
        ui = type_text(zone_keyboard(), 'a' * 50)
        self.assertEqual(len(ui.keyboard.text), MAX_KEYBOARD_TEXT_LENGTH)

    def test_the_eye_toggles_the_text_and_only_for_a_passphrase(self):
        shown, _ = do(passphrase_ui('x'), ActionKind.KEY_SHOW_TEXT, data=READY_DATA)
        self.assertTrue(shown.keyboard.is_text_shown)
        hidden, _ = do(shown, ActionKind.KEY_SHOW_TEXT, data=READY_DATA)
        self.assertFalse(hidden.keyboard.is_text_shown)
        other = zone_keyboard('x')
        self.assertIs(do(other, ActionKind.KEY_SHOW_TEXT)[0], other)
        list_ui = wifi_ui()
        self.assertIs(do(list_ui, ActionKind.KEY_SHOW_TEXT, data=READY_DATA)[0], list_ui)

    def test_ok_connects_with_the_text_as_typed_including_spaces(self):
        text = ' ' + PASSPHRASE + ' '
        new_ui, commands = do(passphrase_ui(text), ActionKind.KEY_OK, data=READY_DATA)
        self.assertEqual((new_ui.keyboard, new_ui.busy), (None, Busy.CONNECTING))
        self.assertEqual(commands, (Command(CommandKind.CONNECT_WIFI, ssid='Home', passphrase=text),))

    def test_the_passphrase_is_never_kept_in_the_ui_state(self):
        new_ui, commands = do(passphrase_ui(PASSPHRASE), ActionKind.KEY_OK, data=READY_DATA)
        self.assertIsNone(new_ui.unsaved_keyboard)
        self.assertNotIn(PASSPHRASE, repr(new_ui))
        self.assertNotIn(PASSPHRASE, repr(commands))
        failed = after_command_failure(new_ui, 'x', NOW, FailureKind.WRONG_PASSPHRASE, commands[0])
        self.assertNotIn(PASSPHRASE, repr(failed))
        self.assertIsNone(after_commands_sent(new_ui).unsaved_keyboard)

    def test_too_short_keeps_the_keyboard_and_says_so(self):
        ui = passphrase_ui('1234567')
        new_ui, commands = do(ui, ActionKind.KEY_OK, data=READY_DATA)
        self.assertEqual((new_ui.keyboard, new_ui.toast.key, new_ui.busy, commands),
                         (ui.keyboard, 'wifi.short', None, ()))

    def test_non_ascii_or_non_printable_text_keeps_the_keyboard_and_says_so(self):
        for text in ('passwórd1', 'password\x00', 'pass\tword1'):
            with self.subTest(text=text):
                new_ui, commands = do(passphrase_ui(text), ActionKind.KEY_OK, data=READY_DATA)
                self.assertEqual((new_ui.keyboard.text, new_ui.toast.key, commands), (text, 'wifi.ascii', ()))

    def test_ok_while_the_device_does_not_answer_keeps_the_typing(self):
        new_ui, commands = do(passphrase_ui(PASSPHRASE), ActionKind.KEY_OK, data=make_data(reachable=False))
        self.assertEqual((new_ui.keyboard.text, new_ui.toast.key, commands), (PASSPHRASE, 'toast.unreachable', ()))

    def test_cancel_and_back_return_to_the_list(self):
        for new_ui in (do(passphrase_ui('abc'), ActionKind.KEY_CANCEL, data=READY_DATA)[0],
                       press_key(passphrase_ui('abc'), Key.BACK, READY_DATA, NOW)[0]):
            self.assertEqual((new_ui.keyboard, new_ui.screen), (None, Screen.WIFI))

    def test_the_keyboard_survives_a_tick(self):
        ui = passphrase_ui('abc')
        self.assertIs(tick(ui, READY_DATA, NOW), ui)


class BusyAndResultTest(unittest.TestCase):
    CONNECT = Command(CommandKind.CONNECT_WIFI, ssid='Home', passphrase=PASSPHRASE)

    def test_busy_blocks_every_action_and_bezel_key(self):
        ui = wifi_ui(busy=Busy.SCANNING)
        for kind in ActionKind:
            with self.subTest(kind=kind):
                self.assertEqual(act(ui, Action(kind, 'Home'), READY_DATA, NOW), (ui, ()))
        for key in Key:
            self.assertEqual(press_key(ui, key, READY_DATA, NOW), (ui, ()))

    def test_tick_leaves_busy_alone(self):
        ui = wifi_ui(busy=Busy.CONNECTING)
        self.assertIs(tick(ui, READY_DATA, NOW), ui)

    def test_scan_result_fills_the_list_and_ends_busy(self):
        ui = dataclasses.replace(wifi_ui(busy=Busy.SCANNING), wifi_networks=(), has_scanned_wifi=False)
        new_ui = after_command(ui, Command(CommandKind.SCAN_WIFI), [SECURED, OPEN], READY_DATA, NOW)
        self.assertEqual((new_ui.wifi_networks, new_ui.has_scanned_wifi, new_ui.busy), ((SECURED, OPEN), True, None))

    def test_connect_in_settings_returns_to_the_network_page(self):
        ui = wifi_ui(busy=Busy.CONNECTING, wifi_ssid='Home')
        new_ui = after_command(ui, self.CONNECT, None, READY_DATA, NOW)
        self.assertEqual((new_ui.screen, new_ui.back_stack, new_ui.busy), (Screen.NETWORK, (Screen.SETTINGS,), None))
        self.assertEqual(new_ui.toast, Toast('wifi.ok', (('ssid', 'Home'),), NOW + theme.TOAST_SECONDS))

    def test_connect_without_the_network_page_below_still_lands_on_it(self):
        ui = UiState(screen=Screen.WIFI, busy=Busy.CONNECTING)
        new_ui = after_command(ui, self.CONNECT, None, READY_DATA, NOW)
        self.assertEqual((new_ui.screen, new_ui.back_stack), (Screen.NETWORK, ()))

    def test_forget_clears_the_ssid_and_other_commands_change_nothing(self):
        ui = UiState(screen=Screen.NETWORK, wifi_ssid='Home')
        self.assertEqual(after_command(ui, Command(CommandKind.FORGET_WIFI), None, READY_DATA, NOW).wifi_ssid, '')
        for command in (Command(CommandKind.SET_CLOCK, epoch_seconds=5), Command(CommandKind.STOP),
                        Command(CommandKind.SAVE_SETTINGS, settings=(('language', 'sk'),))):
            self.assertIs(after_command(ui, command, None, READY_DATA, NOW), ui)

    def test_each_failure_kind_has_its_toast_and_clears_busy(self):
        expected = {FailureKind.WRONG_PASSPHRASE: 'wifi.wrong', FailureKind.NETWORK_NOT_FOUND: 'wifi.gone',
                    FailureKind.HELPER_TIMEOUT: 'wifi.timeout', FailureKind.CLOCK_SYNCHRONISED: 'clock.synced',
                    FailureKind.HELPER_UNAVAILABLE: 'toast.helperDown'}
        for kind, key in expected.items():
            with self.subTest(kind=kind):
                failed = after_command_failure(wifi_ui(busy=Busy.CONNECTING), 'x', NOW, kind, self.CONNECT)
                self.assertEqual((failed.toast.key, failed.busy), (key, None))

    def test_a_failed_wifi_attempt_is_shown_longer_than_other_failures(self):
        for kind, key in ((FailureKind.WRONG_PASSPHRASE, 'wifi.wrong'), (FailureKind.HELPER_TIMEOUT, 'wifi.timeout'),
                          (FailureKind.NETWORK_NOT_FOUND, 'wifi.gone')):
            failed = after_command_failure(wifi_ui(busy=Busy.CONNECTING), 'x', NOW, kind, self.CONNECT)
            self.assertEqual(failed.toast, Toast(key, (), NOW + theme.TOAST_WITH_UNDO_SECONDS))
        failed = after_command_failure(wifi_ui(busy=Busy.CONNECTING), 'x', NOW, FailureKind.HELPER_UNAVAILABLE)
        self.assertEqual(failed.toast.expires_at, NOW + theme.TOAST_SECONDS)

    def test_a_wrong_or_timed_out_passphrase_reopens_an_empty_hidden_keyboard(self):
        for kind in (FailureKind.WRONG_PASSPHRASE, FailureKind.HELPER_TIMEOUT):
            failed = after_command_failure(wifi_ui(busy=Busy.CONNECTING, wifi_ssid='Home'), 'x', NOW, kind,
                                           self.CONNECT)
            self.assertEqual((failed.keyboard, failed.wifi_ssid, failed.unsaved_keyboard),
                             (Keyboard(KeyboardPurpose.WIFI_PASSPHRASE, '', is_text_shown=False), 'Home', None))

    def test_other_failures_do_not_reopen_the_keyboard(self):
        ui = wifi_ui(busy=Busy.CONNECTING, wifi_ssid='Home')
        self.assertIsNone(after_command_failure(ui, 'x', NOW, FailureKind.NETWORK_NOT_FOUND, self.CONNECT).keyboard)
        self.assertIsNone(after_command_failure(ui, 'x', NOW, FailureKind.WRONG_PASSPHRASE).keyboard)
        scan = Command(CommandKind.SCAN_WIFI)
        self.assertIsNone(after_command_failure(ui, 'x', NOW, FailureKind.HELPER_TIMEOUT, scan).keyboard)
        open_network = Command(CommandKind.CONNECT_WIFI, ssid='Cafe')
        self.assertIsNone(after_command_failure(ui, 'x', NOW, FailureKind.HELPER_TIMEOUT, open_network).keyboard)

    def test_clear_busy_is_the_safety_net_and_keeps_identity(self):
        busy = wifi_ui(busy=Busy.SCANNING)
        self.assertIsNone(clear_busy(busy).busy)
        idle = wifi_ui()
        self.assertIs(clear_busy(idle), idle)


class ClockTest(unittest.TestCase):
    def setUp(self):
        self.ui = UiState(screen=Screen.CLOCK, back_stack=(Screen.SETTINGS,))

    def data_at(self, *fields, synchronised=False):
        now = datetime(*fields, tzinfo=BRATISLAVA) if fields else None
        return dataclasses.replace(READY_DATA, now=now, is_clock_synchronised=synchronised)

    def set_clock_to(self, kind, step, *start):
        """The local wall-clock time the command sets; the UI must not change."""
        new_ui, commands = do(self.ui, kind, step, self.data_at(*start))
        self.assertIs(new_ui, self.ui)
        self.assertEqual([command.kind for command in commands], [CommandKind.SET_CLOCK])
        return datetime.fromtimestamp(commands[0].epoch_seconds, BRATISLAVA).replace(tzinfo=None)

    def test_each_field_rolls_over_the_calendar(self):
        hour, minute, day, month, year = (ActionKind.CHANGE_CLOCK_HOUR, ActionKind.CHANGE_CLOCK_MINUTE,
                                          ActionKind.CHANGE_CLOCK_DAY, ActionKind.CHANGE_CLOCK_MONTH,
                                          ActionKind.CHANGE_CLOCK_YEAR)
        cases = [
            (minute, 1, (2027, 3, 4, 10, 59, 30), (2027, 3, 4, 11, 0)),
            (minute, -1, (2027, 3, 4, 10, 0, 30), (2027, 3, 4, 9, 59)),
            (hour, 1, (2027, 3, 4, 23, 15, 30), (2027, 3, 5, 0, 15)),
            (hour, -1, (2027, 3, 1, 0, 15, 30), (2027, 2, 28, 23, 15)),
            (day, 1, (2027, 1, 31, 8, 5), (2027, 2, 1, 8, 5)),
            (day, -1, (2027, 3, 1, 8, 5), (2027, 2, 28, 8, 5)),
            (month, 1, (2027, 12, 15, 8, 5), (2028, 1, 15, 8, 5)),
            (month, -1, (2027, 1, 15, 8, 5), (2026, 12, 15, 8, 5)),
            (month, 1, (2027, 1, 31, 8, 5), (2027, 2, 28, 8, 5)),
            (year, 1, (2028, 2, 29, 8, 5), (2029, 2, 28, 8, 5)),
            (year, -1, (2028, 2, 29, 8, 5), (2027, 2, 28, 8, 5)),
        ]
        for kind, step, start, expected in cases:
            with self.subTest(kind=kind, step=step, start=start):
                self.assertEqual(self.set_clock_to(kind, step, *start), datetime(*expected))

    def test_the_year_stays_within_2026_and_2099(self):
        year, month, day = ActionKind.CHANGE_CLOCK_YEAR, ActionKind.CHANGE_CLOCK_MONTH, ActionKind.CHANGE_CLOCK_DAY
        cases = [(year, -1, (2026, 6, 1, 8, 0)), (year, 1, (2099, 6, 1, 8, 0)),
                 (month, -1, (2026, 1, 5, 8, 0)), (month, 1, (2099, 12, 5, 8, 0)),
                 (day, 1, (2099, 12, 31, 8, 0)), (day, -1, (2026, 1, 1, 8, 0))]
        for kind, step, start in cases:
            with self.subTest(kind=kind, start=start):
                self.assertEqual(do(self.ui, kind, step, self.data_at(*start)), (self.ui, ()))
        self.assertEqual(self.set_clock_to(year, 1, 2098, 6, 1, 8, 0), datetime(2099, 6, 1, 8, 0))
        self.assertEqual(self.set_clock_to(year, -1, 2027, 6, 1, 8, 0), datetime(2026, 6, 1, 8, 0))

    def test_hours_across_a_daylight_saving_change_use_the_wall_clock(self):
        # Europe/Bratislava springs forward on 2027-03-28 at 02:00 and falls back on 2027-10-31 at 03:00; each
        # expected instant is what the wall-clock time means with fold=0.
        for start, expected in (((2027, 3, 28, 1, 30), datetime(2027, 3, 28, 2, 30)),
                                ((2027, 10, 31, 1, 30), datetime(2027, 10, 31, 2, 30))):
            with self.subTest(start=start):
                _, commands = do(self.ui, ActionKind.CHANGE_CLOCK_HOUR, 1, self.data_at(*start))
                self.assertEqual(commands[0].epoch_seconds,
                                 int(expected.replace(tzinfo=BRATISLAVA, fold=0).timestamp()))

    def test_seconds_are_set_to_zero(self):
        _, commands = do(self.ui, ActionKind.CHANGE_CLOCK_MINUTE, 1, self.data_at(2027, 3, 4, 10, 20, 45))
        self.assertEqual(commands[0].epoch_seconds % 60, 0)

    def test_a_synchronised_clock_is_refused_with_a_toast(self):
        data = self.data_at(2027, 3, 4, 10, 20, synchronised=True)
        new_ui, commands = do(self.ui, ActionKind.CHANGE_CLOCK_HOUR, 1, data)
        self.assertEqual((new_ui.toast.key, commands), ('clock.synced', ()))

    def test_bad_values_a_missing_time_and_other_screens_are_ignored(self):
        data = self.data_at(2027, 3, 4, 10, 20)
        for value in (0, 2, True, None, '1'):
            self.assertEqual(do(self.ui, ActionKind.CHANGE_CLOCK_HOUR, value, data), (self.ui, ()))
        self.assertEqual(do(self.ui, ActionKind.CHANGE_CLOCK_HOUR, 1, self.data_at()), (self.ui, ()))
        other = UiState(screen=Screen.NETWORK)
        self.assertEqual(do(other, ActionKind.CHANGE_CLOCK_HOUR, 1, data), (other, ()))

    def test_the_clock_is_not_set_while_the_device_does_not_answer(self):
        data = dataclasses.replace(self.data_at(2027, 3, 4, 10, 20), reachable=False)
        new_ui, commands = do(self.ui, ActionKind.CHANGE_CLOCK_HOUR, 1, data)
        self.assertEqual((new_ui.toast.key, commands), ('toast.unreachable', ()))


class NetworkToastTranslationTest(unittest.TestCase):
    def test_every_new_toast_key_exists_everywhere_with_the_same_placeholders(self):
        toasts = [
            do(UiState(screen=Screen.NETWORK), ActionKind.OPEN_SCREEN, Screen.WIFI, make_data())[0].toast,
            do(passphrase_ui('1234567'), ActionKind.KEY_OK, data=READY_DATA)[0].toast,
            do(passphrase_ui('passwórd1'), ActionKind.KEY_OK, data=READY_DATA)[0].toast,
            do(UiState(screen=Screen.CLOCK), ActionKind.CHANGE_CLOCK_HOUR, 1,
               dataclasses.replace(READY_DATA, is_clock_synchronised=True))[0].toast,
            after_command(wifi_ui(), Command(CommandKind.CONNECT_WIFI, ssid='Home'), None, READY_DATA, NOW).toast,
            *(after_command_failure(UiState(), 'x', NOW, kind).toast for kind in FailureKind),
        ]
        self.assertTrue({'wifi.short', 'wifi.ascii', 'wifi.ok', 'wifi.gone', 'wifi.timeout', 'wifi.wrong',
                         'clock.synced', 'toast.helperDown'} <= {toast.key for toast in toasts})
        catalogs = load_catalogs()
        for toast in toasts:
            given = {name for name, _ in toast.values}
            for language in ('en', 'sk', 'cs'):
                with self.subTest(key=toast.key, language=language):
                    self.assertEqual(placeholder_names(catalogs[language][toast.key]), given)


# Home Assistant

FINGERPRINT = 'cd' * 32
OTHER_FINGERPRINT = 'ef' * 32
STORED = MqttSettings(True, True, 'mqtts://homeassistant.local:8883', 'garden', True, True, FINGERPRINT)
HELPER_UP = dataclasses.replace(make_data(), home_assistant=LinkStatus(LinkState.CONNECTED))


def link_data(state, offered=None, broker_url='mqtts://homeassistant.local:8883'):
    return dataclasses.replace(make_data(), home_assistant=LinkStatus(state, broker_url, offered))


def ha_ui(stored=STORED, **draft_changes) -> UiState:
    from hosepipe.display.home_assistant_draft import draft_from
    draft = dataclasses.replace(draft_from(stored), **draft_changes)
    return UiState(screen=Screen.HOME_ASSISTANT, back_stack=(Screen.SETTINGS,), home_assistant_stored=stored,
                   home_assistant=draft)


class HomeAssistantOpenTest(unittest.TestCase):
    def test_opening_asks_the_helper_for_the_stored_settings(self):
        ui, commands = do(UiState(screen=Screen.SETTINGS), ActionKind.OPEN_SCREEN, Screen.HOME_ASSISTANT, HELPER_UP)
        self.assertEqual((ui.screen, ui.back_stack, ui.home_assistant, commands),
                         (Screen.HOME_ASSISTANT, (Screen.SETTINGS,), None, (Command(CommandKind.LOAD_HOME_ASSISTANT),)))

    def test_it_opens_from_settings_only(self):
        ui, commands = do(UiState(screen=Screen.NETWORK), ActionKind.OPEN_SCREEN, Screen.HOME_ASSISTANT, HELPER_UP)
        self.assertEqual((ui.screen, commands), (Screen.NETWORK, ()))

    def test_a_helper_that_does_not_answer_opens_the_page_with_a_toast_and_no_command(self):
        ui, commands = do(UiState(screen=Screen.SETTINGS), ActionKind.OPEN_SCREEN, Screen.HOME_ASSISTANT, make_data())
        self.assertEqual((ui.screen, ui.toast.key, commands), (Screen.HOME_ASSISTANT, 'ha.down', ()))

    def test_the_settings_become_the_draft(self):
        opened, _ = do(UiState(screen=Screen.SETTINGS), ActionKind.OPEN_SCREEN, Screen.HOME_ASSISTANT, HELPER_UP)
        loaded = after_command(opened, Command(CommandKind.LOAD_HOME_ASSISTANT), STORED, HELPER_UP, NOW)
        self.assertEqual(loaded.home_assistant_stored, STORED)
        self.assertEqual(loaded.home_assistant, HomeAssistantDraft(True, 'mqtts://homeassistant.local:8883',
                                                                   'garden', None, True))

    def test_nothing_stored_starts_with_the_switch_on_and_an_empty_address(self):
        empty = MqttSettings(False, False, None, '', False, False, None)
        loaded = after_command(UiState(screen=Screen.HOME_ASSISTANT), Command(CommandKind.LOAD_HOME_ASSISTANT),
                               empty, HELPER_UP, NOW)
        self.assertEqual(loaded.home_assistant, HomeAssistantDraft(True, '', '', None, False))

    def test_a_failed_load_leaves_no_draft_and_says_why(self):
        ui = after_command_failure(UiState(screen=Screen.HOME_ASSISTANT), 'x', NOW, FailureKind.HELPER_UNAVAILABLE,
                                   Command(CommandKind.LOAD_HOME_ASSISTANT))
        self.assertEqual((ui.home_assistant, ui.toast.key), (None, 'toast.helperDown'))

    def test_leaving_the_page_forgets_the_draft_and_its_password(self):
        ui = ha_ui(password='secret')
        self.assertIsNotNone(tick(ui, HELPER_UP, NOW).home_assistant)
        left = tick(dataclasses.replace(ui, screen=Screen.SETTINGS, back_stack=()), HELPER_UP, NOW)
        self.assertEqual((left.home_assistant, left.home_assistant_stored), (None, None))

    def test_the_draft_stays_while_help_lies_over_the_page(self):
        ui = dataclasses.replace(ha_ui(), screen=Screen.HELP, back_stack=(Screen.HOME_ASSISTANT,))
        self.assertIsNotNone(tick(ui, HELPER_UP, NOW).home_assistant)

    def test_the_repr_of_a_draft_and_of_a_save_never_shows_the_password(self):
        self.assertNotIn('topsecret', repr(HomeAssistantDraft(password='topsecret')))
        self.assertNotIn('topsecret', repr(MqttSave(True, 'mqtts://b:1', 'u', 'topsecret', False, None)))


class HomeAssistantEditTest(unittest.TestCase):
    def test_each_field_opens_the_keyboard_with_its_text(self):
        ui = ha_ui()
        for kind, purpose, text in (
                (ActionKind.EDIT_HOME_ASSISTANT_URL, KeyboardPurpose.HOME_ASSISTANT_URL, STORED.broker_url),
                (ActionKind.EDIT_HOME_ASSISTANT_USERNAME, KeyboardPurpose.HOME_ASSISTANT_USERNAME, 'garden')):
            with self.subTest(kind):
                new_ui, commands = do(ui, kind, data=HELPER_UP)
                self.assertEqual((new_ui.keyboard, commands), (Keyboard(purpose, text), ()))

    def test_the_password_keyboard_starts_hidden_and_empty_for_a_stored_password(self):
        new_ui, _ = do(ha_ui(), ActionKind.EDIT_HOME_ASSISTANT_PASSWORD, data=HELPER_UP)
        self.assertEqual(new_ui.keyboard, Keyboard(KeyboardPurpose.HOME_ASSISTANT_PASSWORD, '', is_text_shown=False))

    def test_ok_on_an_empty_password_field_keeps_the_stored_password(self):
        opened, _ = do(ha_ui(), ActionKind.EDIT_HOME_ASSISTANT_PASSWORD, data=HELPER_UP)
        new_ui, commands = do(opened, ActionKind.KEY_OK, data=HELPER_UP)
        self.assertEqual((new_ui.keyboard, new_ui.home_assistant.password, commands), (None, None, ()))

    def test_the_eye_works_for_the_password(self):
        opened, _ = do(ha_ui(), ActionKind.EDIT_HOME_ASSISTANT_PASSWORD, data=HELPER_UP)
        shown, _ = do(opened, ActionKind.KEY_SHOW_TEXT, data=HELPER_UP)
        self.assertTrue(shown.keyboard.is_text_shown)

    def test_without_a_draft_nothing_opens(self):
        for kind in (ActionKind.EDIT_HOME_ASSISTANT_URL, ActionKind.TOGGLE_HOME_ASSISTANT,
                     ActionKind.TOGGLE_PIN_CERTIFICATE):
            ui = UiState(screen=Screen.HOME_ASSISTANT)
            self.assertEqual(do(ui, kind, data=HELPER_UP), (ui, ()))

    def test_ok_stores_the_typed_text_in_the_draft_without_stripping_a_password(self):
        for purpose, field_name in ((KeyboardPurpose.HOME_ASSISTANT_URL, 'broker_url'),
                                    (KeyboardPurpose.HOME_ASSISTANT_USERNAME, 'username'),
                                    (KeyboardPurpose.HOME_ASSISTANT_PASSWORD, 'password')):
            with self.subTest(purpose):
                ui = dataclasses.replace(ha_ui(), keyboard=Keyboard(purpose, ' typed '))
                new_ui, commands = do(ui, ActionKind.KEY_OK, data=HELPER_UP)
                self.assertEqual((new_ui.keyboard, getattr(new_ui.home_assistant, field_name), commands),
                                 (None, ' typed ', ()))

    def test_ok_works_while_the_daemon_does_not_answer_because_nothing_is_sent(self):
        ui = dataclasses.replace(ha_ui(), keyboard=Keyboard(KeyboardPurpose.HOME_ASSISTANT_URL, 'mqtt://a'))
        new_ui, _ = do(ui, ActionKind.KEY_OK, data=make_data(reachable=False))
        self.assertEqual(new_ui.home_assistant.broker_url, 'mqtt://a')

    def test_cancel_leaves_the_draft_as_it_was(self):
        ui = dataclasses.replace(ha_ui(), keyboard=Keyboard(KeyboardPurpose.HOME_ASSISTANT_URL, 'mqtt://a'))
        new_ui, _ = do(ui, ActionKind.KEY_CANCEL, data=HELPER_UP)
        self.assertEqual((new_ui.keyboard, new_ui.home_assistant), (None, ha_ui().home_assistant))

    def test_the_address_takes_more_than_the_usual_name_length(self):
        text = 'mqtts://' + 'a' * (MAX_KEYBOARD_TEXT_LENGTH + 10)
        ui = dataclasses.replace(ha_ui(), keyboard=Keyboard(KeyboardPurpose.HOME_ASSISTANT_URL, text))
        new_ui, _ = do(ui, ActionKind.KEY_CHARACTER, 'x', HELPER_UP)
        self.assertEqual(len(new_ui.keyboard.text), len(text) + 1)

    def test_the_switches_toggle_the_draft(self):
        ui, commands = do(ha_ui(), ActionKind.TOGGLE_HOME_ASSISTANT, data=HELPER_UP)
        self.assertEqual((ui.home_assistant.enabled, commands), (False, ()))
        ui, commands = do(ui, ActionKind.TOGGLE_PIN_CERTIFICATE, data=HELPER_UP)
        self.assertEqual((ui.home_assistant.pin_certificate, commands), (False, ()))

    def test_the_page_actions_do_nothing_on_other_screens(self):
        ui = dataclasses.replace(ha_ui(), screen=Screen.SETTINGS)
        for kind in (ActionKind.TOGGLE_HOME_ASSISTANT, ActionKind.SAVE_HOME_ASSISTANT,
                     ActionKind.EDIT_HOME_ASSISTANT_URL, ActionKind.TRUST_CERTIFICATE):
            self.assertEqual(do(ui, kind, FINGERPRINT, HELPER_UP), (ui, ()))


class HomeAssistantSaveTest(unittest.TestCase):
    def save(self, ui, data=HELPER_UP):
        return do(ui, ActionKind.SAVE_HOME_ASSISTANT, data=data)

    def test_an_untouched_password_is_sent_as_none_and_the_confirmed_fingerprint_is_kept(self):
        ui, commands = self.save(ha_ui())
        self.assertEqual(commands, (Command(CommandKind.SAVE_HOME_ASSISTANT, mqtt=MqttSave(
            True, 'mqtts://homeassistant.local:8883', 'garden', None, True, FINGERPRINT)),))
        self.assertEqual(ui.toast.key, 'ha.saved')

    def test_a_typed_password_and_an_emptied_one_are_sent_as_they_are(self):
        _, commands = self.save(ha_ui(password='new'))
        self.assertEqual(commands[0].mqtt.password, 'new')
        _, commands = self.save(ha_ui(password=''))
        self.assertEqual(commands[0].mqtt.password, '')

    def test_the_address_is_sent_in_its_full_form(self):
        _, commands = self.save(ha_ui(broker_url='  MQTTS://Broker.Local '))
        self.assertEqual(commands[0].mqtt.broker_url, 'mqtts://broker.local:8883')

    def test_another_broker_does_not_inherit_the_confirmed_fingerprint(self):
        _, commands = self.save(ha_ui(broker_url='mqtts://other.local:8883'))
        self.assertEqual((commands[0].mqtt.pin_certificate, commands[0].mqtt.certificate_fingerprint), (True, None))

    def test_without_pinning_there_is_no_fingerprint(self):
        _, commands = self.save(ha_ui(pin_certificate=False))
        self.assertEqual((commands[0].mqtt.pin_certificate, commands[0].mqtt.certificate_fingerprint), (False, None))

    def test_a_plain_address_never_pins_and_warns_about_the_password(self):
        ui, commands = self.save(ha_ui(broker_url='mqtt://192.168.1.5'))
        self.assertEqual((commands[0].mqtt.broker_url, commands[0].mqtt.pin_certificate,
                          commands[0].mqtt.certificate_fingerprint), ('mqtt://192.168.1.5:1883', False, None))
        self.assertEqual(ui.toast.key, 'ha.savedPlain')

    def test_a_bad_address_is_refused_with_a_toast_and_no_command(self):
        for text in ('', 'homeassistant.local', 'http://x', 'mqtts://'):
            with self.subTest(text):
                ui, commands = self.save(ha_ui(broker_url=text))
                self.assertEqual((ui.toast.key, commands), ('ha.badUrl', ()))

    def test_without_the_daemon_it_is_refused_like_the_other_commands(self):
        ui, commands = self.save(ha_ui(), make_data(reachable=False))
        self.assertEqual((ui.toast.key, commands), ('toast.unreachable', ()))

    def test_a_busy_screen_takes_no_save(self):
        ui = dataclasses.replace(ha_ui(), busy=Busy.CONNECTING)
        self.assertEqual(self.save(ui), (ui, ()))

    def test_after_the_save_the_draft_is_the_stored_state_and_the_typed_password_is_gone(self):
        ui = ha_ui(password='new', username='me')
        _, commands = self.save(ui)
        saved = after_command(ui, commands[0], None, HELPER_UP, NOW)
        self.assertEqual((saved.home_assistant.password, saved.home_assistant.username, saved.home_assistant_stored.has_password,
                          saved.home_assistant_stored.username), (None, 'me', True, 'me'))

    def test_a_refused_save_keeps_the_draft_and_says_why(self):
        ui = ha_ui(password='new')
        failed = after_command_failure(ui, 'bad', NOW, FailureKind.REFUSED, Command(CommandKind.SAVE_HOME_ASSISTANT))
        self.assertEqual((failed.home_assistant, failed.toast.key), (ui.home_assistant, 'toast.failed'))


class HomeAssistantTrustTest(unittest.TestCase):
    def trust(self, state=LinkState.CERTIFICATE_UNCONFIRMED, offered=FINGERPRINT, value=FINGERPRINT, stored=STORED,
              **draft_changes):
        return do(ha_ui(stored, **draft_changes), ActionKind.TRUST_CERTIFICATE, value, link_data(state, offered))

    def test_it_saves_the_stored_settings_with_the_offered_fingerprint_and_no_password(self):
        for state in (LinkState.CERTIFICATE_UNCONFIRMED, LinkState.CERTIFICATE_CHANGED):
            with self.subTest(state):
                ui, commands = self.trust(state, OTHER_FINGERPRINT, OTHER_FINGERPRINT)
                self.assertEqual(commands, (Command(CommandKind.SAVE_HOME_ASSISTANT, mqtt=MqttSave(
                    True, 'mqtts://homeassistant.local:8883', 'garden', None, True, OTHER_FINGERPRINT)),))
                self.assertEqual(ui.toast.key, 'ha.saved')

    def test_unsaved_edits_of_the_draft_are_not_sent(self):
        _, commands = self.trust(broker_url='mqtts://other:8883', username='someone', password='typed')
        mqtt = commands[0].mqtt
        self.assertEqual((mqtt.broker_url, mqtt.username, mqtt.password), (STORED.broker_url, 'garden', None))

    def test_an_offer_left_from_another_broker_is_not_trusted(self):
        # Right after a save to another broker the old status is still there until the restarted bridge writes.
        data = link_data(LinkState.CERTIFICATE_UNCONFIRMED, FINGERPRINT, 'mqtts://old-broker.local:8883')
        ui = ha_ui()
        self.assertEqual(do(ui, ActionKind.TRUST_CERTIFICATE, FINGERPRINT, data), (ui, ()))

    def test_a_tap_for_another_fingerprint_than_the_offered_one_does_nothing(self):
        ui, commands = self.trust(value=OTHER_FINGERPRINT)
        self.assertEqual((ui.toast, commands), (None, ()))

    def test_without_an_offer_or_in_another_state_nothing_is_trusted(self):
        self.assertEqual(self.trust(LinkState.CONNECTED)[1], ())
        self.assertEqual(self.trust(offered=None, value=None)[1], ())
        ui = ha_ui()
        self.assertEqual(do(ui, ActionKind.TRUST_CERTIFICATE, FINGERPRINT, HELPER_UP), (ui, ()))

    def test_nothing_stored_means_nothing_to_trust_for(self):
        nothing = MqttSettings(False, False, None, '', False, False, None)
        self.assertEqual(self.trust(stored=nothing)[1], ())

    def test_without_the_daemon_it_is_refused(self):
        ui = ha_ui()
        new_ui, commands = do(ui, ActionKind.TRUST_CERTIFICATE, FINGERPRINT, dataclasses.replace(
            link_data(LinkState.CERTIFICATE_CHANGED, FINGERPRINT), reachable=False))
        self.assertEqual((new_ui.toast.key, commands), ('toast.unreachable', ()))


class HomeAssistantToastTranslationTest(unittest.TestCase):
    def test_every_toast_key_exists_everywhere_with_the_same_placeholders(self):
        toasts = [do(ha_ui(broker_url='x'), ActionKind.SAVE_HOME_ASSISTANT, data=HELPER_UP)[0].toast,
                  do(ha_ui(), ActionKind.SAVE_HOME_ASSISTANT, data=HELPER_UP)[0].toast,
                  do(ha_ui(broker_url='mqtt://a'), ActionKind.SAVE_HOME_ASSISTANT, data=HELPER_UP)[0].toast,
                  do(UiState(screen=Screen.SETTINGS), ActionKind.OPEN_SCREEN, Screen.HOME_ASSISTANT, make_data())[0].toast]
        self.assertEqual({toast.key for toast in toasts}, {'ha.badUrl', 'ha.saved', 'ha.savedPlain', 'ha.down'})
        catalogs = load_catalogs()
        for toast in toasts:
            for language in ('en', 'sk', 'cs'):
                with self.subTest(key=toast.key, language=language):
                    self.assertEqual(placeholder_names(catalogs[language][toast.key]), set())


if __name__ == '__main__':
    unittest.main()
