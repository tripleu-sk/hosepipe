import unittest

from hosepipe.hardware.contract import ZONE_COUNT, ZONE_TO_BIT
from hosepipe.hardware.gpio_lines import CLOCK, DATA, LATCH, OUTPUT_ENABLE, RESET, BitBangRegisterLines
from hosepipe.hardware.valve_bank import ValveBank
from hosepipe.simulator.board_state import BoardState
from hosepipe.simulator.shift_registers import SimulatedShiftRegisters

POWER_ON = 0xA5A5


def make_registers():
    states = []
    return SimulatedShiftRegisters(states.append, POWER_ON), states


def shift_in(registers, bits):
    for index in range(15, -1, -1):
        registers.set_physical_level(DATA, bool(bits >> index & 1))
        registers.set_physical_level(CLOCK, True)
        registers.set_physical_level(CLOCK, False)


def pulse_latch(registers):
    registers.set_physical_level(LATCH, True)
    registers.set_physical_level(LATCH, False)


class ChipTest(unittest.TestCase):
    def test_starts_safe_with_the_power_on_content_reported_once(self):
        registers, states = make_registers()
        self.assertEqual(states, [BoardState(False, POWER_ON)])
        self.assertEqual(registers.state.valve_outputs, 0)

    def test_the_first_bit_shifted_ends_up_in_bit_15(self):
        registers, _ = make_registers()
        registers.set_physical_level(RESET, True)
        shift_in(registers, 0x8001)
        pulse_latch(registers)
        self.assertEqual(registers.state.latched, 0x8001)

    def test_no_shift_while_reset_is_low(self):
        registers, _ = make_registers()
        shift_in(registers, 0xFFFF)
        pulse_latch(registers)
        self.assertEqual(registers.state.latched, 0)

    def test_reset_clears_the_shift_stage_at_once_but_not_the_latched_stage(self):
        registers, _ = make_registers()
        registers.set_physical_level(RESET, True)
        shift_in(registers, 0xFFFF)
        registers.set_physical_level(RESET, False)
        pulse_latch(registers)
        self.assertEqual(registers.state.latched, 0)
        registers.set_physical_level(RESET, True)
        shift_in(registers, 0x0003)
        pulse_latch(registers)
        registers.set_physical_level(RESET, False)
        self.assertEqual(registers.state.latched, 3)

    def test_latch_copies_only_on_the_rising_edge(self):
        registers, _ = make_registers()
        registers.set_physical_level(RESET, True)
        shift_in(registers, 0x0001)
        registers.set_physical_level(LATCH, True)
        self.assertEqual(registers.state.latched, 1)
        shift_in(registers, 0x0002)
        registers.set_physical_level(LATCH, True)  # still high: no edge
        registers.set_physical_level(LATCH, False)  # falling edge
        self.assertEqual(registers.state.latched, 1)

    def test_clock_shifts_only_on_the_rising_edge(self):
        registers, _ = make_registers()
        registers.set_physical_level(RESET, True)
        registers.set_physical_level(DATA, True)
        registers.set_physical_level(CLOCK, True)
        registers.set_physical_level(CLOCK, True)  # already high
        registers.set_physical_level(CLOCK, False)  # falling edge
        pulse_latch(registers)
        self.assertEqual(registers.state.latched, 1)

    def test_outputs_are_enabled_by_a_low_output_enable(self):
        registers, _ = make_registers()
        registers.set_physical_level(OUTPUT_ENABLE, False)
        self.assertTrue(registers.state.outputs_enabled)

    def test_on_change_fires_only_for_a_real_change(self):
        registers, states = make_registers()
        registers.set_physical_level(DATA, True)
        registers.set_physical_level(CLOCK, True)
        registers.set_physical_level(OUTPUT_ENABLE, True)  # already high
        self.assertEqual(len(states), 1)
        registers.set_physical_level(OUTPUT_ENABLE, False)
        self.assertEqual(states[-1], BoardState(True, POWER_ON))
        self.assertEqual(len(states), 2)

    def test_unknown_line(self):
        registers, _ = make_registers()
        with self.assertRaises(ValueError):
            registers.set_physical_level('bogus', True)

    def test_close_disables_the_outputs_reports_it_and_refuses_further_use(self):
        registers, states = make_registers()
        registers.set_physical_level(OUTPUT_ENABLE, False)
        registers.close()
        self.assertEqual(states[-1], BoardState(False, POWER_ON))
        with self.assertRaises(RuntimeError):
            registers.set_physical_level(DATA, True)


class RealDriverStackTest(unittest.TestCase):
    """The real bit-bang lines and valve bank on top of the model."""

    def setUp(self):
        self.registers, self.states = make_registers()
        self.bank = ValveBank(BitBangRegisterLines(self.registers))

    def test_power_on_garbage_never_reaches_an_enabled_output(self):
        self.bank.start()
        self.assertEqual(self.registers.state, BoardState(True, 0))
        self.assertTrue(all(state.valve_outputs == 0 for state in self.states))

    def test_every_zone_energises_only_its_own_bit(self):
        self.bank.start()
        for zone in range(1, ZONE_COUNT + 1):
            self.bank.open_zone(zone)
            self.assertEqual(self.registers.state.valve_outputs, 1 << ZONE_TO_BIT[zone])
            self.assertEqual(self.registers.state.energised_zones, (zone,))
        self.assertTrue(all(len(state.energised_bits) <= 1 for state in self.states))

    def test_close_all_and_shutdown(self):
        self.bank.start()
        self.bank.open_zone(3)
        self.bank.close_all()
        self.assertEqual(self.registers.state.valve_outputs, 0)
        self.bank.open_zone(4)
        self.bank.shutdown()
        self.assertFalse(self.registers.state.outputs_enabled)
        self.assertEqual(self.registers.state.valve_outputs, 0)


if __name__ == '__main__':
    unittest.main()
