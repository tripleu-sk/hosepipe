import logging
import unittest

from hosepipe import wifi_control
from hosepipe.system_protocol import ErrorKind
from hosepipe.wifi_control import WifiControl, WifiError, build_networks
from hosepipe.wpa_socket import ScanEntry, WpaError, WpaUnavailableError, command_name, psk_hex

PASSPHRASE = 'S3cret "pass" \\ phrase'
SSID = 'Home'
SCAN_HEADER = 'bssid / frequency / signal level / flags / ssid\n'
SCAN_WITH_HOME = SCAN_HEADER + 'aa:aa\t2412\t-40\t[WPA2-PSK-CCMP]\tHome\n'
NETWORKS_HEADER = 'network id / ssid / bssid / flags\n'
ONE_OLD_NETWORK = NETWORKS_HEADER + '0\tOld\tany\t[CURRENT]\n'
TWO_NETWORKS_AFTER_ADD = NETWORKS_HEADER + '0\tOld\tany\t[DISABLED]\n1\tHome\tany\t[CURRENT]\n'
CONNECTED = 'wpa_state=COMPLETED\nssid=Home\nid=1\nip_address=192.168.1.20\n'
NO_NETWORKS = NETWORKS_HEADER


class FakeClock:
    def __init__(self):
        self.now = 100.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FakeWpa:
    """Records every command; answers from `replies` (a string, or a list used one by one, the last repeated).
    A command whose first words are in `failing` raises WpaError; in `refused`, answers FAIL."""

    def __init__(self, replies=None, failing=(), refused=()):
        self.commands = []
        self.replies = {'ADD_NETWORK': '1', 'LIST_NETWORKS': ONE_OLD_NETWORK, 'SCAN_RESULTS': SCAN_WITH_HOME,
                        'STATUS': [CONNECTED], 'SCAN': 'OK', 'SIGNAL_POLL': 'RSSI=-58\n'}
        self.replies.update(replies or {})
        self.failing, self.refused = tuple(failing), tuple(refused)

    def request(self, command):
        self.commands.append(command)
        if command.startswith(self.failing):
            raise WpaError(f'{command_name(command)}: broken')
        if command.startswith(self.refused):
            return 'FAIL'
        reply = self.replies.get(command_name(command), 'OK')
        if isinstance(reply, list):
            return reply.pop(0) if len(reply) > 1 else reply[0]
        return reply

    def request_ok(self, command):
        if self.request(command) != 'OK':
            raise WpaError(f'{command_name(command)} was refused')

    def names(self):
        return [command_name(command) for command in self.commands]


def escaped(ssid):
    """An SSID the way wpa_supplicant prints it: everything but plain printable ASCII as \\xNN."""
    plain = set(range(0x20, 0x7F)) - {ord('"'), ord('\\')}
    return ''.join(chr(byte) if byte in plain else f'\\x{byte:02x}' for byte in ssid.encode())


def control(wpa):
    clock = FakeClock()
    return WifiControl(wpa, clock.sleep, clock.monotonic), clock


class CaptureLogs(unittest.TestCase):
    def setUp(self):
        self.records = []
        handler = logging.Handler()
        handler.emit = self.records.append
        root = logging.getLogger()
        self.addCleanup(setattr, root, 'level', root.level)
        self.addCleanup(root.removeHandler, handler)
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)

    def assert_no_secret_anywhere(self, wpa, *texts):
        everything = ' '.join([record.getMessage() for record in self.records] + [str(text) for text in texts]
                              + [repr(record.exc_info) for record in self.records])
        self.assertNotIn(PASSPHRASE, everything)
        self.assertNotIn(PASSPHRASE, ' '.join(wpa.commands))


