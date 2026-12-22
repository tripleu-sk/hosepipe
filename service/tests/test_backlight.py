import os
import tempfile
import unittest
from unittest import mock

from hosepipe.hardware.backlight import Backlight, LinuxI2cRegisterBus, find_bus_device


class RecordingBus:
    def __init__(self):
        self.writes = []
        self.closed = False

    def write_register(self, register, value):
        self.writes.append((register, value))

    def close(self):
        self.closed = True


class BacklightTest(unittest.TestCase):
    def setUp(self):
        self.bus = RecordingBus()
        self.backlight = Backlight(self.bus)

    def test_zero_disables_sink_only(self):
        self.backlight.set_percent(0)
        self.assertEqual(self.bus.writes, [(0x07, 0x03)])

    def test_duty_is_written_before_enabling_sink(self):
        for percent, duty in ((1, 0), (40, 39), (100, 99)):
            with self.subTest(percent=percent):
                self.bus.writes.clear()
                self.backlight.set_percent(percent)
                self.assertEqual(self.bus.writes, [(0x08, duty), (0x07, 0x0B)])

    def test_invalid_percent_raises_without_writes(self):
        for percent in (-1, 101, True, 40.0):
            with self.subTest(percent=percent):
                with self.assertRaises(ValueError):
                    self.backlight.set_percent(percent)
        self.assertEqual(self.bus.writes, [])

    def test_close_closes_bus_without_writes(self):
        self.backlight.close()
        self.assertTrue(self.bus.closed)
        self.assertEqual(self.bus.writes, [])


class FindBusDeviceTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = os.path.realpath(temporary.name)
        self.sysfs = os.path.join(self.root, 'sysfs')
        os.mkdir(self.sysfs)
        for name, target in (('i2c-0', '44e0b000.i2c'), ('i2c-1', '4802a000.i2c'), ('0-0024', '44e0b000.i2c')):
            os.makedirs(os.path.join(self.root, 'real', target, name), exist_ok=True)
            os.symlink(os.path.join(self.root, 'real', target, name), os.path.join(self.sysfs, name))

    def test_returns_device_of_matching_bus(self):
        self.assertEqual(find_bus_device('44e0b000', self.sysfs, '/dev'), '/dev/i2c-0')
        self.assertEqual(find_bus_device('4802a000', self.sysfs, '/dev'), '/dev/i2c-1')

    def test_entry_not_named_like_adapter_is_ignored(self):
        os.remove(os.path.join(self.sysfs, 'i2c-0'))
        with self.assertRaises(LookupError):
            find_bus_device('44e0b000', self.sysfs, '/dev')

    def test_unknown_address_raises(self):
        with self.assertRaises(LookupError) as raised:
            find_bus_device('deadbeef', self.sysfs, '/dev')
        self.assertIn('deadbeef', str(raised.exception))

    def test_missing_directory_raises(self):
        with self.assertRaises(LookupError):
            find_bus_device('44e0b000', os.path.join(self.root, 'absent'), '/dev')


class LinuxI2cRegisterBusTest(unittest.TestCase):
    def open_bus(self):
        with mock.patch('os.open', return_value=42), mock.patch('fcntl.ioctl'):
            return LinuxI2cRegisterBus('/dev/i2c-0')

    def test_out_of_range_register_or_value_rejected(self):
        bus = self.open_bus()
        with mock.patch('os.write') as write:
            for register, value in ((256, 0), (-1, 0), (0, 256), (0, -1)):
                with self.subTest(register=register, value=value):
                    with self.assertRaises(ValueError):
                        bus.write_register(register, value)
            write.assert_not_called()

    def test_writes_register_and_value_as_two_bytes(self):
        bus = self.open_bus()
        with mock.patch('os.write', return_value=2) as write:
            bus.write_register(0x08, 39)
        write.assert_called_once_with(42, bytes([0x08, 39]))

    def test_short_write_raises(self):
        bus = self.open_bus()
        with mock.patch('os.write', return_value=1):
            with self.assertRaises(OSError):
                bus.write_register(0x08, 39)

    def test_failed_ioctl_closes_descriptor(self):
        with mock.patch('os.open', return_value=42), \
                mock.patch('fcntl.ioctl', side_effect=OSError('busy')), \
                mock.patch('os.close') as close:
            with self.assertRaises(OSError):
                LinuxI2cRegisterBus('/dev/i2c-0')
        close.assert_called_once_with(42)

    def test_close_is_idempotent(self):
        bus = self.open_bus()
        with mock.patch('os.close') as close:
            bus.close()
            bus.close()
        close.assert_called_once_with(42)


if __name__ == '__main__':
    unittest.main()
