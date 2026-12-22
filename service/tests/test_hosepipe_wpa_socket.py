import os
import shutil
import socket
import tempfile
import threading
import unittest

from hosepipe import wpa_socket
from hosepipe.wifi_control import WifiControl
from hosepipe.wpa_socket import (ScanEntry, StoredNetwork, WpaError, WpaSocket, WpaUnavailableError, decode_ssid,
                                 parse_networks, parse_scan_results, parse_signal_poll, parse_status, psk_hex, ssid_hex)

WAIT_SECONDS = 5.0


class KeyDerivationTest(unittest.TestCase):
    def test_the_known_vector(self):
        self.assertEqual(psk_hex('password', 'IEEE'), 'f42c6fc52df0ebef9ebb4b90b38a5f902e83fe1b135a70e23aed762e9710a12e')

    def test_a_quote_in_the_passphrase_stays_out_of_the_text(self):
        self.assertRegex(psk_hex('pass"word\\1', 'x'), r'^[0-9a-f]{64}$')

    def test_the_ssid_is_hex_of_its_utf8_bytes(self):
        self.assertEqual(ssid_hex('a"b\n\U0001F4F6'), (b'a"b\n' + '\U0001F4F6'.encode()).hex())


class ParserTest(unittest.TestCase):
    def test_status(self):
        text = 'bssid=aa:bb\nfreq=2412\nssid=Home\nid=0\nwpa_state=COMPLETED\nip_address=192.168.1.20\nnoise\n'
        self.assertEqual(parse_status(text), {'bssid': 'aa:bb', 'freq': '2412', 'ssid': 'Home', 'id': '0',
                                              'wpa_state': 'COMPLETED', 'ip_address': '192.168.1.20'})
        self.assertEqual(parse_status(''), {})
        self.assertEqual(parse_status('wpa_state=SCANNING\n'), {'wpa_state': 'SCANNING'})

    def test_ssid_escapes(self):
        self.assertEqual(decode_ssid('Caf\\xc3\\xa9'), 'Café')
        self.assertEqual(decode_ssid('say \\"hi\\" \\\\ \\n'), 'say "hi" \\ \n')
        self.assertEqual(decode_ssid('Café'), 'Café')
        self.assertEqual(decode_ssid('trailing\\'), 'trailing\\')
        self.assertEqual(decode_ssid('\\xZZ'), '\\xZZ')
        self.assertIsNone(decode_ssid('bad\\xff'))

    def test_scan_results(self):
        text = ('bssid / frequency / signal level / flags / ssid\n'
                'aa:aa\t2412\t-40\t[WPA2-PSK-CCMP][ESS]\tHome\n'
                'bb:bb\t2437\t-70\t[ESS]\tOpen Cafe\n'
                'cc:cc\t2462\t-55\t[WPA-PSK][WPS]\tCaf\\xc3\\xa9\n'
                'dd:dd\t2412\t-60\t[RSN-SAE-CCMP]\t\n'
                'ee:ee\t2412\t-61\t[WEP]\tOld\n'
                'ff:ff\t2412\tweak\t[ESS]\tBroken\n'
                'short\tline\n'
                'gg:gg\t2412\t-62\t[ESS]\t\\xff\\xfe\n')
        self.assertEqual(parse_scan_results(text), [
            ScanEntry('Home', -40, True), ScanEntry('Open Cafe', -70, False), ScanEntry('Café', -55, True),
            ScanEntry('', -60, True), ScanEntry('Old', -61, True)])

    def test_empty_scan_results(self):
        self.assertEqual(parse_scan_results(''), [])
        self.assertEqual(parse_scan_results('bssid / frequency / signal level / flags / ssid\n'), [])

    def test_networks(self):
        text = ('network id / ssid / bssid / flags\n0\tHome\tany\t[CURRENT]\n1\tOld\tany\t[DISABLED]\n'
                '2\tCaf\\xc3\\xa9\tany\t\n3\tshort\nx\ty\tz\tw\n')
        self.assertEqual(parse_networks(text), [StoredNetwork('0', 'Home', True), StoredNetwork('1', 'Old', False),
                                                StoredNetwork('2', 'Café', False)])
        self.assertEqual(parse_networks(''), [])

    def test_a_network_with_empty_flags_is_listed_wherever_its_row_stands(self):
        header = 'network id / ssid / bssid / flags\n'
        only = header + '0\tSpare\tany\t\n'
        last = header + '0\tHome\tany\t[CURRENT]\n1\tSpare\tany\t\n'
        middle = header + '0\tHome\tany\t[CURRENT]\n1\tSpare\tany\t\n2\tOld\tany\t[DISABLED]\n'
        self.assertEqual(parse_networks(only), [StoredNetwork('0', 'Spare', False)])
        self.assertEqual(parse_networks(last), [StoredNetwork('0', 'Home', True), StoredNetwork('1', 'Spare', False)])
        self.assertEqual([network.ssid for network in parse_networks(middle)], ['Home', 'Spare', 'Old'])

    def test_a_row_with_three_columns_has_empty_flags(self):
        text = 'network id / ssid / bssid / flags\n0\tSpare\tany\n'
        self.assertEqual(parse_networks(text), [StoredNetwork('0', 'Spare', False)])

    def test_disabled_flags_do_not_make_a_network_current(self):
        text = ('network id / ssid / bssid / flags\n0\tA\tany\t[DISABLED]\n1\tB\tany\t[TEMP-DISABLED]\n'
                '2\tC\tany\t[CURRENT]\n')
        self.assertEqual([network.current for network in parse_networks(text)], [False, False, True])

    def test_a_hidden_network_in_the_last_scan_row_is_kept(self):
        text = ('bssid / frequency / signal level / flags / ssid\n'
                'aa:aa\t2412\t-40\t[WPA2-PSK-CCMP]\tHome\n'
                'dd:dd\t2412\t-60\t[RSN-SAE-CCMP]\t\n')
        self.assertEqual(parse_scan_results(text), [ScanEntry('Home', -40, True), ScanEntry('', -60, True)])

    def test_status_values_keep_equals_signs_and_trailing_spaces(self):
        self.assertEqual(parse_status('ssid=a=b \nwpa_state=COMPLETED\n'), {'ssid': 'a=b ', 'wpa_state': 'COMPLETED'})

    def test_signal_poll(self):
        self.assertEqual(parse_signal_poll('RSSI=-58\nLINKSPEED=72\n'), -58)
        self.assertIsNone(parse_signal_poll('FAIL'))
        self.assertIsNone(parse_signal_poll('RSSI=high\n'))


