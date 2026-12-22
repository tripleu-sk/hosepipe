import unittest

from hosepipe.update_status import IDLE, UpdatePhase, UpdateStatus, parse_status, render_status


class UpdateStatusTest(unittest.TestCase):
    def test_round_trip(self):
        status = UpdateStatus(UpdatePhase.WRITING, 'v1.0.0', 42, 95)
        self.assertEqual(parse_status(render_status(status)), status)

    def test_unreadable_text_is_idle(self):
        for text in ('', 'not json', '{"phase": "unknown"}', '[]', '{"version": "v1"}'):
            self.assertEqual(parse_status(text), IDLE, text)

    def test_wrong_field_types_are_dropped(self):
        status = parse_status('{"phase": "staged", "version": 7, "percent": true, "seconds_left": -3}')
        self.assertEqual(status, UpdateStatus(UpdatePhase.STAGED))


class CreateApplyRequestTest(unittest.TestCase):
    def test_creates_the_file_and_accepts_an_existing_one(self):
        import os
        import tempfile
        from hosepipe.update_status import create_apply_request
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'apply')
            create_apply_request(path)
            create_apply_request(path)
            self.assertTrue(os.path.isfile(path))

    def test_refuses_a_symbolic_link(self):
        import os
        import tempfile
        from hosepipe.update_status import create_apply_request
        with tempfile.TemporaryDirectory() as directory:
            target = os.path.join(directory, 'target')
            path = os.path.join(directory, 'apply')
            os.symlink(target, path)
            with self.assertRaises(OSError):
                create_apply_request(path)
            self.assertFalse(os.path.exists(target))
