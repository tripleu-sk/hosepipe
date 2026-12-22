import unittest

from hosepipe.display.gestures import GestureRecogniser, Pressed, Released, Scrolled, Tapped
from hosepipe.display.input_events import TouchDown, TouchMove, TouchUp
from hosepipe.display.theme import DRAG_THRESHOLD_PIXELS
from hosepipe.display.ui import Action, ActionKind, Layout, Rect, ScrollArea, Screen, Target

OPEN_ZONES = Action(ActionKind.OPEN_TOP_SCREEN, Screen.ZONES)
OPEN_ZONE_3 = Action(ActionKind.OPEN_ZONE, 3)
STOP = Action(ActionKind.STOP)
LIST = ScrollArea('list', Rect(100, 50, 300, 100), 400)  # offsets 0..300
LAYOUT = Layout(
    targets=(Target(Rect(0, 0, 80, 200), OPEN_ZONES), Target(Rect(100, 50, 300, 40), OPEN_ZONE_3)),
    scroll_areas=(LIST,))
EMPTY_LAYOUT = Layout()


class GestureRecogniserTest(unittest.TestCase):
    def setUp(self):
        self.recogniser = GestureRecogniser()

    def feed(self, event, layout=LAYOUT, offsets=None):
        return self.recogniser.feed(event, layout, offsets or {})

    def test_tap_presses_then_releases_and_taps_on_up(self):
        self.assertEqual(self.feed(TouchDown(10, 10)), [Pressed(OPEN_ZONES)])
        self.assertEqual(self.feed(TouchUp()), [Released(), Tapped(OPEN_ZONES)])

    def test_reset_drops_a_press_without_reporting_and_its_late_up_taps_nothing(self):
        self.feed(TouchDown(10, 10))
        self.recogniser.reset()
        self.assertEqual(self.feed(TouchUp()), [])
        self.assertEqual(self.feed(TouchDown(10, 10)), [Pressed(OPEN_ZONES)])

    def test_wobble_inside_a_scroll_area_up_to_the_threshold_is_still_a_tap(self):
        self.feed(TouchDown(150, 60))
        self.assertEqual(self.feed(TouchMove(150, 60 + DRAG_THRESHOLD_PIXELS)), [])
        self.assertEqual(self.feed(TouchMove(150, 60 - DRAG_THRESHOLD_PIXELS)), [])
        self.assertEqual(self.feed(TouchUp()), [Released(), Tapped(OPEN_ZONE_3)])

    def test_drag_just_over_the_threshold_releases_scrolls_and_does_not_tap(self):
        self.feed(TouchDown(150, 60), offsets={'list': 20})
        moves = self.feed(TouchMove(150, 60 - DRAG_THRESHOLD_PIXELS - 1), offsets={'list': 20})
        self.assertEqual(moves, [Released(), Scrolled('list', 20 + DRAG_THRESHOLD_PIXELS + 1)])
        self.assertEqual(self.feed(TouchUp()), [])

    def test_drag_releases_only_once_and_scrolls_only_when_the_offset_changes(self):
        self.feed(TouchDown(150, 100))
        self.feed(TouchMove(150, 80))
        self.assertEqual(self.feed(TouchMove(150, 80)), [])
        self.assertEqual(self.feed(TouchMove(150, 70)), [Scrolled('list', 30)])

    def test_dragging_down_clamps_at_the_top(self):
        self.feed(TouchDown(150, 60), offsets={'list': 5})
        self.assertEqual(self.feed(TouchMove(150, 100)), [Released(), Scrolled('list', 0)])
        self.assertEqual(self.feed(TouchMove(150, 140)), [])

    def test_dragging_up_clamps_at_the_end(self):
        self.feed(TouchDown(150, 140))
        self.assertEqual(self.feed(TouchMove(150, 0)), [Scrolled('list', 140)])
        self.assertEqual(self.feed(TouchMove(150, 0 - 400)), [Scrolled('list', 300)])
        self.assertEqual(self.feed(TouchMove(150, -800)), [])

    def test_content_shorter_than_the_window_stays_at_zero_but_still_blocks_the_tap(self):
        layout = Layout(targets=LAYOUT.targets, scroll_areas=(ScrollArea('list', LIST.rect, 60),))
        self.assertEqual(self.feed(TouchDown(150, 60), layout), [Pressed(OPEN_ZONE_3)])
        self.assertEqual(self.feed(TouchMove(150, 30), layout), [Released()])
        self.assertEqual(self.feed(TouchUp(), layout), [])

    def test_press_outside_targets_gives_no_pressed_and_no_tapped(self):
        self.assertEqual(self.feed(TouchDown(450, 250)), [])
        self.assertEqual(self.feed(TouchUp()), [])

    def test_last_overlapping_target_wins(self):
        self.assertEqual(self.feed(TouchDown(120, 60)), [Pressed(OPEN_ZONE_3)])
        self.assertEqual(self.feed(TouchUp()), [Released(), Tapped(OPEN_ZONE_3)])

    def test_last_overlapping_scroll_area_wins(self):
        inner = ScrollArea('inner', Rect(100, 50, 300, 100), 500)
        layout = Layout(scroll_areas=(LIST, inner))
        self.feed(TouchDown(150, 100), layout)
        self.assertEqual(self.feed(TouchMove(150, 80), layout), [Scrolled('inner', 20)])

    def test_press_outside_any_scroll_area_never_becomes_a_drag(self):
        self.feed(TouchDown(10, 10))
        self.assertEqual(self.feed(TouchMove(10, 190)), [])
        self.assertEqual(self.feed(TouchUp()), [Released(), Tapped(OPEN_ZONES)])

    def test_tap_after_the_finger_wandered_uses_the_original_press_point(self):
        self.feed(TouchDown(10, 10))
        self.feed(TouchMove(300, 10))
        self.assertEqual(self.feed(TouchUp()), [Released(), Tapped(OPEN_ZONES)])

    def test_horizontal_movement_never_scrolls(self):
        self.feed(TouchDown(150, 60))
        self.assertEqual(self.feed(TouchMove(390, 60)), [])

    def test_press_in_a_scroll_area_without_a_target_can_still_drag(self):
        self.feed(TouchDown(150, 120), offsets={'list': 10})
        self.assertEqual(self.feed(TouchMove(150, 100)), [Scrolled('list', 30)])
        self.assertEqual(self.feed(TouchUp()), [])

    def test_layout_and_offsets_of_later_events_are_ignored(self):
        self.feed(TouchDown(150, 60), offsets={'list': 10})
        moved = self.feed(TouchMove(150, 40), EMPTY_LAYOUT, {'list': 250})
        self.assertEqual(moved, [Released(), Scrolled('list', 30)])
        self.feed(TouchUp(), EMPTY_LAYOUT)
        self.feed(TouchDown(10, 10))
        self.assertEqual(self.feed(TouchUp(), EMPTY_LAYOUT), [Released(), Tapped(OPEN_ZONES)])

    def test_stray_move_and_up_are_ignored(self):
        self.assertEqual(self.feed(TouchMove(150, 60)), [])
        self.assertEqual(self.feed(TouchUp()), [])

    def test_up_after_the_touch_ended_is_ignored(self):
        self.feed(TouchDown(10, 10))
        self.feed(TouchUp())
        self.assertEqual(self.feed(TouchUp()), [])

    def test_second_down_restarts_and_releases_the_first_press(self):
        self.feed(TouchDown(10, 10))
        self.assertEqual(self.feed(TouchDown(120, 60)), [Released(), Pressed(OPEN_ZONE_3)])
        self.assertEqual(self.feed(TouchUp()), [Released(), Tapped(OPEN_ZONE_3)])

    def test_second_down_after_a_drag_started_does_not_release_again(self):
        self.feed(TouchDown(150, 100))
        self.feed(TouchMove(150, 60))
        self.assertEqual(self.feed(TouchDown(10, 10)), [Pressed(OPEN_ZONES)])


if __name__ == '__main__':
    unittest.main()
