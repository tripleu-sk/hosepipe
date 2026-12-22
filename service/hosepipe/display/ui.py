"""The display's contract: what a screen returns, what a touch means, the state of the user interface and the
snapshot of the device it shows. Screens, gestures, the controller and the application loop code against this.

A screen is a pure function `draw(canvas, data, ui, translator) -> Layout`: it paints the whole frame and says
where it may be touched. It never talks to the device; a touch becomes an Action, the controller turns an action
into a new UiState and Commands, and only the application loop sends commands to the irrigation daemon.
"""
from __future__ import annotations

import enum
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Mapping

from hosepipe.contract import Program, Weather, Zone
from hosepipe.mqtt_link import LinkStatus
from hosepipe.system_protocol import MqttSettings, WifiNetwork, WifiStatus
from hosepipe.update_status import UpdateStatus


@dataclass(frozen=True)
class Rect:
    """Screen pixels; right and bottom edges are exclusive."""

    x: int
    y: int
    width: int
    height: int

    @property
    def right(self) -> int:
        return self.x + self.width

    @property
    def bottom(self) -> int:
        return self.y + self.height

    def contains(self, x: int, y: int) -> bool:
        return self.x <= x < self.right and self.y <= y < self.bottom

    def inset(self, horizontal: int, vertical: int) -> Rect:
        return Rect(self.x + horizontal, self.y + vertical, self.width - 2 * horizontal, self.height - 2 * vertical)

    def intersection(self, other: Rect) -> Rect | None:
        """The pixels both rects cover, or None when they share none."""
        left = max(self.x, other.x)
        top = max(self.y, other.y)
        right = min(self.right, other.right)
        bottom = min(self.bottom, other.bottom)
        if right <= left or bottom <= top:
            return None
        return Rect(left, top, right - left, bottom - top)


class Screen(enum.Enum):
    HOME = 'home'
    ZONES = 'zones'
    ZONE = 'zone'  # detail of UiState.zone_id
    PROGRAMS = 'programs'
    PROGRAM = 'program'  # editor of UiState.program_id
    WEATHER = 'weather'
    SETTINGS = 'settings'
    LANGUAGE = 'language'  # the list of languages, from Settings
    TIME_ZONE = 'time_zone'  # the searchable list of time zones, from Settings
    NETWORK = 'network'  # the Wi-Fi connection, from Settings
    WIFI = 'wifi'  # the list of networks to choose from
    HOME_ASSISTANT = 'home_assistant'  # the link to Home Assistant, from Settings
    CLOCK = 'clock'  # date and time: shown, and set by hand while no network keeps it
    SETUP_DONE = 'setup_done'  # the last page of the first-run setup
    HELP = 'help'  # tips for the screen under it on the back stack, from the Help key


# The first-run setup, shown while DeviceData.setup_done is False: no rail, and Back only inside this chain.
# LANGUAGE -> TIME_ZONE -> WIFI -> SETUP_DONE, or from WIFI without a network: -> CLOCK -> SETUP_DONE.
SETUP_SCREENS = (Screen.LANGUAGE, Screen.TIME_ZONE, Screen.WIFI, Screen.CLOCK, Screen.SETUP_DONE)


# The five items of the navigation rail, top to bottom.
RAIL_SCREENS = (Screen.HOME, Screen.ZONES, Screen.PROGRAMS, Screen.WEATHER, Screen.SETTINGS)


class ProgramTab(enum.Enum):
    """The three pages of the program editor."""

    WHEN = 'time'
    ZONES = 'zones'
    WEATHER = 'weather'


class KeyboardPurpose(enum.Enum):
    """What the text on the on-screen keyboard is for."""

    ZONE_NAME = 'zone_name'  # the zone of UiState.zone_id
    PROGRAM_NAME = 'program_name'  # the program of UiState.program_id
    ZONE_SEARCH = 'zone_search'  # UiState.zone_query, the filter of the time zone list
    WIFI_PASSPHRASE = 'wifi_passphrase'  # for the network UiState.wifi_ssid; hidden unless Keyboard.is_text_shown
    HOME_ASSISTANT_URL = 'home_assistant_url'  # the broker address of UiState.home_assistant
    HOME_ASSISTANT_USERNAME = 'home_assistant_username'
    HOME_ASSISTANT_PASSWORD = 'home_assistant_password'  # hidden unless Keyboard.is_text_shown


