import dataclasses
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

try:
    from PIL import Image
except ImportError:  # the development Python without Pillow: skip cleanly
    Image = None

from hosepipe import update_status
from hosepipe.api_client import ApiUnavailableError
from hosepipe.display import app, controller
from hosepipe.display.data import DeviceReader
from hosepipe.display.session import COMMAND_FAILURES, UpdateRequestError
from hosepipe.display.ui import (ActiveRun, Action, ActionKind, Command, CommandKind, DeviceData, Layout, Rect,
                                 Screen, Target, UiState)
from hosepipe.i18n import Translator, load_catalogs
from hosepipe.update_status import UpdatePhase, UpdateStatus

if Image is not None:
    from hosepipe.display.canvas import DEFAULT_FONT_DIRECTORY, Canvas
    from hosepipe.display.screens import draw_screen, frame, settings, update

FONT_DIRECTORY_CANDIDATES = (os.environ.get('HOSEPIPE_TEST_FONT_DIRECTORY', ''), DEFAULT_FONT_DIRECTORY
                             if Image is not None else '')


def find_font_directory():
    for directory in FONT_DIRECTORY_CANDIDATES:
        if directory and all(os.path.isfile(os.path.join(directory, name))
                             for name in ('DejaVuSans.ttf', 'DejaVuSans-Bold.ttf')):
            return directory
    return None


FONT_DIRECTORY = find_font_directory() if Image is not None else None
needs_pillow_and_fonts = unittest.skipIf(FONT_DIRECTORY is None, 'Pillow or the DejaVu Sans fonts are missing')

NOW = datetime(2026, 12, 10, 13, 5, tzinfo=timezone.utc)
VERSION = '2026.12.2'
TRANSLATOR = Translator(load_catalogs(), 'en')
RUNNING = ActiveRun(zone=1, program_id=None, remaining_seconds=60, total_seconds=120, position=1, step_count=1,
                    queued_zones=())


def status_of(phase, **fields):
    return UpdateStatus(phase, fields.pop('version', VERSION), **fields)


def data_of(status, **changes):
    return DeviceData(**{'reachable': True, 'now': NOW, 'setup_done': True, 'update': status, **changes})


def kinds_of(layout):
    return [target.action.kind for target in layout.targets]


class ViewRulesTest(unittest.TestCase):
    """Which view shows for which status, with nothing drawn."""

    def view(self, status, ui=UiState(), **changes):
        if Image is None:
            self.skipTest('Pillow is missing')
        return update.view_of(data_of(status, **changes), ui)

    def test_no_status_and_idle_show_nothing(self):
        self.assertIsNone(self.view(None))
        self.assertIsNone(self.view(update_status.IDLE))

    def test_each_phase_has_its_view(self):
        expected = {UpdatePhase.WRITING: 'writing', UpdatePhase.STAGED: 'ready', UpdatePhase.APPLYING: 'applying',
                    UpdatePhase.VERIFYING: 'verifying', UpdatePhase.CONFIRMED: 'result',
                    UpdatePhase.ROLLED_BACK: 'result'}
        for phase, name in expected.items():
            with self.subTest(phase):
                self.assertEqual(self.view(status_of(phase)).value, name)

    def test_nothing_shows_during_the_first_run_setup(self):
        data = dataclasses.replace(data_of(status_of(UpdatePhase.WRITING)), setup_done=False)
        if Image is None:
            self.skipTest('Pillow is missing')
        self.assertIsNone(update.view_of(data, UiState()))

    def test_a_postponed_release_stays_closed_but_a_newer_one_opens(self):
        ui = UiState(update_postponed_version=VERSION)
        self.assertIsNone(self.view(status_of(UpdatePhase.STAGED), ui))
        self.assertEqual(self.view(status_of(UpdatePhase.STAGED, version='2026.12.3'), ui).value, 'ready')

    def test_a_dismissed_result_stays_closed_only_for_that_outcome(self):
        ui = UiState(update_result_dismissed=f'confirmed {VERSION}')
        self.assertIsNone(self.view(status_of(UpdatePhase.CONFIRMED), ui))
        self.assertEqual(self.view(status_of(UpdatePhase.ROLLED_BACK), ui).value, 'result')
        self.assertEqual(self.view(status_of(UpdatePhase.CONFIRMED, version='2026.12.3'), ui).value, 'result')


