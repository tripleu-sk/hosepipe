import unittest

from hosepipe.hardware.contract import ZoneError
from hosepipe.hardware.simulator import SimulatedRegisterLines
from hosepipe.hardware.valve_bank import ValveBank


class ValveBankTest(unittest.TestCase):
    def setUp(self):
        self.lines = SimulatedRegisterLines(power_on_garbage=0xFFFF)
        self.bank = ValveBank(self.lines)

    def test_construction_does_no_io(self):
        self.assertFalse(self.lines.outputs_enabled)
        self.assertTrue(self.lines.reset_asserted)
        self.assertEqual(self.lines.latched, 0xFFFF)

    def test_start_never_exposes_garbage_and_enables_outputs(self):
        self.bank.start()
        self.assertEqual(self.lines.history, [0])
        self.assertTrue(self.lines.outputs_enabled)
        self.assertIsNone(self.bank.open_zone_number)

    def test_zone_one_is_bit_fifteen(self):
        self.bank.start()
        self.bank.open_zone(1)
        self.assertEqual(self.lines.valve_outputs, 1 << 15)
        self.assertEqual(self.bank.open_zone_number, 1)

    def test_zone_eight_is_bit_zero(self):
        self.bank.start()
        self.bank.open_zone(8)
        self.assertEqual(self.lines.valve_outputs, 1)

    def test_switching_zone_never_energises_two_outputs(self):
        self.bank.start()
        self.bank.open_zone(3)
        self.bank.open_zone(5)
        self.assertEqual(self.lines.valve_outputs, 1 << 11)
        for value in self.lines.history:
            self.assertLessEqual(bin(value).count('1'), 1)

    def test_close_all_turns_everything_off(self):
        self.bank.start()
        self.bank.open_zone(2)
        self.bank.close_all()
        self.assertEqual(self.lines.valve_outputs, 0)
        self.assertIsNone(self.bank.open_zone_number)

    def test_operations_before_start_raise_runtime_error(self):
        with self.assertRaises(RuntimeError):
            self.bank.open_zone(1)
        with self.assertRaises(RuntimeError):
            self.bank.close_all()

    def test_invalid_zones_raise_and_leave_outputs_unchanged(self):
        self.bank.start()
        self.bank.open_zone(4)
        for bad_zone in (0, 13, -1, True, '1'):
            with self.subTest(zone=bad_zone):
                with self.assertRaises(ZoneError):
                    self.bank.open_zone(bad_zone)
                self.assertEqual(self.lines.valve_outputs, 1 << 14)
                self.assertEqual(self.bank.open_zone_number, 4)

    def test_shutdown_turns_off_closes_lines_and_is_idempotent(self):
        self.bank.start()
        self.bank.open_zone(6)
        self.bank.shutdown()
        self.assertEqual(self.lines.valve_outputs, 0)
        self.assertTrue(self.lines.closed)
        self.bank.shutdown()
        with self.assertRaises(RuntimeError):
            self.bank.open_zone(1)

    def test_shutdown_without_start_still_closes_lines(self):
        self.bank.shutdown()
        self.assertTrue(self.lines.closed)


if __name__ == '__main__':
    unittest.main()