# The purposes whose text is a secret: shown as dots until the eye is tapped.
SECRET_PURPOSES = (KeyboardPurpose.WIFI_PASSPHRASE, KeyboardPurpose.HOME_ASSISTANT_PASSWORD)


class KeyboardLayer(enum.Enum):
    LETTERS = 'abc'
    NUMBERS = 'num'
    ACCENTS = 'acc'


@dataclass(frozen=True)
class Keyboard:
    """The on-screen keyboard while it is open. It covers the whole screen."""

    purpose: KeyboardPurpose
    # repr=False: a Wi-Fi passphrase must not reach a log line or a traceback through the dataclass repr.
    text: str = field(default='', repr=False)
    layer: KeyboardLayer = KeyboardLayer.LETTERS
    shift: bool = False  # the next character key is upper case, then it switches off
    is_text_shown: bool = True  # False = dots instead of the characters (a passphrase until the eye is tapped)


class Busy(enum.Enum):
    """A slow request to the system helper is on its way: the screen says so and takes no input meanwhile."""

    SCANNING = 'scanning'  # looking for Wi-Fi networks (up to about ten seconds)
    CONNECTING = 'connecting'  # joining UiState.wifi_ssid (up to about half a minute)


class ActionKind(enum.Enum):
    OPEN_TOP_SCREEN = 'open_top_screen'  # value: Screen; forgets the back stack (rail, bezel keys)
    OPEN_HELP = 'open_help'  # the Help key: tips for the screen shown now, which Back returns to
    BACK = 'back'
    OPEN_ZONE = 'open_zone'  # value: zone id
    STOP = 'stop'
    SKIP_STEP = 'skip_step'
    EXTEND = 'extend'  # by EXTEND_SECONDS
    CHANGE_ZONE_DURATION = 'change_zone_duration'  # value: +1 or -1, one step through MANUAL_DURATIONS
    SET_ZONE_DURATION = 'set_zone_duration'  # value: seconds, one of MANUAL_DURATIONS
    TOGGLE_ZONE_USED = 'toggle_zone_used'  # the zone of UiState.zone_id
    START_ZONE = 'start_zone'  # the zone of UiState.zone_id for UiState.zone_seconds
    # Programs list
    OPEN_PROGRAM = 'open_program'  # value: program id
    NEW_PROGRAM = 'new_program'
    TOGGLE_PROGRAM_ENABLED = 'toggle_program_enabled'  # value: program id
    # Program editor: all act on the program of UiState.program_id and are saved at once
    SELECT_PROGRAM_TAB = 'select_program_tab'  # value: ProgramTab
    CHANGE_PROGRAM_HOUR = 'change_program_hour'  # value: +1 or -1, wraps 0..23
    CHANGE_PROGRAM_MINUTE = 'change_program_minute'  # value: +5 or -5, wraps 0..59
    TOGGLE_PROGRAM_DAY = 'toggle_program_day'  # value: weekday 0 (Monday) .. 6
    CHANGE_PROGRAM_ZONE_MINUTES = 'change_program_zone_minutes'  # value: (zone id, +1 or -1); 0 = zone not in it
    CHANGE_RULE_RAIN = 'change_rule_rain'  # value: +1 or -1 mm
    CHANGE_RULE_FORECAST = 'change_rule_forecast'  # value: +1 or -1 mm
    CHANGE_RULE_FROST = 'change_rule_frost'  # value: +1 or -1 degree
    TOGGLE_RULE_SCALE = 'toggle_rule_scale'
    RUN_PROGRAM = 'run_program'
    ASK_DELETE_PROGRAM = 'ask_delete_program'  # opens the confirmation
    CANCEL_DELETE_PROGRAM = 'cancel_delete_program'
    CONFIRM_DELETE_PROGRAM = 'confirm_delete_program'
    UNDO_DELETE_PROGRAM = 'undo_delete_program'  # on the toast after a delete
    NOTHING = 'nothing'  # a surface that swallows taps (the body of a dialog)
    # Settings
    OPEN_SCREEN = 'open_screen'  # value: Screen; keeps the back stack (a page under Settings)
    OPEN_NETWORK = 'open_network'  # the Wi-Fi icon in the header: Settings, then its Network page
    OPEN_UPDATE = 'open_update'  # shows the staged update's dialog again (Settings, version row)
    APPLY_UPDATE = 'apply_update'  # install the staged update now: the device reboots into it
    POSTPONE_UPDATE = 'postpone_update'  # close the staged update's dialog; it stays staged
    DISMISS_UPDATE_RESULT = 'dismiss_update_result'  # close the confirmed / rolled-back notice
    SELECT_LANGUAGE = 'select_language'  # value: language code, e.g. 'sk'
    SELECT_TIME_ZONE = 'select_time_zone'  # value: IANA name, e.g. 'Europe/Bratislava'
    CLEAR_ZONE_QUERY = 'clear_zone_query'
    # Opening the keyboard
    EDIT_ZONE_NAME = 'edit_zone_name'  # the zone of UiState.zone_id
    EDIT_PROGRAM_NAME = 'edit_program_name'  # the program of UiState.program_id
    EDIT_ZONE_QUERY = 'edit_zone_query'
    # Keys of the keyboard
    KEY_CHARACTER = 'key_character'  # value: one character as printed on the key (lower case)
    KEY_SHIFT = 'key_shift'
    KEY_DELETE = 'key_delete'
    KEY_LAYER = 'key_layer'  # value: KeyboardLayer
    KEY_OK = 'key_ok'
    KEY_CANCEL = 'key_cancel'
    KEY_SHOW_TEXT = 'key_show_text'  # the eye in a passphrase field: show or hide the characters
    # Home Assistant (page under Settings): act on the draft of UiState.home_assistant
    EDIT_HOME_ASSISTANT_URL = 'edit_home_assistant_url'
    EDIT_HOME_ASSISTANT_USERNAME = 'edit_home_assistant_username'
    EDIT_HOME_ASSISTANT_PASSWORD = 'edit_home_assistant_password'
    TOGGLE_HOME_ASSISTANT = 'toggle_home_assistant'  # the "On" switch
    TOGGLE_PIN_CERTIFICATE = 'toggle_pin_certificate'
    SAVE_HOME_ASSISTANT = 'save_home_assistant'  # "Save and connect"
    TRUST_CERTIFICATE = 'trust_certificate'  # saves the stored settings with the fingerprint the broker offered
    # Network and clock (pages under Settings, and steps of the first-run setup)
    SCAN_WIFI = 'scan_wifi'  # look for networks (again)
    PICK_WIFI = 'pick_wifi'  # value: SSID; opens the passphrase keyboard, or connects at once to an open network
    ASK_FORGET_WIFI = 'ask_forget_wifi'  # opens the confirmation to disconnect and forget the network
    CANCEL_FORGET_WIFI = 'cancel_forget_wifi'
    CONFIRM_FORGET_WIFI = 'confirm_forget_wifi'
    SKIP_WIFI = 'skip_wifi'  # first-run setup only: go on without a network
    CHANGE_CLOCK_HOUR = 'change_clock_hour'  # value: +1 or -1; each of these five sets the device clock at once
    CHANGE_CLOCK_MINUTE = 'change_clock_minute'
    CHANGE_CLOCK_DAY = 'change_clock_day'
    CHANGE_CLOCK_MONTH = 'change_clock_month'
    CHANGE_CLOCK_YEAR = 'change_clock_year'
    CONTINUE_SETUP = 'continue_setup'  # first-run setup: from CLOCK on to SETUP_DONE
    FINISH_SETUP = 'finish_setup'  # stores setup_done and opens Home
    RESTART_SETUP = 'restart_setup'  # from Settings: clears setup_done; the setup starts again


