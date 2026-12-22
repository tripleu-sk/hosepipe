import os
import tempfile
import unittest
from unittest import mock

from hosepipe.display import splash

class TakeoverTest(unittest.TestCase):
    def test_announcing_creates_the_flag_and_waits_for_the_bar_to_stop(self):
        pauses = []
        with tempfile.TemporaryDirectory() as directory:
            flag = os.path.join(directory, 'taking-over')
            splash.announce_takeover(flag, sleep=pauses.append)
            self.assertTrue(os.path.exists(flag))
        self.assertEqual(pauses, [splash.HANDOVER_SECONDS])

    def test_a_flag_that_cannot_be_written_is_logged_and_not_waited_for(self):
        pauses = []
        with self.assertLogs('hosepipe.splash', level='WARNING'):
            splash.announce_takeover('/nonexistent-directory/taking-over', sleep=pauses.append)
        self.assertEqual(pauses, [])


class FramesFileTest(unittest.TestCase):
    def test_frames_round_trip_through_the_file_format(self):
        from hosepipe.display.framebuffer import PixelFormat
        from hosepipe.display import splash_frames
        pixel_format = PixelFormat(480, 272, 32, 1920, 16, 8, 8, 8, 0, 8)
        data = splash_frames.build(pixel_format)
        frames = splash.parse_frames(data, splash.frames_version(pixel_format))
        self.assertIsNotNone(frames)
        # 160 px in steps of 2: 81 levels, each 3 whole screen rows and the bar's width in the 4th.
        self.assertEqual((frames.levels, frames.block_bytes, frames.target), (81, 3 * 1920 + 640, 250 * 1920 + 640))
        self.assertEqual(frames.header_bytes % frames.unit, 0)
        self.assertNotEqual(frames.block(0), frames.block(80))
        self.assertEqual(frames.block(0)[640:1920], frames.block(80)[640:1920])  # the background between rows

    def test_another_version_damaged_or_short_data_is_refused(self):
        from hosepipe.display.framebuffer import PixelFormat
        from hosepipe.display import splash_frames
        pixel_format = PixelFormat(480, 272, 32, 1920, 16, 8, 8, 8, 0, 8)
        data = splash_frames.build(pixel_format)
        version = splash.frames_version(pixel_format)
        self.assertIsNone(splash.parse_frames(data, 'another'))
        self.assertIsNone(splash.parse_frames(data[:-1], version))
        self.assertIsNone(splash.parse_frames(b'not json\n', version))
        self.assertIsNone(splash.parse_frames(b'', version))

    def test_frames_are_drawn_once_then_read_from_the_state_directory(self):
        from hosepipe.display.framebuffer import PixelFormat
        from hosepipe.display import splash_frames
        pixel_format = PixelFormat(480, 272, 32, 1920, 16, 8, 8, 8, 0, 8)
        with tempfile.TemporaryDirectory() as directory:
            first = splash.load_frames(directory, pixel_format)
            self.assertTrue(os.path.exists(os.path.join(directory, splash.FRAMES_FILE)))
            with mock.patch.object(splash_frames, 'build', side_effect=AssertionError('drawn again')):
                second = splash.load_frames(directory, pixel_format)
        self.assertEqual(first, second)


if __name__ == '__main__':
    unittest.main()
