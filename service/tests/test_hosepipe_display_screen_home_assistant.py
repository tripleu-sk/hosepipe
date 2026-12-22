import dataclasses
import os
import unittest
from datetime import datetime, timezone

try:
    from PIL import Image
except ImportError:  # the development Python without Pillow: skip cleanly
    Image = None

from hosepipe.display import theme
from hosepipe.display.home_assistant_draft import draft_from
from hosepipe.display.ui import (HOME_ASSISTANT_SCROLL_NAME, Action, ActionKind, DeviceData, Rect, Screen, UiState)
from hosepipe.i18n import Translator, load_catalogs
from hosepipe.mqtt_link import RECOMMENDED_BROKER_URL, LinkState, LinkStatus
from hosepipe.system_protocol import MqttSettings

if Image is not None:
    from hosepipe.display.canvas import DEFAULT_FONT_DIRECTORY, Canvas
    from hosepipe.display.screens import draw_screen, help_tips, home_assistant, settings
    from hosepipe.display.screens.home_assistant_status import REASON_KEYS, status_text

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

NOW = datetime(2026, 12, 14, 13, 5, tzinfo=timezone.utc)
FINGERPRINT = 'ab12cd34' * 8
STORED = MqttSettings(True, True, 'mqtts://homeassistant.local:8883', 'garden', True, True, None)
NOTHING_STORED = MqttSettings(False, False, None, '', False, False, None)
WINDOW = Rect(theme.CONTENT_LEFT, theme.BODY_TOP, theme.CONTENT_WIDTH, theme.CONTENT_BOTTOM - theme.BODY_TOP)
LANGUAGES = ('en', 'sk', 'cs')
TRANSLATORS = {language: Translator(load_catalogs(), language) for language in LANGUAGES}


def link(state, offered=None):
    return LinkStatus(state, 'mqtts://homeassistant.local:8883', offered)


def draw(status=link(LinkState.CONNECTED), stored=STORED, language='en', offset=0, screen=Screen.HOME_ASSISTANT,
         **draft_changes):
    canvas = Canvas(font_directory=FONT_DIRECTORY)
    data = DeviceData(reachable=True, now=NOW, language=language, home_assistant=status)
    draft = None if stored is None else dataclasses.replace(draft_from(stored), **draft_changes)
    ui = UiState(screen=screen, back_stack=(Screen.SETTINGS,), home_assistant_stored=stored, home_assistant=draft,
                 scroll_offsets={HOME_ASSISTANT_SCROLL_NAME: offset})
    return canvas, draw_screen(canvas, data, ui, TRANSLATORS[language])


def actions(layout):
    return [target.action for target in layout.targets]


class StatusTextTest(unittest.TestCase):
    @needs_pillow_and_fonts
    def test_every_state_has_its_text_in_every_language(self):
        expected = {
            LinkState.CONNECTED: 'Connected', LinkState.DISABLED: 'Off', LinkState.NOT_CONFIGURED: 'Not set up',
            LinkState.UNREACHABLE: 'Not connected: unreachable',
            LinkState.LOGIN_REFUSED: 'Not connected: login refused',
            LinkState.CERTIFICATE_INVALID: 'Not connected: certificate not trusted',
            LinkState.CERTIFICATE_UNCONFIRMED: 'Not connected: certificate not confirmed yet',
            LinkState.CERTIFICATE_CHANGED: 'Not connected: certificate changed',
            LinkState.CONFIG_ERROR: 'Not connected: settings error',
            LinkState.CONNECTING: 'Not connected: connecting',
        }
        self.assertEqual(set(expected), set(LinkState))
        for state, text in expected.items():
            self.assertEqual(status_text(link(state), TRANSLATORS['en']), text)
            for language in ('sk', 'cs'):
                self.assertNotEqual(status_text(link(state), TRANSLATORS[language]), text)

    @needs_pillow_and_fonts
    def test_an_unknown_state_is_a_dash(self):
        self.assertEqual(status_text(None, TRANSLATORS['en']), '–')

    @needs_pillow_and_fonts
    def test_every_reason_has_a_translation_key(self):
        catalogs = load_catalogs()
        for state in LinkState:
            if state in REASON_KEYS:
                for language in LANGUAGES:
                    self.assertIn(REASON_KEYS[state], catalogs[language])


