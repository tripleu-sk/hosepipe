import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest

try:
    from PIL import Image
except ImportError:
    Image = None

SCRIPT = os.path.join(os.path.dirname(__file__), '..', 'hosepipe', 'display', 'boot_bar.sh')
WIDTH, HEIGHT, BYTES_PER_PIXEL = 480, 272, 4


@unittest.skipIf(Image is None or shutil.which('dd') is None or shutil.which('awk') is None,
                 'Pillow, dd or awk is missing')
class BootBarScriptTest(unittest.TestCase):
    def setUp(self):
        from hosepipe.display import splash_frames, spray_logo
        from hosepipe.display.framebuffer import PixelFormat
        self.spray_logo = spray_logo
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        join = lambda name: os.path.join(self.directory.name, name)
        self.state, self.framebuffer, self.flag = join('state'), join('fb0'), join('taking-over')
        self.uptime, stride = join('uptime'), join('stride')
        os.mkdir(self.state)
        pixel_format = PixelFormat(WIDTH, HEIGHT, 32, WIDTH * BYTES_PER_PIXEL, 16, 8, 8, 8, 0, 8)
        splash_frames.write_bytes(os.path.join(self.state, 'frames.raw'), splash_frames.build(pixel_format))
        with open(self.framebuffer, 'wb') as framebuffer:
            framebuffer.write(bytes(WIDTH * HEIGHT * BYTES_PER_PIXEL))
        with open(stride, 'w') as stride_file:
            stride_file.write(f'{WIDTH * BYTES_PER_PIXEL}\n')
        self.environment = dict(os.environ, STATE_DIRECTORY=self.state, HOSEPIPE_TAKEOVER_FLAG=self.flag,
                                HOSEPIPE_FRAMEBUFFER=self.framebuffer, HOSEPIPE_STRIDE_FILE=stride,
                                HOSEPIPE_UPTIME_FILE=self.uptime)

    def run_until_takeover(self, seconds, bar_seconds):
        with open(os.path.join(self.state, 'bar-seconds'), 'w') as stored:
            stored.write(f'{bar_seconds}\n')
        boot = time.monotonic() - 40.0  # the bar starts 40 s into the "boot"
        stop = threading.Event()

        def tick():
            while not stop.is_set():
                with open(self.uptime + '.tmp', 'w') as uptime:
                    uptime.write(f'{time.monotonic() - boot:.2f} 0.00\n')
                os.replace(self.uptime + '.tmp', self.uptime)
                time.sleep(0.02)

        tick_thread = threading.Thread(target=tick)
        tick_thread.start()
        time.sleep(0.05)
        try:
            process = subprocess.Popen(['/bin/sh', SCRIPT], env=self.environment)
            time.sleep(seconds)
            open(self.flag, 'w').close()
            self.assertEqual(process.wait(timeout=5), 0)
        finally:
            stop.set()
            tick_thread.join()

    def filled_pixels(self):
        """Pixels of the bar's middle row that differ from the empty bar (level 0 of the stored blocks)."""
        from hosepipe.display import splash
        from hosepipe.display.framebuffer import PixelFormat
        bar = self.spray_logo.SPLASH_PROGRESS
        with open(os.path.join(self.state, 'frames.raw'), 'rb') as stored:
            frames = splash.parse_frames(stored.read(), splash.frames_version(
                PixelFormat(WIDTH, HEIGHT, 32, WIDTH * BYTES_PER_PIXEL, 16, 8, 8, 8, 0, 8)))
        empty = frames.block(0)
        with open(self.framebuffer, 'rb') as framebuffer:
            data = framebuffer.read()
        row = bar.height // 2
        filled = 0
        for column in range(bar.width):
            in_block = row * WIDTH * BYTES_PER_PIXEL + column * BYTES_PER_PIXEL
            on_screen = frames.target + in_block
            if data[on_screen:on_screen + BYTES_PER_PIXEL] != empty[in_block:in_block + BYTES_PER_PIXEL]:
                filled += 1
        return filled

    def test_the_bar_fills_from_its_own_start_and_the_running_time_is_stored(self):
        # 3 s expected: 90 % after 2.7 s. After 1.5 s about half of the 160 pixels are filled.
        self.run_until_takeover(1.5, 3.0)
        filled = self.filled_pixels()
        self.assertTrue(55 <= filled <= 95, filled)
        with open(os.path.join(self.state, 'bar-seconds')) as stored:
            self.assertAlmostEqual(float(stored.read()), 1.5, delta=0.4)

    def test_a_missing_or_absurd_stored_time_uses_the_default(self):
        self.run_until_takeover(0.6, 'nonsense')
        # 20 s default: after 0.6 s only a few pixels.
        self.assertLess(self.filled_pixels(), 15)


if __name__ == '__main__':
    unittest.main()
