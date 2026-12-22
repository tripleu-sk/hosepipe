import os
import tempfile
import unittest

from hosepipe.hardware.contract import ZONE_TO_BIT
from hosepipe.simulator.board_state import BoardState, read_board_state, write_board_state


class BoardStateTest(unittest.TestCase):
    def test_disabled_outputs_energise_nothing(self):
        state = BoardState(outputs_enabled=False, latched=0xFFFF)
        self.assertEqual(state.valve_outputs, 0)
        self.assertEqual(state.energised_zones, ())

    def test_zone_bits_are_reported_as_zones_and_other_bits_as_unwired(self):
        state = BoardState(outputs_enabled=True, latched=1 << ZONE_TO_BIT[3] | 1 << ZONE_TO_BIT[1] | 1 << 2)
        self.assertEqual(state.energised_zones, (1, 3))
        self.assertEqual(state.energised_unwired_bits, (2,))

    def test_written_state_is_read_back(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'board.json')
            self.assertIsNone(read_board_state(path))
            write_board_state(path, BoardState(True, 0x2000))
            self.assertEqual(read_board_state(path), BoardState(True, 0x2000))
            self.assertEqual(os.listdir(directory), ['board.json'])

    def test_foreign_content_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'board.json')
            for content in ('', '[]', '{"outputs_enabled": 1, "latched": 0}', '{"outputs_enabled": true, "latched": 65536}',
                            '{"outputs_enabled": true, "latched": true}'):
                with open(path, 'w', encoding='utf-8') as file:
                    file.write(content)
                with self.assertRaises(ValueError, msg=content):
                    read_board_state(path)


if __name__ == '__main__':
    unittest.main()
