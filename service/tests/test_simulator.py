import unittest

from hosepipe.hardware.simulator import SimulatedRegisterLines


class SimulatedRegisterLinesTest(unittest.TestCase):
    def test_power_on_garbage_is_invisible_while_outputs_disabled(self):
        lines = SimulatedRegisterLines(power_on_garbage=0xFFFF)
        self.assertEqual(lines.valve_outputs, 0)
        self.assertEqual(lines.history, [0])

    def test_enabling_outputs_before_clearing_exposes_garbage(self):
        lines = SimulatedRegisterLines(power_on_garbage=0x00F0)
        lines.set_outputs_enabled(True)
        self.assertEqual(lines.history, [0, 0x00F0])

    def test_write_latches_zero_while_reset_asserted(self):
        lines = SimulatedRegisterLines()
        lines.write(0x8000)
        lines.set_outputs_enabled(True)
        self.assertEqual(lines.valve_outputs, 0)

    def test_write_rejects_more_than_sixteen_bits(self):
        with self.assertRaises(ValueError):
            SimulatedRegisterLines().write(1 << 16)

    def test_close_disables_outputs(self):
        lines = SimulatedRegisterLines()
        lines.set_reset_asserted(False)
        lines.write(0x0001)
        lines.set_outputs_enabled(True)
        lines.close()
        self.assertEqual(lines.valve_outputs, 0)
        self.assertTrue(lines.closed)


if __name__ == '__main__':
    unittest.main()
