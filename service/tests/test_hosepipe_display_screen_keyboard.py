import os
import unicodedata
import unittest

try:
    from PIL import Image
except ImportError:  # the development Python without Pillow: skip cleanly
    Image = None

from hosepipe.display import theme
from hosepipe.display.ui import (MAX_KEYBOARD_TEXT_LENGTH, MAX_PASSPHRASE_LENGTH, SECRET_PURPOSES, Action, ActionKind, DeviceData, Keyboard, KeyboardLayer,
                                 KeyboardPurpose, Rect, Toast, UiState)
from hosepipe.i18n import Translator, load_catalogs

if Image is not None:
    from hosepipe.display.canvas import DEFAULT_FONT_DIRECTORY, Canvas
    from hosepipe.display.screens import keyboard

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

TRANSLATORS = {language: Translator(load_catalogs(), language) for language in ('en', 'sk')}
DATA = DeviceData(reachable=True)
SCREEN = Rect(0, 0, theme.SCREEN_WIDTH, theme.SCREEN_HEIGHT)
LEFT_EDGE = 6
RIGHT_EDGE = 474
KEY_GAP = 4
MINIMUM_KEY_SIZE = 40
MINIMUM_NUMBER_ROW_KEY_WIDTH = 35  # nine symbols and two wide keys share one row: about 35.7 px each
FIELD = Rect(56, 6, 418, 34)
HINT_LINE = Rect(10, 44, 460, 16)
HINT_TEXT_AREA = Rect(10, 44, 300, 16)  # clear of the counter at the right end
EXPECTED_CHARACTERS = {
    KeyboardLayer.LETTERS: 'qwertzuiopasdfghjklyxcvbnm',
    KeyboardLayer.NUMBERS: '1234567890@#$%&*+=()!?:;/,._-',
    KeyboardLayer.ACCENTS: 'áäčďéíľĺňóôŕřšťúůýžěöüßñç',
}
ROW_LENGTHS = {KeyboardLayer.LETTERS: (10, 9, 7), KeyboardLayer.NUMBERS: (10, 10, 9),
               KeyboardLayer.ACCENTS: (10, 9, 6)}


def draw(text='', layer=KeyboardLayer.LETTERS, shift=False, purpose=KeyboardPurpose.ZONE_NAME, toast=None,
         pressed=None, language='en', is_text_shown=True, wifi_ssid=''):
    canvas = Canvas(font_directory=FONT_DIRECTORY)
    ui = UiState(keyboard=Keyboard(purpose, text, layer, shift, is_text_shown), toast=toast, pressed=pressed,
                 wifi_ssid=wifi_ssid)
    return canvas, keyboard.draw(canvas, DATA, ui, TRANSLATORS[language])


def key_targets(layout):
    return layout.targets[1:]  # the first target is the back button


def rows_of(layout):
    rows = {}
    for target in key_targets(layout):
        rows.setdefault(target.rect.y, []).append(target)
    return [sorted(row, key=lambda target: target.rect.x) for _, row in sorted(rows.items())]


def target_for(layout, action):
    return next(target for target in layout.targets if target.action == action)


def character_action(character):
    return Action(ActionKind.KEY_CHARACTER, character)


def pixel_count(canvas, rect, matches):
    region = canvas.image.crop((rect.x, rect.y, rect.right, rect.bottom))
    return sum(1 for pixel in region.getdata() if matches(pixel))


def is_warm(pixel):  # WARN is orange; the dim text and the keys are grey or blue
    return pixel[0] > pixel[2] + 60


def region_bytes(canvas, rect):
    return canvas.image.crop((rect.x, rect.y, rect.right, rect.bottom)).tobytes()


