"""Where an update stands, as the display and the Home Assistant bridge see it (docs/ota.md, Contract).

`hosepipe.ota` (root) writes the status file; the display and the bridge only read it. To install a staged update
they create the apply request file, and a systemd path unit runs `python3 -m hosepipe.ota apply` as root.
"""
from __future__ import annotations

import enum
import os
import json
from dataclasses import dataclass

STATUS_DIRECTORY = '/run/hosepipe-ota'  # in memory: progress written every second must not wear the card
STATUS_FILE = STATUS_DIRECTORY + '/status.json'  # root 0644
REQUEST_DIRECTORY = STATUS_DIRECTORY + '/request'  # root:hosepipe-update 0770
APPLY_REQUEST_FILE = REQUEST_DIRECTORY + '/apply'  # its existence is the request; the content is ignored


class UpdatePhase(enum.Enum):
    IDLE = 'idle'  # nothing staged, nothing running
    WRITING = 'writing'  # scripts/ota.sh streams a new system into the inactive slot; percent and seconds_left set
    STAGED = 'staged'  # a verified new system waits for someone to install it (display or Home Assistant)
    APPLYING = 'applying'  # install requested: the database is saved and the device is about to reboot
    VERIFYING = 'verifying'  # the new system runs on trial; seconds_left until it confirms itself
    CONFIRMED = 'confirmed'  # the new system confirmed itself; version = the new release
    ROLLED_BACK = 'rolled-back'  # the new system failed and the old one runs again; version = the one that failed


@dataclass(frozen=True)
class UpdateStatus:
    phase: UpdatePhase
    version: str | None = None  # the release this status is about (the staged, tried or failed one)
    percent: int | None = None  # 0..100 while WRITING
    seconds_left: int | None = None  # estimate while WRITING, countdown while VERIFYING
    # Why the last install request was refused: 'watering' (phase stays STAGED) or 'nothing-staged' (IDLE).
    message: str | None = None


IDLE = UpdateStatus(UpdatePhase.IDLE)
REFUSED_WATERING = 'watering'
REFUSED_NOTHING_STAGED = 'nothing-staged'


def render_status(status: UpdateStatus) -> str:
    return json.dumps({'phase': status.phase.value, 'version': status.version, 'percent': status.percent,
                       'seconds_left': status.seconds_left, 'message': status.message}) + '\n'


def parse_status(text: str) -> UpdateStatus:
    """The status in the file; IDLE when it is empty or not what render_status writes (a reader never fails)."""
    try:
        fields = json.loads(text)
        phase = UpdatePhase(fields['phase'])
    except (ValueError, KeyError, TypeError):
        return IDLE
    return UpdateStatus(phase, _text(fields.get('version')), _count(fields.get('percent')),
                        _count(fields.get('seconds_left')), _text(fields.get('message')))


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _count(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def create_apply_request(path: str = APPLY_REQUEST_FILE) -> None:
    """Asks for the staged update to be installed. Never follows a symbolic link: the request directory is shared
    by two unprivileged users. An existing request is enough; an OSError reaches the caller."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o660)
    os.close(descriptor)