class ConnectSuccessTest(CaptureLogs):
    def test_the_exact_command_sequence_and_the_old_network_goes_last(self):
        wpa = FakeWpa(replies={'LIST_NETWORKS': [ONE_OLD_NETWORK, ONE_OLD_NETWORK, TWO_NETWORKS_AFTER_ADD]})
        wifi, _ = control(wpa)
        wifi.connect(SSID, PASSPHRASE)
        self.assertEqual(wpa.commands, [
            'SCAN_RESULTS', 'LIST_NETWORKS', 'ADD_NETWORK',
            f'SET_NETWORK 1 ssid {SSID.encode().hex()}', f'SET_NETWORK 1 psk {psk_hex(PASSPHRASE, SSID)}',
            'SELECT_NETWORK 1', 'STATUS',
            'ENABLE_NETWORK 1', 'SAVE_CONFIG', 'LIST_NETWORKS', 'REMOVE_NETWORK 0', 'SAVE_CONFIG'])
        self.assert_no_secret_anywhere(wpa)

    def test_an_open_network_uses_key_mgmt_none_and_no_psk(self):
        wpa = FakeWpa(replies={'LIST_NETWORKS': NO_NETWORKS})
        control(wpa)[0].connect(SSID, None)
        self.assertIn('SET_NETWORK 1 key_mgmt NONE', wpa.commands)
        self.assertFalse([command for command in wpa.commands if ' psk ' in command])

    def test_waits_for_the_address_not_only_the_association(self):
        associated = 'wpa_state=COMPLETED\nssid=Home\nid=1\n'
        wpa = FakeWpa(replies={'STATUS': ['wpa_state=ASSOCIATING\n', associated, CONNECTED]})
        wifi, clock = control(wpa)
        wifi.connect(SSID, PASSPHRASE)
        self.assertEqual(wpa.names().count('STATUS'), 3)
        self.assertEqual(clock.now, 101.0)  # two pauses of 0.5 s

    def test_the_old_network_with_the_same_ssid_is_not_taken_for_the_new_one(self):
        old_still_connected = 'wpa_state=COMPLETED\nssid=Home\nid=0\nip_address=192.168.1.20\n'
        wpa = FakeWpa(replies={'STATUS': [old_still_connected, CONNECTED]})
        control(wpa)[0].connect(SSID, PASSPHRASE)
        self.assertEqual(wpa.names().count('STATUS'), 2)

    def test_ssids_with_quotes_newlines_and_emoji_go_out_as_hex(self):
        for ssid in ('say "hi"', 'two\\nlines', 'wifi \U0001F4F6', 'a\nb'):
            with self.subTest(ssid=ssid):
                status = f'wpa_state=COMPLETED\nssid={escaped(ssid)}\nid=1\nip_address=1.2.3.4\n'
                wpa = FakeWpa(replies={'SCAN_RESULTS': SCAN_HEADER, 'STATUS': status})
                control(wpa)[0].connect(ssid, PASSPHRASE)
                set_ssid = [command for command in wpa.commands if ' ssid ' in command][0]
                self.assertEqual(set_ssid, f'SET_NETWORK 1 ssid {ssid.encode().hex()}')
                self.assertEqual(len(set_ssid.splitlines()), 1)
                self.assertNotIn('"', set_ssid)


