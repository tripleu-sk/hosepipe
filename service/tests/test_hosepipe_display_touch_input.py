import os
import struct
import tempfile
import unittest

from hosepipe.display.input_events import Key, KeyPress, TouchDown, TouchMove, TouchUp
from hosepipe.display.touch_input import (
    ABS_MT_POSITION_X, ABS_MT_POSITION_Y, ABS_MT_SLOT, ABS_MT_TRACKING_ID, ABS_X, ABS_Y, BTN_TOUCH,
    BEZEL_KEY_ZONES, EV_ABS, EV_KEY, EV_SYN, SYN_DROPPED, SYN_REPORT, Calibration, KeyZone, TouchDecoder,
    find_touch_device, open_nonblocking, read_available)


def event(event_type, code, value):
    return struct.pack('<IIHHi', 1, 2, event_type, code, value)


def sync():
    return event(EV_SYN, SYN_REPORT, 0)


def touch_down(raw_x, raw_y, slot=0):
    return (event(EV_ABS, ABS_MT_SLOT, slot) + event(EV_ABS, ABS_MT_TRACKING_ID, 7)
            + event(EV_ABS, ABS_MT_POSITION_X, raw_x) + event(EV_ABS, ABS_MT_POSITION_Y, raw_y) + sync())


def move_to(raw_x, raw_y):
    return event(EV_ABS, ABS_MT_POSITION_X, raw_x) + event(EV_ABS, ABS_MT_POSITION_Y, raw_y) + sync()


def touch_up():
    return event(EV_ABS, ABS_MT_TRACKING_ID, -1) + sync()


class CalibrationTest(unittest.TestCase):
    def test_corners_and_center(self):
        calibration = Calibration()
        self.assertEqual(calibration.to_screen(28, 59), (0, 0))
        self.assertEqual(calibration.to_screen(1014, 583), (479, 271))
        self.assertEqual(calibration.to_screen(521, 321), (240, 136))

    def test_small_overshoot_is_clamped(self):
        self.assertEqual(Calibration().to_screen(20, 590), (0, 271))

    def test_far_outside_is_none(self):
        self.assertIsNone(Calibration().to_screen(1200, 300))
        self.assertIsNone(Calibration().to_screen(500, 700))


