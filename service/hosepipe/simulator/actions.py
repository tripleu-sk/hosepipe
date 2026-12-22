"""The POST actions of the simulator page: each validates its arguments, then calls the API or the device."""
from __future__ import annotations

import enum
import math
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from hosepipe.api_client import ApiClient, ApiError
from hosepipe.api_codec import MAX_PROGRAM_ID, program_from_json, zone_from_json
from hosepipe.contract import (MAX_ZONE_MINUTES, SECONDS_PER_MINUTE, STATION_WEATHER_SOURCE, StoreError,
                               ValidationError, ValveError, Weather, ZONE_COUNT)
from hosepipe.display.input_events import SCREEN_HEIGHT, SCREEN_WIDTH, Key
from hosepipe.simulator.device_control import ALLOWED_UNITS, DeviceControl, DeviceControlError
from hosepipe.simulator.touch_panel import TouchPanelError, TouchSequenceError, VirtualTouchPanel

MAX_CLOCK_SHIFT_SECONDS = 365 * 24 * 60 * 60
TOUCH_PHASES = ('down', 'move', 'up')

HTTP_BAD_REQUEST = 400
HTTP_INTERNAL_ERROR = 500
HTTP_UNAVAILABLE = 503


class ActionError(Exception):
    """The action did not succeed; `status_code` is the HTTP status the page gets."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


def _one_line(error: Exception) -> str:
    return ' '.join(str(error).split()) or type(error).__name__


# Argument checks: each takes the untrusted value and the argument's name, returns the value or raises ValueError.

def _integer(minimum: int, maximum: int) -> Callable[[object, str], int]:
    def check(value: object, name: str) -> int:
        # bool is an int in Python; true must never pass as 1.
        if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
            raise ValueError(f'{name} must be an integer {minimum}..{maximum}')
        return value
    return check


def _number(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f'{name} must be a finite number')
    try:
        number = float(value)
    except OverflowError:  # an integer too large for a float
        number = math.inf
    if not math.isfinite(number):
        raise ValueError(f'{name} must be a finite number')
    return number


def _settings(value: object, name: str) -> dict:
    settings = _object(value, name)
    # The keys become keyword arguments of ApiClient.save_settings; this one would collide with the method itself.
    if 'self' in settings:
        raise ValueError(f'{name} holds an unknown setting')
    return settings


def _boolean(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f'{name} must be true or false')
    return value


def _object(value: object, name: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f'{name} must be an object')
    return value


def _unit(value: object, name: str) -> str:
    if value not in ALLOWED_UNITS:
        raise ValueError(f'{name} must be one of {", ".join(ALLOWED_UNITS)}')
    return value


def _touch_phase(value: object, name: str) -> str:
    if value not in TOUCH_PHASES:
        raise ValueError(f'{name} must be one of {", ".join(TOUCH_PHASES)}')
    return value


def _bezel_key(value: object, name: str) -> Key:
    try:
        return Key(value)
    except ValueError:
        raise ValueError(f'{name} must be one of {", ".join(key.value for key in Key)}') from None


def _clock_shift(value: object, name: str) -> int:
    seconds = _integer(-MAX_CLOCK_SHIFT_SECONDS, MAX_CLOCK_SHIFT_SECONDS)(value, name)
    if seconds == 0:
        raise ValueError(f'{name} must not be 0')
    return seconds


# Effects: (api, device, panel, now, arguments).

def _set_weather(api: ApiClient, device: DeviceControl, panel: VirtualTouchPanel, now: datetime,
                 arguments: dict) -> None:
    api.set_weather(Weather(outdoor_celsius=arguments['outdoor_celsius'], rain_24h_mm=arguments['rain_24h_mm'],
                            forecast_24h_mm=arguments['forecast_24h_mm'], measured_at=now), STATION_WEATHER_SOURCE)


def _set_network_time(api: ApiClient, device: DeviceControl, panel: VirtualTouchPanel, now: datetime,
                      arguments: dict) -> None:
    if arguments['enabled']:
        device.start_network_time()
    else:
        device.stop_network_time()


def _set_network(api: ApiClient, device: DeviceControl, panel: VirtualTouchPanel, now: datetime,
                 arguments: dict) -> None:
    if arguments['up']:
        device.bring_network_up()
    else:
        device.bring_network_down()


def _touch(api: ApiClient, device: DeviceControl, panel: VirtualTouchPanel, now: datetime, arguments: dict) -> None:
    phase = arguments['phase']
    if phase == 'down':
        panel.down(arguments['x'], arguments['y'])
    elif phase == 'move':
        panel.move(arguments['x'], arguments['y'])
    else:
        panel.up()


def _press_key(api: ApiClient, device: DeviceControl, panel: VirtualTouchPanel, now: datetime,
               arguments: dict) -> None:
    panel.press_key(arguments['key'])


class ActionResource(enum.Enum):
    """What an action needs exclusive use of: the web server serialises actions per resource, so a touch does not
    wait for the daemon's slow answers."""
    DAEMON = 'daemon'  # the one ApiClient connection, and the guest's units, clock and network
    PANEL = 'panel'  # the virtual touch panel alone


