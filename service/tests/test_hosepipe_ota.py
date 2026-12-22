import contextlib
import gzip
import hashlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hosepipe import ota, update_status
from hosepipe.update_status import UpdatePhase, UpdateStatus

PENDING_TEXT = 'from=a\nto=b\nversion=v1.2\n'


class ParsingTest(unittest.TestCase):
    def test_pending_good(self) -> None:
        self.assertEqual(ota.parse_pending(PENDING_TEXT), ota.Pending('a', 'b', 'v1.2'))

    def test_pending_missing_field(self) -> None:
        with self.assertRaises(ota.PendingError):
            ota.parse_pending('from=a\nto=b\n')

    def test_pending_unknown_field_and_slot(self) -> None:
        with self.assertRaises(ota.PendingError):
            ota.parse_pending(PENDING_TEXT + 'extra=1\n')
        with self.assertRaises(ota.PendingError):
            ota.parse_pending('from=a\nto=c\nversion=v\n')

    def test_render_slot_file(self) -> None:
        self.assertEqual(ota.render_slot_file('b'), 'slot=b\n')

    def test_decide_action(self) -> None:
        pending = ota.Pending('a', 'b', 'v')
        self.assertIs(ota.decide_action(pending, 'b'), ota.Action.CONFIRM)
        self.assertIs(ota.decide_action(pending, 'a'), ota.Action.ROLL_BACK)
        with self.assertLogs('hosepipe.ota', 'WARNING'):
            self.assertIs(ota.decide_action(pending, None), ota.Action.NOTHING)
        self.assertIs(ota.decide_action(None, 'a'), ota.Action.NOTHING)


