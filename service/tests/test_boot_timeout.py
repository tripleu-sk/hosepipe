import unittest
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
DROP_IN = "etc/systemd/system/multi-user.target.d/boot-timeout.conf"


class BootTimeoutTest(unittest.TestCase):
    def test_drop_in_reboots_a_stalled_boot_after_ten_minutes(self):
        lines = (REPOSITORY_ROOT / "overlay" / DROP_IN).read_text().splitlines()
        self.assertIn("[Unit]", lines)
        self.assertIn("JobTimeoutSec=10min", lines)
        self.assertIn("JobTimeoutAction=reboot-force", lines)

    def test_deploy_installs_the_drop_in(self):
        self.assertIn(DROP_IN, (REPOSITORY_ROOT / "scripts" / "deploy.sh").read_text())


if __name__ == "__main__":
    unittest.main()