@dataclass(frozen=True)
class Action:
    kind: ActionKind
    value: Screen | ProgramTab | KeyboardLayer | int | str | tuple[int, int] | None = None


@dataclass(frozen=True)
class Target:
    """A place that reacts to a tap. Where targets overlap, the LAST one in the layout wins (drawn on top)."""

    rect: Rect
    action: Action


@dataclass(frozen=True)
class ScrollArea:
    """A list that scrolls vertically by dragging. Its offset lives in UiState.scroll_offsets[name]."""

    name: str
    rect: Rect  # the visible window
    content_height: int  # of everything in the list; the largest offset is content_height - rect.height

    def clamped(self, offset: int) -> int:
        """`offset` limited to what can be scrolled: the controller stores what the gesture reports, so a stale
        value can be out of range."""
        return min(max(0, offset), max(0, self.content_height - self.rect.height))


@dataclass(frozen=True)
class Layout:
    targets: tuple[Target, ...] = ()
    scroll_areas: tuple[ScrollArea, ...] = ()
    # Places where the session draws the animated spray (spray_logo) over the frame while a zone waters; the screen
    # itself leaves them as they are under the spray.
    sprays: tuple[Rect, ...] = ()


@dataclass(frozen=True)
class Toast:
    key: str  # translation key
    values: tuple[tuple[str, object], ...] = ()  # its placeholders, as pairs so the toast stays hashable
    expires_at: float = 0.0  # monotonic seconds
    action: Action | None = None  # a link on the toast ("Undo"), or None