@needs_pillow_and_fonts
class SettingsRowTest(unittest.TestCase):
    def test_the_row_shows_the_short_status_and_opens_the_page(self):
        data = DeviceData(reachable=True, now=NOW, home_assistant=link(LinkState.LOGIN_REFUSED))
        row = next(row for row in settings.link_rows(data, TRANSLATORS['en']) if row.label == 'Home Assistant')
        self.assertEqual((row.value, row.action), ('Not connected: login refused',
                                                   Action(ActionKind.OPEN_SCREEN, Screen.HOME_ASSISTANT)))

    def test_the_row_is_a_dash_while_the_helper_does_not_answer(self):
        rows = settings.link_rows(DeviceData(reachable=True, now=NOW), TRANSLATORS['en'])
        self.assertEqual(next(row.value for row in rows if row.label == 'Home Assistant'), '–')


@needs_pillow_and_fonts
class DrawTest(unittest.TestCase):
    def test_every_state_draws_in_every_language_and_the_targets_stay_inside_the_window(self):
        for language in LANGUAGES:
            for state in LinkState:
                for offset in (0, 10_000):
                    with self.subTest(language=language, state=state, offset=offset):
                        offered = FINGERPRINT if state in (LinkState.CERTIFICATE_UNCONFIRMED,
                                                           LinkState.CERTIFICATE_CHANGED) else None
                        _, layout = draw(link(state, offered), language=language, offset=offset)
                        for target in layout.targets:
                            if target.rect.x >= WINDOW.x:
                                self.assertEqual(target.rect.intersection(WINDOW), target.rect)

    def test_without_a_status_and_settings_it_says_so_and_offers_nothing_to_edit(self):
        _, layout = draw(None, stored=None)
        self.assertEqual([action.kind for action in actions(layout)
                          if action.kind is not ActionKind.OPEN_TOP_SCREEN], [ActionKind.BACK])

    def test_the_page_offers_the_switch_the_three_fields_and_save_in_order(self):
        _, layout = draw()
        wanted = [ActionKind.TOGGLE_HOME_ASSISTANT, ActionKind.EDIT_HOME_ASSISTANT_URL,
                  ActionKind.EDIT_HOME_ASSISTANT_USERNAME, ActionKind.EDIT_HOME_ASSISTANT_PASSWORD]
        shown = [action.kind for action in actions(layout) if action.kind in wanted]
        self.assertEqual(list(dict.fromkeys(shown)), wanted)  # the switch has two targets: its row and the switch

    def test_the_scroll_area_is_the_window_and_the_end_shows_save(self):
        _, layout = draw(offset=10_000)
        (area,) = layout.scroll_areas
        self.assertEqual((area.name, area.rect), (HOME_ASSISTANT_SCROLL_NAME, WINDOW))
        save = next(target for target in layout.targets if target.action == Action(ActionKind.SAVE_HOME_ASSISTANT))
        self.assertEqual(save.rect.bottom, WINDOW.bottom)

    def test_the_pin_switch_shows_for_a_tls_address_only(self):
        pin = ActionKind.TOGGLE_PIN_CERTIFICATE
        _, tls = draw(offset=10_000)
        _, plain = draw(offset=10_000, broker_url='mqtt://192.168.1.5:1883')
        _, empty = draw(offset=10_000, broker_url='')
        self.assertIn(pin, [action.kind for action in actions(tls)])
        self.assertNotIn(pin, [action.kind for action in actions(plain)])
        self.assertNotIn(pin, [action.kind for action in actions(empty)])

    def test_an_empty_address_shows_the_recommended_one_dimmed(self):
        def colours_of_address_row(broker_url):
            canvas, layout = draw(stored=NOTHING_STORED, broker_url=broker_url)
            row = next(t.rect for t in layout.targets if t.action.kind is ActionKind.EDIT_HOME_ASSISTANT_URL)
            return {pixel[:3] for pixel in canvas.image.crop((row.x, row.y, row.right, row.bottom)).getdata()}

        self.assertIn(theme.PLACEHOLDER, colours_of_address_row(''))
        self.assertNotIn(theme.PLACEHOLDER, colours_of_address_row(RECOMMENDED_BROKER_URL))

    def test_the_password_is_dots_never_the_text(self):
        for password, stored_password, expected in ((None, True, 'dots'), (None, False, 'none'),
                                                    ('typed', False, 'dots'), ('', True, 'none')):
            with self.subTest(password=password, stored=stored_password):
                stored = dataclasses.replace(STORED, has_password=stored_password)
                text = home_assistant._password_value(
                    dataclasses.replace(draft_from(stored), password=password),
                    UiState(home_assistant_stored=stored), TRANSLATORS['en'])
                self.assertEqual(text, home_assistant.PASSWORD_MASK if expected == 'dots' else 'not set')
                self.assertNotIn('typed', text)

    def test_a_password_that_is_set_and_one_that_is_not_look_different(self):
        with_password, _ = draw()
        without, _ = draw(stored=dataclasses.replace(STORED, has_password=False))
        self.assertNotEqual(with_password.image.tobytes(), without.image.tobytes())


