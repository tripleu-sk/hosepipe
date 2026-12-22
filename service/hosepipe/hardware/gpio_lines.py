"""Bit-banged RegisterLines over GPIO lines located by hardware address."""
import os
from dataclasses import dataclass
from typing import Protocol

from .contract import REGISTER_BITS

OUTPUT_ENABLE = 'output_enable'
RESET = 'reset'
CLOCK = 'clock'
DATA = 'data'
LATCH = 'latch'

CONSUMER_NAME = 'hosepipe-valves'


@dataclass(frozen=True)
class LineLocation:
    bank_address: str
    offset: int


# The roles come from the vendor's kernel module (rainmachine-valves.ko, rmvalves_hardcoded_platform_data): data
# gpio0_19, clock gpio3_17, output enable gpio3_14, strobe (latch) gpio3_15, reset gpio3_16.
LINE_LOCATIONS: dict[str, LineLocation] = {
    OUTPUT_ENABLE: LineLocation('481ae000', 14),
    RESET: LineLocation('481ae000', 16),
    CLOCK: LineLocation('481ae000', 17),
    DATA: LineLocation('44e07000', 19),
    LATCH: LineLocation('481ae000', 15),
}

# Physical level each line must have right after it is requested: outputs disabled, register cleared, others low.
SAFE_PHYSICAL_LEVELS: dict[str, bool] = {
    OUTPUT_ENABLE: True, RESET: False, CLOCK: False, DATA: False, LATCH: False,
}


class LineDriver(Protocol):
    def set_physical_level(self, line_name: str, high: bool) -> None: ...

    def close(self) -> None: ...


def find_chip_path(bank_address: str, sysfs_devices_directory: str = '/sys/bus/gpio/devices',
                   device_directory: str = '/dev') -> str:
    # Chip numbering follows probe order, not the bank number, so the sysfs symlink target is the only stable key.
    try:
        entry_names = sorted(os.listdir(sysfs_devices_directory))
    except FileNotFoundError:
        raise LookupError(f'No GPIO chip for bank {bank_address}: {sysfs_devices_directory} does not exist')
    for entry_name in entry_names:
        if not entry_name.startswith('gpiochip'):
            continue
        if bank_address in os.path.realpath(os.path.join(sysfs_devices_directory, entry_name)):
            return os.path.join(device_directory, entry_name)
    raise LookupError(f'No GPIO chip found for bank {bank_address}')


class BitBangRegisterLines:
    def __init__(self, driver: LineDriver) -> None:
        self._driver = driver

    def set_outputs_enabled(self, enabled: bool) -> None:
        self._driver.set_physical_level(OUTPUT_ENABLE, not enabled)

    def set_reset_asserted(self, asserted: bool) -> None:
        self._driver.set_physical_level(RESET, not asserted)

    def write(self, bits: int) -> None:
        if not 0 <= bits < 1 << REGISTER_BITS:
            raise ValueError(f'bits must fit in {REGISTER_BITS} bits, got {bits}')
        for bit_index in range(REGISTER_BITS - 1, -1, -1):
            self._driver.set_physical_level(DATA, bool((bits >> bit_index) & 1))
            self._driver.set_physical_level(CLOCK, True)
            self._driver.set_physical_level(CLOCK, False)
        self._driver.set_physical_level(LATCH, True)
        self._driver.set_physical_level(LATCH, False)

    def close(self) -> None:
        self._driver.set_physical_level(OUTPUT_ENABLE, True)
        self._driver.close()


class GpiodLineDriver:
    """LineDriver on libgpiod v2. Logical value equals physical level (no active_low)."""

    def __init__(self) -> None:
        # Imported here because gpiod exists only on the device.
        import gpiod
        from gpiod.line import Direction, Value

        self._active = Value.ACTIVE
        self._inactive = Value.INACTIVE
        self._requests: dict[str, object] = {}
        self._line_requests: dict[str, object] = {}
        for bank_address in dict.fromkeys(location.bank_address for location in LINE_LOCATIONS.values()):
            names = [name for name, location in LINE_LOCATIONS.items() if location.bank_address == bank_address]
            config = {
                LINE_LOCATIONS[name].offset: gpiod.LineSettings(
                    direction=Direction.OUTPUT,
                    output_value=Value.ACTIVE if SAFE_PHYSICAL_LEVELS[name] else Value.INACTIVE)
                for name in names
            }
            try:
                request = gpiod.request_lines(find_chip_path(bank_address), consumer=CONSUMER_NAME, config=config)
            except Exception:
                self.close()
                raise
            self._requests[bank_address] = request
            for name in names:
                self._line_requests[name] = request

    def set_physical_level(self, line_name: str, high: bool) -> None:
        self._line_requests[line_name].set_value(
            LINE_LOCATIONS[line_name].offset, self._active if high else self._inactive)

    def close(self) -> None:
        requests, self._requests, self._line_requests = list(self._requests.values()), {}, {}
        for request in requests:
            request.release()
