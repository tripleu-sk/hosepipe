import os
import unittest
from unittest import mock

try:
    from PIL import Image, ImageChops, ImageDraw
except ImportError:  # the development Python without Pillow: skip cleanly
    Image = None

from hosepipe.display import theme
from hosepipe.display.ui import Action, ActionKind, ProgramTab, Rect

if Image is not None:
    from hosepipe.display.canvas import DEFAULT_FONT_DIRECTORY, Canvas, Weight
    from hosepipe.display.widgets import (ButtonStyle, button, card, chip, day_button, icon_button, number_badge,
                                          picture, progress_bar, segmented, small_button, stepper_row, switch,
                                          toggle_row)

FONT_DIRECTORY_CANDIDATES = (os.environ.get('HOSEPIPE_TEST_FONT_DIRECTORY', ''), DEFAULT_FONT_DIRECTORY
                             if Image is not None else '')


def find_font_directory():
    for directory in FONT_DIRECTORY_CANDIDATES:
        if directory and all(os.path.isfile(os.path.join(directory, name))
                             for name in ('DejaVuSans.ttf', 'DejaVuSans-Bold.ttf')):
            return directory
    return None


FONT_DIRECTORY = find_font_directory() if Image is not None else None
needs_pillow_and_fonts = unittest.skipIf(FONT_DIRECTORY is None, 'Pillow or the DejaVu Sans fonts are missing')

ACTION = Action(ActionKind.STOP)
OTHER_ACTION = Action(ActionKind.BACK)
RECT = Rect(20, 20, 120, 44)
LONG_TEXT = 'A label that is far too long to fit into any of these widgets'


def new_canvas():
    canvas = Canvas(200, 120, font_directory=FONT_DIRECTORY)
    canvas.fill(theme.SURFACE)
    return canvas


def ink_outside(canvas, rect):
    """Bounding box of everything that differs from the background outside `rect`, or None."""
    image = canvas.image.copy()
    ImageDraw.Draw(image).rectangle((rect.x, rect.y, rect.right - 1, rect.bottom - 1), fill=theme.SURFACE)
    return ImageChops.difference(image, Image.new('RGB', image.size, theme.SURFACE)).getbbox()


def centre_left(rect):
    return rect.x + 5, rect.y + rect.height // 2  # inside the rounded corners, clear of the label


def brightness(pixel):
    return sum(pixel)


@needs_pillow_and_fonts
class ButtonTests(unittest.TestCase):
    def test_returns_a_target_with_its_rect_and_action(self):
        target = button(new_canvas(), RECT, 'Go', ACTION, None)
        self.assertEqual((target.rect, target.action), (RECT, ACTION))

    def test_style_fills(self):
        for style, colour in ((ButtonStyle.NORMAL, theme.CARD_RAISED), (ButtonStyle.GO, theme.OK),
                              (ButtonStyle.STOP, theme.DANGER), (ButtonStyle.SELECTED, theme.OK)):
            with self.subTest(style=style):
                canvas = new_canvas()
                button(canvas, RECT, 'Go', ACTION, None, style)
                self.assertEqual(canvas.image.getpixel(centre_left(RECT)), colour)

    def test_held_button_is_brighter_than_a_normal_one(self):
        normal, held = new_canvas(), new_canvas()
        button(normal, RECT, 'Go', ACTION, None)
        button(held, RECT, 'Go', ACTION, ACTION)
        self.assertGreater(brightness(held.image.getpixel(centre_left(RECT))),
                           brightness(normal.image.getpixel(centre_left(RECT))))

    def test_another_action_held_does_not_lighten_it(self):
        normal, other = new_canvas(), new_canvas()
        button(normal, RECT, 'Go', ACTION, None)
        button(other, RECT, 'Go', ACTION, OTHER_ACTION)
        self.assertEqual(normal.image.tobytes(), other.image.tobytes())

    def test_long_label_stays_inside_the_button(self):
        for icon in (None, 'play'):
            with self.subTest(icon=icon):
                canvas = new_canvas()
                button(canvas, RECT, LONG_TEXT, ACTION, None, icon=icon)
                self.assertIsNone(ink_outside(canvas, RECT))

    def test_icon_and_label_are_drawn_as_a_centred_pair(self):
        canvas = new_canvas()
        button(canvas, RECT, 'Go', ACTION, None, ButtonStyle.GO, icon='play')
        region = canvas.image.crop((RECT.x, RECT.y, RECT.right, RECT.bottom))
        ink = ImageChops.difference(region, Image.new('RGB', region.size, theme.OK)).getbbox()
        left_gap, right_gap = ink[0], RECT.width - ink[2]
        self.assertLessEqual(abs(left_gap - right_gap), 3)

    def test_icon_button_target_and_colours(self):
        canvas = new_canvas()
        rect = Rect(20, 20, 44, 44)
        target = icon_button(canvas, rect, 'plus', ACTION, None, ButtonStyle.STOP)
        self.assertEqual((target.rect, target.action), (rect, ACTION))
        self.assertEqual(canvas.image.getpixel(centre_left(rect)), theme.DANGER)
        self.assertNotEqual(canvas.image.getpixel((rect.x + 22, rect.y + 22)), theme.DANGER)  # the plus's crossing