@needs_pillow_and_fonts
class DrawTest(unittest.TestCase):
    def draw(self, status, ui=UiState(), screen=Screen.HOME, **changes):
        data = data_of(status, **changes)
        return draw_screen(Canvas(font_directory=FONT_DIRECTORY), data, dataclasses.replace(ui, screen=screen),
                           TRANSLATOR)

    def test_without_an_update_nothing_is_added(self):
        plain = self.draw(None)
        self.assertEqual(self.draw(update_status.IDLE), plain)

    def test_writing_is_a_banner_that_leaves_the_screen_usable(self):
        layout = self.draw(status_of(UpdatePhase.WRITING, percent=40, seconds_left=90), active=RUNNING)
        self.assertEqual(layout, self.draw(None, active=RUNNING))
        self.assertIn(ActionKind.STOP, kinds_of(layout))

    def test_applying_swallows_every_tap(self):
        layout = self.draw(status_of(UpdatePhase.APPLYING))
        self.assertEqual(kinds_of(layout), [ActionKind.NOTHING])

    def test_applying_is_drawn_while_the_daemon_does_not_answer(self):
        layout = self.draw(status_of(UpdatePhase.APPLYING), reachable=False)
        self.assertEqual(kinds_of(layout), [ActionKind.NOTHING])
        self.assertNotEqual(layout, self.draw(None, reachable=False))

    def test_other_views_do_not_replace_the_unreachable_screen(self):
        for phase in (UpdatePhase.WRITING, UpdatePhase.STAGED, UpdatePhase.VERIFYING):
            self.assertEqual(self.draw(status_of(phase), reachable=False), self.draw(None, reachable=False))

    def test_a_stale_watering_message_without_a_run_keeps_install_and_hides_the_hint(self):
        stale = self.draw(status_of(UpdatePhase.STAGED, message='watering'))
        self.assertIn(ActionKind.APPLY_UPDATE, kinds_of(stale))
        canvas = Canvas(font_directory=FONT_DIRECTORY)
        sheet_of = lambda status: draw_screen(canvas, data_of(status), UiState(), TRANSLATOR) and canvas.image.tobytes()
        self.assertEqual(sheet_of(status_of(UpdatePhase.STAGED)), sheet_of(status_of(UpdatePhase.STAGED, message='watering')))

    def test_staged_offers_install_and_later(self):
        layout = self.draw(status_of(UpdatePhase.STAGED))
        self.assertIn(Action(ActionKind.APPLY_UPDATE), [target.action for target in layout.targets])
        self.assertIn(Action(ActionKind.POSTPONE_UPDATE), [target.action for target in layout.targets])
        self.assertNotIn(ActionKind.OPEN_TOP_SCREEN, kinds_of(layout))  # the rail below is out of reach

    def test_staged_while_watering_has_no_install_target(self):
        layout = self.draw(status_of(UpdatePhase.STAGED), active=RUNNING)
        self.assertNotIn(ActionKind.APPLY_UPDATE, kinds_of(layout))
        self.assertIn(ActionKind.POSTPONE_UPDATE, kinds_of(layout))

    def test_a_postponed_staged_update_draws_the_screen_alone(self):
        ui = UiState(update_postponed_version=VERSION)
        self.assertEqual(self.draw(status_of(UpdatePhase.STAGED), ui), self.draw(None))

    def test_verifying_is_a_banner_that_blocks_nothing(self):
        layout = self.draw(status_of(UpdatePhase.VERIFYING, seconds_left=40))
        self.assertEqual(layout, self.draw(None))

    def test_a_result_notice_has_one_ok_button_that_names_its_outcome(self):
        for phase in (UpdatePhase.CONFIRMED, UpdatePhase.ROLLED_BACK):
            with self.subTest(phase):
                layout = self.draw(status_of(phase))
                ok = [target.action for target in layout.targets if target.action.kind is ActionKind.DISMISS_UPDATE_RESULT]
                self.assertEqual(ok, [Action(ActionKind.DISMISS_UPDATE_RESULT, f'{phase.value} {VERSION}')])

    def test_the_dialog_lies_over_a_confirmation_that_is_open(self):
        data = data_of(status_of(UpdatePhase.STAGED))
        ui = UiState(confirm_forget_wifi=True)
        canvas = Canvas(font_directory=FONT_DIRECTORY)
        layout = frame.add_overlays(canvas, data, ui, TRANSLATOR, Layout())
        self.assertIn(ActionKind.APPLY_UPDATE, kinds_of(layout))

    def test_every_view_draws_in_slovak_and_czech(self):
        for language in ('sk', 'cs'):
            for phase in UpdatePhase:
                with self.subTest(language=language, phase=phase):
                    data = data_of(status_of(phase, percent=5, seconds_left=3))
                    draw_screen(Canvas(font_directory=FONT_DIRECTORY), data, UiState(),
                                Translator(load_catalogs(), language))

    def test_the_estimate_rounds_up_and_is_absent_without_seconds(self):
        self.assertEqual(update.eta_text(None, TRANSLATOR), '')
        self.assertEqual(update.eta_text(0, TRANSLATOR), '<1 min left')
        self.assertEqual(update.eta_text(1, TRANSLATOR), 'about 1 min left')
        self.assertEqual(update.eta_text(61, TRANSLATOR), 'about 2 min left')
        self.assertEqual(update.eta_text(120, TRANSLATOR), 'about 2 min left')