EXTEND_SECONDS = 5 * 60
DEFAULT_ZONE_SECONDS = 600
# Durations a person can choose for a manual start: 10 s steps up to 50 s, then whole minutes.
MANUAL_DURATIONS = (10, 20, 30, 40, 50) + tuple(minutes * 60 for minutes in range(1, 61))
# 30 s to check a valve, then 5, 10 and 30 minutes.
ZONE_DURATION_PRESETS = (30, 300, 600, 900)
PROGRAM_MINUTE_STEP = 5
# Limits of the weather rules the editor offers.
RULE_RAIN_RANGE_MM = (1, 30)
RULE_FORECAST_RANGE_MM = (1, 30)
RULE_FROST_RANGE_CELSIUS = (-5, 10)
# A new program: off until the user sets it up, at this local time, every day, no zones.
NEW_PROGRAM_START_MINUTE = 6 * 60
PROGRAMS_SCROLL_NAME = 'programs'
PROGRAM_ZONES_SCROLL_NAME = 'program/zones'
SETTINGS_SCROLL_NAME = 'settings'
LANGUAGES_SCROLL_NAME = 'languages'
TIME_ZONES_SCROLL_NAME = 'time_zones'
MAX_KEYBOARD_TEXT_LENGTH = 32  # characters; a name longer than this does not fit any screen
MIN_PASSPHRASE_LENGTH = 8  # WPA: 8 to 63 printable ASCII characters
MAX_PASSPHRASE_LENGTH = 63
MAX_BROKER_URL_TEXT_LENGTH = 100  # typed on a touch keyboard; the protocol allows 300
MAX_LOGIN_TEXT_LENGTH = 64  # username and password of the broker
# How many characters each keyboard takes; a purpose not listed takes MAX_KEYBOARD_TEXT_LENGTH.
KEYBOARD_TEXT_LIMITS = {
    KeyboardPurpose.WIFI_PASSPHRASE: MAX_PASSPHRASE_LENGTH,
    KeyboardPurpose.HOME_ASSISTANT_URL: MAX_BROKER_URL_TEXT_LENGTH,
    KeyboardPurpose.HOME_ASSISTANT_USERNAME: MAX_LOGIN_TEXT_LENGTH,
    KeyboardPurpose.HOME_ASSISTANT_PASSWORD: MAX_LOGIN_TEXT_LENGTH,
}
WIFI_SCROLL_NAME = 'wifi'
HOME_ASSISTANT_SCROLL_NAME = 'home_assistant'
CLOCK_SCROLL_NAME = 'clock'
MAX_LISTED_TIME_ZONES = 40