class TouchDecoderTest(unittest.TestCase):
    def setUp(self):
        self.decoder = TouchDecoder()

    def test_touch_down_emitted_once_at_report(self):
        self.assertEqual(self.decoder.feed(touch_down(28, 59)), [TouchDown(0, 0)])

    def test_up_ends_the_touch(self):
        self.assertEqual(self.decoder.feed(touch_down(28, 59) + touch_up()), [TouchDown(0, 0), TouchUp()])

    def test_record_split_across_calls(self):
        stream = touch_down(1014, 583)
        self.assertEqual(self.decoder.feed(stream[:-5]), [])
        self.assertEqual(self.decoder.feed(stream[-5:]), [TouchDown(479, 271)])

    def test_second_touch_after_release(self):
        events = self.decoder.feed(touch_down(28, 59) + touch_up() + touch_down(1014, 583))
        self.assertEqual(events, [TouchDown(0, 0), TouchUp(), TouchDown(479, 271)])

    def test_moving_finger_gives_a_move_per_new_position(self):
        events = self.decoder.feed(touch_down(28, 59) + move_to(521, 321) + move_to(521, 321) + touch_up())
        self.assertEqual(events, [TouchDown(0, 0), TouchMove(240, 136), TouchUp()])

    def test_report_without_movement_gives_nothing(self):
        self.decoder.feed(touch_down(28, 59))
        self.assertEqual(self.decoder.feed(sync()), [])

    def test_touch_down_waits_until_both_coordinates_known(self):
        first = event(EV_ABS, ABS_MT_TRACKING_ID, 1) + event(EV_ABS, ABS_MT_POSITION_X, 28) + sync()
        second = event(EV_ABS, ABS_MT_POSITION_Y, 59) + sync()
        self.assertEqual(self.decoder.feed(first), [])
        self.assertEqual(self.decoder.feed(second), [TouchDown(0, 0)])

    def test_second_tap_with_unchanged_x_still_gives_down_and_up(self):
        first = touch_down(28, 59) + touch_up()
        # The kernel drops the unchanged X: only Y and the tracking id arrive.
        second = event(EV_ABS, ABS_MT_TRACKING_ID, 8) + event(EV_ABS, ABS_MT_POSITION_Y, 583) + sync()
        self.assertEqual(self.decoder.feed(first + second + touch_up()),
                         [TouchDown(0, 0), TouchUp(), TouchDown(0, 271), TouchUp()])

    def test_second_tap_with_unchanged_y_still_gives_down_and_up(self):
        first = touch_down(28, 59) + touch_up()
        second = event(EV_ABS, ABS_MT_TRACKING_ID, 8) + event(EV_ABS, ABS_MT_POSITION_X, 1014) + sync()
        self.assertEqual(self.decoder.feed(first + second + touch_up()),
                         [TouchDown(0, 0), TouchUp(), TouchDown(479, 0), TouchUp()])

    def test_second_tap_at_exactly_the_same_point_still_gives_down_and_up(self):
        first = touch_down(521, 321) + touch_up()
        # Only the tracking id and BTN_TOUCH arrive: both coordinates are unchanged.
        second = event(EV_ABS, ABS_MT_TRACKING_ID, 8) + event(EV_KEY, BTN_TOUCH, 1) + sync()
        self.assertEqual(self.decoder.feed(first + second + touch_up()),
                         [TouchDown(240, 136), TouchUp(), TouchDown(240, 136), TouchUp()])

    def test_dropped_events_end_a_touch_that_was_down(self):
        events = self.decoder.feed(touch_down(28, 59) + event(EV_SYN, SYN_DROPPED, 0))
        self.assertEqual(events, [TouchDown(0, 0), TouchUp()])

    def test_dropped_events_without_a_touch_give_nothing_and_decoding_continues(self):
        self.assertEqual(self.decoder.feed(event(EV_SYN, SYN_DROPPED, 0)), [])
        self.assertEqual(self.decoder.feed(touch_down(28, 59)), [TouchDown(0, 0)])

    def test_touch_after_dropped_events_is_a_new_touch(self):
        stream = touch_down(28, 59) + event(EV_SYN, SYN_DROPPED, 0) + touch_down(1014, 583) + touch_up()
        self.assertEqual(self.decoder.feed(stream), [TouchDown(0, 0), TouchUp(), TouchDown(479, 271), TouchUp()])

    def test_reset_ends_a_contact_whose_lift_up_will_never_come(self):
        self.assertEqual(self.decoder.feed(touch_down(28, 59)), [TouchDown(0, 0)])
        self.decoder.reset()
        self.assertEqual(self.decoder.feed(touch_up()), [])
        self.assertEqual(self.decoder.feed(touch_down(1014, 583)), [TouchDown(479, 271)])

    def test_reset_drops_a_half_read_event(self):
        stream = touch_down(1014, 583)
        self.decoder.feed(stream[:-5])
        self.decoder.reset()
        self.assertEqual(self.decoder.feed(touch_down(28, 59)), [TouchDown(0, 0)])

    def test_contact_that_ends_before_both_coordinates_gives_nothing(self):
        first = event(EV_ABS, ABS_MT_TRACKING_ID, 1) + event(EV_ABS, ABS_MT_POSITION_X, 28) + sync()
        self.assertEqual(self.decoder.feed(first + touch_up()), [])
        self.assertEqual(self.decoder.feed(touch_down(28, 59)), [TouchDown(0, 0)])

    def test_out_of_display_touch_gives_nothing_for_its_whole_duration(self):
        self.assertEqual(self.decoder.feed(touch_down(1200, 300) + move_to(500, 300) + touch_up()), [])
        self.assertEqual(self.decoder.feed(touch_down(28, 59)), [TouchDown(0, 0)])

    def test_move_off_the_screen_keeps_the_last_valid_position_and_up_arrives(self):
        events = self.decoder.feed(touch_down(521, 321) + move_to(1200, 321) + move_to(1200, 700) + touch_up())
        self.assertEqual(events, [TouchDown(240, 136), TouchUp()])

    def test_coming_back_after_leaving_the_screen_moves_again(self):
        events = self.decoder.feed(touch_down(521, 321) + move_to(1200, 321) + move_to(28, 59))
        self.assertEqual(events, [TouchDown(240, 136), TouchMove(0, 0)])

    def test_other_slots_are_ignored(self):
        self.assertEqual(self.decoder.feed(touch_down(28, 59, slot=1)), [])

    def test_multi_touch_device_with_single_touch_emulation_gives_one_touch(self):
        stream = (event(EV_ABS, ABS_MT_TRACKING_ID, 3) + event(EV_ABS, ABS_MT_POSITION_X, 28)
                  + event(EV_ABS, ABS_MT_POSITION_Y, 59) + event(EV_KEY, BTN_TOUCH, 1)
                  + event(EV_ABS, ABS_X, 28) + event(EV_ABS, ABS_Y, 59) + sync())
        self.assertEqual(self.decoder.feed(stream), [TouchDown(0, 0)])

    def test_single_touch_protocol(self):
        down = event(EV_KEY, BTN_TOUCH, 1) + event(EV_ABS, ABS_X, 1014) + event(EV_ABS, ABS_Y, 583) + sync()
        up = event(EV_KEY, BTN_TOUCH, 0) + sync()
        self.assertEqual(self.decoder.feed(down + up + down),
                         [TouchDown(479, 271), TouchUp(), TouchDown(479, 271)])

    def test_key_codes_fire_on_key_down_only(self):
        decoder = TouchDecoder(key_codes={102: Key.HOME})
        stream = event(EV_KEY, 102, 1) + event(EV_KEY, 102, 0) + event(EV_KEY, 999, 1)
        self.assertEqual(decoder.feed(stream), [KeyPress(Key.HOME)])

    def test_key_zone_wins_over_calibration(self):
        zone = KeyZone(1020, 100, 1100, 200, Key.BACK)
        decoder = TouchDecoder(key_zones=(zone,))
        self.assertEqual(decoder.feed(touch_down(1050, 150)), [KeyPress(Key.BACK)])
        self.assertEqual(decoder.feed(touch_up() + touch_down(28, 59)), [TouchDown(0, 0)])

    def test_touch_starting_in_a_key_zone_is_only_a_key_press_wherever_it_moves(self):
        zone = KeyZone(1020, 100, 1100, 200, Key.BACK)
        decoder = TouchDecoder(key_zones=(zone,))
        events = decoder.feed(touch_down(1050, 150) + move_to(521, 321) + move_to(28, 59) + touch_up())
        self.assertEqual(events, [KeyPress(Key.BACK)])

    def test_touch_moving_into_a_key_zone_stays_a_touch(self):
        zone = KeyZone(1020, 100, 1100, 200, Key.BACK)
        decoder = TouchDecoder(key_zones=(zone,))
        events = decoder.feed(touch_down(521, 321) + move_to(1030, 150) + touch_up())
        self.assertEqual(events, [TouchDown(240, 136), TouchMove(479, 47), TouchUp()])