@dataclass(frozen=True)
class Action:
    parameters: dict[str, Callable[[object, str], object]]
    perform: Callable[[ApiClient, DeviceControl, VirtualTouchPanel, datetime, dict], None]
    resource: ActionResource = ActionResource.DAEMON


_PROGRAM_ID = _integer(1, MAX_PROGRAM_ID)

_ACTIONS: dict[str, Action] = {
    'start_zone': Action({'zone': _integer(1, ZONE_COUNT), 'minutes': _integer(1, MAX_ZONE_MINUTES)},
                         lambda api, device, panel, now, a: api.start_zone(a['zone'],
                                                                           a['minutes'] * SECONDS_PER_MINUTE)),
    'stop': Action({}, lambda api, device, panel, now, a: api.stop()),
    'skip_step': Action({}, lambda api, device, panel, now, a: api.skip_step()),
    'run_program': Action({'program_id': _PROGRAM_ID},
                          lambda api, device, panel, now, a: api.run_program(a['program_id'])),
    'save_zone': Action({'zone': _object},
                        lambda api, device, panel, now, a: api.save_zone(zone_from_json(a['zone']))),
    'save_program': Action({'program': _object},
                           lambda api, device, panel, now, a: api.save_program(program_from_json(a['program']))),
    'delete_program': Action({'program_id': _PROGRAM_ID},
                             lambda api, device, panel, now, a: api.delete_program(a['program_id'])),
    'save_settings': Action({'settings': _settings},
                            lambda api, device, panel, now, a: api.save_settings(**a['settings'])),
    'set_weather': Action({'outdoor_celsius': _number, 'rain_24h_mm': _number, 'forecast_24h_mm': _number},
                          _set_weather),
    'clear_weather': Action({}, lambda api, device, panel, now, a: api.set_weather(None, STATION_WEATHER_SOURCE)),
    'shift_clock': Action({'seconds': _clock_shift},
                          lambda api, device, panel, now, a: device.shift_clock(a['seconds'])),
    'set_network_time': Action({'enabled': _boolean}, _set_network_time),
    'restart_unit': Action({'unit': _unit}, lambda api, device, panel, now, a: device.restart_unit(a['unit'])),
    'kill_unit': Action({'unit': _unit}, lambda api, device, panel, now, a: device.kill_unit(a['unit'])),
    'set_network': Action({'up': _boolean}, _set_network),
    'power_cut': Action({}, lambda api, device, panel, now, a: device.power_cut()),
    'touch': Action({'phase': _touch_phase, 'x': _integer(0, SCREEN_WIDTH - 1), 'y': _integer(0, SCREEN_HEIGHT - 1)},
                    _touch, ActionResource.PANEL),
    'key': Action({'key': _bezel_key}, _press_key, ActionResource.PANEL),
}


def _validated_arguments(body: dict) -> tuple[Action, dict]:
    name = body.get('action')
    action = _ACTIONS.get(name) if isinstance(name, str) else None
    if action is None:
        raise ValueError('unknown action')
    given = {key: value for key, value in body.items() if key != 'action'}
    for key in given:
        if key not in action.parameters:
            raise ValueError(f'unknown argument {key[:40]!r}')
    for key in action.parameters:
        if key not in given:
            raise ValueError(f'{key} is required')
    return action, {key: check(given[key], key) for key, check in action.parameters.items()}


def needed_resource(body: dict) -> ActionResource:
    """The resource the body's action needs; an unknown action gets the daemon's, run_action refuses it there."""
    name = body.get('action')
    action = _ACTIONS.get(name) if isinstance(name, str) else None
    return ActionResource.DAEMON if action is None else action.resource


def run_action(body: dict, api: ApiClient, device: DeviceControl, panel: VirtualTouchPanel, now: datetime) -> None:
    """Raises ActionError with the status code the page must get."""
    try:
        action, arguments = _validated_arguments(body)
    except ValueError as error:
        raise ActionError(HTTP_BAD_REQUEST, _one_line(error)) from error
    try:
        action.perform(api, device, panel, now, arguments)
    except (ValidationError, TouchSequenceError) as error:
        raise ActionError(HTTP_BAD_REQUEST, _one_line(error)) from error
    except (ApiError, StoreError, ValveError) as error:
        raise ActionError(HTTP_UNAVAILABLE, _one_line(error)) from error
    except (DeviceControlError, TouchPanelError) as error:
        raise ActionError(HTTP_INTERNAL_ERROR, _one_line(error)) from error