@dataclass(frozen=True)
class HomeAssistantDraft:
    """The Home Assistant settings as the person edits them; nothing is sent before "Save and connect"."""

    enabled: bool = False
    broker_url: str = ''
    username: str = ''
    # repr=False: the password must not reach a log line or a traceback through the dataclass repr.
    password: str | None = field(default=None, repr=False)  # None = keep the stored one; '' = remove it
    pin_certificate: bool = False


@dataclass(frozen=True)
class UiState:
    """Everything the user interface remembers that the device does not."""

    screen: Screen = Screen.HOME
    back_stack: tuple[Screen, ...] = ()
    zone_id: int = 1  # the zone Screen.ZONE shows
    zone_seconds: int = DEFAULT_ZONE_SECONDS  # chosen on Screen.ZONE for a manual start
    scroll_offsets: Mapping[str, int] = field(default_factory=dict)
    pressed: Action | None = None  # the target under the finger: drawn lighter while it is held
    program_id: int = 0  # the program Screen.PROGRAM shows
    program_tab: ProgramTab = ProgramTab.WHEN
    confirm_delete_program_id: int | None = None  # set = the delete confirmation lies over the screen
    confirm_forget_wifi: bool = False  # set = the disconnect confirmation lies over the Network page
    # The staged update's dialog stays closed for this release after Later; a new staged release opens it again.
    update_postponed_version: str | None = None
    # The confirmed / rolled-back notice for this status was closed: '<phase value> <version>', e.g. 'confirmed v1'.
    update_result_dismissed: str | None = None
    deleted_program: Program | None = None  # what "Undo" on the toast brings back
    keyboard: Keyboard | None = None  # set = the keyboard lies over everything
    # The keyboard as it was when its text was sent to the device; brought back if that send fails.
    unsaved_keyboard: Keyboard | None = None
    zone_query: str = ''  # what the time zone list is filtered by
    wifi_networks: tuple[WifiNetwork, ...] = ()  # the result of the last scan, strongest first
    has_scanned_wifi: bool = False  # False = no scan yet since the Wi-Fi list was opened (it starts one)
    wifi_ssid: str = ''  # the network being joined: picked from the list, typed a passphrase for, connecting to
    home_assistant_stored: MqttSettings | None = None  # what the helper holds; None = not read (yet)
    home_assistant: HomeAssistantDraft | None = None  # the edit of it; None while home_assistant_stored is None
    busy: Busy | None = None  # set = a slow command is about to be sent or running; cleared by its result
    toast: Toast | None = None


@dataclass(frozen=True)
class ActiveRun:
    zone: int
    program_id: int | None  # None = started by hand
    remaining_seconds: int
    total_seconds: int
    position: int  # 1-based step of the plan
    step_count: int
    queued_zones: tuple[int, ...]


@dataclass(frozen=True)
class UpcomingStart:
    program_id: int
    starts_at: datetime  # aware, in the device's time zone
    percent: int  # dose; 0 when skipped
    skip_reason: str | None  # 'frost', 'rain', 'forecast' or None
    weather_used: bool


@dataclass(frozen=True)
class LastRun:
    started_at: datetime  # aware, in the device's time zone
    seconds: int  # watered, rounded to whole seconds