@needs_pillow_and_fonts
class CertificateCardTest(unittest.TestCase):
    TRUST = Action(ActionKind.TRUST_CERTIFICATE, FINGERPRINT)

    def test_an_offered_certificate_gets_the_fingerprint_and_a_trust_button(self):
        for state in (LinkState.CERTIFICATE_UNCONFIRMED, LinkState.CERTIFICATE_CHANGED):
            with self.subTest(state):
                _, layout = draw(link(state, FINGERPRINT))
                self.assertIn(self.TRUST, actions(layout))

    def test_no_trust_button_without_an_offer_or_in_other_states(self):
        for status in (link(LinkState.CERTIFICATE_UNCONFIRMED), link(LinkState.CONNECTED),
                       link(LinkState.CERTIFICATE_INVALID, FINGERPRINT), None):
            with self.subTest(status=status):
                _, layout = draw(status)
                self.assertNotIn(ActionKind.TRUST_CERTIFICATE, [action.kind for action in actions(layout)])

    def test_an_offer_for_another_broker_than_the_stored_one_is_not_shown(self):
        status = LinkStatus(LinkState.CERTIFICATE_UNCONFIRMED, 'mqtts://old-broker.local:8883', FINGERPRINT)
        _, layout = draw(status)
        self.assertNotIn(ActionKind.TRUST_CERTIFICATE, [action.kind for action in actions(layout)])

    def test_the_trust_button_is_the_first_thing_under_the_status(self):
        _, layout = draw(link(LinkState.CERTIFICATE_UNCONFIRMED, FINGERPRINT))
        page = [target for target in layout.targets if target.rect.x >= WINDOW.x and target.rect.y >= WINDOW.y]
        self.assertEqual(page[0].action, self.TRUST)

    def test_a_changed_certificate_shows_the_warning_and_a_new_one_does_not(self):
        changed, changed_layout = draw(link(LinkState.CERTIFICATE_CHANGED, FINGERPRINT))
        new, new_layout = draw(link(LinkState.CERTIFICATE_UNCONFIRMED, FINGERPRINT))
        card_height_changed = next(t.rect.y for t in changed_layout.targets if t.action == self.TRUST)
        card_height_new = next(t.rect.y for t in new_layout.targets if t.action == self.TRUST)
        self.assertGreater(card_height_changed, card_height_new)

    def test_the_card_does_not_paint_over_the_button(self):
        for language in LANGUAGES:
            with self.subTest(language=language):
                canvas, layout = draw(link(LinkState.CERTIFICATE_CHANGED, FINGERPRINT), language=language)
                button = next(t.rect for t in layout.targets if t.action == self.TRUST)
                centre = canvas.image.getpixel((button.x + 3, button.y + button.height // 2))
                self.assertEqual(centre[:3], theme.OK)


@needs_pillow_and_fonts
class HelpAndFrameTest(unittest.TestCase):
    def test_back_is_offered(self):
        _, layout = draw()
        self.assertIn(Action(ActionKind.BACK), actions(layout))

    def test_the_help_screen_has_three_tips_for_it_in_every_language(self):
        catalogs = load_catalogs()
        tips = help_tips.TIP_ICONS[Screen.HOME_ASSISTANT]
        for language in LANGUAGES:
            for number in range(1, len(tips) + 1):
                self.assertIn(f'help.home_assistant.{number}', catalogs[language])
            self.assertIn('help.home_assistant.name', catalogs[language])
        self.assertGreaterEqual(len(tips), 2)

    def test_the_help_screen_draws_over_this_page(self):
        canvas = Canvas(font_directory=FONT_DIRECTORY)
        ui = UiState(screen=Screen.HELP, back_stack=(Screen.HOME_ASSISTANT,))
        for language in LANGUAGES:
            draw_screen(canvas, DeviceData(reachable=True, now=NOW, language=language), ui, TRANSLATORS[language])


if __name__ == '__main__':
    unittest.main()
