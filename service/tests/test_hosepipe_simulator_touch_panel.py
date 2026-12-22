import os
import struct
import tempfile
import unittest
import unittest.mock

from hosepipe.display.input_events import (BEZEL_KEY_CODES, SCREEN_HEIGHT, SCREEN_WIDTH, Key, KeyPress, TouchDown,
                                           TouchMove, TouchUp)
from hosepipe.display.touch_input import (ABS_MT_POSITION_X, ABS_MT_SLOT, ABS_MT_TRACKING_ID, BTN_TOUCH, EV_ABS,
                                          EV_KEY, EV_SYN, SYN_REPORT, Calibration, TouchDecoder, find_touch_device)
from hosepipe.simulator import touch_panel
from hosepipe.simulator.touch_panel import (TouchPanelError, TouchSequenceError, VirtualTouchPanel, down_events,
                                            lazy_writer, move_events, open_uinput_device, up_events)

CORNERS = [(0, 0), (SCREEN_WIDTH - 1, 0), (0, SCREEN_HEIGHT - 1), (SCREEN_WIDTH - 1, SCREEN_HEIGHT - 1)]
CENTRE = (SCREEN_WIDTH // 2, SCREEN_HEIGHT // 2)


def as_bytes(events):
    return b''.join(touch_panel.pack_event(event) for event in events)


def decode(events):
    return TouchDecoder().feed(as_bytes(events))


class IoctlNumberTest(unittest.TestCase):
    def test_numbers_match_the_kernel_headers_on_arm(self):
        self.assertEqual(touch_panel.UI_DEV_CREATE, 0x5501)
        self.assertEqual(touch_panel.UI_DEV_DESTROY, 0x5502)
        self.assertEqual(touch_panel.UI_DEV_SETUP, 0x405C5503)
        self.assertEqual(touch_panel.UI_ABS_SETUP, 0x401C5504)
        self.assertEqual(touch_panel.UI_SET_EVBIT, 0x40045564)
        self.assertEqual(touch_panel.UI_SET_KEYBIT, 0x40045565)
        self.assertEqual(touch_panel.UI_SET_ABSBIT, 0x40045567)
        self.assertEqual(touch_panel.UI_SET_PROPBIT, 0x4004556E)


class PackingTest(unittest.TestCase):
    def test_device_setup_is_92_bytes_with_the_virtual_bus_and_the_name(self):
        packed = touch_panel.pack_device_setup()
        self.assertEqual(len(packed), 0x5C)
        self.assertEqual(struct.unpack_from('<HHHH', packed), (0x06, 0, 0, 0))
        self.assertEqual(packed[8:88].rstrip(b'\0'), b'Hosepipe simulated edt-ft5x06 touch')
        self.assertEqual(packed[88:], bytes(4))

    def test_the_device_name_is_found_by_the_display_application(self):
        with tempfile.TemporaryDirectory() as directory:
            os.makedirs(os.path.join(directory, 'event3', 'device'))
            with open(os.path.join(directory, 'event3', 'device', 'name'), 'w') as name_file:
                name_file.write(touch_panel.DEVICE_NAME + '\n')
            self.assertEqual(find_touch_device(directory, '/dev/input'), '/dev/input/event3')

    def test_abs_setup_is_28_bytes_with_the_limits_in_place(self):
        packed = touch_panel.pack_abs_setup(ABS_MT_TRACKING_ID, 0, 65535)
        self.assertEqual(len(packed), 0x1C)
        self.assertEqual(struct.unpack('<H2x6i', packed), (ABS_MT_TRACKING_ID, 0, 0, 65535, 0, 0, 0))

    def test_event_is_16_bytes_with_a_zero_timestamp(self):
        self.assertEqual(touch_panel.pack_event((EV_ABS, ABS_MT_POSITION_X, 300)),
                         struct.pack('<IIHHi', 0, 0, EV_ABS, ABS_MT_POSITION_X, 300))

    def test_declared_ranges_cover_the_calibration(self):
        calibration = Calibration()
        limits = {code: maximum for code, _, maximum in touch_panel.ABS_AXES}
        self.assertGreaterEqual(limits[ABS_MT_POSITION_X], calibration.raw_x_right)
        self.assertGreaterEqual(limits[touch_panel.ABS_MT_POSITION_Y], calibration.raw_y_bottom)
        self.assertEqual(limits[ABS_MT_SLOT], 0)


class EventSequenceTest(unittest.TestCase):
    def test_down_events_in_the_order_of_a_real_controller(self):
        events = down_events(100, 50, tracking_id=7)
        self.assertEqual([(kind, code) for kind, code, _ in events], [
            (EV_ABS, ABS_MT_SLOT), (EV_ABS, ABS_MT_TRACKING_ID), (EV_ABS, ABS_MT_POSITION_X),
            (EV_ABS, touch_panel.ABS_MT_POSITION_Y), (EV_KEY, BTN_TOUCH), (EV_ABS, touch_panel.ABS_X),
            (EV_ABS, touch_panel.ABS_Y), (EV_SYN, SYN_REPORT)])
        self.assertEqual([events[0][2], events[1][2], events[4][2]], [0, 7, 1])

    def test_move_events_carry_no_tracking_id_or_button(self):
        codes = [(kind, code) for kind, code, _ in move_events(100, 50)]
        self.assertEqual(codes, [(EV_ABS, ABS_MT_SLOT), (EV_ABS, ABS_MT_POSITION_X),
                                 (EV_ABS, touch_panel.ABS_MT_POSITION_Y), (EV_ABS, touch_panel.ABS_X),
                                 (EV_ABS, touch_panel.ABS_Y), (EV_SYN, SYN_REPORT)])

    def test_up_events_release_the_tracking_id(self):
        self.assertEqual(up_events(), [(EV_ABS, ABS_MT_SLOT, 0), (EV_ABS, ABS_MT_TRACKING_ID, -1),
                                       (EV_KEY, BTN_TOUCH, 0), (EV_SYN, SYN_REPORT, 0)])

    def test_every_position_round_trips_through_the_real_decoder(self):
        points = [*CORNERS, CENTRE,
                  *((x, y) for x in range(0, SCREEN_WIDTH, 7) for y in range(0, SCREEN_HEIGHT, 5))]
        for x, y in points:
            decoded = decode(down_events(x, y, 0))
            self.assertEqual(len(decoded), 1, (x, y))
            tap = decoded[0]
            self.assertIsInstance(tap, TouchDown)
            self.assertLessEqual(abs(tap.x - x), 1, (x, y))
            self.assertLessEqual(abs(tap.y - y), 1, (x, y))

    def test_raw_positions_stay_inside_the_declared_ranges(self):
        for x, y in CORNERS:
            for value in touch_panel.raw_position(x, y, Calibration()):
                self.assertTrue(0 <= value <= touch_panel.RAW_AXIS_MAXIMUM)


class VirtualTouchPanelTest(unittest.TestCase):
    def setUp(self):
        self.written = []
        self.panel = VirtualTouchPanel(self.written.append)

    def test_a_touch_writes_down_move_and_up(self):
        self.panel.down(10, 20)
        self.panel.move(30, 40)
        self.panel.up()
        self.assertEqual(len(self.written), 3)
        self.assertEqual(self.written[0][1][2], 0)
        self.assertEqual(self.written[2], up_events())

    def test_the_decoder_sees_down_move_and_up(self):
        self.panel.down(10, 20)
        self.panel.move(30, 40)
        self.panel.up()
        decoder = TouchDecoder()
        decoded = [event for events in self.written for event in decoder.feed(as_bytes(events))]
        self.assertEqual([type(event) for event in decoded], [TouchDown, TouchMove, TouchUp])

    def test_a_key_press_writes_press_and_release_with_a_report_after_each(self):
        self.panel.press_key(Key.ZONES)
        self.assertEqual(self.written, [[(EV_KEY, 59, 1), (EV_SYN, SYN_REPORT, 0),
                                         (EV_KEY, 59, 0), (EV_SYN, SYN_REPORT, 0)]])

    def test_the_decoder_turns_every_key_into_one_key_press(self):
        for key in Key:
            decoder = TouchDecoder(key_codes=BEZEL_KEY_CODES)
            self.written.clear()
            self.panel.press_key(key)
            self.assertEqual(decoder.feed(as_bytes(self.written[0])), [KeyPress(key)])

    def test_keys_do_not_disturb_a_touch_in_progress(self):
        decoder = TouchDecoder(key_codes=BEZEL_KEY_CODES)
        self.panel.down(10, 20)
        self.panel.press_key(Key.HOME)
        self.panel.move(30, 40)
        self.panel.up()
        decoded = [event for events in self.written for event in decoder.feed(as_bytes(events))]
        self.assertEqual([type(event) for event in decoded], [TouchDown, KeyPress, TouchMove, TouchUp])

    def test_every_key_code_is_declared_on_the_virtual_device(self):
        declared = []
        with unittest.mock.patch.object(touch_panel.fcntl, 'ioctl',
                                        lambda descriptor, request, argument=0: declared.append((request, argument))):
            touch_panel._declare_device(0)
        keys = {argument for request, argument in declared if request == touch_panel.UI_SET_KEYBIT}
        self.assertEqual(keys, {BTN_TOUCH, *BEZEL_KEY_CODES})

    def test_tracking_ids_increase_per_touch(self):
        for _ in range(3):
            self.panel.down(1, 1)
            self.panel.up()
        self.assertEqual([self.written[index][1][2] for index in (0, 2, 4)], [0, 1, 2])

    def test_tracking_ids_wrap_inside_the_declared_range(self):
        for _ in range(touch_panel.MAX_TRACKING_ID + 2):
            self.panel.down(1, 1)
            self.panel.up()
        ids = [events[1][2] for events in self.written[::2]]
        self.assertEqual(max(ids), touch_panel.MAX_TRACKING_ID)
        self.assertEqual(ids[-1], 0)

    def test_down_while_down_lifts_the_old_finger_first(self):
        self.panel.down(10, 20)
        self.panel.down(30, 40)
        self.assertEqual(len(self.written), 2)
        second = self.written[1]
        self.assertEqual(second[:4], up_events())
        self.assertEqual(second[4:], down_events(30, 40, 1))

    def test_move_and_up_without_a_finger_are_refused(self):
        with self.assertRaises(TouchSequenceError):
            self.panel.move(1, 1)
        with self.assertRaises(TouchSequenceError):
            self.panel.up()
        self.panel.down(1, 1)
        self.panel.up()
        with self.assertRaises(TouchSequenceError):
            self.panel.up()
        self.assertEqual(len(self.written), 2)

    def test_positions_outside_the_screen_are_refused(self):
        for x, y in [(-1, 0), (0, -1), (SCREEN_WIDTH, 0), (0, SCREEN_HEIGHT)]:
            with self.assertRaises(ValueError):
                self.panel.down(x, y)
        self.panel.down(1, 1)
        with self.assertRaises(ValueError):
            self.panel.move(SCREEN_WIDTH, 1)
        self.assertEqual(len(self.written), 1)

    def test_a_failed_write_leaves_the_state_unchanged(self):
        def failing_write(events):
            raise TouchPanelError('boom')
        panel = VirtualTouchPanel(failing_write)
        with self.assertRaises(TouchPanelError):
            panel.down(1, 1)
        with self.assertRaises(TouchSequenceError):
            panel.up()


class LazyWriterTest(unittest.TestCase):
    def test_the_device_is_opened_on_the_first_write_only(self):
        opened, written = [], []

        def open_writer():
            opened.append(1)
            return written.append
        write = lazy_writer(open_writer)
        self.assertEqual(opened, [])
        write(['a'])
        write(['b'])
        self.assertEqual((opened, written), ([1], [['a'], ['b']]))

    def test_open_now_opens_before_the_first_write_and_only_once(self):
        opened, written = [], []

        def open_writer():
            opened.append(1)
            return written.append
        write = lazy_writer(open_writer)
        write.open_now()
        write.open_now()
        write(['a'])
        self.assertEqual((opened, written), ([1], [['a']]))

    def test_open_now_reports_a_missing_device(self):
        def open_writer():
            raise TouchPanelError('no uinput')
        with self.assertRaises(TouchPanelError):
            lazy_writer(open_writer).open_now()

    def test_a_failed_open_is_tried_again_by_the_next_write(self):
        attempts, written = [], []

        def open_writer():
            attempts.append(1)
            if len(attempts) == 1:
                raise TouchPanelError('no uinput')
            return written.append
        write = lazy_writer(open_writer)
        with self.assertRaises(TouchPanelError):
            write(['a'])
        write(['b'])
        self.assertEqual((len(attempts), written), (2, [['b']]))


class OpenUinputDeviceTest(unittest.TestCase):
    def test_a_missing_device_file_is_a_panel_error_naming_the_module(self):
        with self.assertRaises(TouchPanelError) as raised:
            open_uinput_device('/nonexistent/uinput')
        self.assertIn('uinput', str(raised.exception))

    def test_a_file_that_is_no_uinput_device_is_a_panel_error(self):
        with tempfile.NamedTemporaryFile() as plain_file:
            with self.assertRaises(TouchPanelError):
                open_uinput_device(plain_file.name)


if __name__ == '__main__':
    unittest.main()