@dataclass(frozen=True)
class DeviceData:
    """One reading of the irrigation daemon, converted for drawing. `reachable` False = the other fields are
    the defaults below and the screens show that the device software does not answer."""

    reachable: bool = False
    now: datetime | None = None  # aware, in the device's time zone; None only when not reachable
    language: str = 'en'
    time_zone: str = 'UTC'
    wifi: WifiStatus | None = None  # None = the system helper does not answer (the screens say "unknown")
    home_assistant: LinkStatus | None = None  # None = the system helper does not answer
    is_clock_synchronised: bool = False  # True = the network keeps the clock; it cannot be set by hand then
    # True = the first-run setup was finished (the daemon's setting). The default is True: while the device does not
    # answer nothing is known, and the setup must never start, nor the rail vanish, because the daemon is silent.
    setup_done: bool = True
    software_version: str | None = None  # release.RELEASE_FILE; None = not known (a development tree)
    system_slot: str | None = None  # 'a' or 'b': the root the device booted (release.booted_slot)
    update: UpdateStatus | None = None  # update_status.STATUS_FILE; None = not readable
    zones: tuple[Zone, ...] = ()  # all twelve, ascending id
    programs: tuple[Program, ...] = ()
    active: ActiveRun | None = None
    upcoming: UpcomingStart | None = None
    weather: Weather | None = None  # None = no usable reading
    store_failed: bool = False
    valves_reachable: bool = True
    daily_minutes: tuple[tuple[date, int], ...] = ()  # the last seven local days, oldest first, today last
    last_runs: Mapping[int, LastRun] = field(default_factory=dict)  # zone id -> its latest finished run


def zone_minutes_to_water(program: Program, data: DeviceData) -> tuple[tuple[int, int], ...]:
    """(zone id, minutes) of the program's zones that a run really waters: in use and with minutes. The one rule
    behind the list, the editor's total, the Home screen and the device's run_program."""
    used_ids = {zone.id for zone in data.zones if zone.used}
    return tuple((zone_id, minutes) for zone_id, minutes in program.zone_minutes
                 if zone_id in used_ids and minutes > 0)


class CommandKind(enum.Enum):
    START_ZONE = 'start_zone'  # zone_id, seconds
    STOP = 'stop'
    SKIP_STEP = 'skip_step'
    EXTEND = 'extend'  # seconds
    SAVE_ZONE = 'save_zone'  # zone
    SAVE_PROGRAM = 'save_program'  # program (id 0 = a new one)
    DELETE_PROGRAM = 'delete_program'  # program_id
    RUN_PROGRAM = 'run_program'  # program_id
    SAVE_SETTINGS = 'save_settings'  # settings
    # To the system helper (hosepipe-system), not the irrigation daemon:
    SCAN_WIFI = 'scan_wifi'  # result: the networks found
    CONNECT_WIFI = 'connect_wifi'  # ssid, passphrase (None = an open network)
    FORGET_WIFI = 'forget_wifi'
    SET_CLOCK = 'set_clock'  # epoch_seconds
    LOAD_HOME_ASSISTANT = 'load_home_assistant'  # result: the stored MqttSettings
    SAVE_HOME_ASSISTANT = 'save_home_assistant'  # mqtt
    APPLY_UPDATE = 'apply_update'  # creates update_status.APPLY_REQUEST_FILE


@dataclass(frozen=True)
class MqttSave:
    """The arguments of the helper's mqtt_save."""

    enabled: bool
    broker_url: str
    username: str
    password: str | None = field(repr=False)  # None = keep the stored one
    pin_certificate: bool
    certificate_fingerprint: str | None


@dataclass(frozen=True)
class Command:
    """Something to ask of the irrigation daemon; the application loop sends it through ApiClient."""

    kind: CommandKind
    zone_id: int = 0
    seconds: int = 0
    zone: Zone | None = None
    program: Program | None = None
    program_id: int = 0
    settings: tuple[tuple[str, str | bool], ...] = ()  # name and value, e.g. (('language', 'sk'),)
    ssid: str = ''
    passphrase: str | None = field(default=None, repr=False)  # never shown in a log or an error text
    epoch_seconds: int = 0
    mqtt: MqttSave | None = None

    @property
    def is_slow(self) -> bool:
        """The session draws the frame (UiState.busy) BEFORE it sends a slow command: nothing else could be
        drawn while the helper works."""
        return self.kind in (CommandKind.SCAN_WIFI, CommandKind.CONNECT_WIFI)
