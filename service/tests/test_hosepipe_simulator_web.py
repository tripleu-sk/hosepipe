import http.client
import json
import os
import socket
import struct
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone

from hosepipe.api_client import ApiUnavailableError
from hosepipe.contract import Program, Zone
from hosepipe.simulator.board_state import BoardState, write_board_state
from hosepipe.simulator.device_control import DeviceControlError
from hosepipe.simulator.display_capture import DisplayUnavailableError, RawFrame
from hosepipe.simulator.frame_watch import FrameWatcher, TooManyWatchersError, frame_token
from hosepipe.simulator.touch_panel import TouchPanelError, VirtualTouchPanel, lazy_writer
from hosepipe.simulator.fake_wifi import FakeSupplicant
from hosepipe.simulator.web import build_server, open_touch_device_at_start, read_fake_wifi
from hosepipe.system_client import SystemHelperUnavailableError
from hosepipe.wpa_socket import WpaUnavailableError, psk_hex

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
PNG = b'\x89PNG fake'


class FakeApi:
    def __init__(self):
        self.calls = []
        self.failure = None

    def _read(self, result):
        if self.failure is not None:
            raise self.failure
        return result

    def status(self):
        return self._read({'running': False})

    def zones(self):
        return self._read([Zone(id=1, used=True, name='Lawn', photo=None)])

    def programs(self):
        return self._read([Program(id=2, name='Morning', enabled=True, start_minute=360, weekdays=frozenset({0}),
                                   zone_minutes=((1, 5),))])

    def settings(self):
        return self._read({'language': 'en'})

    def stop(self):
        self.calls.append('stop')
        if self.failure is not None:
            raise self.failure


class FakeDevice:
    def __init__(self):
        self.calls = []
        self.journal_failure = None

    def unit_state(self, unit):
        return 'active'

    def network_time_active(self):
        return True

    def network_up(self):
        return True

    def journal(self):
        if self.journal_failure is not None:
            raise self.journal_failure
        return 'line 1\nline 2\n'

    def power_cut(self):
        self.calls.append('power_cut')


class WebTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.board_file = os.path.join(self.directory.name, 'board.json')
        self.page_file = os.path.join(self.directory.name, 'page.html')
        with open(self.page_file, 'w', encoding='utf-8') as file:
            file.write('<html>page</html>')
        self.api, self.device = FakeApi(), FakeDevice()
        self.display = lambda: PNG
        self.touch_events = []
        self.touch_device_failure = None
        self.panel = VirtualTouchPanel(lazy_writer(self.open_touch_device))
        self.frames = FrameWatcher(lambda: self.read_raw_frame(), lambda frame: b'bmp of ' + frame.pixels,
                                   time.sleep, time.monotonic, poll_seconds=0.005, max_wait_seconds=0.2)
        self.wifi_reply = {'available': True, 'networks': []}
        self.helper_failure = None
        self.server = build_server(('127.0.0.1', 0), self.api, self.device, self.panel, self.board_file,
                                   self.page_file, lambda: self.display(), self.frames, lambda: self.wifi_reply,
                                   self.read_helper, now=lambda: NOW)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def read_helper(self):
        if self.helper_failure is not None:
            raise self.helper_failure
        return {'wifi': {'connected': False}, 'clock': {'synchronised': False}}

    def read_raw_frame(self):
        return RawFrame(b'frame one', None)

    def open_touch_device(self):
        if self.touch_device_failure is not None:
            raise self.touch_device_failure
        return self.touch_events.extend

    def request(self, method, path, body=None, headers=None, host='localhost:1234'):
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        self.addCleanup(connection.close)
        connection.putrequest(method, path, skip_host=True)
        if host is not None:
            connection.putheader('Host', host)
        for name, value in (headers or {}).items():
            connection.putheader(name, value)
        connection.endheaders(body)
        response = connection.getresponse()
        return response, response.read()

    def post(self, body, headers=None, host='localhost:1234'):
        payload = body if isinstance(body, bytes) else json.dumps(body).encode()
        sent = {'Content-Type': 'application/json', 'Content-Length': str(len(payload))}
        sent.update(headers or {})
        return self.request('POST', '/api/action', payload, sent, host)

    def test_deeply_nested_body_is_refused_as_bad_json(self):
        response, _ = self.post(b'[' * 30000)
        self.assertEqual(response.status, 400)

    def test_state_does_not_wait_for_a_request_that_holds_the_daemon(self):
        context = self.server.context
        with context.api_lock:
            response, body = self.request('GET', '/api/state')
        daemon = json.loads(body)['daemon']
        self.assertEqual((response.status, daemon['reachable'], daemon['status']), (200, False, None))
        self.assertIn('still waiting', daemon['error'])
        # The lock is free again: the next poll reaches the daemon.
        self.assertTrue(json.loads(self.request('GET', '/api/state')[1])['daemon']['reachable'])

    def test_page_is_served_without_caching(self):
        response, body = self.request('GET', '/')
        self.assertEqual((response.status, body), (200, b'<html>page</html>'))
        self.assertEqual(response.getheader('Content-Type'), 'text/html; charset=utf-8')
        self.assertEqual(response.getheader('Cache-Control'), 'no-store')

    def test_missing_page_is_a_json_500(self):
        os.remove(self.page_file)
        response, body = self.request('GET', '/')
        self.assertEqual(response.status, 500)
        self.assertFalse(json.loads(body)['ok'])

    def test_state_happy_path(self):
        write_board_state(self.board_file, BoardState(True, 1 << 13))
        response, body = self.request('GET', '/api/state')
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader('Cache-Control'), 'no-store')
        self.assertEqual(json.loads(body), {
            'board': {'available': True, 'outputs_enabled': True, 'latched': 8192, 'energised_bits': [13],
                      'energised_zones': [3], 'energised_unwired_bits': []},
            'daemon': {'reachable': True, 'error': None, 'status': {'running': False},
                       'zones': [{'id': 1, 'used': True, 'name': 'Lawn', 'photo': None}],
                       'programs': [{'id': 2, 'name': 'Morning', 'enabled': True, 'start_minute': 360,
                                     'weekdays': [0], 'zones': [{'zone': 1, 'minutes': 5}],
                                     'rules': {'skip_rain_mm': 5.0, 'skip_forecast_mm': 5.0,
                                               'skip_below_celsius': 3.0, 'scale_dose': True}}],
                       'settings': {'language': 'en'}},
            'units': {'hosepipe-valved': 'active', 'hosepipe-irrigationd': 'active', 'hosepipe-display': 'active',
                      'hosepipe-system': 'active', 'hosepipe-fake-wifi': 'active'},
            'clock': {'now': '2026-12-10T12:00:00+00:00', 'synchronised_by_network': True},
            'network': {'up': True},
        })

    def test_state_without_board_file(self):
        state = json.loads(self.request('GET', '/api/state')[1])
        self.assertEqual(state['board'], {'available': False, 'outputs_enabled': False, 'latched': 0,
                                          'energised_bits': [], 'energised_zones': [],
                                          'energised_unwired_bits': []})

    def test_state_with_unreadable_board_file(self):
        with open(self.board_file, 'w') as file:
            file.write('not json')
        self.assertFalse(json.loads(self.request('GET', '/api/state')[1])['board']['available'])

    def test_state_when_the_daemon_is_unreachable(self):
        self.api.failure = ApiUnavailableError('cannot connect\nto the socket')
        state = json.loads(self.request('GET', '/api/state')[1])
        self.assertEqual(state['daemon'], {'reachable': False, 'error': 'cannot connect to the socket',
                                           'status': None, 'zones': None, 'programs': None, 'settings': None})
        self.assertEqual(state['units']['hosepipe-valved'], 'active')

    def test_wifi_is_what_the_reader_returns(self):
        self.wifi_reply = {'available': True, 'connected_ssid': 'Garden', 'networks': [{'ssid': 'Garden'}]}
        response, body = self.request('GET', '/api/wifi')
        self.assertEqual((response.status, json.loads(body)), (200, self.wifi_reply))
        self.assertEqual(response.getheader('Cache-Control'), 'no-store')

    def test_helper_is_what_the_system_helper_answered(self):
        response, body = self.request('GET', '/api/helper')
        self.assertEqual((response.status, json.loads(body)),
                         (200, {'wifi': {'connected': False}, 'clock': {'synchronised': False}}))

    def test_helper_that_does_not_answer_is_a_503(self):
        self.helper_failure = SystemHelperUnavailableError('connection to the system helper was lost')
        response, body = self.request('GET', '/api/helper')
        self.assertEqual((response.status, json.loads(body)),
                         (503, {'ok': False, 'error': 'connection to the system helper was lost'}))

    def test_wifi_and_helper_are_read_only(self):
        for path in ('/api/wifi', '/api/helper'):
            self.assertEqual(self.request('DELETE', path)[0].status, 405)
            self.assertEqual(self.request('POST', path, b'{}', {'Content-Length': '2'})[0].status, 405)

    def test_log_is_plain_text(self):
        response, body = self.request('GET', '/api/log')
        self.assertEqual((response.status, body), (200, b'line 1\nline 2\n'))
        self.assertEqual(response.getheader('Content-Type'), 'text/plain; charset=utf-8')

    def test_log_failure_is_a_500(self):
        self.device.journal_failure = DeviceControlError('journalctl failed')
        response, body = self.request('GET', '/api/log')
        self.assertEqual((response.status, json.loads(body)['error']), (500, 'journalctl failed'))

    def test_display_png(self):
        response, body = self.request('GET', '/display.png')
        self.assertEqual((response.status, body, response.getheader('Content-Type')), (200, PNG, 'image/png'))
        # The page shows a frame it has just loaded off screen: the browser may reuse it instead of asking again.
        self.assertEqual(response.getheader('Cache-Control'), 'private, max-age=30')

    def test_missing_display_is_a_503(self):
        def missing():
            raise DisplayUnavailableError('no framebuffer')
        self.display = missing
        response, body = self.request('GET', '/display.png')
        self.assertEqual((response.status, json.loads(body)), (503, {'ok': False, 'error': 'no framebuffer'}))

    def test_next_frame_without_a_token_is_the_current_frame_with_its_token(self):
        response, body = self.request('GET', '/display/next')
        token = frame_token(RawFrame(b'frame one', None))
        self.assertEqual((response.status, body, response.getheader('Content-Type')), (200, b'bmp of frame one', 'image/bmp'))
        self.assertEqual(response.getheader('X-Frame-Token'), token)
        self.assertEqual(response.getheader('Cache-Control'), 'no-store')

    def test_next_frame_with_an_unknown_token_is_the_current_frame(self):
        response, body = self.request('GET', '/display/next?after=stale')
        self.assertEqual((response.status, body), (200, b'bmp of frame one'))

    def test_next_frame_with_the_current_token_waits_then_is_204_with_the_same_token(self):
        token = frame_token(RawFrame(b'frame one', None))
        response, body = self.request('GET', f'/display/next?after={token}')
        self.assertEqual((response.status, body, response.getheader('X-Frame-Token')), (204, b'', token))

    def test_next_frame_answers_when_the_frame_changes(self):
        token = frame_token(RawFrame(b'frame one', None))
        reads = []

        def frame_that_changes_on_the_second_look():
            reads.append(1)
            return RawFrame(b'frame two' if len(reads) > 1 else b'frame one', None)
        self.read_raw_frame = frame_that_changes_on_the_second_look
        response, body = self.request('GET', f'/display/next?after={token}')
        self.assertEqual((response.status, body), (200, b'bmp of frame two'))
        self.assertEqual(response.getheader('X-Frame-Token'), frame_token(RawFrame(b'frame two', None)))

    def test_next_frame_without_a_framebuffer_is_a_503(self):
        def missing():
            raise DisplayUnavailableError('no framebuffer')
        self.read_raw_frame = missing
        response, body = self.request('GET', '/display/next')
        self.assertEqual((response.status, json.loads(body)), (503, {'ok': False, 'error': 'no framebuffer'}))

    def test_next_frame_over_the_waiter_cap_is_a_503_with_a_one_line_error(self):
        def refuse(token):
            raise TooManyWatchersError('full')
        self.frames.wait_for_other_frame = refuse
        response, body = self.request('GET', '/display/next')
        self.assertEqual((response.status, json.loads(body)),
                         (503, {'ok': False, 'error': 'too many pages are watching the display'}))

    def test_a_page_that_leaves_during_the_wait_is_dropped_quietly_and_frees_its_slot(self):
        token = frame_token(RawFrame(b'frame one', None))
        with self.assertLogs('hosepipe.simulator.web', 'DEBUG') as logged:
            with socket.create_connection(('127.0.0.1', self.port)) as client:
                client.sendall(f'GET /display/next?after={token} HTTP/1.1\r\nHost: localhost:1234\r\n\r\n'.encode())
                # Linger 0 closes with a reset: the server's next write fails as it does for a closed tab.
                client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
            deadline = time.monotonic() + 5
            while not logged.records and time.monotonic() < deadline:
                time.sleep(0.01)
        self.assertEqual([(record.levelname, record.exc_info) for record in logged.records], [('DEBUG', None)])
        self.assertEqual(self.frames._waiter_count, 0)

    def test_unknown_path_and_wrong_method(self):
        self.assertEqual(self.request('GET', '/nothing')[0].status, 404)
        self.assertEqual(self.request('GET', '/api/action')[0].status, 405)
        self.assertEqual(self.request('POST', '/api/state', b'{}', {'Content-Length': '2'})[0].status, 405)
        self.assertEqual(self.request('DELETE', '/api/state')[0].status, 405)

    def test_query_string_is_ignored(self):
        self.assertEqual(self.request('GET', '/api/log?x=1')[0].status, 200)

    def test_host_rule(self):
        for host in ('evil.example', 'localhost.evil.example', 'evil.example:80', 'localhost:80:90', None):
            self.assertEqual(self.request('GET', '/api/state', host=host)[0].status, 403, host)
        for host in ('localhost', 'localhost:1234', '127.0.0.1:8080', '[::1]:8080', '[::1]'):
            self.assertEqual(self.request('GET', '/api/state', host=host)[0].status, 200, host)

    def test_action_succeeds(self):
        response, body = self.post({'action': 'stop'})
        self.assertEqual((response.status, json.loads(body)), (200, {'ok': True}))
        self.assertEqual(self.api.calls, ['stop'])

    def test_content_type_may_carry_parameters(self):
        response, _ = self.post({'action': 'stop'}, {'Content-Type': 'application/json; charset=utf-8'})
        self.assertEqual(response.status, 200)

    def test_wrong_content_type_is_refused(self):
        for content_type in ('text/plain', 'application/x-www-form-urlencoded'):
            self.assertEqual(self.post({'action': 'stop'}, {'Content-Type': content_type})[0].status, 403)
        self.assertEqual(self.api.calls, [])

    def test_origin_rule(self):
        same = self.post({'action': 'stop'}, {'Origin': 'http://localhost:1234'})
        self.assertEqual(same[0].status, 200)
        for origin in ('http://evil.example', 'http://localhost:9999', 'https://localhost:1234', 'null'):
            self.assertEqual(self.post({'action': 'stop'}, {'Origin': origin})[0].status, 403, origin)
        self.assertEqual(self.api.calls, ['stop'])

    def test_foreign_host_cannot_act(self):
        self.assertEqual(self.post({'action': 'stop'}, host='evil.example')[0].status, 403)
        self.assertEqual(self.api.calls, [])

    def test_body_that_is_not_a_json_object_is_a_400(self):
        for body in (b'[1]', b'"stop"', b'not json', b'\xff\xfe', b''):
            self.assertEqual(self.post(body)[0].status, 400, body)

    def test_content_length_problems_are_a_400(self):
        for length in ('abc', '-1', ''):
            response, _ = self.request('POST', '/api/action', b'{}',
                                       {'Content-Type': 'application/json', 'Content-Length': length})
            self.assertEqual(response.status, 400, length)
        response, _ = self.request('POST', '/api/action', None, {'Content-Type': 'application/json'})
        self.assertEqual(response.status, 400)

    def test_oversized_body_is_a_413_without_reading_it(self):
        response, _ = self.request('POST', '/api/action', None,
                                   {'Content-Type': 'application/json', 'Content-Length': '65537'})
        self.assertEqual(response.status, 413)
        padding = ' ' * (65536 - len('{"action": "stop"}'))
        self.assertEqual(self.post(b'{"action": "stop"}' + padding.encode())[0].status, 200)

    def test_action_errors_map_to_their_status(self):
        response, body = self.post({'action': 'start_zone', 'zone': 99, 'minutes': 5})
        self.assertEqual((response.status, json.loads(body)['ok']), (400, False))
        self.api.failure = ApiUnavailableError('daemon down')
        response, body = self.post({'action': 'stop'})
        self.assertEqual((response.status, json.loads(body)), (503, {'ok': False, 'error': 'daemon down'}))

    def test_device_action_runs_on_the_device(self):
        self.assertEqual(self.post({'action': 'power_cut'})[0].status, 200)
        self.assertEqual(self.device.calls, ['power_cut'])

    def test_touch_action_reaches_the_virtual_panel(self):
        response, body = self.post({'action': 'touch', 'phase': 'down', 'x': 10, 'y': 20})
        self.assertEqual((response.status, json.loads(body)), (200, {'ok': True}))
        self.assertTrue(self.touch_events)
        self.assertEqual(self.post({'action': 'touch', 'phase': 'up', 'x': 0, 'y': 0})[0].status, 200)

    def test_touch_does_not_wait_for_a_request_that_holds_the_daemon(self):
        started = time.monotonic()
        with self.server.context.api_lock:
            response, _ = self.post({'action': 'touch', 'phase': 'down', 'x': 10, 'y': 20})
            key_response, _ = self.post({'action': 'key', 'key': 'back'})
        self.assertEqual((response.status, key_response.status), (200, 200))
        self.assertLess(time.monotonic() - started, 2)

    def test_daemon_actions_still_wait_for_the_daemon_lock_not_the_panel_lock(self):
        with self.server.context.panel_lock:
            self.assertEqual(self.post({'action': 'stop'})[0].status, 200)

    def test_two_panel_actions_are_serialised(self):
        panel_lock = self.server.context.panel_lock
        answers = []
        with panel_lock:
            thread = threading.Thread(target=lambda: answers.append(
                self.post({'action': 'touch', 'phase': 'down', 'x': 10, 'y': 20})[0].status), daemon=True)
            thread.start()
            thread.join(0.2)
            self.assertTrue(thread.is_alive())  # it waits for the lock held here
            self.assertEqual(self.touch_events, [])
        thread.join(5)
        self.assertEqual(answers, [200])
        self.assertTrue(self.touch_events)

    def test_touch_without_a_finger_down_is_a_400(self):
        response, body = self.post({'action': 'touch', 'phase': 'move', 'x': 10, 'y': 20})
        self.assertEqual((response.status, json.loads(body)['ok']), (400, False))

    def test_missing_touch_device_is_a_500_and_the_next_touch_tries_again(self):
        self.touch_device_failure = TouchPanelError('cannot open /dev/uinput (is the uinput module loaded?)')
        response, body = self.post({'action': 'touch', 'phase': 'down', 'x': 10, 'y': 20})
        self.assertEqual((response.status, json.loads(body)['ok']), (500, False))
        self.assertIn('uinput', json.loads(body)['error'])
        # The rest of the server is unaffected, and the module may have been loaded since.
        self.assertEqual(self.post({'action': 'stop'})[0].status, 200)
        self.touch_device_failure = None
        self.assertEqual(self.post({'action': 'touch', 'phase': 'down', 'x': 10, 'y': 20})[0].status, 200)