class ConnectFailureTest(CaptureLogs):
    def failed_attempt(self, wpa, passphrase=PASSPHRASE):
        wifi, clock = control(wpa)
        with self.assertRaises(WifiError) as caught:
            wifi.connect(SSID, passphrase)
        return caught.exception, clock

    def assert_rolled_back(self, wpa, has_old=True):
        tail = ['REMOVE_NETWORK 1'] + (['SELECT_NETWORK 0', 'ENABLE_NETWORK 0'] if has_old else [])
        self.assertEqual(wpa.commands[-len(tail):], tail)
        self.assertNotIn('SAVE_CONFIG', wpa.commands)
        self.assertNotIn('REMOVE_NETWORK 0', wpa.commands)

    def test_a_handshake_that_never_completes_is_probably_a_wrong_passphrase(self):
        wpa = FakeWpa(replies={'STATUS': ['wpa_state=ASSOCIATED\n', 'wpa_state=4WAY_HANDSHAKE\n', 'wpa_state=DISCONNECTED\n']})
        error, clock = self.failed_attempt(wpa)
        self.assertEqual(error.kind, ErrorKind.WRONG_PASSPHRASE)
        self.assertIn('probably', str(error))
        self.assertGreaterEqual(clock.now - 100.0, wifi_control.CONNECT_WAIT_SECONDS)
        self.assert_rolled_back(wpa)
        self.assert_no_secret_anywhere(wpa, error)

    def test_repeated_association_failures_are_probably_a_wrong_passphrase(self):
        wpa = FakeWpa(replies={'STATUS': ['wpa_state=ASSOCIATING\n', 'wpa_state=DISCONNECTED\n'] * 2 + ['wpa_state=SCANNING\n']})
        error, _ = self.failed_attempt(wpa)
        self.assertEqual(error.kind, ErrorKind.WRONG_PASSPHRASE)

    def test_one_failed_association_is_only_a_timeout(self):
        wpa = FakeWpa(replies={'STATUS': ['wpa_state=ASSOCIATING\n', 'wpa_state=DISCONNECTED\n', 'wpa_state=SCANNING\n']})
        error, clock = self.failed_attempt(wpa)
        self.assertEqual(error.kind, ErrorKind.TIMEOUT)
        self.assertIn('weak signal', str(error))
        self.assertAlmostEqual(clock.now - 100.0, wifi_control.CONNECT_WAIT_SECONDS, delta=1)
        self.assert_rolled_back(wpa)

    def test_an_open_network_is_never_blamed_on_a_passphrase(self):
        wpa = FakeWpa(replies={'STATUS': 'wpa_state=4WAY_HANDSHAKE\n'})
        error, _ = self.failed_attempt(wpa, passphrase=None)
        self.assertEqual(error.kind, ErrorKind.TIMEOUT)

    def test_an_ssid_missing_from_the_last_scan_is_refused_before_anything_changes(self):
        wpa = FakeWpa(replies={'SCAN_RESULTS': SCAN_HEADER + 'aa:aa\t2412\t-40\t[ESS]\tOther\n'})
        error, _ = self.failed_attempt(wpa)
        self.assertEqual(error.kind, ErrorKind.NOT_FOUND)
        self.assertEqual(wpa.commands, ['SCAN_RESULTS'])

    def test_with_no_scan_results_at_all_the_attempt_is_made(self):
        wpa = FakeWpa(replies={'SCAN_RESULTS': SCAN_HEADER})
        control(wpa)[0].connect(SSID, PASSPHRASE)
        self.assertIn('ADD_NETWORK', wpa.commands)

    def test_without_a_previous_network_only_the_new_one_is_removed(self):
        wpa = FakeWpa(replies={'LIST_NETWORKS': NO_NETWORKS, 'STATUS': 'wpa_state=SCANNING\n'})
        error, _ = self.failed_attempt(wpa)
        self.assertEqual(error.kind, ErrorKind.TIMEOUT)
        self.assert_rolled_back(wpa, has_old=False)

    def test_a_network_that_is_stored_but_not_current_is_not_selected_again(self):
        disabled_only = NETWORKS_HEADER + '0\tOld\tany\t[DISABLED]\n'
        wpa = FakeWpa(replies={'LIST_NETWORKS': disabled_only, 'STATUS': 'wpa_state=SCANNING\n'})
        self.failed_attempt(wpa)
        self.assert_rolled_back(wpa, has_old=False)

    def test_every_step_that_fails_rolls_back_and_reports_the_original_error(self):
        steps = ['SET_NETWORK 1 ssid', 'SET_NETWORK 1 psk', 'SELECT_NETWORK 1', 'STATUS']
        for step in steps:
            for how in ('failing', 'refused'):
                if step == 'STATUS' and how == 'refused':
                    continue  # a FAIL reply to STATUS is just "not connected yet"
                with self.subTest(step=step, how=how):
                    wpa = FakeWpa(**{how: (step,)})
                    wifi, _ = control(wpa)
                    with self.assertRaises(WpaError) as caught:
                        wifi.connect(SSID, PASSPHRASE)
                    self.assertIn(command_name(step), str(caught.exception))
                    self.assert_rolled_back(wpa)
                    self.assert_no_secret_anywhere(wpa, caught.exception)

    def test_add_network_failing_leaves_nothing_to_roll_back(self):
        for replies in ({'ADD_NETWORK': 'FAIL'}, {'ADD_NETWORK': ''}):
            wpa = FakeWpa(replies=replies)
            error, _ = self.failed_attempt(wpa)
            self.assertEqual(error.kind, ErrorKind.FAILED)
            self.assertNotIn('REMOVE_NETWORK 1', wpa.commands)
        wpa = FakeWpa(failing=('ADD_NETWORK',))
        with self.assertRaises(WpaError):
            control(wpa)[0].connect(SSID, PASSPHRASE)
        self.assertEqual(wpa.names().count('REMOVE_NETWORK'), 0)

    def test_a_failing_rollback_step_is_logged_the_others_still_run_and_the_original_error_wins(self):
        for broken in ('REMOVE_NETWORK 1', 'SELECT_NETWORK 0', 'ENABLE_NETWORK 0'):
            with self.subTest(broken=broken):
                self.records.clear()
                wpa = FakeWpa(replies={'STATUS': 'wpa_state=SCANNING\n'}, failing=(broken,))
                error, _ = self.failed_attempt(wpa)
                self.assertEqual(error.kind, ErrorKind.TIMEOUT)
                for step in ('REMOVE_NETWORK 1', 'SELECT_NETWORK 0', 'ENABLE_NETWORK 0'):
                    self.assertIn(step, wpa.commands)
                self.assertTrue([record for record in self.records if record.levelno >= logging.ERROR])
                self.assert_no_secret_anywhere(wpa, error)

    def test_an_exception_half_way_still_rolls_back(self):
        class Interrupted(BaseException):
            pass

        class InterruptingWpa(FakeWpa):
            def request(self, command):
                if command == 'STATUS':
                    raise Interrupted()
                return super().request(command)

        wpa = InterruptingWpa()
        wifi, _ = control(wpa)
        with self.assertRaises(Interrupted):
            wifi.connect(SSID, PASSPHRASE)
        self.assert_rolled_back(wpa)


