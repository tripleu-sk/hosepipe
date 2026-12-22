"""Which software runs: the release written at build or deploy time, and the system slot the device booted.

Shared by the display (Settings shows both) and the update service (hosepipe.ota). The layout they rely on is in
docs/ota.md.
"""
from __future__ import annotations

RELEASE_FILE = '/etc/hosepipe-release'  # one line, `git describe --tags --dirty` of the tree it was built from
KERNEL_COMMAND_LINE = '/proc/cmdline'
SLOT_PARAMETER = 'hosepipe.slot'  # set by boot/uEnv.txt: hosepipe.slot=a or hosepipe.slot=b
SLOTS = ('a', 'b')
SLOT_PARTITION = {'a': 2, 'b': 4}  # partition number on the microSD card (mmcblk0p2, mmcblk0p4)


def booted_slot(command_line: str) -> str | None:
    """The slot named on the kernel command line; None when it names none or an unknown one (an old boot script)."""
    prefix = SLOT_PARAMETER + '='
    for word in command_line.split():
        if word.startswith(prefix) and word[len(prefix):] in SLOTS:
            return word[len(prefix):]
    return None


def release_name(file_text: str) -> str | None:
    """The first line of the release file without spaces around it; None when the file is empty."""
    lines = file_text.strip().splitlines()
    return lines[0].strip() if lines else None