class OpenTouchDeviceAtStartTest(unittest.TestCase):
    def test_the_device_is_opened_before_any_touch(self):
        opened = []
        open_touch_device_at_start(lazy_writer(lambda: opened.append(1) or (lambda events: None)))
        self.assertEqual(opened, [1])

    def test_a_missing_uinput_logs_one_warning_and_the_first_touch_retries(self):
        attempts = []

        def open_writer():
            attempts.append(1)
            if len(attempts) == 1:
                raise TouchPanelError('no uinput')
            return lambda events: None
        writer = lazy_writer(open_writer)
        with self.assertLogs('hosepipe.simulator.web', 'WARNING') as logged:
            open_touch_device_at_start(writer)
        self.assertEqual(len(logged.records), 1)
        writer([])
        self.assertEqual(len(attempts), 2)


class WpaOfFakeSupplicant:
    def __init__(self, supplicant, failure=None):
        self.supplicant = supplicant
        self.failure = failure

    def request(self, command):
        if self.failure is not None:
            raise self.failure
        return self.supplicant.handle(command, 0.0).strip()


class ReadFakeWifiTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.supplicant = FakeSupplicant(os.path.join(self.directory.name, 'state.json'), lambda: 0.0)

    def test_not_connected_lists_the_air_with_the_passphrases(self):
        wifi = read_fake_wifi(WpaOfFakeSupplicant(self.supplicant))
        self.assertEqual((wifi['available'], wifi['connected_ssid']), (True, None))
        garden = wifi['networks'][0]
        self.assertEqual((garden['ssid'], garden['passphrase'], garden['secured']), ('Garden', 'hosepipe1', True))
        self.assertEqual([network['passphrase'] for network in wifi['networks']],
                         ['hosepipe1', 'correct horse', None, None, 'dazdnik88'])

    def test_a_completed_connection_names_its_ssid_decoded(self):
        for command in ('ADD_NETWORK', 'SET_NETWORK 0 ssid ' + 'Ďaleká sieť ☂'.encode().hex(),
                        'SET_NETWORK 0 psk ' + psk_hex('dazdnik88', 'Ďaleká sieť ☂'), 'SELECT_NETWORK 0'):
            self.supplicant.handle(command, 0.0)

        class Later(WpaOfFakeSupplicant):
            def request(self, command):
                return self.supplicant.handle(command, 10.0).strip()

        self.assertEqual(read_fake_wifi(Later(self.supplicant))['connected_ssid'], 'Ďaleká sieť ☂')

    def test_a_supplicant_that_does_not_answer_still_lists_the_air(self):
        wifi = read_fake_wifi(WpaOfFakeSupplicant(self.supplicant, WpaUnavailableError('no socket at the path')))
        self.assertEqual((wifi['available'], wifi['error'], wifi['connected_ssid']),
                         (False, 'no socket at the path', None))
        self.assertEqual(len(wifi['networks']), 5)


if __name__ == '__main__':
    unittest.main()