class ConnectCommitTest(CaptureLogs):
    def test_a_failing_first_save_keeps_the_connection_and_the_old_network(self):
        wpa = FakeWpa(failing=('SAVE_CONFIG',))
        wifi, _ = control(wpa)
        with self.assertRaises(WifiError) as caught:
            wifi.connect(SSID, PASSPHRASE)
        self.assertEqual(caught.exception.kind, ErrorKind.FAILED)
        self.assertIn('will not survive a restart', str(caught.exception))
        self.assertNotIn('REMOVE_NETWORK', wpa.names())
        self.assertNotIn('SELECT_NETWORK 0', wpa.commands)

    def test_a_failing_second_save_is_reported_but_the_connection_stays(self):
        class SecondSaveFails(FakeWpa):
            saves = 0

            def request(self, command):
                if command == 'SAVE_CONFIG':
                    self.saves += 1
                    if self.saves == 2:
                        raise WpaError('SAVE_CONFIG: broken')
                return super().request(command)

        wpa = SecondSaveFails(replies={'LIST_NETWORKS': TWO_NETWORKS_AFTER_ADD})
        with self.assertRaises(WifiError) as caught:
            control(wpa)[0].connect(SSID, PASSPHRASE)
        self.assertEqual(caught.exception.kind, ErrorKind.FAILED)
        self.assertNotIn('REMOVE_NETWORK 1', wpa.commands)

    def test_a_failing_enable_after_the_connection_works_does_not_undo_it(self):
        wpa = FakeWpa(failing=('ENABLE_NETWORK',))
        with self.assertRaises(WpaError):
            control(wpa)[0].connect(SSID, PASSPHRASE)
        self.assertNotIn('REMOVE_NETWORK 1', wpa.commands)

    def test_a_failing_removal_of_an_old_network_is_an_error_after_the_first_save(self):
        wpa = FakeWpa(replies={'LIST_NETWORKS': TWO_NETWORKS_AFTER_ADD}, failing=('REMOVE_NETWORK 0',))
        with self.assertRaises(WpaError):
            control(wpa)[0].connect(SSID, PASSPHRASE)
        self.assertEqual(wpa.names().count('SAVE_CONFIG'), 1)


