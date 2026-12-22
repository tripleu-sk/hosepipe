import os
import tempfile
import unittest
from unittest import mock

from hosepipe.simulator import valved as simulator_valved
from hosepipe.simulator.board_state import BoardState, read_board_state
from hosepipe.simulator.shift_registers import SimulatedShiftRegisters

LOGGER_NAME = 'hosepipe.simulator.valved'


class BoardFileWriterTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        self.path = os.path.join(self.directory, 'board.json')

    def test_writes_what_read_board_state_reads_back(self):
        simulator_valved.board_file_writer(self.path)(BoardState(True, 0x0010))
        self.assertEqual(read_board_state(self.path), BoardState(True, 0x0010))

    def test_a_write_failure_is_logged_and_does_not_raise(self):
        write = simulator_valved.board_file_writer(os.path.join(self.directory, 'missing', 'board.json'))
        with self.assertLogs(LOGGER_NAME, 'ERROR'):
            write(BoardState(True, 0))

    def test_removal_deletes_the_file_and_tolerates_a_missing_one(self):
        simulator_valved.board_file_writer(self.path)(BoardState(False, 0))
        simulator_valved.remove_board_file(self.path)
        self.assertFalse(os.path.exists(self.path))
        simulator_valved.remove_board_file(self.path)


class MainTest(unittest.TestCase):
    def test_the_daemon_gets_the_simulated_registers_and_the_file_is_removed_at_the_end(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'board.json')
            seen = {}

            def daemon_main(new_line_driver):
                registers = new_line_driver()
                self.assertIsInstance(registers, SimulatedShiftRegisters)
                seen['during'] = read_board_state(path)

            with mock.patch.dict(os.environ, {simulator_valved.BOARD_FILE_ENVIRONMENT_VARIABLE: path}), \
                    mock.patch.object(simulator_valved.valved, 'main', daemon_main):
                simulator_valved.main()
            self.assertEqual(seen['during'], BoardState(False, 0xA5A5))
            self.assertFalse(os.path.exists(path))


if __name__ == '__main__':
    unittest.main()