@needs_pillow_and_fonts
class KeyLayoutTests(unittest.TestCase):
    def test_each_layer_has_exactly_its_characters_in_reading_order(self):
        for layer, expected in EXPECTED_CHARACTERS.items():
            with self.subTest(layer=layer):
                _, layout = draw(layer=layer)
                characters = [target.action.value for row in rows_of(layout) for target in row
                              if target.action.kind is ActionKind.KEY_CHARACTER and target.action.value != ' ']
                self.assertEqual(''.join(characters), expected)

    def test_each_row_holds_the_keys_the_layer_lists(self):
        for layer, (first, second, third) in ROW_LENGTHS.items():
            with self.subTest(layer=layer):
                _, layout = draw(layer=layer)
                lengths = [len(row) for row in rows_of(layout)]
                self.assertEqual(lengths, [first, second, third + 2, 5])  # Shift and Delete; three layers, space, OK

    def test_rows_tile_the_width_with_exact_gaps(self):
        for layer in KeyboardLayer:
            _, layout = draw(layer=layer)
            for row_index, row in enumerate(rows_of(layout)):
                with self.subTest(layer=layer, row=row_index):
                    inset = theme.KEYBOARD_SHORT_ROW_INSET if row_index == 1 and len(row) < 10 else 0
                    self.assertEqual(row[0].rect.x, LEFT_EDGE + inset)
                    self.assertEqual(row[-1].rect.right, RIGHT_EDGE - inset)
                    for left, right in zip(row, row[1:]):
                        self.assertEqual(right.rect.x - left.rect.right, KEY_GAP)

    def test_only_a_short_second_row_is_inset(self):
        starts = {layer: [row[0].rect.x for row in rows_of(draw(layer=layer)[1])] for layer in KeyboardLayer}
        self.assertEqual(starts[KeyboardLayer.LETTERS], [6, 26, 6, 6])
        self.assertEqual(starts[KeyboardLayer.NUMBERS], [6, 6, 6, 6])
        self.assertEqual(starts[KeyboardLayer.ACCENTS], [6, 26, 6, 6])

    def test_key_rows_tile_the_height_from_below_the_hint_to_the_bottom_padding(self):
        _, layout = draw()
        rows = rows_of(layout)
        self.assertEqual(rows[0][0].rect.y, 64)
        self.assertEqual(rows[-1][0].rect.bottom, theme.SCREEN_HEIGHT - theme.KEYBOARD_PADDING_BOTTOM)
        heights = [row[0].rect.height for row in rows]
        self.assertLessEqual(max(heights) - min(heights), 1)
        for upper, lower in zip(rows, rows[1:]):
            self.assertEqual(lower[0].rect.y - upper[0].rect.bottom, KEY_GAP)

    def test_targets_lie_inside_the_screen_and_never_overlap(self):
        for layer in KeyboardLayer:
            _, layout = draw(layer=layer)
            for target in layout.targets:
                self.assertEqual(target.rect.intersection(SCREEN), target.rect)
            for index, first in enumerate(layout.targets):
                for second in layout.targets[index + 1:]:
                    with self.subTest(layer=layer, first=first.action, second=second.action):
                        self.assertIsNone(first.rect.intersection(second.rect))

    def test_every_key_is_large_enough_to_touch(self):
        for layer in KeyboardLayer:
            minimum_width = MINIMUM_NUMBER_ROW_KEY_WIDTH if layer is KeyboardLayer.NUMBERS else MINIMUM_KEY_SIZE
            _, layout = draw(layer=layer)
            for target in key_targets(layout):
                with self.subTest(layer=layer, action=target.action):
                    self.assertGreaterEqual(target.rect.width, minimum_width)
                    self.assertGreaterEqual(target.rect.height, MINIMUM_KEY_SIZE)

    def test_the_layout_has_no_scroll_areas(self):
        self.assertEqual(draw()[1].scroll_areas, ())

    def test_the_back_button_cancels(self):
        _, layout = draw()
        back = layout.targets[0]
        self.assertEqual(back.action, Action(ActionKind.KEY_CANCEL))
        self.assertEqual(back.rect, Rect(6, 6, 44, 34))

    def test_function_keys_carry_their_actions_and_values(self):
        _, layout = draw()
        actions = [target.action for target in layout.targets]
        for action in (Action(ActionKind.KEY_SHIFT), Action(ActionKind.KEY_DELETE), Action(ActionKind.KEY_OK),
                       character_action(' ')):
            self.assertEqual(actions.count(action), 1)
        for layer in KeyboardLayer:
            self.assertEqual(actions.count(Action(ActionKind.KEY_LAYER, layer)), 1)

    def test_the_function_keys_stand_where_the_spec_puts_them(self):
        _, layout = draw()
        rows = rows_of(layout)
        self.assertEqual(rows[2][0].action, Action(ActionKind.KEY_SHIFT))
        self.assertEqual(rows[2][-1].action, Action(ActionKind.KEY_DELETE))
        self.assertEqual([target.action for target in rows[3]],
                         [Action(ActionKind.KEY_LAYER, layer) for layer in KeyboardLayer]
                         + [character_action(' '), Action(ActionKind.KEY_OK)])

    def test_the_wide_keys_are_wider_than_the_character_keys(self):
        _, layout = draw()
        rows = rows_of(layout)
        self.assertGreater(rows[2][0].rect.width, rows[2][1].rect.width)
        self.assertGreater(rows[3][3].rect.width, rows[3][4].rect.width)  # space over OK
        self.assertGreater(rows[3][4].rect.width, rows[3][0].rect.width)  # OK over a layer key


