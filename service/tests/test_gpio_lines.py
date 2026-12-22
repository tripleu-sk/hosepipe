import os
import tempfile
import unittest

from hosepipe.hardware.gpio_lines import (
    CLOCK, DATA, LATCH, LINE_LOCATIONS, OUTPUT_ENABLE, RESET, BitBangRegisterLines, LineLocation, find_chip_path,
)


class RecordingDriver:
    def __init__(self):
        self.calls = []

    def set_physical_level(self, line_name, high):
        self.calls.append((line_name, high))

    def close(self):
        self.calls.append(('close', None))


class FindChipPathTest(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        root = self._temporary.name
        self.sysfs = os.path.join(root, 'devices')
        os.makedirs(self.sysfs)
        for chip, bank in (('gpiochip2', '481ae000.gpio'), ('gpiochip3', '44e07000.gpio')):
            target = os.path.join(root, 'platform', bank, 'gpio', chip)
            os.makedirs(target)
            os.symlink(target, os.path.join(self.sysfs, chip))

    def test_finds_chip_by_bank_address(self):
        self.assertEqual(find_chip_path('481ae000', self.sysfs, '/dev'), '/dev/gpiochip2')
        self.assertEqual(find_chip_path('44e07000', self.sysfs, '/dev'), '/dev/gpiochip3')

    def test_unknown_address_raises(self):
        with self.assertRaisesRegex(LookupError, 'deadbeef'):
            find_chip_path('deadbeef', self.sysfs)

    def test_missing_directory_raises(self):
        with self.assertRaisesRegex(LookupError, '481ae000'):
            find_chip_path('481ae000', os.path.join(self.sysfs, 'nope'))


class BitBangRegisterLinesTest(unittest.TestCase):
    def setUp(self):
        self.driver = RecordingDriver()
        self.lines = BitBangRegisterLines(self.driver)

    def test_construction_makes_no_driver_calls(self):
        self.assertEqual(self.driver.calls, [])

    def test_write_shifts_bit_15_first_then_latches(self):
        self.lines.write(0x8001)
        expected = []
        for level in [True] + [False] * 14 + [True]:
            expected += [(DATA, level), (CLOCK, True), (CLOCK, False)]
        expected += [(LATCH, True), (LATCH, False)]
        self.assertEqual(self.driver.calls, expected)

    def test_write_out_of_range_raises_without_driver_calls(self):
        for bits in (-1, 1 << 16):
            with self.assertRaises(ValueError):
                self.lines.write(bits)
        self.assertEqual(self.driver.calls, [])

    def test_outputs_enabled_is_active_low(self):
        self.lines.set_outputs_enabled(True)
        self.lines.set_outputs_enabled(False)
        self.assertEqual(self.driver.calls, [(OUTPUT_ENABLE, False), (OUTPUT_ENABLE, True)])

    def test_reset_asserted_is_active_low(self):
        self.lines.set_reset_asserted(True)
        self.lines.set_reset_asserted(False)
        self.assertEqual(self.driver.calls, [(RESET, False), (RESET, True)])

    def test_close_disables_outputs_then_closes_driver(self):
        self.lines.close()
        self.assertEqual(self.driver.calls, [(OUTPUT_ENABLE, True), ('close', None)])


class LineLocationsTest(unittest.TestCase):
    def test_locations_match_the_vendor_driver(self):
        # rainmachine-valves.ko, rmvalves_hardcoded_platform_data: data gpio 19, clock 113, output enable 110,
        # strobe 111, reset 112 (bank 0 at 44e07000, bank 3 at 481ae000, 32 lines per bank). The roles assumed
        # before energised the wrong terminals on the board (2026-12-13).
        self.assertEqual(LINE_LOCATIONS, {
            OUTPUT_ENABLE: LineLocation('481ae000', 14),
            RESET: LineLocation('481ae000', 16),
            CLOCK: LineLocation('481ae000', 17),
            DATA: LineLocation('44e07000', 19),
            LATCH: LineLocation('481ae000', 15),
        })


if __name__ == '__main__':
    unittest.main()
