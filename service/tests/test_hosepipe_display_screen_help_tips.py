import os
import unittest
from datetime import datetime, timezone

try:
    from PIL import Image
except ImportError:  # the development Python without Pillow: skip cleanly
    Image = None

from hosepipe.display.ui import SETUP_SCREENS, DeviceData, Screen, UiState
from hosepipe.i18n import Translator, load_catalogs

if Image is not None:
    from hosepipe.display import chrome, theme
    from hosepipe.display.canvas import DEFAULT_FONT_DIRECTORY, Canvas
    from hosepipe.display.screens import help_tips
    from hosepipe.display.text_layout import wrap_words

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

NOW = datetime(2026, 12, 10, 13, 5, tzinfo=timezone.utc)
CATALOGS = load_catalogs()
LANGUAGES = ('en', 'sk', 'cs')
# Every screen the Help key can be pressed on once the setup is done (the setup pages double as Settings pages).
SCREENS_WITH_HELP = tuple(screen for screen in Screen if screen not in (Screen.HELP, Screen.SETUP_DONE))


def data_of(language='en'):
    return DeviceData(reachable=True, now=NOW, language=language, time_zone='Europe/Bratislava', setup_done=True)


def help_over(screen):
    return UiState(screen=Screen.HELP, back_stack=(Screen.HOME, screen))


@unittest.skipIf(Image is None, 'Pillow is missing')
class TopicTest(unittest.TestCase):
    def test_every_screen_with_the_help_key_has_tips(self):
        self.assertEqual(set(help_tips.TIP_ICONS), set(SCREENS_WITH_HELP))

    def test_the_topic_is_the_screen_under_help(self):
        self.assertIs(help_tips.topic(help_over(Screen.CLOCK)), Screen.CLOCK)

    def test_help_without_a_screen_under_it_is_about_home(self):
        self.assertIs(help_tips.topic(UiState(screen=Screen.HELP)), Screen.HOME)

    def test_the_rail_keeps_the_item_of_the_screen_the_tips_are_about(self):
        self.assertIs(chrome.rail_item_shown(help_over(Screen.ZONE)), Screen.ZONES)
        self.assertIs(chrome.rail_item_shown(help_over(Screen.WIFI)), Screen.SETTINGS)


@unittest.skipIf(Image is None, 'Pillow is missing')
class TextsTest(unittest.TestCase):
    def test_every_tip_and_name_is_translated_in_every_language(self):
        for language in LANGUAGES:
            for screen, icons in help_tips.TIP_ICONS.items():
                keys = [f'help.{screen.value}.name'] + [f'help.{screen.value}.{n}' for n in range(1, len(icons) + 1)]
                for key in keys + ['help.footer']:
                    with self.subTest(language=language, key=key):
                        self.assertIn(key, CATALOGS[language])

    def test_no_tip_is_left_without_an_icon(self):
        for screen, icons in help_tips.TIP_ICONS.items():
            with self.subTest(screen=screen):
                self.assertNotIn(f'help.{screen.value}.{len(icons) + 1}', CATALOGS['en'])

    @needs_pillow_and_fonts
    def test_every_tip_fits_its_card_without_being_cut(self):
        canvas = Canvas(font_directory=FONT_DIRECTORY)
        content = chrome.CONTENT_BOX
        width = (content.right - help_tips.CARD_PADDING_X
                 - (content.x + help_tips.CARD_PADDING_X + help_tips.ICON_SIZE + help_tips.ICON_GAP))
        for language in LANGUAGES:
            translator = Translator(CATALOGS, language)
            for screen, icons in help_tips.TIP_ICONS.items():
                for number in range(1, len(icons) + 1):
                    text = translator.text(f'help.{screen.value}.{number}')
                    with self.subTest(language=language, text=text):
                        lines = wrap_words(canvas, text, theme.FONT_BODY, width, help_tips.TIP_MAX_LINES)
                        self.assertEqual(' '.join(lines), text)


@needs_pillow_and_fonts
class DrawTest(unittest.TestCase):
    def test_draws_every_topic_with_only_the_back_target(self):
        for screen in SCREENS_WITH_HELP:
            with self.subTest(screen=screen):
                canvas = Canvas(font_directory=FONT_DIRECTORY)
                layout = help_tips.draw(canvas, data_of('sk'), help_over(screen), Translator(CATALOGS, 'sk'))
                actions = {target.action.kind.value for target in layout.targets}
                self.assertEqual(actions - {'open_top_screen'}, {'back'})


if __name__ == '__main__':
    unittest.main()