class StatusTest(unittest.TestCase):
    def test_connected(self):
        status = control(FakeWpa(replies={'STATUS': 'wpa_state=COMPLETED\nssid=Caf\\xc3\\xa9\nip_address=10.0.0.5\n'}))[0].status()
        self.assertEqual((status.connected, status.ssid, status.signal_dbm, status.address), (True, 'Café', -58, '10.0.0.5'))

    def test_connected_without_an_address_yet(self):
        status = control(FakeWpa(replies={'STATUS': 'wpa_state=COMPLETED\nssid=Home\n'}))[0].status()
        self.assertEqual((status.connected, status.address), (True, None))

    def test_not_connected(self):
        for text in ('wpa_state=SCANNING\n', 'wpa_state=DISCONNECTED\nssid=Home\n', '', 'wpa_state=COMPLETED\n'):
            with self.subTest(text=text):
                status = control(FakeWpa(replies={'STATUS': text}))[0].status()
                self.assertEqual((status.connected, status.ssid, status.signal_dbm, status.address), (False, None, None, None))

    def test_a_failing_signal_poll_only_leaves_the_level_out(self):
        status = control(FakeWpa(replies={'STATUS': CONNECTED}, failing=('SIGNAL_POLL',)))[0].status()
        self.assertEqual((status.connected, status.signal_dbm), (True, None))

    def test_a_missing_supplicant_propagates(self):
        class Gone(FakeWpa):
            def request(self, command):
                raise WpaUnavailableError('no')

        with self.assertRaises(WpaUnavailableError):
            control(Gone())[0].status()


class ScanTest(unittest.TestCase):
    def scan_text(self, *lines):
        return SCAN_HEADER + ''.join(f'{bssid}\t2412\t{signal}\t{flags}\t{ssid}\n' for bssid, signal, flags, ssid in lines)

    def test_fresh_results_end_the_wait_early(self):
        old, new = self.scan_text(('a', -80, '[ESS]', 'Old')), self.scan_text(('a', -50, '[WPA2-PSK]', 'Home'))
        wpa = FakeWpa(replies={'SCAN_RESULTS': [old, old, new], 'LIST_NETWORKS': ONE_OLD_NETWORK})
        wifi, clock = control(wpa)
        networks = wifi.scan()
        self.assertEqual([network.ssid for network in networks], ['Home'])
        self.assertEqual(clock.now, 102.0)
        self.assertEqual(wpa.commands[:2], ['SCAN_RESULTS', 'SCAN'])

    def test_unchanged_results_are_returned_after_the_wait(self):
        text = self.scan_text(('a', -50, '[ESS]', 'Home'))
        wifi, clock = control(FakeWpa(replies={'SCAN_RESULTS': text}))
        self.assertEqual(len(wifi.scan()), 1)
        self.assertGreaterEqual(clock.now - 100.0, wifi_control.SCAN_WAIT_SECONDS)

    def test_an_empty_place_is_an_empty_list(self):
        wifi, _ = control(FakeWpa(replies={'SCAN_RESULTS': SCAN_HEADER}))
        self.assertEqual(wifi.scan(), [])

    def test_a_busy_scan_is_waited_for(self):
        new = self.scan_text(('a', -50, '[ESS]', 'Home'))
        wpa = FakeWpa(replies={'SCAN': 'FAIL-BUSY', 'SCAN_RESULTS': [SCAN_HEADER, 'FAIL-BUSY', new]})
        self.assertEqual(len(control(wpa)[0].scan()), 1)

    def test_a_refused_scan_is_an_error(self):
        with self.assertRaises(WifiError) as caught:
            control(FakeWpa(replies={'SCAN': 'FAIL'}))[0].scan()
        self.assertEqual(caught.exception.kind, ErrorKind.FAILED)

    def test_known_networks_are_marked(self):
        text = self.scan_text(('a', -50, '[ESS]', 'Home'), ('b', -60, '[ESS]', 'Old'))
        wifi, _ = control(FakeWpa(replies={'SCAN_RESULTS': text}))
        self.assertEqual({network.ssid: network.known for network in wifi.scan()}, {'Home': False, 'Old': True})


