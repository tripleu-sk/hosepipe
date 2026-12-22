"""The simulator page must keep to the documented contract in docs/simulator.md (no server runs here)."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parents[2]
PAGE = (REPOSITORY / 'service/hosepipe/simulator/page.html').read_text(encoding='utf-8')
DOCUMENTED_ENDPOINTS = {'/api/state', '/api/log', '/api/wifi', '/api/helper', '/api/action', '/display.png',
                        '/display/next'}
NOT_USED_BY_THE_PAGE = {'/display.png', '/api/helper'}  # for scripts: the smoke test and a person with curl


def documented_actions() -> set[str]:
    docs = (REPOSITORY / 'docs/simulator.md').read_text(encoding='utf-8')
    return set(re.findall(r'^\| `([a-z_]+)` \|', docs, flags=re.MULTILINE))


class SimulatorPageTest(unittest.TestCase):
    def test_references_no_external_url(self):
        # The SVG namespace is an identifier for createElementNS, not a resource that is loaded.
        self.assertNotRegex(PAGE.replace("'http://www.w3.org/2000/svg'", ''), r'https?://')
        self.assertNotRegex(PAGE, r'''(src|href)\s*=\s*["']?//''')
        self.assertNotRegex(PAGE, r'@import|url\(')

    def test_requests_only_documented_endpoints(self):
        used = set(re.findall(r'''['"`](/(?:api/[a-z_]+|display\.png|display/next))''', PAGE))
        self.assertTrue(used, 'no endpoint found in the page')
        self.assertLessEqual(used, DOCUMENTED_ENDPOINTS)
        # /display.png stays documented for scripts; the page itself gets its frames from /display/next.
        self.assertEqual(used, DOCUMENTED_ENDPOINTS - NOT_USED_BY_THE_PAGE)

    def test_every_fetch_goes_through_the_timeout_helper(self):
        self.assertEqual(len(re.findall(r'\bfetch\(', PAGE)), 1)

    def test_sends_only_documented_actions(self):
        documented = documented_actions()
        self.assertGreaterEqual(len(documented), 16, 'action table not parsed from docs/simulator.md')
        sent = set(re.findall(r"sendAction\(\s*'([a-z_]+)'", PAGE))
        self.assertTrue(sent, 'no action found in the page')
        self.assertLessEqual(sent, documented)
        self.assertIn('save_settings', sent)

    def test_the_display_image_is_a_touch_panel(self):
        self.assertIn('touch', documented_actions())
        self.assertRegex(PAGE, r"action: 'touch'")
        image_tag = re.search(r'<img id="display-image"[^>]*>', PAGE).group(0)
        self.assertIn('draggable="false"', image_tag)
        self.assertRegex(PAGE, r'#display-image \{[^}]*touch-action: none')
        for event_name in ('pointerdown', 'pointermove', 'pointerup', 'pointercancel'):
            self.assertIn(f"addEventListener('{event_name}'", PAGE)
        self.assertIn('setPointerCapture', PAGE)
        self.assertIn('Click or drag on the display: it is the touch panel.', PAGE)

    def test_the_display_is_pushed_by_a_long_poll_and_never_polled(self):
        self.assertRegex(PAGE, r'const DISPLAY_WAIT_TIMEOUT_MS = 35000;')
        self.assertRegex(PAGE, r'const DISPLAY_RETRY_MS = 1000;')
        self.assertIn('/display/next', PAGE)
        self.assertIn("reply.blob()", PAGE)
        self.assertIn('URL.createObjectURL', PAGE)
        self.assertIn('URL.revokeObjectURL', PAGE)
        self.assertIn('X-Frame-Token', PAGE)
        self.assertNotIn('/display.png?', PAGE)
        self.assertNotIn('new Image()', PAGE)
        self.assertNotRegex(PAGE, r'DISPLAY_POLL|DISPLAY_BURST|refreshDisplay')

    def test_the_device_has_five_labelled_keys_that_send_the_key_action(self):
        self.assertIn('key', documented_actions())
        self.assertRegex(PAGE, r"action: 'key'")
        for name in ('help', 'zones', 'settings', 'back', 'home'):
            self.assertRegex(PAGE, rf"\b{name}: \{{label: '[A-Za-z]+', path: 'M[^']+'\}}")
        self.assertIn("setAttribute('aria-label'", PAGE)
        self.assertIn('button.title', PAGE)
        self.assertIn('createElementNS', PAGE)
        self.assertIn('The five keys beside the screen are the device\'s touch keys.', PAGE)

    def test_the_key_icons_are_the_displays_icon_paths(self):
        icons = (REPOSITORY / 'service/hosepipe/display/icons.py').read_text(encoding='utf-8')
        for page_name, icon_name in (('help', 'help'), ('zones', 'zones'), ('settings', 'settings'),
                                     ('back', 'undo'), ('home', 'home')):
            path = re.search(rf"^    '{icon_name}': (\(?(?:'[^']*'\s*)+\)?),$", icons, re.MULTILINE).group(1)
            icon_path = ''.join(re.findall(r"'([^']*)'", path))
            self.assertIn(f"{page_name}: {{label:", PAGE)
            self.assertIn(f"path: '{icon_path}'", PAGE)

    def test_the_device_is_scaled_to_the_card_and_the_pointer_mapping_follows_the_scale(self):
        self.assertIn('new ResizeObserver(fitDevice)', PAGE)
        self.assertIn('box.width / image.offsetWidth', PAGE)
        self.assertRegex(PAGE, r'\.card-wide \{ grid-column: span 2; \}')

    def test_the_display_shows_the_frame_in_exactly_480_by_272_css_pixels(self):
        rule = re.search(r'#display-image \{[^}]*\}', PAGE).group(0)
        self.assertIn('box-sizing: content-box', rule)  # else the 2 px border shrinks the content to 476 x 268
        self.assertIn('width: 480px', rule)
        self.assertIn('height: 272px', rule)

    def test_the_pointer_mapping_is_a_pure_function_of_the_border_and_the_content_size(self):
        self.assertIn('function displayPixelAt(offsetX, offsetY, borderLeft, borderTop, width, height)', PAGE)
        self.assertIn('image.clientLeft, image.clientTop, image.clientWidth, image.clientHeight', PAGE)

    @unittest.skipUnless(shutil.which('node'), 'node is not installed')
    def test_the_first_and_the_last_content_pixel_map_to_the_corners_of_the_frame(self):
        clamp = re.search(r'function clamp\([^\n]*\n', PAGE).group(0)
        mapping = re.search(r'function displayPixelAt.*?\n\}\n', PAGE, re.DOTALL).group(0)
        script = (f'const DISPLAY_WIDTH = 480, DISPLAY_HEIGHT = 272;\n{clamp}{mapping}'
                  'const pixel = (x, y) => displayPixelAt(x, y, 2, 2, 480, 272);\n'
                  'console.log(JSON.stringify([pixel(2, 2), pixel(481.9, 273.9), pixel(0, 0), pixel(483, 275)]));')
        result = subprocess.run(['node', '-e', script], capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(result.stdout),
                         [{'x': 0, 'y': 0}, {'x': 479, 'y': 271}, {'x': 0, 'y': 0}, {'x': 479, 'y': 271}])

    def test_a_hidden_tab_stops_asking_for_frames_and_polls_and_resumes_when_shown(self):
        self.assertIn("document.visibilityState === 'hidden'", PAGE)
        self.assertIn("document.addEventListener('visibilitychange', onVisibilityChange)", PAGE)
        self.assertRegex(PAGE, r'if \(display\.request\) display\.request\.abort\(\)')  # the request in flight
        self.assertRegex(PAGE, r'async function pollState\(\) \{\s*if \(view\.stateBusy \|\| pageIsHidden\(\)\) return;')
        self.assertRegex(PAGE, r'async function pollLog\(\) \{\s*if \(view\.logBusy \|\| pageIsHidden\(\)\) return;')
        watcher = re.search(r'async function watchDisplay\(\) \{.*?\n\}\n', PAGE, re.DOTALL).group(0)
        self.assertLess(watcher.index('pageIsHidden()'), watcher.index('fetchNextFrame('))
        self.assertEqual(len(re.findall(r'\bfetch\(', PAGE)), 1)

    def test_the_wifi_card_lists_the_air_with_passphrases_and_pauses_while_hidden(self):
        self.assertIn('Wi-Fi (pretend)', PAGE)
        self.assertRegex(PAGE, r'async function pollWifi\(\) \{\s*if \(view\.wifiBusy \|\| pageIsHidden\(\)\) return;')
        self.assertIn('passphrase: ${network.passphrase}', PAGE)
        self.assertIn('pollWifi();\n}', PAGE)  # caught up at once when the tab is shown again
        self.assertEqual(len(re.findall(r'\bfetch\(', PAGE)), 1)

    def test_never_builds_html_from_server_text(self):
        # The only innerHTML is the constant icon markup.
        self.assertEqual(len(re.findall(r'innerHTML', PAGE)), 1)
        self.assertNotIn('window.confirm', PAGE)
        self.assertNotIn('confirm(', PAGE.replace('confirmDelete(', ''))


if __name__ == '__main__':
    unittest.main()
