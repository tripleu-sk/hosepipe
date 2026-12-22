import os
import tempfile
import unittest

from hosepipe.hardware.key_light import KeyLight


class KeyLightTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = os.path.join(directory.name, 'brightness')

    def written(self):
        with open(self.path) as brightness:
            return brightness.read()

    def test_lit_writes_one_and_dark_writes_zero(self):
        light = KeyLight(self.path)
        open(self.path, 'w').close()
        light.show(True)
        self.assertEqual(self.written(), '1')
        light.show(False)
        self.assertEqual(self.written(), '0')

    def test_an_unchanged_state_is_not_rewritten(self):
        light = KeyLight(self.path)
        light.show(True)
        os.remove(self.path)
        light.show(True)  # would recreate the file if it wrote again
        self.assertFalse(os.path.exists(self.path))

    def test_a_missing_path_logs_once_and_does_not_raise(self):
        missing = os.path.join(self.path, 'no', 'such')
        light = KeyLight(missing)
        with self.assertLogs('hosepipe.key_light', 'WARNING') as logged:
            light.show(True)
            light.show(True)
            light.show(False)
        self.assertEqual(len(logged.records), 1)

    def test_a_write_is_retried_after_a_failure(self):
        light = KeyLight(os.path.join(self.path, 'sub', 'brightness'))
        with self.assertLogs('hosepipe.key_light', 'WARNING'):
            light.show(True)
        light._brightness_path = self.path
        light.show(True)
        self.assertEqual(self.written(), '1')


if __name__ == '__main__':
    unittest.main()