@needs_pillow_and_fonts
class SwitchTests(unittest.TestCase):
    HIT_AREA = Rect(10, 10, theme.SWITCH_WIDTH, theme.MIN_TOUCH_SIZE)

    def probes(self, canvas):
        left = canvas.image.getpixel((self.HIT_AREA.x + 5 + 3 + 10, self.HIT_AREA.y + 22))  # centre of the left knob
        right = canvas.image.getpixel((self.HIT_AREA.x + 5 + 46 - 3 - 10, self.HIT_AREA.y + 22))
        return left, right

    def test_target_is_the_whole_hit_area(self):
        target = switch(new_canvas(), self.HIT_AREA, False, ACTION, None)
        self.assertEqual((target.rect, target.action), (self.HIT_AREA, ACTION))

    def test_off_has_the_knob_on_the_left_and_the_grey_track(self):
        canvas = new_canvas()
        switch(canvas, self.HIT_AREA, False, ACTION, None)
        self.assertEqual(self.probes(canvas), (theme.WHITE, theme.SWITCH_TRACK_OFF))

    def test_on_has_the_knob_on_the_right_and_the_ok_track(self):
        canvas = new_canvas()
        switch(canvas, self.HIT_AREA, True, ACTION, None)
        self.assertEqual(self.probes(canvas), (theme.OK, theme.WHITE))

    def test_held_track_is_brighter(self):
        normal, held = new_canvas(), new_canvas()
        switch(normal, self.HIT_AREA, False, ACTION, None)
        switch(held, self.HIT_AREA, False, ACTION, ACTION)
        self.assertGreater(brightness(self.probes(held)[1]), brightness(self.probes(normal)[1]))

    def test_track_does_not_leave_the_hit_area(self):
        canvas = new_canvas()
        switch(canvas, self.HIT_AREA, True, ACTION, ACTION)
        self.assertIsNone(ink_outside(canvas, self.HIT_AREA))


@needs_pillow_and_fonts
class ProgressBarTests(unittest.TestCase):
    BAR = Rect(10, 10, 100, theme.PROGRESS_HEIGHT)

    def filled_columns(self, fraction):
        canvas = new_canvas()
        progress_bar(canvas, self.BAR, fraction)
        row = self.BAR.y + self.BAR.height // 2
        return sum(canvas.image.getpixel((x, row)) == theme.OK for x in range(self.BAR.x, self.BAR.right))

    def test_fill_boundary(self):
        self.assertEqual(self.filled_columns(0), 0)
        self.assertEqual(self.filled_columns(0.35), 35)
        self.assertEqual(self.filled_columns(1), 100)

    def test_fraction_is_clamped(self):
        self.assertEqual(self.filled_columns(-3), 0)
        self.assertEqual(self.filled_columns(7), 100)

    def test_track_has_the_shade_colour(self):
        canvas = new_canvas()
        progress_bar(canvas, self.BAR, 0.35)
        self.assertEqual(canvas.image.getpixel((self.BAR.x + 80, self.BAR.y + 4)), theme.SHADE)