class BuildNetworksTest(unittest.TestCase):
    def test_strongest_first_one_per_ssid_and_hidden_left_out(self):
        entries = [ScanEntry('A', -70, True), ScanEntry('B', -40, False), ScanEntry('A', -50, True), ScanEntry('', -10, True)]
        networks = build_networks(entries, {'B'})
        self.assertEqual([(network.ssid, network.signal_dbm, network.known) for network in networks],
                         [('B', -40, True), ('A', -50, False)])

    def test_names_with_control_or_direction_characters_are_left_out(self):
        bad = ['a\x01b', 'a\x7fb', 'a\u202eb', 'a\u2066b', 'a\u2069b', 'a\u200eb', 'a\u200fb', 'a\u202ab']
        entries = [ScanEntry(ssid, -40, True) for ssid in bad] + [ScanEntry('Café 5G', -60, True)]
        self.assertEqual([network.ssid for network in build_networks(entries, set())], ['Café 5G'])

    def test_at_most_thirty(self):
        entries = [ScanEntry(f'n{number}', -number - 1, True) for number in range(45)]
        networks = build_networks(entries, set())
        self.assertEqual(len(networks), 30)
        self.assertEqual(networks[0].ssid, 'n0')


class ForgetTest(unittest.TestCase):
    def test_removes_everything_and_saves(self):
        wpa = FakeWpa(replies={'LIST_NETWORKS': TWO_NETWORKS_AFTER_ADD})
        control(wpa)[0].forget()
        self.assertEqual(wpa.commands, ['LIST_NETWORKS', 'REMOVE_NETWORK 0', 'REMOVE_NETWORK 1', 'SAVE_CONFIG'])

    def test_nothing_stored_writes_nothing(self):
        # SAVE_CONFIG rewrites the config file on flash: no reason to do it when nothing changed.
        wpa = FakeWpa(replies={'LIST_NETWORKS': NO_NETWORKS})
        control(wpa)[0].forget()
        self.assertEqual(wpa.commands, ['LIST_NETWORKS'])

    def test_a_failing_save_is_reported(self):
        with self.assertRaises(WifiError) as caught:
            control(FakeWpa(failing=('SAVE_CONFIG',)))[0].forget()
        self.assertEqual(caught.exception.kind, ErrorKind.FAILED)

    def test_a_failing_removal_stops_before_saving(self):
        wpa = FakeWpa(failing=('REMOVE_NETWORK',))
        with self.assertRaises(WpaError):
            control(wpa)[0].forget()
        self.assertNotIn('SAVE_CONFIG', wpa.commands)


if __name__ == '__main__':
    unittest.main()
