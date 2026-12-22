"""The watering-can light on the bezel: lit exactly while a valve is open.

Purely cosmetic: a missing LED (the simulator) or a failing write never reaches the valves; each distinct
error is logged once.
"""
from __future__ import annotations

import logging

WATER_LIGHT_BRIGHTNESS_PATH = '/sys/class/leds/water/brightness'

_LOG = logging.getLogger('hosepipe.key_light')


class KeyLight:
    def __init__(self, brightness_path: str = WATER_LIGHT_BRIGHTNESS_PATH) -> None:
        self._brightness_path = brightness_path
        self._shown: bool | None = None  # what the LED was last set to; None until the first write succeeds
        self._logged_errors: set[str] = set()

    def show(self, lit: bool) -> None:
        if lit == self._shown:
            return
        try:
            with open(self._brightness_path, 'w') as brightness:
                brightness.write('1' if lit else '0')
        except OSError as error:
            if str(error) not in self._logged_errors:
                self._logged_errors.add(str(error))
                _LOG.warning('cannot set the water key light: %s', error)
            return
        self._shown = lit