class BoardKeyZonesTest(unittest.TestCase):
    def test_the_points_measured_on_the_board_are_the_five_keys(self):
        measured = {(1120, 767): Key.HELP, (1184, 767): Key.ZONES, (1279, 767): Key.SETTINGS,
                    (1120, 672): Key.BACK, (1180, 669): Key.HOME}
        for (raw_x, raw_y), key in measured.items():
            decoder = TouchDecoder(key_zones=BEZEL_KEY_ZONES)
            self.assertEqual(decoder.feed(touch_down(raw_x, raw_y) + touch_up()), [KeyPress(key)])

    def test_the_screen_corners_are_not_keys(self):
        decoder = TouchDecoder(key_zones=BEZEL_KEY_ZONES)
        self.assertEqual(decoder.feed(touch_down(1014, 583) + touch_up()), [TouchDown(479, 271), TouchUp()])


class FindTouchDeviceTest(unittest.TestCase):
    def make_tree(self, directory, names):
        for entry, name in names.items():
            os.makedirs(os.path.join(directory, entry, 'device'))
            with open(os.path.join(directory, entry, 'device', 'name'), 'w') as name_file:
                name_file.write(name + '\n')

    def test_finds_by_name_fragment_case_insensitive(self):
        with tempfile.TemporaryDirectory() as directory:
            self.make_tree(directory, {'event0': 'gpio-keys', 'event1': 'generic ft5x06 (79)'})
            os.makedirs(os.path.join(directory, 'mouse0'))
            self.assertEqual(find_touch_device(directory, '/dev/input'), '/dev/input/event1')

    def test_no_match_lists_names(self):
        with tempfile.TemporaryDirectory() as directory:
            self.make_tree(directory, {'event0': 'gpio-keys'})
            with self.assertRaisesRegex(LookupError, 'gpio-keys'):
                find_touch_device(directory)


class DescriptorTest(unittest.TestCase):
    def test_read_available_returns_empty_when_nothing_to_read(self):
        read_end, write_end = os.pipe()
        try:
            os.set_blocking(read_end, False)
            self.assertEqual(read_available(read_end), b'')
            os.write(write_end, b'abc')
            self.assertEqual(read_available(read_end), b'abc')
        finally:
            os.close(read_end)
            os.close(write_end)

    def test_open_nonblocking_does_not_block_on_empty_fifo(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'fifo')
            os.mkfifo(path)
            file_descriptor = open_nonblocking(path)
            try:
                self.assertEqual(read_available(file_descriptor), b'')
            finally:
                os.close(file_descriptor)


if __name__ == '__main__':
    unittest.main()