@needs_pillow_and_fonts
class KeyAppearanceTests(unittest.TestCase):
    def test_shift_draws_upper_case_but_keeps_the_lower_case_action_value(self):
        plain_canvas, plain = draw()
        shifted_canvas, shifted = draw(shift=True)
        key = target_for(plain, character_action('a')).rect
        self.assertEqual(target_for(shifted, character_action('a')).rect, key)
        self.assertNotEqual(region_bytes(plain_canvas, key), region_bytes(shifted_canvas, key))
        self.assertEqual([target.action for target in key_targets(plain)[:10]],
                         [target.action for target in key_targets(shifted)[:10]])

    def test_a_character_without_a_one_letter_capital_is_unchanged(self):
        self.assertEqual(keyboard.displayed_character('ß', True), 'ß')
        self.assertEqual(keyboard.displayed_character('á', True), 'Á')
        self.assertEqual(keyboard.displayed_character('á', False), 'á')
        plain_canvas, plain = draw(layer=KeyboardLayer.ACCENTS)
        shifted_canvas, shifted = draw(layer=KeyboardLayer.ACCENTS, shift=True)
        key = target_for(plain, character_action('ß')).rect
        self.assertEqual(region_bytes(plain_canvas, key), region_bytes(shifted_canvas, key))

    def test_the_current_layer_key_has_an_ok_border_and_the_others_do_not(self):
        for current in KeyboardLayer:
            canvas, layout = draw(layer=current)
            for layer in KeyboardLayer:
                with self.subTest(current=current, layer=layer):
                    rect = target_for(layout, Action(ActionKind.KEY_LAYER, layer)).rect
                    border_pixel = canvas.image.getpixel((rect.x, rect.y + rect.height // 2))
                    self.assertEqual(border_pixel == theme.OK, layer is current)

    def test_shift_is_highlighted_only_while_it_is_on(self):
        for is_on in (False, True):
            canvas, layout = draw(shift=is_on)
            rect = target_for(layout, Action(ActionKind.KEY_SHIFT)).rect
            self.assertEqual(canvas.image.getpixel((rect.x, rect.y + rect.height // 2)) == theme.OK, is_on)

    def test_the_ok_key_is_filled_with_the_ok_colour(self):
        canvas, layout = draw()
        rect = target_for(layout, Action(ActionKind.KEY_OK)).rect
        self.assertEqual(canvas.image.getpixel((rect.x + 6, rect.y + 6)), theme.OK)

    def test_a_pressed_key_is_lighter_and_only_that_key(self):
        pressed = character_action('g')
        plain_canvas, plain = draw()
        pressed_canvas, _ = draw(pressed=pressed)
        key = target_for(plain, pressed).rect
        other = target_for(plain, character_action('h')).rect
        self.assertNotEqual(region_bytes(plain_canvas, key), region_bytes(pressed_canvas, key))
        self.assertEqual(region_bytes(plain_canvas, other), region_bytes(pressed_canvas, other))

    def test_the_space_key_is_labelled_in_the_language_of_the_translator(self):
        english_canvas, layout = draw(language='en')
        slovak_canvas, _ = draw(language='sk')
        rect = target_for(layout, character_action(' ')).rect
        self.assertNotEqual(region_bytes(english_canvas, rect), region_bytes(slovak_canvas, rect))


@needs_pillow_and_fonts
class InputRowTests(unittest.TestCase):
    def caret_columns(self, canvas):
        row = FIELD.y + FIELD.height // 2
        return [x for x in range(FIELD.x + 4, FIELD.right - 3) if canvas.image.getpixel((x, row)) == theme.OK]

    def test_the_caret_follows_a_short_text(self):
        empty_canvas, _ = draw()
        text_canvas, _ = draw('Rosa')
        self.assertEqual(len(self.caret_columns(empty_canvas)), theme.KEYBOARD_CARET_WIDTH)
        self.assertGreater(self.caret_columns(text_canvas)[0], self.caret_columns(empty_canvas)[0])

    def test_a_long_text_shows_its_end_with_the_caret_inside_the_field(self):
        canvas, _ = draw('W' * MAX_KEYBOARD_TEXT_LENGTH)
        columns = self.caret_columns(canvas)
        self.assertEqual(len(columns), theme.KEYBOARD_CARET_WIDTH)
        self.assertLess(columns[-1], FIELD.right - theme.KEYBOARD_FIELD_BORDER)
        near_end = Rect(columns[0] - 40, FIELD.y + 4, 38, FIELD.height - 8)
        self.assertGreater(pixel_count(canvas, near_end, lambda pixel: pixel[0] > 200 and pixel[2] > 200), 40)

    def test_a_long_text_starts_with_an_ellipsis_and_a_short_one_does_not(self):
        canvas = Canvas(font_directory=FONT_DIRECTORY)
        room = FIELD.width - 40
        long_text = 'W' * MAX_KEYBOARD_TEXT_LENGTH
        shown = keyboard._end_of(canvas, long_text, room)
        self.assertTrue(shown.startswith('…'))
        self.assertTrue(long_text.endswith(shown[1:]))
        self.assertLessEqual(canvas.text_width(shown, theme.FONT_TITLE), room)
        self.assertEqual(keyboard._end_of(canvas, 'Rosa', room), 'Rosa')

    def test_the_end_of_a_text_never_starts_on_a_combining_accent(self):
        canvas = Canvas(font_directory=FONT_DIRECTORY)
        text = 'W' * 20 + 'é' * 3
        shown = keyboard._end_of(canvas, text, canvas.text_width('…Wé', theme.FONT_TITLE))
        self.assertNotEqual(shown[1:2], '́')

    def test_the_counter_is_dim_below_the_limit_and_warns_at_it(self):
        counter = Rect(400, 44, 70, 16)
        below, _ = draw('x' * (MAX_KEYBOARD_TEXT_LENGTH - 1))
        at_limit, _ = draw('x' * MAX_KEYBOARD_TEXT_LENGTH)
        self.assertEqual(pixel_count(below, counter, is_warm), 0)
        self.assertGreater(pixel_count(at_limit, counter, is_warm), 0)

    def test_the_counter_shows_the_length(self):
        short_canvas, _ = draw('a')
        longer_canvas, _ = draw('abcdefghij')
        self.assertNotEqual(region_bytes(short_canvas, Rect(400, 44, 70, 16)),
                            region_bytes(longer_canvas, Rect(400, 44, 70, 16)))


@needs_pillow_and_fonts
class HintLineTests(unittest.TestCase):
    def test_each_purpose_has_its_own_hint_in_the_translators_language(self):
        for language in ('en', 'sk'):
            hints = {purpose: region_bytes(draw(purpose=purpose, language=language)[0], HINT_TEXT_AREA)
                     for purpose in KeyboardPurpose}
            self.assertEqual(len(set(hints.values())), len(KeyboardPurpose), language)
        self.assertNotEqual(region_bytes(draw(language='en')[0], HINT_TEXT_AREA),
                            region_bytes(draw(language='sk')[0], HINT_TEXT_AREA))

    def test_the_hint_does_not_depend_on_the_text(self):
        self.assertEqual(region_bytes(draw('')[0], HINT_TEXT_AREA), region_bytes(draw('Rosa')[0], HINT_TEXT_AREA))

    def test_a_toast_replaces_the_hint_in_the_warning_colour(self):
        plain_canvas, _ = draw()
        toast_canvas, layout = draw(toast=Toast('toast.stopped'))
        self.assertEqual(pixel_count(plain_canvas, HINT_TEXT_AREA, is_warm), 0)
        self.assertGreater(pixel_count(toast_canvas, HINT_TEXT_AREA, is_warm), 0)
        self.assertEqual(len(layout.targets), len(draw()[1].targets))

    def test_a_toast_with_values_is_formatted(self):
        values_canvas, _ = draw(toast=Toast('toast.zoneOn', (('n', 3),)))
        other_canvas, _ = draw(toast=Toast('toast.zoneOn', (('n', 4),)))
        self.assertNotEqual(region_bytes(values_canvas, HINT_TEXT_AREA), region_bytes(other_canvas, HINT_TEXT_AREA))


PASSPHRASE = KeyboardPurpose.WIFI_PASSPHRASE
EYE = Action(ActionKind.KEY_SHOW_TEXT)
COUNTER = Rect(400, 44, 70, 16)


def draw_passphrase(text='Heslo12345ab', is_text_shown=False, **options):
    return draw(text, purpose=PASSPHRASE, is_text_shown=is_text_shown, wifi_ssid='Home-5G', **options)


@needs_pillow_and_fonts
class PassphraseTests(unittest.TestCase):
    def test_every_purpose_has_a_hint_key(self):
        self.assertEqual(set(keyboard.HINT_KEYS), set(KeyboardPurpose))

    def test_a_hidden_passphrase_shows_one_dot_per_character(self):
        for length in (0, 1, 12):
            with self.subTest(length=length):
                shown = keyboard.field_text(Keyboard(PASSPHRASE, 'a' * length, is_text_shown=False))
                self.assertEqual(shown, keyboard.HIDDEN_CHARACTER * length)

    def test_a_shown_passphrase_and_other_purposes_show_the_text(self):
        self.assertEqual(keyboard.field_text(Keyboard(PASSPHRASE, 'abc', is_text_shown=True)), 'abc')
        self.assertEqual(keyboard.field_text(Keyboard(KeyboardPurpose.ZONE_NAME, 'abc', is_text_shown=False)), 'abc')

    def test_hidden_and_shown_look_different_but_the_same_length_hides_the_text(self):
        hidden, _ = draw_passphrase('Heslo12345ab')
        other, _ = draw_passphrase('Zzzzz99999yy')
        shown, _ = draw_passphrase('Heslo12345ab', is_text_shown=True)
        self.assertEqual(region_bytes(hidden, FIELD), region_bytes(other, FIELD))
        self.assertNotEqual(region_bytes(hidden, FIELD), region_bytes(shown, FIELD))

    def test_a_long_hidden_passphrase_keeps_the_caret_before_the_eye(self):
        canvas, layout = draw_passphrase('x' * MAX_PASSPHRASE_LENGTH)
        eye = target_for(layout, EYE).rect
        row = FIELD.y + FIELD.height // 2
        caret = [x for x in range(FIELD.x + 4, eye.x) if canvas.image.getpixel((x, row)) == theme.OK]
        self.assertEqual(len(caret), theme.KEYBOARD_CARET_WIDTH)

    def test_the_eye_is_there_for_a_passphrase_only_and_inside_the_field(self):
        _, passphrase = draw_passphrase()
        eye = target_for(passphrase, EYE).rect
        self.assertEqual((eye.width, eye.height), (40, 34))
        self.assertEqual(eye.intersection(FIELD), eye)
        for purpose in KeyboardPurpose:
            if purpose not in SECRET_PURPOSES:
                with self.subTest(purpose=purpose):
                    self.assertNotIn(EYE, [target.action for target in draw(purpose=purpose)[1].targets])

    def test_the_eye_does_not_overlap_any_other_target(self):
        _, layout = draw_passphrase()
        eye = target_for(layout, EYE).rect
        for target in layout.targets:
            if target.action != EYE:
                self.assertIsNone(target.rect.intersection(eye), target.action)

    def test_the_eye_is_ok_coloured_when_the_text_is_shown_and_dim_when_hidden(self):
        def eye_pixels(is_text_shown):
            canvas, layout = draw_passphrase(is_text_shown=is_text_shown)
            inside_border = target_for(layout, EYE).rect.inset(4, 4)  # the field's own OK border is blue too
            return pixel_count(canvas, inside_border, lambda pixel: pixel[2] > 200 and pixel[0] < 100)

        self.assertGreater(eye_pixels(True), 0)
        self.assertEqual(eye_pixels(False), 0)

    def test_a_pressed_eye_is_lighter(self):
        plain, layout = draw_passphrase()
        pressed, _ = draw_passphrase(pressed=EYE)
        eye = target_for(layout, EYE).rect
        self.assertNotEqual(region_bytes(plain, eye), region_bytes(pressed, eye))

    def test_the_hint_names_the_network(self):
        home, _ = draw_passphrase()
        cafe, _ = draw(
            'Heslo12345ab', purpose=PASSPHRASE, is_text_shown=False, wifi_ssid='Cafe')
        self.assertNotEqual(region_bytes(home, HINT_TEXT_AREA), region_bytes(cafe, HINT_TEXT_AREA))

    def test_the_passphrase_counter_counts_to_63_and_warns_at_it(self):
        below, _ = draw_passphrase('x' * (MAX_PASSPHRASE_LENGTH - 1))
        at_limit, _ = draw_passphrase('x' * MAX_PASSPHRASE_LENGTH)
        beyond_name_limit, _ = draw_passphrase('x' * MAX_KEYBOARD_TEXT_LENGTH)
        self.assertEqual(pixel_count(below, COUNTER, is_warm), 0)
        self.assertGreater(pixel_count(at_limit, COUNTER, is_warm), 0)
        self.assertEqual(pixel_count(beyond_name_limit, COUNTER, is_warm), 0)  # 32 is not a limit for a passphrase

    def test_the_text_limit_depends_on_the_purpose(self):
        self.assertEqual(keyboard.text_limit(PASSPHRASE), 63)
        self.assertEqual(keyboard.text_limit(KeyboardPurpose.ZONE_NAME), MAX_KEYBOARD_TEXT_LENGTH)

    def test_the_other_targets_do_not_move(self):
        _, passphrase = draw_passphrase()
        _, plain = draw()
        self.assertEqual([target for target in passphrase.targets if target.action != EYE], list(plain.targets))


@needs_pillow_and_fonts
class WholeFrameTests(unittest.TestCase):
    def test_nothing_of_the_screen_below_is_left_and_the_rail_is_gone(self):
        canvas = Canvas(font_directory=FONT_DIRECTORY)
        canvas.fill((255, 0, 0))
        ui = UiState(keyboard=Keyboard(KeyboardPurpose.ZONE_NAME))
        keyboard.draw(canvas, DATA, ui, TRANSLATORS['en'])
        self.assertEqual(pixel_count(canvas, SCREEN, lambda pixel: pixel == (255, 0, 0)), 0)
        self.assertEqual(canvas.image.getpixel((0, 0)), theme.SURFACE)


if __name__ == '__main__':
    unittest.main()
