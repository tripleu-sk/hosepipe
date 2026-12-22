import threading
import time
import unittest

from hosepipe.simulator.display_capture import DisplayUnavailableError, RawFrame
from hosepipe.simulator.frame_watch import MAX_WAITERS, FrameWatcher, TooManyWatchersError, frame_token

PIXEL_FORMAT = None  # the watcher only hashes the bytes; the encoder is a fake
POLL_SECONDS = 0.005
SHORT_WAIT_SECONDS = 0.1
GIVE_UP_SECONDS = 5.0  # a test that waits this long has failed


def token_of(pixels):
    return frame_token(RawFrame(pixels, PIXEL_FORMAT))


def wait_until(condition):
    deadline = time.monotonic() + GIVE_UP_SECONDS
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError('the condition never came true')
        time.sleep(0.001)


class Fixture(unittest.TestCase):
    max_wait_seconds = SHORT_WAIT_SECONDS
    max_waiters = MAX_WAITERS

    def setUp(self):
        self.frame = b'first'
        self.reads = 0
        self.encoded = []
        self.failure = None
        self.sleep = time.sleep
        self.watcher = FrameWatcher(self.read_raw_frame, self.encode_image, lambda seconds: self.sleep(seconds),
                                    time.monotonic, POLL_SECONDS, self.max_wait_seconds, self.max_waiters)

    def read_raw_frame(self):
        self.reads += 1
        if self.failure is not None:
            raise self.failure
        return RawFrame(self.frame, PIXEL_FORMAT)

    def encode_image(self, frame):
        self.encoded.append(frame.pixels)
        return b'image of ' + frame.pixels

    def start_waiter(self, token):
        """Waits for another frame in its own thread; the outcome lands in the returned dict."""
        outcome = {}

        def wait():
            try:
                outcome['answer'] = self.watcher.wait_for_other_frame(token)
            except Exception as error:  # noqa: BLE001 - the test inspects it
                outcome['error'] = error
        thread = threading.Thread(target=wait, daemon=True)
        thread.start()
        outcome['thread'] = thread
        return outcome

    def finish(self, outcome):
        outcome['thread'].join(GIVE_UP_SECONDS)
        self.assertFalse(outcome['thread'].is_alive())
        return outcome


class WaitForOtherFrameTest(Fixture):
    def test_a_missing_token_gets_the_current_frame_at_once(self):
        answer = self.watcher.wait_for_other_frame(None)
        self.assertEqual((answer.image, answer.token), (b'image of first', token_of(b'first')))

    def test_an_unknown_token_gets_the_current_frame_at_once(self):
        self.assertEqual(self.watcher.wait_for_other_frame('not a token').image, b'image of first')

    def test_a_changed_frame_answers_as_soon_as_it_differs(self):
        waiter = self.start_waiter(token_of(b'first'))
        wait_until(lambda: self.reads >= 2)
        self.frame = b'second'
        answer = self.finish(waiter)['answer']
        self.assertEqual((answer.image, answer.token), (b'image of second', token_of(b'second')))

    def test_an_unchanged_frame_answers_without_an_image_after_the_longest_wait(self):
        token = token_of(b'first')
        started = time.monotonic()
        answer = self.watcher.wait_for_other_frame(token)
        self.assertEqual((answer.image, answer.token), (None, token))
        self.assertGreaterEqual(time.monotonic() - started, SHORT_WAIT_SECONDS)
        self.assertEqual(self.encoded, [])

    def test_no_framebuffer_is_reported(self):
        self.failure = DisplayUnavailableError('no framebuffer')
        with self.assertRaises(DisplayUnavailableError):
            self.watcher.wait_for_other_frame(None)

    def test_a_framebuffer_that_vanishes_while_waiting_is_reported(self):
        waiter = self.start_waiter(token_of(b'first'))
        wait_until(lambda: self.reads >= 2)
        self.failure = DisplayUnavailableError('gone')
        self.assertIsInstance(self.finish(waiter)['error'], DisplayUnavailableError)

    def test_two_pages_waiting_for_one_change_encode_it_once(self):
        self.watcher.wait_for_other_frame(None)
        self.watcher.wait_for_other_frame(None)
        self.assertEqual(self.encoded, [b'first'])

    def test_a_new_frame_is_encoded_again(self):
        self.watcher.wait_for_other_frame(None)
        wait_until(lambda: not self.watcher._watching)  # else the next waiter may still see the thread's last look
        self.frame = b'second'
        self.watcher.wait_for_other_frame(None)
        self.assertEqual(self.encoded, [b'first', b'second'])

    def test_a_waiter_that_starts_after_the_thread_stopped_sees_the_frame_as_it_is_then(self):
        self.watcher.wait_for_other_frame(None)
        wait_until(lambda: not self.watcher._watching)
        self.frame = b'second'
        self.assertEqual(self.watcher.wait_for_other_frame(token_of(b'first')).image, b'image of second')