class FakeSupplicant:
    """A datagram server at the control path; answers every command through `answer`."""

    def __init__(self, path, answer):
        self.path, self.answer, self.received, self.senders = path, answer, [], []
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.server.bind(path)
        self.server.settimeout(0.2)
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        while not self.stop.is_set():
            try:
                data, sender = self.server.recvfrom(4096)
            except TimeoutError:
                continue
            self.received.append(data.decode())
            self.senders.append(sender)
            reply = self.answer(data.decode())
            if reply is not None:
                self.server.sendto(reply.encode(), sender)

    def close(self):
        self.stop.set()
        self.thread.join(WAIT_SECONDS)
        self.server.close()


STORED_BEHIND_ITS_FLAGS = ('network id / ssid / bssid / flags\n'
                           '0\tOld\tany\t[CURRENT]\n2\tHome\tany\t[DISABLED]\n1\tSpare\tany\t\n')


class WifiControlOverTheSocketTest(unittest.TestCase):
    """WifiControl against a real datagram socket, so the replies reach it exactly as the supplicant sends them."""

    def setUp(self):
        self.directory = tempfile.mkdtemp(prefix='hp')
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.control_path = os.path.join(self.directory, 'wlan0')
        self.own_directory = os.path.join(self.directory, 'own')
        os.mkdir(self.own_directory)

    def wifi(self, replies):
        def answer(command):
            return replies.get(command.split(' ', 1)[0], 'OK\n')

        fake = FakeSupplicant(self.control_path, answer)
        self.addCleanup(fake.close)
        wpa = WpaSocket(self.control_path, self.own_directory)
        return WifiControl(wpa, lambda seconds: None, lambda: 0.0), fake

    def test_forget_removes_a_stored_network_that_is_not_current(self):
        wifi, fake = self.wifi({'LIST_NETWORKS': STORED_BEHIND_ITS_FLAGS})
        wifi.forget()
        self.assertEqual(fake.received, ['LIST_NETWORKS', 'REMOVE_NETWORK 0', 'REMOVE_NETWORK 2',
                                         'REMOVE_NETWORK 1', 'SAVE_CONFIG'])

    def test_a_successful_connect_removes_both_old_networks(self):
        status = 'wpa_state=COMPLETED\nssid=Fresh\nid=3\nip_address=10.0.0.2\n'
        listed = ('network id / ssid / bssid / flags\n0\tOld\tany\t[CURRENT]\n3\tFresh\tany\t[CURRENT]\n'
                  '1\tSpare\tany\t\n')
        wifi, fake = self.wifi({'LIST_NETWORKS': listed, 'ADD_NETWORK': '3\n', 'STATUS': status,
                                'SCAN_RESULTS': 'bssid / frequency / signal level / flags / ssid\n'})
        wifi.connect('Fresh', None)
        self.assertIn('REMOVE_NETWORK 0', fake.received)
        self.assertIn('REMOVE_NETWORK 1', fake.received)
        self.assertNotIn('REMOVE_NETWORK 3', fake.received)


class WpaSocketTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp(prefix='hp')  # short: Unix socket paths are limited to ~100 bytes
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.control_path = os.path.join(self.directory, 'wlan0')
        self.own_directory = os.path.join(self.directory, 'own')
        os.mkdir(self.own_directory)

    def supplicant(self, answer):
        fake = FakeSupplicant(self.control_path, answer)
        self.addCleanup(fake.close)
        return fake

    def test_a_request_gets_its_reply_and_leaves_no_socket_file_behind(self):
        fake = self.supplicant(lambda command: 'wpa_state=COMPLETED\n' if command == 'STATUS' else 'FAIL')
        wpa = WpaSocket(self.control_path, self.own_directory)
        self.assertEqual(wpa.request('STATUS'), 'wpa_state=COMPLETED')
        self.assertEqual(fake.received, ['STATUS'])
        self.assertEqual(os.listdir(self.own_directory), [])
        self.assertTrue(os.path.basename(fake.senders[0]).startswith(f'wpa-{os.getpid()}-'))

    def test_a_trailing_tab_of_the_last_row_survives_the_request(self):
        self.supplicant(lambda command: 'network id / ssid / bssid / flags\n0\tSpare\tany\t\n')
        reply = WpaSocket(self.control_path, self.own_directory).request('LIST_NETWORKS')
        self.assertEqual(reply, 'network id / ssid / bssid / flags\n0\tSpare\tany\t')

    def test_an_ssid_ending_in_spaces_survives_the_request(self):
        self.supplicant(lambda command: 'bssid=aa\nssid=Home  \n')
        reply = WpaSocket(self.control_path, self.own_directory).request('STATUS')
        self.assertEqual(parse_status(reply)['ssid'], 'Home  ')

    def test_every_request_uses_a_fresh_client_socket(self):
        fake = self.supplicant(lambda command: 'OK')
        wpa = WpaSocket(self.control_path, self.own_directory)
        wpa.request('A')
        wpa.request('B')
        self.assertNotEqual(fake.senders[0], fake.senders[1])

    def test_a_reply_longer_than_a_status_line_is_read_whole(self):
        self.supplicant(lambda command: 'x' * 1500)
        self.assertEqual(len(WpaSocket(self.control_path, self.own_directory).request('SCAN_RESULTS')), 1500)

    def test_no_control_socket_means_unavailable(self):
        with self.assertRaises(WpaUnavailableError):
            WpaSocket(self.control_path, self.own_directory).request('STATUS')
        self.assertEqual(os.listdir(self.own_directory), [])

    def test_a_stale_socket_file_means_unavailable(self):
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        stale.bind(self.control_path)
        stale.close()  # the file stays, nobody listens
        with self.assertRaises(WpaUnavailableError):
            WpaSocket(self.control_path, self.own_directory).request('STATUS')

    def test_no_answer_is_a_timeout_error_that_leaves_nothing_behind(self):
        self.supplicant(lambda command: None)
        with self.assertRaises(WpaError) as caught:
            WpaSocket(self.control_path, self.own_directory, timeout_seconds=0.2).request('STATUS')
        self.assertNotIsInstance(caught.exception, WpaUnavailableError)
        self.assertEqual(os.listdir(self.own_directory), [])

    def test_an_unusable_own_directory_is_an_error(self):
        self.supplicant(lambda command: 'OK')
        with self.assertRaises(WpaError):
            WpaSocket(self.control_path, os.path.join(self.directory, 'missing')).request('STATUS')

    def test_a_refused_command_raises_without_its_arguments(self):
        self.supplicant(lambda command: 'FAIL')
        wpa = WpaSocket(self.control_path, self.own_directory)
        with self.assertRaises(WpaError) as caught:
            wpa.request_ok('SET_NETWORK 0 psk ' + 'ab' * 32)
        self.assertIn('SET_NETWORK', str(caught.exception))
        self.assertNotIn('abab', str(caught.exception))

    def test_ok_passes(self):
        self.supplicant(lambda command: 'OK\n')
        WpaSocket(self.control_path, self.own_directory).request_ok('SAVE_CONFIG')


if __name__ == '__main__':
    unittest.main()
