"""The boot screen's shared parts: the stored progress-bar rows, and the display application's takeover.

The bar itself is filled by boot_bar.sh (hosepipe-splash.service): Python started too slowly while the board
booted. This module checks and builds the rows the script copies (deploy.sh calls load_frames), and gives the
display application announce_takeover, which tells the script to stop before the application's first frame.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

FRAMES_FILE = 'frames.raw'
# The display application creates this file just before its first frame and waits HANDOVER_SECONDS: the bar sees
# it within its 0.1 s pause and stops, so the two never draw over each other.
TAKEOVER_FLAG = '/run/hosepipe-display/taking-over'
HANDOVER_SECONDS = 0.4
# The files the bar is drawn from: a change in either makes the stored rows stale.
_FRAME_SOURCES = ('spray_logo.py', 'splash_frames.py')

_LOG = logging.getLogger('hosepipe.splash')


@dataclass(frozen=True)
class Frames:
    """The stored fill levels of the progress bar (splash_frames.py), as boot_bar.sh reads them."""

    header_bytes: int
    unit: int
    levels: int
    block_bytes: int
    target: int  # the first block byte's place in the frame buffer
    blocks: bytes

    def block(self, level: int) -> bytes:
        return self.blocks[level * self.block_bytes:(level + 1) * self.block_bytes]


def frames_version(pixel_format) -> str:
    digest = hashlib.sha256(repr(pixel_format).encode())
    for name in _FRAME_SOURCES:
        digest.update((Path(__file__).parent / name).read_bytes())
    return digest.hexdigest()[:16]


def parse_frames(data: bytes, version: str) -> Frames | None:
    """The stored levels, or None when they are missing parts, damaged or drawn by another version."""
    header_line, separator, body = data.partition(b'\n')
    if not separator:
        return None
    try:
        header = json.loads(header_line)
        if header['version'] != version:
            return None
        unit, levels = int(header['unit']), int(header['levels'])
        block_bytes, target = int(header['block_bytes']), int(header['target'])
    except (ValueError, KeyError, TypeError):
        return None
    header_bytes = len(header_line) + 1
    if unit <= 0 or levels <= 0 or header_bytes % unit or block_bytes % unit or target % unit:
        return None
    if len(body) != levels * block_bytes:
        return None
    return Frames(header_bytes, unit, levels, block_bytes, target, body)


def load_frames(state_directory: str | None, pixel_format) -> Frames:
    """The stored rows; drawn and stored first when missing or stale (deploy.sh calls this on the device)."""
    version = frames_version(pixel_format)
    path = os.path.join(state_directory, FRAMES_FILE) if state_directory else None
    if path:
        try:
            with open(path, 'rb') as stored:
                frames = parse_frames(stored.read(), version)
            if frames is not None:
                return frames
        except OSError:
            pass  # not there yet: drawn below
    from hosepipe.display import splash_frames
    data = splash_frames.build(pixel_format)
    if path:
        splash_frames.write_bytes(path, data)
    frames = parse_frames(data, version)
    if frames is None:
        raise ValueError('the rows just drawn do not parse')
    return frames


def announce_takeover(flag_path: str = TAKEOVER_FLAG, sleep: Callable[[float], None] = time.sleep) -> None:
    """Called by the display application before its first frame: tells the animation to stop, and gives it time."""
    try:
        with open(flag_path, 'w'):
            pass
    except OSError as error:
        _LOG.warning('cannot announce the takeover to the boot animation: %s', error)
        return
    sleep(HANDOVER_SECONDS)
