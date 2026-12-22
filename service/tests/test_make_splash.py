import importlib.util
import os
import unittest
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
FONT_DIRECTORY = os.environ.get('HOSEPIPE_TEST_FONT_DIRECTORY', '')


def load_script():
    spec = importlib.util.spec_from_file_location('make_splash', REPOSITORY_ROOT / 'scripts' / 'make_splash.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@unittest.skipUnless(FONT_DIRECTORY, 'HOSEPIPE_TEST_FONT_DIRECTORY is not set')
class MakeSplashTest(unittest.TestCase):
    def test_size_and_byte_order(self):
        from hosepipe.display.spray_logo import splash_frame
        data = load_script().splash_bytes(FONT_DIRECTORY)
        self.assertEqual(len(data), 480 * 272 * 4)
        red, green, blue = splash_frame(0, FONT_DIRECTORY).getpixel((0, 0))
        # Brand strip, first pixel: bytes are B, G, R, X.
        self.assertEqual(tuple(data[0:3]), (blue, green, red))

    def test_main_writes_the_splash_and_the_bar_blocks(self):
        import tempfile

        from hosepipe.display.splash import frames_version, parse_frames
        script = load_script()
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(script.main([directory, FONT_DIRECTORY]), 0)
            self.assertEqual((Path(directory) / 'splash.raw').stat().st_size, 522240)
            blocks = (Path(directory) / 'boot-bar.raw').read_bytes()
            # The version the device computes from its frame buffer: a mismatch would make deploy.sh redraw them.
            self.assertIsNotNone(parse_frames(blocks, frames_version(script.BOARD_PIXEL_FORMAT)))

    def test_a_file_name_instead_of_the_build_directory_is_refused(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(load_script().main([str(Path(directory) / 'splash.raw'), FONT_DIRECTORY]), 2)
            self.assertEqual(sorted(path.name for path in Path(directory).iterdir()), [])

    def test_missing_fonts_fail_without_a_file(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(load_script().main([directory, directory]), 1)
            self.assertEqual(sorted(path.name for path in Path(directory).iterdir()), [])


if __name__ == '__main__':
    unittest.main()
