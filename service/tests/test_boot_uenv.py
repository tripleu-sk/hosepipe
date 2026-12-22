"""Static checks of boot/uEnv.txt; the boot behaviour itself can only be seen on the board."""

import re
import unittest
from pathlib import Path

UENV_PATH = Path(__file__).resolve().parents[2] / "boot" / "uEnv.txt"
# U-Boot 2014.07 hangs on very long variables; measured on the board.
MAX_LINE_LENGTH = 280

# Copied from the single-slot base commit; the display bring-up must not change.
UNCHANGED_LINES = (
    "loadaddr=0x82000000",
    "fdtaddr=0x88000000",
    "rdaddr=0x88080000",
    "fb=0x98000000",
    "lcdclk=mw 0x44E00018 2; mw 0x44E00534 0; mw 0x44E00498 4; mw 0x44E00454 0x403; mw 0x44E004A4 1; mw 0x44E00498 7",
    "lcdpin1=mw 0x44E108A0 8; mw 0x44E108A4 8; mw 0x44E108A8 8; mw 0x44E108AC 8; mw 0x44E108B0 8; mw 0x44E108B4 8; mw 0x44E108B8 8; mw 0x44E108BC 8; mw 0x44E108C0 8; mw 0x44E108C4 8; mw 0x44E108C8 8; mw 0x44E108CC 8; mw 0x44E108D0 8; mw 0x44E108D4 8; mw 0x44E108D8 8; mw 0x44E108DC 8",
    "lcdpin2=mw 0x44E10820 1; mw 0x44E10824 1; mw 0x44E10828 1; mw 0x44E1082C 1; mw 0x44E10830 1; mw 0x44E10834 1; mw 0x44E10838 1; mw 0x44E1083C 1; mw 0x44E108E0 0; mw 0x44E108E4 0; mw 0x44E108E8 0; mw 0x44E108EC 0; mw 0x44E109A4 7; gpio set 115",
    "lcdon=mw 0x4830E06C 7; mw 0x4830E054 0x14; mw 0x4830E004 0x201; mw 0x4830E02C 0x2B0811D0; mw 0x4830E030 0x0C04290F; mw 0x4830E034 0x0230FF00; mw 0x4830E040 0x41; mw 0x4830E044 ${fb}; mw 0x4830E048 0x9807F7FC; mw 0x4830E04C ${fb}; mw 0x4830E050 0x9807F7FC; mw 0x4830E028 0x06280081",
)


def _variables(text: str) -> dict[str, str]:
    pairs = (line.split("=", 1) for line in text.splitlines() if line and not line.startswith("#"))
    return {name: value for name, value in pairs}


def _expand(variables: dict[str, str], name: str) -> str:
    """Inline every `run <variable>` so the order of commands across variables can be checked."""
    return re.sub(r"\brun (\w+)", lambda match: _expand(variables, match.group(1)), variables[name])


class BootUenvTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = UENV_PATH.read_text()

    def test_every_line_is_short_enough_for_uboot(self) -> None:
        for line in self.text.splitlines():
            self.assertLessEqual(len(line), MAX_LINE_LENGTH, line[:60])

    def test_uenvcmd_only_runs_variables(self) -> None:
        commands = [part.strip() for part in _variables(self.text)["uenvcmd"].split(";")]
        for command in commands:
            self.assertTrue(command.startswith("run "), command)

    def test_every_run_target_is_defined(self) -> None:
        variables = _variables(self.text)
        for value in variables.values():
            for part in value.split(";"):
                part = part.strip()
                if part.startswith("run "):
                    self.assertIn(part[4:], variables)

    def test_slot_contract_strings_are_present(self) -> None:
        for expected in (
            "SLOT.TXT",
            "fatwrite",
            "PARTUUID=52414d31-0",
            "hosepipe.slot=",
            "panic=10",
            "omap_wdt.early_enable=1",
            "omap_wdt.timer_margin=120",
            "${slot}/zImage",
            "${slot}/am335x-rainmachine.dtb",
            "${slot}/uInitrd",
        ):
            self.assertIn(expected, self.text)

    def test_trial_switches_slot_only_after_slot_file_is_read_back(self) -> None:
        trial = _expand(_variables(self.text), "trial")
        write = trial.index("fatwrite mmc 0:1 ${loadaddr} SLOT.TXT")
        read_back = trial.index("load mmc 0:1 ${loadaddr} SLOT.TXT", write)
        switch = trial.index("setenv slot ${trialslot}", read_back)
        self.assertLess(trial.index("env import -t", read_back), switch)
        self.assertLess(trial.index('test "x${try}" = x', read_back), switch)
        self.assertIn(_variables(self.text)["wdtarm"], trial[switch:])
        self.assertNotIn("setenv slot ${try}", trial)

    def test_display_bring_up_is_unchanged(self) -> None:
        lines = self.text.splitlines()
        for expected in UNCHANGED_LINES:
            self.assertIn(expected, lines)


if __name__ == "__main__":
    unittest.main()
