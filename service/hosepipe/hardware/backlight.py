"""LCD backlight control by writing the TPS65217 WLED registers over I2C.

The Debian kernel has no backlight driver for this PMIC, so the registers
are written directly through the i2c-dev interface.
"""
import fcntl
import os
import re
from typing import Protocol

PMIC_ADDRESS = 0x24
PMIC_BUS_HARDWARE_ADDRESS = '44e0b000'
WLED_CONTROL_REGISTER = 0x07
WLED_DUTY_REGISTER = 0x08

# Bit 3 = current sink enable, bits 1..0 = PWM dimming frequency, here 1000 Hz (the highest). At 200 Hz the
# dimmed backlight flickered visibly on the board (2026-12-13).
WLED_SINK_DISABLED_1000_HZ = 0x03
WLED_SINK_ENABLED_1000_HZ = 0x0B

# The kernel MFD driver owns the PMIC address, so a plain I2C_SLAVE would fail with EBUSY.
I2C_SLAVE_FORCE = 0x0706

_BUS_ENTRY_PATTERN = re.compile(r'i2c-\d+')


class RegisterBus(Protocol):
    def write_register(self, register: int, value: int) -> None: ...

    def close(self) -> None: ...


def find_bus_device(
    hardware_address: str = PMIC_BUS_HARDWARE_ADDRESS,
    sysfs_devices_directory: str = '/sys/bus/i2c/devices',
    device_directory: str = '/dev',
) -> str:
    try:
        entry_names = sorted(os.listdir(sysfs_devices_directory))
    except FileNotFoundError:
        raise LookupError(f'I2C bus {hardware_address}: {sysfs_devices_directory} does not exist') from None
    for entry_name in entry_names:
        if not _BUS_ENTRY_PATTERN.fullmatch(entry_name):
            continue
        entry_path = os.path.join(sysfs_devices_directory, entry_name)
        if hardware_address in os.path.realpath(entry_path):
            return os.path.join(device_directory, entry_name)
    raise LookupError(f'No I2C bus with hardware address {hardware_address} in {sysfs_devices_directory}')


class Backlight:
    def __init__(self, bus: RegisterBus) -> None:
        self._bus = bus

    def set_percent(self, percent: int) -> None:
        if isinstance(percent, bool) or not isinstance(percent, int) or not 0 <= percent <= 100:
            raise ValueError(f'Backlight percent must be an int in 0..100, got {percent!r}')
        if percent == 0:
            self._bus.write_register(WLED_CONTROL_REGISTER, WLED_SINK_DISABLED_1000_HZ)
            return
        # Duty first so the panel never lights up at the previous brightness.
        self._bus.write_register(WLED_DUTY_REGISTER, percent - 1)
        self._bus.write_register(WLED_CONTROL_REGISTER, WLED_SINK_ENABLED_1000_HZ)

    def close(self) -> None:
        self._bus.close()


class LinuxI2cRegisterBus:
    def __init__(self, device_path: str, device_address: int = PMIC_ADDRESS) -> None:
        self._descriptor: int | None = os.open(device_path, os.O_RDWR)
        try:
            fcntl.ioctl(self._descriptor, I2C_SLAVE_FORCE, device_address)
        except OSError:
            os.close(self._descriptor)
            self._descriptor = None
            raise

    def write_register(self, register: int, value: int) -> None:
        if not 0 <= register <= 0xFF:
            raise ValueError(f'Register out of range: {register}')
        if not 0 <= value <= 0xFF:
            raise ValueError(f'Value out of range: {value}')
        if self._descriptor is None:
            raise OSError('I2C bus is closed')
        written = os.write(self._descriptor, bytes([register, value]))
        if written != 2:
            raise OSError(f'Short I2C write: {written} of 2 bytes')

    def close(self) -> None:
        if self._descriptor is None:
            return
        descriptor, self._descriptor = self._descriptor, None
        os.close(descriptor)