@needs_pillow_and_fonts
class SettingsRowTest(unittest.TestCase):
    def version_row(self, status):
        data = dataclasses.replace(data_of(status), software_version='2026.12.1')
        return settings.link_rows(data, TRANSLATOR)[-1]

    def test_a_staged_update_makes_the_row_a_link_to_the_dialog(self):
        row = self.version_row(status_of(UpdatePhase.STAGED))
        self.assertEqual((row.value, row.action), (f'2026.12.1 - {VERSION} ready', Action(ActionKind.OPEN_UPDATE)))

    def test_otherwise_the_row_is_unchanged(self):
        for status in (None, update_status.IDLE, status_of(UpdatePhase.WRITING), status_of(UpdatePhase.CONFIRMED)):
            with self.subTest(status):
                row = self.version_row(status)
                self.assertEqual((row.value, row.action), ('2026.12.1', Action(ActionKind.NOTHING)))


class ControllerTest(unittest.TestCase):
    def act(self, kind, status, ui=UiState(), value=None, **changes):
        return controller.act(ui, Action(kind, value), data_of(status, **changes), 0.0)

    def test_apply_sends_the_command_for_a_staged_update_when_nothing_waters(self):
        ui, commands = self.act(ActionKind.APPLY_UPDATE, status_of(UpdatePhase.STAGED))
        self.assertEqual(commands, (Command(CommandKind.APPLY_UPDATE),))

    def test_apply_is_ignored_while_watering(self):
        self.assertEqual(self.act(ActionKind.APPLY_UPDATE, status_of(UpdatePhase.STAGED), active=RUNNING),
                         (UiState(), ()))

    def test_apply_is_ignored_when_nothing_is_staged(self):
        for status in (None, update_status.IDLE, status_of(UpdatePhase.WRITING), status_of(UpdatePhase.APPLYING),
                       status_of(UpdatePhase.VERIFYING), status_of(UpdatePhase.CONFIRMED)):
            with self.subTest(status):
                self.assertEqual(self.act(ActionKind.APPLY_UPDATE, status)[1], ())

    def test_apply_is_ignored_during_the_setup(self):
        self.assertEqual(self.act(ActionKind.APPLY_UPDATE, status_of(UpdatePhase.STAGED), setup_done=False)[1], ())

    def test_apply_needs_the_daemon_to_answer(self):
        ui, commands = self.act(ActionKind.APPLY_UPDATE, status_of(UpdatePhase.STAGED), reachable=False)
        self.assertEqual(commands, ())
        self.assertIsNotNone(ui.toast)

    def test_the_dialog_buttons_work_through_an_open_confirmation(self):
        ui = UiState(confirm_forget_wifi=True)
        self.assertEqual(self.act(ActionKind.APPLY_UPDATE, status_of(UpdatePhase.STAGED), ui)[1],
                         (Command(CommandKind.APPLY_UPDATE),))
        ui, _ = self.act(ActionKind.POSTPONE_UPDATE, status_of(UpdatePhase.STAGED), ui)
        self.assertEqual(ui.update_postponed_version, VERSION)

    def test_later_remembers_the_version_and_open_forgets_it(self):
        postponed, commands = self.act(ActionKind.POSTPONE_UPDATE, status_of(UpdatePhase.STAGED))
        self.assertEqual((postponed.update_postponed_version, commands), (VERSION, ()))
        opened, _ = self.act(ActionKind.OPEN_UPDATE, status_of(UpdatePhase.STAGED),
                             dataclasses.replace(postponed, screen=Screen.SETTINGS))
        self.assertIsNone(opened.update_postponed_version)

    def test_later_does_nothing_without_a_staged_update(self):
        self.assertEqual(self.act(ActionKind.POSTPONE_UPDATE, status_of(UpdatePhase.WRITING)), (UiState(), ()))

    def test_open_works_only_from_settings(self):
        ui = UiState(update_postponed_version=VERSION)
        self.assertEqual(self.act(ActionKind.OPEN_UPDATE, status_of(UpdatePhase.STAGED), ui), (ui, ()))

    def test_ok_remembers_the_dismissed_outcome(self):
        ui, commands = self.act(ActionKind.DISMISS_UPDATE_RESULT, status_of(UpdatePhase.CONFIRMED),
                                value=f'confirmed {VERSION}')
        self.assertEqual((ui.update_result_dismissed, commands), (f'confirmed {VERSION}', ()))

    def test_ok_without_a_key_does_nothing(self):
        self.assertEqual(self.act(ActionKind.DISMISS_UPDATE_RESULT, status_of(UpdatePhase.CONFIRMED)),
                         (UiState(), ()))


class RequestFileTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'apply'

    def create(self):
        original = update_status.APPLY_REQUEST_FILE
        update_status.APPLY_REQUEST_FILE = str(self.path)
        self.addCleanup(setattr, update_status, 'APPLY_REQUEST_FILE', original)
        app.create_apply_request()

    def test_the_request_is_an_empty_file(self):
        self.create()
        self.assertEqual(self.path.read_bytes(), b'')

    def test_a_request_already_waiting_is_left_alone(self):
        self.path.write_bytes(b'')
        self.create()
        self.assertTrue(self.path.exists())

    def test_a_missing_directory_is_a_failure_the_session_reports(self):
        self.path = Path(self.directory.name) / 'missing' / 'apply'
        with self.assertLogs('hosepipe.display', 'ERROR'), self.assertRaises(UpdateRequestError):
            self.create()
        self.assertTrue(issubclass(UpdateRequestError, COMMAND_FAILURES))

    def test_a_symlink_is_not_followed(self):
        target = Path(self.directory.name) / 'elsewhere'
        self.path.symlink_to(target)
        with self.assertLogs('hosepipe.display', 'ERROR'), self.assertRaises(UpdateRequestError):
            self.create()
        self.assertFalse(target.exists())

    def test_the_command_goes_to_the_request_function_and_not_to_a_client(self):
        calls = []
        result = app.send_command(None, None, Command(CommandKind.APPLY_UPDATE), lambda: calls.append('requested'))
        self.assertEqual((result, calls), (None, ['requested']))

    def test_the_command_is_not_a_helper_command(self):
        from hosepipe.display.session import HELPER_COMMAND_KINDS
        self.assertNotIn(CommandKind.APPLY_UPDATE, HELPER_COMMAND_KINDS)
        self.assertFalse(Command(CommandKind.APPLY_UPDATE).is_slow)

    def test_a_failure_becomes_an_error_toast(self):
        error = UpdateRequestError('cannot request the update: Permission denied')
        ui = controller.after_command_failure(UiState(), str(error), 0.0, controller.FailureKind.REFUSED)
        self.assertEqual((ui.toast.key, dict(ui.toast.values)), ('toast.failed', {'reason': str(error)}))


class StatusReadingTest(unittest.TestCase):
    class Api:
        def __getattr__(self, name):
            raise ApiUnavailableError('stub daemon')

    def reader_of(self, files):
        def read_file(path):
            if path not in files:
                raise FileNotFoundError(path)
            return files[path]
        return DeviceReader(self.Api(), read_file=read_file)

    def read(self, files):
        with self.assertLogs('hosepipe.display.data', 'WARNING'):  # the stub daemon does not answer
            return self.reader_of(files).read(NOW)

    def test_the_status_file_is_in_every_snapshot_even_without_the_daemon(self):
        text = update_status.render_status(status_of(UpdatePhase.WRITING, percent=7, seconds_left=300))
        data = self.read({update_status.STATUS_FILE: text})
        self.assertFalse(data.reachable)
        self.assertEqual(data.update, status_of(UpdatePhase.WRITING, percent=7, seconds_left=300))

    def test_a_missing_file_is_none_not_an_error(self):
        self.assertIsNone(self.read({}).update)

    def test_an_unreadable_file_is_none(self):
        def read_file(path):
            if path == update_status.STATUS_FILE:
                raise PermissionError(path)
            raise FileNotFoundError(path)
        with self.assertLogs('hosepipe.display.data', 'WARNING'):
            self.assertIsNone(DeviceReader(self.Api(), read_file=read_file).read(NOW).update)

    def test_a_file_that_is_not_text_is_none(self):
        def read_file(path):
            raise UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'invalid start byte')
        with self.assertLogs('hosepipe.display.data', 'WARNING'):
            self.assertIsNone(DeviceReader(self.Api(), read_file=read_file).read(NOW).update)

    def test_the_file_is_read_again_at_every_read(self):
        files = {update_status.STATUS_FILE: update_status.render_status(status_of(UpdatePhase.STAGED))}
        reader = self.reader_of(files)
        with self.assertLogs('hosepipe.display.data', 'WARNING'):
            self.assertEqual(reader.read(NOW).update.phase, UpdatePhase.STAGED)
            files[update_status.STATUS_FILE] = update_status.render_status(status_of(UpdatePhase.APPLYING))
            self.assertEqual(reader.read(NOW).update.phase, UpdatePhase.APPLYING)


if __name__ == '__main__':
    unittest.main()