@needs_pillow_and_fonts
class ChipTests(unittest.TestCase):
    def test_returned_rect_contains_all_the_ink(self):
        canvas = new_canvas()
        rect = chip(canvas, 15, 20, 'Skipped', theme.WARN, 150)
        self.assertEqual((rect.x, rect.y), (15, 20))
        self.assertIsNone(ink_outside(canvas, rect))
        self.assertEqual(canvas.image.getpixel((rect.x + rect.width // 2, rect.y + 1)), theme.WARN)

    def test_long_text_is_cut_to_the_maximum_width(self):
        canvas = new_canvas()
        rect = chip(canvas, 15, 20, LONG_TEXT, theme.OK, 90)
        self.assertLessEqual(rect.width, 90)
        self.assertGreater(rect.width, 60)
        self.assertIsNone(ink_outside(canvas, rect))

    def test_a_maximum_width_below_the_padding_still_keeps_the_rect_within_it(self):
        self.assertLessEqual(chip(new_canvas(), 15, 20, 'Skipped', theme.OK, 12).width, 12)

    def test_wider_text_gives_a_wider_chip(self):
        canvas = new_canvas()
        self.assertGreater(chip(canvas, 0, 0, 'Longer text', theme.SUN, 150).width,
                           chip(canvas, 0, 40, 'Hi', theme.SUN, 150).width)


@needs_pillow_and_fonts
class PictureTests(unittest.TestCase):
    PHOTO = Rect(10, 10, 100, 70)

    def test_a_missing_image_draws_the_placeholder(self):
        canvas = new_canvas()
        picture(canvas, self.PHOTO, None, theme.RADIUS_PHOTO)
        self.assertEqual(canvas.image.getpixel((self.PHOTO.x + 50, self.PHOTO.y + 35)), theme.PLACEHOLDER)
        self.assertEqual(canvas.image.getpixel((self.PHOTO.x + 50, self.PHOTO.y + 3)), theme.CARD)

    def test_a_given_image_is_cover_fitted(self):
        canvas = new_canvas()
        picture(canvas, self.PHOTO, Image.new('RGB', (30, 30), (200, 10, 10)), theme.RADIUS_PHOTO)
        self.assertEqual(canvas.image.getpixel((self.PHOTO.x + 50, self.PHOTO.y + 35)), (200, 10, 10))
        self.assertIsNone(ink_outside(canvas, self.PHOTO))

    def test_the_placeholder_is_scaled_once_and_a_given_key_is_passed_on(self):
        canvas = new_canvas()
        with mock.patch.object(Canvas, '_scale_and_crop', side_effect=Canvas._scale_and_crop) as scale:
            picture(canvas, self.PHOTO, None, theme.RADIUS_PHOTO)
            picture(canvas, self.PHOTO, None, theme.RADIUS_PHOTO, is_dimmed=True)
            photo = Image.new('RGB', (30, 30), (200, 10, 10))
            picture(canvas, self.PHOTO, photo, theme.RADIUS_PHOTO, cache_key='zone 3')
            picture(canvas, self.PHOTO, photo, theme.RADIUS_PHOTO, cache_key='zone 3')
        self.assertEqual(scale.call_count, 2)

    def test_dimmed_is_darker(self):
        white = Image.new('RGB', (30, 30), theme.WHITE)
        normal, dimmed = new_canvas(), new_canvas()
        picture(normal, self.PHOTO, white, theme.RADIUS_PHOTO)
        picture(dimmed, self.PHOTO, white, theme.RADIUS_PHOTO, is_dimmed=True)
        probe = (self.PHOTO.x + 50, self.PHOTO.y + 35)
        self.assertLess(brightness(dimmed.image.getpixel(probe)), brightness(normal.image.getpixel(probe)))
        self.assertGreater(brightness(dimmed.image.getpixel(probe)), brightness(theme.SURFACE))

    def test_dimmed_fades_into_the_screen_not_into_what_was_below(self):
        canvas = new_canvas()
        canvas.fill(theme.WHITE)
        picture(canvas, self.PHOTO, Image.new('RGB', (30, 30), theme.SURFACE), theme.RADIUS_PHOTO, is_dimmed=True)
        self.assertEqual(canvas.image.getpixel((self.PHOTO.x + 50, self.PHOTO.y + 35)), theme.SURFACE)


@needs_pillow_and_fonts
class CardAndBadgeTests(unittest.TestCase):
    def test_card_fill_and_border(self):
        canvas = new_canvas()
        card(canvas, RECT)
        self.assertEqual(canvas.image.getpixel((RECT.x + 60, RECT.y + 20)), theme.CARD)
        self.assertNotEqual(canvas.image.getpixel((RECT.x + 60, RECT.y)), theme.SURFACE)  # the 1 px border
        self.assertIsNone(ink_outside(canvas, RECT))

    def test_badge_is_at_least_twenty_wide_and_grows_with_its_text(self):
        narrow, wide = new_canvas(), new_canvas()
        number_badge(narrow, 10, 10, '7')
        number_badge(wide, 10, 10, '12345678')
        self.assertIsNone(ink_outside(narrow, Rect(10, 10, 20, 20)))
        self.assertIsNotNone(ink_outside(wide, Rect(10, 10, 20, 20)))

    def test_badge_uses_the_given_fill(self):
        canvas = new_canvas()
        number_badge(canvas, 10, 10, '7', theme.OK)
        self.assertEqual(canvas.image.getpixel((10 + 2, 10 + 10)), theme.OK)


def wide_canvas():
    canvas = Canvas(420, 120, font_directory=FONT_DIRECTORY)
    canvas.fill(theme.SURFACE)
    return canvas


def overlaps(first, second):
    return first.x < second.right and second.x < first.right and first.y < second.bottom and second.y < first.bottom


@needs_pillow_and_fonts
class SegmentedTests(unittest.TestCase):
    TRACK = Rect(10, 10, 402, 44)
    ACTIONS = tuple(Action(ActionKind.SELECT_PROGRAM_TAB, tab) for tab in ProgramTab)
    CELLS = tuple((label, action) for label, action in zip(('When', 'Zones', 'Weather'), ACTIONS))

    def test_one_equal_cell_per_entry_inside_the_track_without_overlap(self):
        targets = segmented(wide_canvas(), self.TRACK, self.CELLS, self.ACTIONS[0], None)
        self.assertEqual([target.action for target in targets], list(self.ACTIONS))
        self.assertEqual(len({target.rect.width for target in targets}), 1)
        for first, second in zip(targets, targets[1:]):
            self.assertEqual(second.rect.x - first.rect.right, theme.SEGMENT_GAP)
        for target in targets:
            self.assertGreaterEqual(target.rect.height, 38)
            self.assertTrue(self.TRACK.contains(target.rect.x, target.rect.y))
            self.assertTrue(self.TRACK.contains(target.rect.right - 1, target.rect.bottom - 1))

    def test_track_is_the_shade_and_only_the_current_cell_is_raised(self):
        canvas = wide_canvas()
        targets = segmented(canvas, self.TRACK, self.CELLS, self.ACTIONS[1], None)
        probe_y = self.TRACK.y + 5  # above the label text, inside the cells
        self.assertEqual(canvas.image.getpixel((self.TRACK.x + 1 + 20, probe_y + 20)), theme.SHADE)
        fills = [canvas.image.getpixel((target.rect.x + 8, probe_y)) for target in targets]
        self.assertEqual(fills, [theme.SHADE, theme.CARD_RAISED, theme.SHADE])

    def test_current_label_is_brighter_than_the_others(self):
        current, other = wide_canvas(), wide_canvas()
        segmented(current, self.TRACK, self.CELLS, self.ACTIONS[0], None)
        segmented(other, self.TRACK, self.CELLS, self.ACTIONS[1], None)
        first_cell = Rect(self.TRACK.x + 3, self.TRACK.y + 3, 130, 38)
        brightest = lambda canvas: max(sum(pixel) for _, pixel in canvas.image.crop(
            (first_cell.x, first_cell.y, first_cell.right, first_cell.bottom)).getcolors())
        self.assertGreater(brightest(current), brightest(other))

    def test_pressed_cell_is_lighter(self):
        plain, held = wide_canvas(), wide_canvas()
        targets = segmented(plain, self.TRACK, self.CELLS, self.ACTIONS[0], None)
        segmented(held, self.TRACK, self.CELLS, self.ACTIONS[0], self.ACTIONS[2])
        probe = (targets[2].rect.x + 8, targets[2].rect.y + 3)
        self.assertGreater(sum(held.image.getpixel(probe)), sum(plain.image.getpixel(probe)))

    def test_long_label_stays_inside_its_cell(self):
        canvas = wide_canvas()
        cells = ((LONG_TEXT, self.ACTIONS[0]), ('Zones', self.ACTIONS[1]), ('Weather', self.ACTIONS[2]))
        targets = segmented(canvas, self.TRACK, cells, self.ACTIONS[1], None)
        gap_x = targets[0].rect.right + 1
        self.assertEqual(canvas.image.getpixel((gap_x, self.TRACK.y + 22)), theme.SHADE)


@needs_pillow_and_fonts
class StepperRowTests(unittest.TestCase):
    ROW = Rect(10, 10, 402, 46)
    DECREASE = Action(ActionKind.CHANGE_PROGRAM_HOUR, -1)
    INCREASE = Action(ActionKind.CHANGE_PROGRAM_HOUR, 1)

    def draw(self, label='Hour', value='06', dimmed=False, pressed=None):
        canvas = wide_canvas()
        targets = stepper_row(canvas, self.ROW, label, value, self.DECREASE, self.INCREASE, pressed, dimmed)
        return canvas, targets

    def test_minus_left_of_plus_both_44_square_and_apart(self):
        _, (minus, plus) = self.draw()
        self.assertEqual((minus.action, plus.action), (self.DECREASE, self.INCREASE))
        self.assertLess(minus.rect.right, plus.rect.x)
        self.assertEqual((minus.rect.width, minus.rect.height, plus.rect.width, plus.rect.height), (44, 44, 44, 44))
        self.assertEqual(plus.rect.right, self.ROW.right)
        self.assertEqual(plus.rect.x - minus.rect.right, 64 + 2 * 8)  # the value and two gaps
        self.assertFalse(overlaps(minus.rect, plus.rect))

    def test_separator_runs_along_the_bottom(self):
        canvas, _ = self.draw()
        self.assertNotEqual(canvas.image.getpixel((self.ROW.x + 100, self.ROW.bottom - 1)), theme.SURFACE)
        self.assertEqual(canvas.image.getpixel((self.ROW.x + 100, self.ROW.bottom)), theme.SURFACE)

    def value_ink(self, canvas, minus, plus):
        crop = canvas.image.crop((minus.rect.right + 4, self.ROW.y + 4, plus.rect.x - 4, self.ROW.bottom - 4))
        return max(sum(pixel) for _, pixel in crop.getcolors())

    def test_dimmed_value_is_dimmer(self):
        normal, targets = self.draw()
        dimmed, _ = self.draw(dimmed=True)
        self.assertLess(self.value_ink(dimmed, *targets), self.value_ink(normal, *targets))

    def test_long_label_never_reaches_the_controls(self):
        canvas, (minus, _) = self.draw(label=LONG_TEXT * 3)
        gap = canvas.image.crop((minus.rect.x - 6, self.ROW.y, minus.rect.x - 1, self.ROW.bottom - 1))
        self.assertEqual({pixel for _, pixel in gap.getcolors()}, {theme.SURFACE})

    def test_pressed_minus_is_lighter(self):
        plain, (minus, _) = self.draw()
        held, _ = self.draw(pressed=self.DECREASE)
        probe = (minus.rect.x + 4, minus.rect.y + 22)
        self.assertGreater(sum(held.image.getpixel(probe)), sum(plain.image.getpixel(probe)))


@needs_pillow_and_fonts
class ToggleRowTests(unittest.TestCase):
    ROW = Rect(10, 10, 402, 46)
    ACTION = Action(ActionKind.TOGGLE_RULE_SCALE)

    def test_switch_target_is_56_by_44_at_the_right_end(self):
        target = toggle_row(wide_canvas(), self.ROW, 'Scale', 'now 80 %', True, self.ACTION, None)
        self.assertEqual(target.action, self.ACTION)
        self.assertEqual((target.rect.width, target.rect.height, target.rect.right), (56, 44, self.ROW.right))

    def test_sub_label_adds_a_second_dimmer_line(self):
        single, double = wide_canvas(), wide_canvas()
        toggle_row(single, self.ROW, 'Scale', '', False, self.ACTION, None)
        toggle_row(double, self.ROW, 'Scale', 'now 80 %', False, self.ACTION, None)
        text_area = (self.ROW.x, self.ROW.y, self.ROW.x + 200, self.ROW.bottom)
        blank = wide_canvas().image.crop(text_area)
        lowest = lambda canvas: ImageChops.difference(canvas.image.crop(text_area), blank).getbbox()[3]
        self.assertGreater(lowest(double), lowest(single))

    def test_long_texts_stop_before_the_switch(self):
        canvas = wide_canvas()
        target = toggle_row(canvas, self.ROW, LONG_TEXT * 3, LONG_TEXT * 3, False, self.ACTION, None)
        gap = canvas.image.crop((target.rect.x - 6, self.ROW.y, target.rect.x - 1, self.ROW.bottom))
        self.assertEqual({pixel for _, pixel in gap.getcolors()}, {theme.SURFACE})


@needs_pillow_and_fonts
class DayButtonTests(unittest.TestCase):
    RECT = Rect(20, 20, 54, 44)

    def fill_of(self, is_on):
        canvas = new_canvas()
        target = day_button(canvas, self.RECT, 'Mo', is_on, ACTION, None)
        self.assertEqual((target.rect, target.action), (self.RECT, ACTION))
        return canvas.image.getpixel((self.RECT.x + 4, self.RECT.y + 22))

    def test_on_is_filled_with_ok_and_off_with_card(self):
        self.assertEqual(self.fill_of(True), theme.OK)
        self.assertEqual(self.fill_of(False), theme.CARD)

    def test_off_label_is_dim_and_on_label_is_dark(self):
        on, off = new_canvas(), new_canvas()
        day_button(on, self.RECT, 'Mo', True, ACTION, None)
        day_button(off, self.RECT, 'Mo', False, ACTION, None)
        pixels = lambda canvas: {pixel for _, pixel in canvas.image.crop(
            (self.RECT.x + 10, self.RECT.y + 8, self.RECT.right - 10, self.RECT.bottom - 8)).getcolors()}
        self.assertTrue(any(sum(pixel) < 150 for pixel in pixels(on)))
        self.assertTrue(any(sum(pixel) > 500 for pixel in pixels(off)))


@needs_pillow_and_fonts
class SmallButtonTests(unittest.TestCase):
    RECT = Rect(20, 20, 80, 36)

    def test_target_is_the_given_rect_and_style_fill_applies(self):
        canvas = new_canvas()
        target = small_button(canvas, self.RECT, 'Run', ACTION, None, ButtonStyle.GO, icon='play')
        self.assertEqual((target.rect, target.action), (self.RECT, ACTION))
        self.assertEqual(canvas.image.getpixel((self.RECT.x + 3, self.RECT.y + 18)), theme.OK)

    def test_label_is_smaller_than_a_normal_buttons(self):
        small, normal = new_canvas(), new_canvas()
        small_button(small, self.RECT, 'Run now', ACTION, None)
        button(normal, self.RECT, 'Run now', ACTION, None)
        self.assertNotEqual(small.image.tobytes(), normal.image.tobytes())
        self.assertLess(small.text_width('Run now', theme.FONT_SMALL, Weight.BOLD),
                        small.text_width('Run now', theme.FONT_BUTTON, Weight.BOLD))

    def test_long_label_stays_inside(self):
        canvas = new_canvas()
        small_button(canvas, self.RECT, LONG_TEXT, ACTION, None)
        self.assertIsNone(ink_outside(canvas, self.RECT))


if __name__ == '__main__':
    unittest.main()
