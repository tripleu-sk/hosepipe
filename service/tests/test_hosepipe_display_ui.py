import unittest

from hosepipe.display.ui import Keyboard, KeyboardPurpose, Rect, ScrollArea, UiState


class RectIntersectionTests(unittest.TestCase):
    def test_overlapping_rects_give_the_shared_pixels(self):
        self.assertEqual(Rect(0, 0, 10, 10).intersection(Rect(4, 6, 10, 10)), Rect(4, 6, 6, 4))

    def test_it_does_not_matter_which_rect_asks(self):
        first, second = Rect(0, 0, 10, 10), Rect(4, 6, 10, 10)
        self.assertEqual(first.intersection(second), second.intersection(first))

    def test_a_rect_inside_another_is_its_own_intersection(self):
        inner = Rect(2, 2, 3, 3)
        self.assertEqual(inner.intersection(Rect(0, 0, 10, 10)), inner)

    def test_rects_that_only_touch_share_nothing_as_the_edges_are_exclusive(self):
        self.assertIsNone(Rect(0, 0, 10, 10).intersection(Rect(10, 0, 5, 10)))
        self.assertIsNone(Rect(0, 0, 10, 10).intersection(Rect(0, 10, 10, 5)))

    def test_distant_rects_share_nothing(self):
        self.assertIsNone(Rect(0, 0, 10, 10).intersection(Rect(50, 50, 5, 5)))

    def test_an_empty_rect_shares_nothing(self):
        self.assertIsNone(Rect(5, 5, 0, 0).intersection(Rect(0, 0, 10, 10)))


class ScrollAreaClampTests(unittest.TestCase):
    AREA = ScrollArea('list', Rect(0, 0, 100, 200), content_height=500)

    def test_an_offset_in_range_stays(self):
        self.assertEqual(self.AREA.clamped(120), 120)

    def test_a_negative_offset_becomes_zero(self):
        self.assertEqual(self.AREA.clamped(-5), 0)

    def test_an_offset_past_the_end_becomes_the_largest_one(self):
        self.assertEqual(self.AREA.clamped(10_000), 300)

    def test_content_shorter_than_the_window_never_scrolls(self):
        short = ScrollArea('list', Rect(0, 0, 100, 200), content_height=150)
        self.assertEqual(short.clamped(40), 0)


class KeyboardReprTests(unittest.TestCase):
    def test_the_typed_text_is_not_in_a_repr(self):
        keyboard = Keyboard(KeyboardPurpose.WIFI_PASSPHRASE, 'hunter2-secret', is_text_shown=False)
        self.assertNotIn('hunter2-secret', repr(keyboard))
        self.assertNotIn('hunter2-secret', repr(UiState(keyboard=keyboard, unsaved_keyboard=keyboard)))
        self.assertEqual(keyboard, Keyboard(KeyboardPurpose.WIFI_PASSPHRASE, 'hunter2-secret', is_text_shown=False))
        self.assertNotEqual(keyboard, Keyboard(KeyboardPurpose.WIFI_PASSPHRASE, 'other', is_text_shown=False))


if __name__ == '__main__':
    unittest.main()
