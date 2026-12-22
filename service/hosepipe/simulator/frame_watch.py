"""Tells the page when the framebuffer changed, so it does not poll for pictures (the long poll `/display/next`)."""
from __future__ import annotations

import hashlib
import threading
from dataclasses import dataclass
from typing import Callable

from hosepipe.simulator.display_capture import DisplayUnavailableError, RawFrame

POLL_SECONDS = 0.04
MAX_WAIT_SECONDS = 25.0
# Each waiting page holds a connection and a server thread; more pages than this are a leak, not a user.
MAX_WAITERS = 8
_TOKEN_BYTES = 8


@dataclass(frozen=True)
class FrameAnswer:
    token: str
    # None when the frame did not change within the wait: the client asks again with the same token.
    image: bytes | None


def frame_token(frame: RawFrame) -> str:
    return hashlib.blake2b(frame.pixels, digest_size=_TOKEN_BYTES).hexdigest()


class TooManyWatchersError(Exception):
    """Every waiter slot is taken; the page may try again later."""


class _ObservedFrame:
    def __init__(self, token: str, frame: RawFrame) -> None:
        self.token = token
        self.frame = frame


class FrameWatcher:
    """One background thread reads and hashes the raw framebuffer (0.5 MB, cheap) while at least one request waits
    and wakes the waiters when the hash changes; with nobody waiting it stops, so an idle simulator costs the guest
    nothing. Only the encoded image is shared too, so two pages waiting for the same change encode it once.

    The thread is a thin loop around `check_once`, which tests step by hand."""

    def __init__(self, read_raw_frame: Callable[[], RawFrame], encode_image: Callable[[RawFrame], bytes],
                 sleep: Callable[[float], None], monotonic: Callable[[], float],
                 poll_seconds: float = POLL_SECONDS, max_wait_seconds: float = MAX_WAIT_SECONDS,
                 max_waiters: int = MAX_WAITERS) -> None:
        self._read_raw_frame = read_raw_frame
        self._encode_image = encode_image
        self._sleep = sleep
        self._monotonic = monotonic
        self._poll_seconds = poll_seconds
        self._max_wait_seconds = max_wait_seconds
        self._max_waiters = max_waiters
        # Guards everything below and wakes the waiters when `_observed` or `_failure` changes.
        self._changed = threading.Condition()
        self._waiter_count = 0
        self._watching = False
        self._observed: _ObservedFrame | None = None
        self._failure: DisplayUnavailableError | None = None
        self._cached: tuple[str, bytes] | None = None

    def wait_for_other_frame(self, token: str | None) -> FrameAnswer:
        """The current frame once it differs from the one `token` names (at once for a missing or unknown token).

        Raises DisplayUnavailableError when there is no framebuffer to read, TooManyWatchersError when the
        waiter slots are taken."""
        with self._changed:
            if self._waiter_count >= self._max_waiters:
                raise TooManyWatchersError(f'at most {self._max_waiters} requests may wait for a frame')
            self._waiter_count += 1
            self._start_watching_if_stopped()
        try:
            return self._await_other_frame(token)
        finally:
            with self._changed:
                self._waiter_count -= 1

    def check_once(self) -> None:
        """Reads the framebuffer once and wakes the waiters if it differs from what they last saw."""
        try:
            frame = self._read_raw_frame()
        except DisplayUnavailableError as error:
            self._publish(None, error)
            return
        self._publish(_ObservedFrame(frame_token(frame), frame), None)

    def _publish(self, observed: _ObservedFrame | None, failure: DisplayUnavailableError | None) -> None:
        with self._changed:
            if observed is not None and (self._observed is None or self._observed.token != observed.token):
                self._observed = observed
            self._failure = failure
            self._changed.notify_all()

    def _start_watching_if_stopped(self) -> None:
        if self._watching:
            return
        self._watching = True
        threading.Thread(target=self._watch, name='frame-watcher', daemon=True).start()

    def _watch(self) -> None:
        try:
            while self._keep_watching():
                self.check_once()
                self._sleep(self._poll_seconds)
        except Exception as error:
            # A bug in reading must fail the waiters now, not leave them waiting on a thread that is gone.
            with self._changed:
                self._watching = False
                self._failure = DisplayUnavailableError(f'the frame watcher stopped: {error}')
                self._changed.notify_all()
            raise

    def _keep_watching(self) -> bool:
        with self._changed:
            if self._waiter_count > 0:
                return True
            # Forget what was seen: it would be stale when the next waiter starts the thread again.
            self._watching = False
            self._observed = None
            self._failure = None
            return False

    def _await_other_frame(self, token: str | None) -> FrameAnswer:
        give_up_at = self._monotonic() + self._max_wait_seconds
        with self._changed:
            while True:
                if self._failure is not None:
                    raise self._failure
                observed = self._observed
                if observed is not None and observed.token != token:
                    return FrameAnswer(observed.token, self._image_of(observed))
                remaining = give_up_at - self._monotonic()
                if observed is not None and remaining <= 0:
                    return FrameAnswer(observed.token, None)
                self._changed.wait(max(remaining, self._poll_seconds))

    def _image_of(self, observed: _ObservedFrame) -> bytes:
        # Called with the condition held, so a second page waiting for the same change finds the first one's image.
        if self._cached is None or self._cached[0] != observed.token:
            self._cached = (observed.token, self._encode_image(observed.frame))
        return self._cached[1]