class SharedReaderTest(Fixture):
    max_wait_seconds = GIVE_UP_SECONDS

    def setUp(self):
        super().setUp()
        self.idle = threading.Semaphore(0)
        self.proceed = threading.Semaphore(0)

        def gated_sleep(seconds):
            self.idle.release()  # a check is done; the test decides when the next one runs
            self.proceed.acquire(timeout=GIVE_UP_SECONDS)
        self.sleep = gated_sleep
        self.addCleanup(lambda: [self.proceed.release() for _ in range(100)])

    def test_two_waiters_share_one_read_per_check(self):
        first = self.start_waiter(token_of(b'first'))
        second = self.start_waiter(token_of(b'first'))
        wait_until(lambda: self.watcher._waiter_count == 2)
        self.assertTrue(self.idle.acquire(timeout=GIVE_UP_SECONDS))  # the first check is done
        self.assertEqual(self.reads, 1)
        self.frame = b'second'
        self.proceed.release()
        for waiter in (first, second):
            self.assertEqual(self.finish(waiter)['answer'].image, b'image of second')
        self.assertEqual(self.reads, 2)  # two checks, not four reads

    def test_with_no_waiter_the_framebuffer_is_not_read(self):
        time.sleep(0.05)
        self.assertEqual(self.reads, 0)

    def test_the_thread_stops_reading_when_the_last_waiter_leaves(self):
        waiter = self.start_waiter(token_of(b'first'))
        self.assertTrue(self.idle.acquire(timeout=GIVE_UP_SECONDS))
        self.frame = b'second'
        self.proceed.release()
        self.finish(waiter)
        self.proceed.release()
        wait_until(lambda: not self.watcher._watching)
        reads = self.reads
        time.sleep(0.05)
        self.assertEqual(self.reads, reads)


class WaiterCapTest(Fixture):
    max_wait_seconds = GIVE_UP_SECONDS
    max_waiters = 2

    def test_a_waiter_over_the_cap_is_refused_and_a_slot_comes_back_when_one_leaves(self):
        waiters = [self.start_waiter(token_of(b'first')) for _ in range(self.max_waiters)]
        wait_until(lambda: self.watcher._waiter_count == self.max_waiters)
        with self.assertRaises(TooManyWatchersError):
            self.watcher.wait_for_other_frame(token_of(b'first'))
        self.frame = b'second'
        for waiter in waiters:
            self.finish(waiter)
        self.assertEqual(self.watcher.wait_for_other_frame(None).image, b'image of second')

    def test_a_waiter_whose_read_fails_gives_its_slot_back(self):
        self.failure = DisplayUnavailableError('no framebuffer')
        for _ in range(self.max_waiters + 1):
            with self.assertRaises(DisplayUnavailableError):
                self.watcher.wait_for_other_frame(None)


if __name__ == '__main__':
    unittest.main()
