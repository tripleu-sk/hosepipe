import unittest
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
UNIT_DIRECTORY = REPOSITORY_ROOT / "overlay" / "etc" / "systemd" / "system"
APPLY_UNIT = UNIT_DIRECTORY / "hosepipe-ota-apply.service"
STOP_HOOK_PREFIX = "ExecStopPost="


def stop_hook_starts(path):
    return [
        line
        for line in path.read_text().splitlines()
        if line.startswith(STOP_HOOK_PREFIX) and "systemctl start" in line
    ]


class StopHookJobModeTest(unittest.TestCase):
    def test_every_stop_hook_start_refuses_to_replace_a_queued_shutdown(self):
        for path in sorted(UNIT_DIRECTORY.glob("*.service")):
            for line in stop_hook_starts(path):
                with self.subTest(unit=path.name, line=line):
                    self.assertIn("--job-mode=fail", line.split())

    def test_apply_unit_restarts_watering_from_a_stop_hook(self):
        self.assertTrue(stop_hook_starts(APPLY_UNIT))


if __name__ == "__main__":
    unittest.main()