class DirectoryTestCase(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        (root / 'ota').mkdir()
        (root / 'db').mkdir()
        (root / 'boot').mkdir()
        (root / 'incoming').mkdir()
        self.root = root
        self.paths = ota.OtaPaths(pending=root / 'ota/pending', staged=root / 'ota/staged',
                                  database_copy=root / 'ota/copy', result=root / 'ota/result',
                                  database=root / 'db/hosepipe.db', boot_mount_point=root / 'boot', lock=root / 'ota/lock',
                                  incoming=root / 'incoming',
                                  status_file=root / 'run/status.json', apply_request=root / 'run/apply',
                                  slot_device=lambda slot: str(root / f'device-{slot}'))
        self.statuses: list[UpdateStatus] = []

    def publish(self, _paths: ota.OtaPaths, status: UpdateStatus) -> None:
        self.statuses.append(status)

    def write_staged(self, slot: str = 'b') -> None:
        self.paths.staged.write_text(f'to={slot}\nversion=v1.2\n')

    def write_pending(self) -> None:
        self.paths.pending.write_text(PENDING_TEXT)


class RollbackTest(DirectoryTestCase):
    def test_restores_database(self) -> None:
        self.write_pending()
        self.paths.database.write_text('broken')
        os.chmod(self.paths.database, 0o640)
        Path(str(self.paths.database) + '-wal').write_text('x')
        Path(str(self.paths.database) + '-shm').write_text('x')
        self.paths.database_copy.write_text('good')
        ota.rollback(self.paths, 'a')
        self.assertEqual(self.paths.database.read_text(), 'good')
        self.assertEqual(self.paths.database.stat().st_mode & 0o777, 0o640)
        self.assertEqual(sorted(path.name for path in self.paths.database.parent.iterdir()), ['hosepipe.db'])
        self.assertEqual(self.paths.result.read_text(), 'rolled-back v1.2\n')
        self.assertFalse(self.paths.pending.exists())
        self.assertFalse(self.paths.database_copy.exists())

    def test_restores_by_rename_and_keeps_owner_and_mode(self) -> None:
        self.write_pending()
        self.paths.database.write_text('broken')
        os.chmod(self.paths.database, 0o640)
        self.paths.database_copy.write_text('good')
        inode = self.paths.database_copy.stat().st_ino
        ota.restore_database(self.paths)
        self.assertFalse(self.paths.database_copy.exists())
        self.assertEqual(self.paths.database.stat().st_ino, inode)
        self.assertEqual(self.paths.database.read_text(), 'good')
        self.assertEqual(self.paths.database.stat().st_mode & 0o777, 0o640)

    def test_failed_replace_is_logged_and_the_result_still_written(self) -> None:
        self.write_pending()
        self.paths.database.write_text('broken')
        self.paths.database_copy.write_text('good')
        with mock.patch.object(ota.os, 'chown', side_effect=OSError('full')), \
                self.assertLogs('hosepipe.ota', 'ERROR'):
            ota.rollback(self.paths, 'a')
        self.assertEqual(self.paths.database.read_text(), 'broken')
        self.assertEqual(self.paths.result.read_text(), 'rolled-back v1.2\n')
        self.assertFalse(self.paths.pending.exists())

    def test_missing_copy_still_settles(self) -> None:
        self.write_pending()
        self.paths.database.write_text('as is')
        with self.assertLogs('hosepipe.ota', 'ERROR'):
            ota.rollback(self.paths, 'a')
        self.assertEqual(self.paths.database.read_text(), 'as is')
        self.assertEqual(self.paths.result.read_text(), 'rolled-back v1.2\n')
        self.assertFalse(self.paths.pending.exists())

    def test_nothing_when_tried_system_booted_or_no_pending(self) -> None:
        ota.rollback(self.paths, 'a')
        self.write_pending()
        ota.rollback(self.paths, 'b')
        self.assertTrue(self.paths.pending.exists())
        self.assertFalse(self.paths.result.exists())


class ConfirmTest(DirectoryTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.write_pending()
        self.paths.database_copy.write_text('copy')
        self.events: list[str] = []
        self.sleeps: list[float] = []

    @contextlib.contextmanager
    def fake_mount(self, paths: ota.OtaPaths):
        self.events.append('mount')
        try:
            yield paths.boot_mount_point
        finally:
            self.events.append('unmount')

    def run_confirm(self, active: bool = True, daemon_healthy: bool = True, mount_boot=None) -> None:
        ota.confirm(self.paths, 'b', is_active=lambda _service: active, daemon_healthy=lambda: daemon_healthy,
                    mount_boot=mount_boot or self.fake_mount, reboot=lambda: self.events.append('reboot'),
                    sleep=self.sleeps.append, publish=self.publish)

    def test_healthy(self) -> None:
        self.run_confirm()
        self.assertEqual((self.root / 'boot/SLOT.TXT').read_text(), 'slot=b\n')
        self.assertFalse((self.root / 'boot/SLOT.NEW').exists())
        self.assertEqual(self.paths.result.read_text(), 'confirmed v1.2\n')
        self.assertFalse(self.paths.pending.exists())
        self.assertFalse(self.paths.database_copy.exists())
        self.assertEqual(self.events, ['mount', 'unmount'])

    def test_unhealthy(self) -> None:
        with self.assertLogs('hosepipe.ota', 'ERROR'):
            self.run_confirm(active=False)
        self.assertEqual(self.paths.result.read_text(), 'unhealthy v1.2\n')
        self.assertTrue(self.paths.pending.exists())
        self.assertTrue(self.paths.database_copy.exists())
        self.assertEqual(self.events, ['reboot'])

    def test_one_inactive_service_is_enough(self) -> None:
        checked: list[str] = []

        def is_active(service: str) -> bool:
            checked.append(service)
            return service != 'hosepipe-display'

        with self.assertLogs('hosepipe.ota', 'ERROR'):
            ota.confirm(self.paths, 'b', is_active=is_active, daemon_healthy=lambda: True, mount_boot=self.fake_mount,
                        reboot=lambda: self.events.append('reboot'), sleep=self.sleeps.append, publish=self.publish)
        self.assertEqual(checked, list(ota.HEALTHY_SERVICES))
        self.assertEqual(self.events, ['reboot'])

    def test_unhealthy_daemon_reboots(self) -> None:
        with self.assertLogs('hosepipe.ota', 'ERROR'):
            self.run_confirm(daemon_healthy=False)
        self.assertEqual(self.paths.result.read_text(), 'unhealthy v1.2\n')
        self.assertTrue(self.paths.pending.exists())
        self.assertEqual(self.events, ['reboot'])

    def test_daemon_health_reads_the_status(self) -> None:
        with mock.patch.object(ota, 'ApiClient') as client:
            status = client.return_value.status
            for reply, healthy in (({'store_failed': False, 'close_pending': False}, True),
                                   ({'store_failed': True, 'close_pending': False}, False),
                                   ({'store_failed': False, 'close_pending': True}, False),
                                   ({}, False)):
                status.return_value = reply
                self.assertEqual(ota.daemon_is_healthy(), healthy, reply)
            status.side_effect = ota.ApiError('down')
            with self.assertLogs('hosepipe.ota', 'WARNING'):
                self.assertFalse(ota.daemon_is_healthy())

    def test_slot_file_failing_twice_is_unhealthy(self) -> None:
        self.paths = ota.OtaPaths(**{**self.paths.__dict__, 'boot_mount_point': self.root / 'missing'})
        with self.assertLogs('hosepipe.ota', 'ERROR'):
            self.run_confirm()
        self.assertEqual(self.events, ['mount', 'unmount', 'mount', 'unmount', 'reboot'])
        self.assertEqual(self.sleeps.count(ota.SLOT_FILE_RETRY_SECONDS), 18 + 1)
        self.assertEqual(self.paths.result.read_text(), 'unhealthy v1.2\n')
        self.assertTrue(self.paths.pending.exists())

    def test_slot_file_failing_once_is_retried(self) -> None:
        attempts: list[int] = []

        @contextlib.contextmanager
        def fails_first(paths: ota.OtaPaths):
            attempts.append(1)
            if len(attempts) == 1:
                raise OSError('card busy')
            with self.fake_mount(paths) as directory:
                yield directory

        with self.assertLogs('hosepipe.ota', 'ERROR'):
            self.run_confirm(mount_boot=fails_first)
        self.assertEqual(self.paths.result.read_text(), 'confirmed v1.2\n')
        self.assertNotIn('reboot', self.events)

    def test_nothing_when_old_system_booted(self) -> None:
        ota.confirm(self.paths, 'a', is_active=lambda _service: True, daemon_healthy=lambda: True,
                    mount_boot=self.fake_mount,
                    sleep=self.sleeps.append, publish=self.publish)
        self.assertEqual(self.events, [])
        self.assertEqual((self.sleeps, self.statuses), ([], []))
        self.assertTrue(self.paths.pending.exists())

    def test_no_pending_does_not_wait(self) -> None:
        self.paths.pending.unlink()
        self.run_confirm()
        self.assertEqual((self.sleeps, self.statuses), ([], []))

    def test_counts_down_then_confirms(self) -> None:
        self.run_confirm()
        self.assertEqual(self.sleeps, [5] * 18)
        self.assertEqual(self.statuses[:-1], [UpdateStatus(UpdatePhase.VERIFYING, 'v1.2', seconds_left=left)
                                              for left in range(90, 0, -5)])
        self.assertEqual(self.statuses[-1], UpdateStatus(UpdatePhase.CONFIRMED, 'v1.2'))

    def test_unhealthy_stays_verifying(self) -> None:
        with self.assertLogs('hosepipe.ota', 'ERROR'):
            self.run_confirm(active=False)
        self.assertIs(self.statuses[-1].phase, UpdatePhase.VERIFYING)


class BootStatusTest(DirectoryTestCase):
    def boot(self, booted: str) -> UpdateStatus:
        ota.rollback(self.paths, booted, publish=self.publish)
        self.assertEqual(len(self.statuses), 1)
        return self.statuses[0]

    def test_after_a_rollback(self) -> None:
        self.write_pending()
        self.assertEqual(self.boot('a'), UpdateStatus(UpdatePhase.ROLLED_BACK, 'v1.2'))

    def test_tried_system_is_verifying(self) -> None:
        self.write_pending()
        self.assertEqual(self.boot('b'), UpdateStatus(UpdatePhase.VERIFYING, 'v1.2', seconds_left=90))

    def test_staged(self) -> None:
        self.write_staged()
        self.assertEqual(self.boot('a'), UpdateStatus(UpdatePhase.STAGED, 'v1.2'))

    def test_staged_for_the_booted_slot_is_ignored(self) -> None:
        self.write_staged('a')
        with self.assertLogs('hosepipe.ota', 'WARNING'):
            self.assertEqual(self.boot('a'), update_status.IDLE)

    def test_idle(self) -> None:
        self.assertEqual(self.boot('a'), update_status.IDLE)

    def test_status_comes_before_the_work(self) -> None:
        self.write_pending()
        self.paths.database_copy.write_text('good')
        self.paths.database.write_text('broken')
        seen: list[bool] = []
        ota.rollback(self.paths, 'a', publish=lambda *_: seen.append(self.paths.pending.exists()))
        self.assertEqual(seen, [True])

    def test_default_writer_makes_the_directory_and_a_readable_file(self) -> None:
        ota.rollback(self.paths, 'a')
        self.assertEqual(update_status.parse_status(self.paths.status_file.read_text()), update_status.IDLE)
        self.assertEqual(self.paths.status_file.stat().st_mode & 0o777, 0o644)

    def test_status_write_failure_is_only_logged(self) -> None:
        (self.root / 'run').write_text('a file where the directory should be')
        with self.assertLogs('hosepipe.ota', 'WARNING'):
            ota.write_status(self.paths, update_status.IDLE)


SMALL_IMAGE_BYTES = 2 * 1024 * 1024 + 123
HALF_MEBIBYTE = 512 * 1024


class WriteTest(DirectoryTestCase):
    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch.object(ota, 'ROOT_IMAGE_BYTES', SMALL_IMAGE_BYTES)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.image = os.urandom(SMALL_IMAGE_BYTES)
        self.sha256 = hashlib.sha256(self.image).hexdigest()
        self.device = self.root / 'device-b'
        self.device.write_bytes(b'\xff' * (SMALL_IMAGE_BYTES + 10))  # a partition is never truncated

    def run_write(self, image: bytes, sha256: str | None = None, **options) -> None:
        ota.write_image(self.paths, 'a', 'b', sha256 or self.sha256, 'v1.2', io.BytesIO(gzip.compress(image)),
                        publish=self.publish, **options)

    def writing(self) -> list[UpdateStatus]:
        return [status for status in self.statuses if status.phase is UpdatePhase.WRITING]

    def test_good_stream(self) -> None:
        self.run_write(self.image)
        content = self.device.read_bytes()
        self.assertEqual(content[:SMALL_IMAGE_BYTES], self.image)
        self.assertEqual(len(content), SMALL_IMAGE_BYTES + 10)
        self.assertEqual(self.statuses[-1], update_status.IDLE)

    def test_wrong_hash(self) -> None:
        with self.assertRaisesRegex(ota.OtaError, 'sha256'):
            self.run_write(self.image, sha256='0' * 64)
        self.assertEqual(self.statuses[-1], update_status.IDLE)

    def test_too_much_data(self) -> None:
        with self.assertRaisesRegex(ota.OtaError, 'more than'):
            self.run_write(self.image + b'x', sha256=hashlib.sha256(self.image + b'x').hexdigest())
        self.assertEqual(self.statuses[-1], update_status.IDLE)

    def test_too_little_data(self) -> None:
        with self.assertRaisesRegex(ota.OtaError, 'expected'):
            self.run_write(self.image[:-1], sha256=hashlib.sha256(self.image[:-1]).hexdigest())
        self.assertEqual(self.statuses[-1], update_status.IDLE)

    def test_broken_stream_ends_idle(self) -> None:
        with self.assertRaises(EOFError):
            ota.write_image(self.paths, 'a', 'b', self.sha256, 'v1.2', io.BytesIO(gzip.compress(self.image)[:-100]),
                            publish=self.publish)
        self.assertEqual(self.statuses[-1], update_status.IDLE)

    def test_refused_while_a_trial_runs(self) -> None:
        self.write_pending()
        with self.assertRaisesRegex(ota.OtaError, 'trial'):
            self.run_write(self.image)
        self.assertEqual(self.device.read_bytes(), b'\xff' * (SMALL_IMAGE_BYTES + 10))
        self.assertEqual(self.statuses, [])

    def test_removes_a_staged_record_for_its_slot_first(self) -> None:
        self.write_staged('b')
        seen: list[bool] = []
        self.run_write(self.image, monotonic=lambda: seen.append(self.paths.staged.exists()) or 0.0)
        self.assertEqual(seen[0], False)
        self.assertFalse(self.paths.staged.exists())
        self.assertEqual(self.statuses[0], update_status.IDLE)

    def test_refuses_the_booted_slot_and_bad_arguments(self) -> None:
        for slot, booted, sha256, version in (('a', 'a', self.sha256, 'v1'), ('c', 'a', self.sha256, 'v1'),
                                              ('b', None, self.sha256, 'v1'), ('b', 'a', 'abc', 'v1'),
                                              ('b', 'a', self.sha256, 'v 1'), ('b', 'a', self.sha256, '')):
            with self.subTest(slot=slot, booted=booted, sha256=sha256[:3], version=version):
                with self.assertRaises(ota.OtaError):
                    ota.write_image(self.paths, booted, slot, sha256, version, io.BytesIO(gzip.compress(self.image)),
                                    publish=self.publish)
        self.assertEqual(self.device.read_bytes(), b'\xff' * (SMALL_IMAGE_BYTES + 10))
        self.assertEqual(self.statuses, [])

    def test_reports_the_percent_written(self) -> None:
        clock = iter(float(second) for second in range(100))  # one second per chunk: every chunk reports
        with mock.patch.object(ota, 'WRITE_CHUNK_BYTES', HALF_MEBIBYTE):
            self.run_write(self.image, monotonic=lambda: next(clock))
        self.assertEqual([status.percent for status in self.writing()], [24, 49, 74, 99, 100])
        self.assertTrue(all(status.version == 'v1.2' for status in self.writing()))

    def test_reports_at_most_once_a_second_and_estimates_after_five(self) -> None:
        # started, then the clock after each of the five chunks
        clock = iter([0.0, 0.1, 0.2, 10.0, 10.1, 10.2])
        with mock.patch.object(ota, 'WRITE_CHUNK_BYTES', HALF_MEBIBYTE):
            self.run_write(self.image, monotonic=lambda: next(clock))
        first, second = self.writing()
        self.assertIsNone(first.seconds_left)
        written = 3 * HALF_MEBIBYTE
        self.assertEqual(second.seconds_left, round((SMALL_IMAGE_BYTES - written) * 10.0 / written))

    def test_main_exit_codes(self) -> None:
        with mock.patch.object(ota, 'read_booted_slot', return_value='b'), self.assertLogs('hosepipe.ota', 'ERROR'):
            self.assertEqual(ota.main(['write', 'b', self.sha256, 'v1']), 1)
        with self.assertLogs('hosepipe.ota', 'ERROR'):
            self.assertEqual(ota.main(['write', 'b']), 2)


class StageTest(DirectoryTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.events: list[str] = []
        self.files = {name: os.urandom(100) + name.encode() for name in ota.BOOT_FILE_NAMES}
        for name, content in self.files.items():
            (self.paths.incoming / name).write_bytes(content)
        self.write_sums()

    def write_sums(self) -> None:
        (self.paths.incoming / 'SHA256SUMS').write_text(''.join(
            f'{hashlib.sha256(content).hexdigest()}  {name}\n' for name, content in self.files.items()))

    @contextlib.contextmanager
    def fake_mount(self, paths: ota.OtaPaths):
        self.events.append('mount')
        try:
            yield paths.boot_mount_point
        finally:
            self.events.append('unmount')

    def run_stage(self, booted: str = 'a') -> None:
        ota.stage(self.paths, booted, 'b', 'v1.2', publish=self.publish, mount_boot=self.fake_mount)

    def test_stages(self) -> None:
        self.run_stage()
        self.assertEqual(self.paths.staged.read_text(), 'to=b\nversion=v1.2\n')
        self.assertEqual(self.paths.staged.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.statuses, [UpdateStatus(UpdatePhase.STAGED, 'v1.2')])
        self.assertEqual(self.events, ['mount', 'unmount'])
        for name, content in self.files.items():
            self.assertEqual((self.root / 'boot/b' / name).read_bytes(), content)
        self.assertEqual(sorted(path.name for path in (self.root / 'boot/b').iterdir()), sorted(self.files))
        self.assertEqual(list(self.paths.incoming.iterdir()), [])

    def test_a_mismatch_copies_nothing(self) -> None:
        (self.paths.incoming / 'uInitrd').write_bytes(b'tampered')
        with self.assertRaisesRegex(ota.OtaError, 'uInitrd'):
            self.run_stage()
        self.assertEqual(self.events, [])
        self.assertFalse(self.paths.staged.exists())
        self.assertEqual(self.statuses, [])
        self.assertTrue((self.paths.incoming / 'zImage').exists())

    def test_a_missing_file_or_sum_copies_nothing(self) -> None:
        (self.paths.incoming / 'zImage').unlink()
        with self.assertRaises(ota.OtaError):
            self.run_stage()
        (self.paths.incoming / 'zImage').write_bytes(self.files['zImage'])
        del self.files['am335x-rainmachine.dtb']
        self.write_sums()
        with self.assertRaises(ota.OtaError):
            self.run_stage()
        (self.paths.incoming / 'SHA256SUMS').unlink()
        with self.assertRaises(ota.OtaError):
            self.run_stage()
        self.assertEqual((self.events, self.paths.staged.exists()), ([], False))

    def test_unmounts_when_copying_fails_and_leaves_no_temporary_files(self) -> None:
        with mock.patch.object(ota.os, 'replace', side_effect=OSError('read-only')), self.assertRaises(OSError):
            self.run_stage()
        self.assertEqual(self.events, ['mount', 'unmount'])
        self.assertEqual(list((self.root / 'boot/b').iterdir()), [])
        self.assertFalse(self.paths.staged.exists())
        self.assertTrue((self.paths.incoming / 'zImage').exists())

    def test_refuses_the_booted_slot(self) -> None:
        with self.assertRaises(ota.OtaError):
            self.run_stage(booted='b')
        self.assertFalse(self.paths.staged.exists())
        self.assertEqual((self.events, self.statuses), ([], []))

    def test_refused_while_a_trial_runs(self) -> None:
        self.write_pending()
        with self.assertRaisesRegex(ota.OtaError, 'trial'):
            self.run_stage()
        self.assertEqual((self.events, self.statuses), ([], []))


class LockTest(DirectoryTestCase):
    def test_a_held_lock_refuses_a_command_that_does_not_wait(self) -> None:
        with ota.command_lock(self.paths, ota.FAIL_IF_LOCKED):
            self.assertEqual(self.paths.lock.stat().st_mode & 0o777, 0o600)
            with self.assertRaisesRegex(ota.OtaError, 'another update command'):
                with ota.command_lock(self.paths, ota.FAIL_IF_LOCKED):
                    self.fail('the lock was taken twice')
        with ota.command_lock(self.paths, ota.FAIL_IF_LOCKED):  # released afterwards
            pass

    def test_main_refuses_while_the_lock_is_held(self) -> None:
        with mock.patch.object(ota, 'OtaPaths', return_value=self.paths), \
                mock.patch.object(ota, 'read_booted_slot', return_value='a'), \
                mock.patch.object(ota, 'stage') as stage, \
                ota.command_lock(self.paths, ota.FAIL_IF_LOCKED), self.assertLogs('hosepipe.ota', 'ERROR'):
            self.assertEqual(ota.main(['stage', 'b', 'v2']), 1)
        stage.assert_not_called()

    def test_apply_waits_for_the_lock_instead_of_refusing(self) -> None:
        import threading
        results: list[int] = []
        holder = ota.command_lock(self.paths, ota.FAIL_IF_LOCKED)
        holder.__enter__()
        with mock.patch.object(ota, 'OtaPaths', return_value=self.paths), \
                mock.patch.object(ota, 'read_booted_slot', return_value='a'), \
                mock.patch.object(ota, 'apply') as apply:
            waiting = threading.Thread(target=lambda: results.append(ota.main(['apply'])))
            waiting.start()
            waiting.join(0.3)
            self.assertTrue(waiting.is_alive())  # blocked on the lock, not refused
            apply.assert_not_called()
            holder.__exit__(None, None, None)
            waiting.join(5)
        self.assertEqual(results, [0])
        apply.assert_called_once()


class ApplyTest(DirectoryTestCase):
    def setUp(self) -> None:
        super().setUp()
        (self.root / 'run').mkdir()
        self.paths.apply_request.write_text('')
        self.paths.database.write_text('database')
        (self.root / 'boot/SLOT.TXT').write_text('slot=a\n')
        self.events: list[str] = []
        self.watering = False
        self.fail_at: str | None = None

    def step(self, name: str) -> None:
        self.events.append(name)
        if self.fail_at == name:
            raise OSError(f'{name} broke')

    @contextlib.contextmanager
    def fake_mount(self, paths: ota.OtaPaths):
        self.step('mount')
        try:
            yield paths.boot_mount_point
        finally:
            self.events.append('unmount')

    def back_up(self, paths: ota.OtaPaths) -> None:
        self.step('backup')
        paths.database_copy.write_text('copy')

    def publish(self, paths: ota.OtaPaths, status: UpdateStatus) -> None:
        self.events.append(status.phase.value + (f'/{status.message}' if status.message else ''))
        super().publish(paths, status)

    def run_apply(self, mount_boot=None) -> None:
        ota.apply(self.paths, 'a', watering=lambda: self.watering, stop_daemon=lambda: self.step('stop'),
                  start_daemon=lambda: self.events.append('start'), back_up=self.back_up,
                  mount_boot=mount_boot or self.fake_mount, reboot=lambda: self.step('reboot'),
                  publish=self.publish)

    def test_nothing_staged(self) -> None:
        self.run_apply()
        self.assertFalse(self.paths.apply_request.exists())
        self.assertEqual(self.statuses, [UpdateStatus(UpdatePhase.IDLE, message='nothing-staged')])
        self.assertEqual(self.events, ['idle/nothing-staged'])

    def test_a_directory_as_request_is_removed_and_refused(self) -> None:
        self.paths.apply_request.unlink()
        self.paths.apply_request.mkdir()
        (self.paths.apply_request / 'inner').write_text('x')
        self.write_staged()
        with self.assertLogs('hosepipe.ota', 'ERROR'):
            self.run_apply()
        self.assertFalse(self.paths.apply_request.exists())
        self.assertEqual((self.events, self.statuses), ([], []))
        self.assertTrue(self.paths.staged.exists())

    def test_a_link_as_request_is_removed_and_refused_without_touching_its_target(self) -> None:
        target = self.root / 'target'
        target.write_text('keep')
        self.paths.apply_request.unlink()
        self.paths.apply_request.symlink_to(target)
        self.write_staged()
        with self.assertLogs('hosepipe.ota', 'ERROR'):
            self.run_apply()
        self.assertFalse(self.paths.apply_request.is_symlink())
        self.assertEqual(target.read_text(), 'keep')
        self.assertEqual((self.events, self.statuses), ([], []))

    def test_request_file_may_be_missing(self) -> None:
        self.paths.apply_request.unlink()
        self.run_apply()
        self.assertEqual(self.statuses[-1].message, 'nothing-staged')

    def test_watering_keeps_everything(self) -> None:
        self.write_staged()
        self.watering = True
        self.run_apply()
        self.assertEqual(self.statuses, [UpdateStatus(UpdatePhase.STAGED, 'v1.2', message='watering')])
        self.assertEqual(self.events, ['staged/watering'])
        self.assertTrue(self.paths.staged.exists())
        self.assertFalse(self.paths.apply_request.exists())

    def test_success(self) -> None:
        self.write_staged()
        self.paths.result.write_text('confirmed v1.0\n')
        self.run_apply()
        self.assertEqual(self.events, ['applying', 'stop', 'backup', 'mount', 'unmount', 'reboot'])
        self.assertEqual(self.paths.database_copy.read_text(), 'copy')
        self.assertEqual(ota.parse_pending(self.paths.pending.read_text()), ota.Pending('a', 'b', 'v1.2'))
        self.assertEqual((self.root / 'boot/SLOT.TXT').read_text(), 'slot=a\ntry=b\n')
        self.assertFalse((self.root / 'boot/SLOT.NEW').exists())
        self.assertFalse(self.paths.staged.exists())
        self.assertFalse(self.paths.result.exists())
        self.assertEqual(self.statuses, [UpdateStatus(UpdatePhase.APPLYING, 'v1.2')])

    def test_failure_of_every_step_after_the_stop_is_undone(self) -> None:
        for failing in ('stop', 'backup', 'mount', 'reboot'):
            with self.subTest(failing=failing):
                self.events.clear()
                self.statuses.clear()
                self.write_staged()
                self.fail_at = failing
                with self.assertLogs('hosepipe.ota', 'ERROR'), self.assertRaises(OSError):
                    self.run_apply()
                self.assertFalse(self.paths.pending.exists())
                self.assertEqual(self.paths.staged.read_text(), 'to=b\nversion=v1.2\n')
                self.assertEqual((self.root / 'boot/SLOT.TXT').read_text(), 'slot=a\n')
                self.assertEqual(self.events[-2:], ['start', 'staged'])
                self.assertEqual(self.statuses[-1], UpdateStatus(UpdatePhase.STAGED, 'v1.2'))

    def test_failed_reboot_mounts_again_to_restore_the_slot_file(self) -> None:
        self.write_staged()
        self.fail_at = 'reboot'
        with self.assertLogs('hosepipe.ota', 'ERROR'), self.assertRaises(OSError):
            self.run_apply()
        self.assertEqual(self.events, ['applying', 'stop', 'backup', 'mount', 'unmount', 'reboot', 'mount',
                                       'unmount', 'start', 'staged'])

    def test_a_failing_undo_step_does_not_skip_the_rest(self) -> None:
        self.write_staged()
        self.fail_at = 'reboot'
        mounts: list[int] = []

        @contextlib.contextmanager
        def second_mount_fails(paths: ota.OtaPaths):
            mounts.append(1)
            if len(mounts) == 2:
                raise OSError('no card')
            with self.fake_mount(paths) as directory:
                yield directory

        with self.assertLogs('hosepipe.ota', 'ERROR'), self.assertRaises(OSError):
            self.run_apply(mount_boot=second_mount_fails)
        self.assertFalse(self.paths.pending.exists())
        self.assertTrue(self.paths.staged.exists())
        self.assertEqual(self.events[-2:], ['start', 'staged'])

    def test_database_backup_is_a_consistent_copy(self) -> None:
        import sqlite3
        self.paths.database.unlink()
        with sqlite3.connect(self.paths.database) as connection:
            connection.execute('create table zones (id integer)')
            connection.execute('insert into zones values (7)')
        connection.close()
        ota.backup_database(self.paths)
        self.assertEqual(self.paths.database_copy.stat().st_mode & 0o777, 0o600)
        with sqlite3.connect(self.paths.database_copy) as copy:
            self.assertEqual(copy.execute('select id from zones').fetchall(), [(7,)])
        copy.close()
        self.assertEqual([path.name for path in self.paths.database_copy.parent.iterdir()], ['copy'])

    def test_database_backup_does_not_invent_a_missing_database(self) -> None:
        self.paths.database.unlink()
        with self.assertRaises(Exception):
            ota.backup_database(self.paths)
        self.assertFalse(self.paths.database.exists())
        self.assertFalse(self.paths.database_copy.exists())

    def test_daemon_that_does_not_answer_is_not_watering(self) -> None:
        with mock.patch.object(ota, 'ApiClient') as client:
            client.return_value.status.side_effect = ota.ApiError('down')
            with self.assertLogs('hosepipe.ota', 'WARNING'):
                self.assertFalse(ota.is_watering())
            client.return_value.status.side_effect = None
            client.return_value.status.return_value = {'active': {'zone': 1}}
            self.assertTrue(ota.is_watering())
            client.return_value.status.return_value = {'active': None}
            self.assertFalse(ota.is_watering())


if __name__ == '__main__':
    unittest.main()

