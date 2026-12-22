import os
import socket
import tempfile
import unittest

from hosepipe.simulator.fake_wifi import AIR, FakeSupplicant, FakeWifiServer
from hosepipe.system_protocol import ErrorKind
from hosepipe.wifi_control import WifiControl, WifiError
from hosepipe.wpa_socket import WpaError, parse_scan_results, parse_status, psk_hex, ssid_hex

GARDEN_PASSPHRASE = 'hosepipe1'
FAR_SSID = 'Ďaleká sieť ☂'
MAX_SOCKET_DIRECTORY_CHARACTERS = 80
EMPTY_LIST = 'network id / ssid / bssid / flags'


class Clock:
    def __init__(self):
        self.now = 1000.0

    def sleep(self, seconds):
        self.now += seconds

    def monotonic(self):
        return self.now


class DirectWpa:
    """What WpaSocket is to the code under test, with the supplicant called directly and the clock injected."""

    def __init__(self, supplicant, clock):
        self._supplicant = supplicant
        self._clock = clock

    def request(self, command):
        return self._supplicant.handle(command, self._clock.now).strip()

    def request_ok(self, command):
        reply = self.request(command)
        if reply != 'OK':
            raise WpaError(f'{command.split(" ", 1)[0]} was refused: {reply[:40]!r}')


class FakeWifiTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.state_path = os.path.join(self.directory.name, 'state.json')
        self.clock = Clock()
        self.supplicant = self.new_supplicant()
        self.control = self.control_for(self.supplicant)

    def new_supplicant(self):
        return FakeSupplicant(self.state_path, self.clock.monotonic)

    def control_for(self, supplicant):
        return WifiControl(DirectWpa(supplicant, self.clock), self.clock.sleep, self.clock.monotonic)

    def ask(self, command):
        return self.supplicant.handle(command, self.clock.now)

    def status_fields(self):
        return parse_status(self.ask('STATUS'))

    def connected_ssid(self):
        status = self.control.status()
        return status.ssid if status.connected else None

    def stored_ssids(self, control=None):
        # The client's own reading of LIST_NETWORKS.
        return [network.ssid for network in (control or self.control)._stored()]

    def let_time_pass(self, seconds):
        self.clock.now += seconds

    def test_ping_and_unknown_commands(self):
        self.assertEqual(self.ask('PING'), 'PONG')
        self.assertEqual(self.ask('FROBNICATE'), 'UNKNOWN COMMAND')
        self.assertEqual(self.ask(''), 'UNKNOWN COMMAND')

    def test_scan_lists_the_five_networks_strongest_first_with_the_secured_flags(self):
        networks = self.control.scan()
        self.assertEqual([network.ssid for network in networks],
                         ['Garden', 'House 5G', 'Cafe open', 'Susedia', FAR_SSID])
        self.assertEqual([network.secured for network in networks], [True, True, False, True, True])
        self.assertTrue(all(network.signal_dbm < 0 for network in networks))
        self.assertEqual([network.known for network in networks], [False] * 5)

    def test_every_scan_changes_the_table_so_the_client_does_not_wait_out_its_deadline(self):
        before = self.clock.now
        self.control.scan()
        self.assertLess(self.clock.now - before, 2.0)

    def test_the_scan_table_escapes_non_ascii_ssid_bytes_and_the_client_reads_them_back(self):
        table = self.ask('SCAN_RESULTS')
        self.assertIn('\\xc4\\x8e', table)  # the capital D with a caron, as wpa_supplicant prints it
        self.assertTrue(table.isascii())
        self.assertIn(FAR_SSID, [entry.ssid for entry in parse_scan_results(table)])

    def test_scan_results_have_a_header_and_five_tab_separated_columns(self):
        lines = self.ask('SCAN_RESULTS').splitlines()
        self.assertTrue(lines[0].startswith('bssid'))
        self.assertTrue(all(len(line.split('\t')) == 5 for line in lines[1:]))

    def test_nothing_is_connected_at_the_start(self):
        self.assertEqual(self.ask('LIST_NETWORKS').splitlines(), [EMPTY_LIST])
        self.assertFalse(self.control.status().connected)

    def test_connect_with_the_right_passphrase_leaves_exactly_one_saved_network(self):
        self.control.connect('Garden', GARDEN_PASSPHRASE)
        status = self.control.status()
        self.assertEqual((status.connected, status.ssid, status.address), (True, 'Garden', '10.0.2.15'))
        self.assertLess(status.signal_dbm, 0)
        self.assertEqual(self.stored_ssids(), ['Garden'])

    def test_the_connection_goes_through_associating_handshake_and_completed_before_the_address(self):
        self.ask('ADD_NETWORK')
        self.ask(f'SET_NETWORK 0 ssid {ssid_hex("Garden")}')
        self.ask(f'SET_NETWORK 0 psk {psk_hex(GARDEN_PASSPHRASE, "Garden")}')
        self.ask('SELECT_NETWORK 0')
        observed = []
        for _ in range(4):
            fields = self.status_fields()
            observed.append((fields['wpa_state'], 'ip_address' in fields))
            self.let_time_pass(1.0)
        self.assertEqual(observed, [('ASSOCIATING', False), ('4WAY_HANDSHAKE', False),
                                    ('COMPLETED', False), ('COMPLETED', True)])

    def test_a_wrong_passphrase_fails_and_the_previous_network_is_back(self):
        self.control.connect('Garden', GARDEN_PASSPHRASE)
        with self.assertRaises(WifiError) as raised:
            self.control.connect('House 5G', 'not the passphrase')
        self.assertEqual(raised.exception.kind, ErrorKind.WRONG_PASSPHRASE)
        self.let_time_pass(5.0)
        self.assertEqual(self.connected_ssid(), 'Garden')
        self.assertEqual(self.stored_ssids(), ['Garden'])

    def test_a_wrong_passphrase_without_a_previous_network_leaves_nothing_stored(self):
        with self.assertRaises(WifiError):
            self.control.connect('Garden', 'wrong passphrase')
        self.assertEqual(self.stored_ssids(), [])
        self.assertFalse(self.control.status().connected)

    def test_the_network_whose_passphrase_nobody_knows_always_fails(self):
        for passphrase in ('hosepipe1', 'correct horse', 'password', '12345678'):
            with self.assertRaises(WifiError):
                self.control.connect('Susedia', passphrase)

    def test_the_open_network_connects_without_a_passphrase(self):
        self.control.connect('Cafe open', None)
        self.assertEqual(self.connected_ssid(), 'Cafe open')

    def test_a_secured_network_is_not_joined_as_if_it_were_open(self):
        with self.assertRaises(WifiError):
            self.control.connect('Garden', None)

    def test_an_ssid_that_is_not_in_the_air_never_completes(self):
        self.ask('ADD_NETWORK')
        self.ask(f'SET_NETWORK 0 ssid {ssid_hex("Nowhere")}')
        self.ask('SET_NETWORK 0 key_mgmt NONE')
        self.ask('SELECT_NETWORK 0')
        for _ in range(30):
            self.assertNotEqual(self.status_fields()['wpa_state'], 'COMPLETED')
            self.let_time_pass(1.0)

    def test_the_diacritics_and_symbol_ssid_round_trips_through_hex_and_the_escaped_table(self):
        self.control.connect(FAR_SSID, 'dazdnik88')
        self.assertEqual(self.connected_ssid(), FAR_SSID)
        self.assertEqual(self.stored_ssids(), [FAR_SSID])
        self.assertTrue(self.ask('LIST_NETWORKS').isascii())

    def test_saved_networks_survive_a_new_supplicant_on_the_same_state_file_and_reconnect(self):
        self.control.connect('Garden', GARDEN_PASSPHRASE)
        control = self.control_for(self.new_supplicant())
        self.let_time_pass(5.0)
        self.assertEqual(control.status().ssid, 'Garden')
        self.assertEqual(self.stored_ssids(control), ['Garden'])

    def test_a_network_that_was_never_saved_is_gone_after_a_restart(self):
        self.ask('ADD_NETWORK')
        self.ask(f'SET_NETWORK 0 ssid {ssid_hex("Garden")}')
        restarted = self.new_supplicant()
        self.assertEqual(restarted.handle('LIST_NETWORKS', self.clock.now).splitlines(), [EMPTY_LIST])

    def test_the_state_file_is_written_atomically_without_leftovers(self):
        self.control.connect('Garden', GARDEN_PASSPHRASE)
        self.assertEqual(os.listdir(self.directory.name), ['state.json'])

    def test_an_unreadable_state_file_starts_clean(self):
        with open(self.state_path, 'w', encoding='utf-8') as file:
            file.write('{not json')
        restarted = self.new_supplicant()
        self.assertEqual(restarted.handle('LIST_NETWORKS', 0.0).splitlines(), [EMPTY_LIST])

    def test_forget_removes_every_stored_network_and_saves(self):
        self.control.connect('Garden', GARDEN_PASSPHRASE)
        self.control.forget()
        self.assertEqual(self.stored_ssids(), [])
        self.assertFalse(self.control.status().connected)
        restarted = self.new_supplicant()
        self.assertEqual(restarted.handle('LIST_NETWORKS', self.clock.now).splitlines(), [EMPTY_LIST])

    def test_set_network_refuses_unknown_fields_ids_and_malformed_values(self):
        self.ask('ADD_NETWORK')
        for command in ('SET_NETWORK 0 mode 1', 'SET_NETWORK 7 ssid 41', 'SET_NETWORK 0 ssid zz',
                        'SET_NETWORK 0 psk abcd', 'SET_NETWORK 0 key_mgmt WPA-PSK', 'SET_NETWORK x ssid 41',
                        'SET_NETWORK 0', 'SELECT_NETWORK 9', 'ENABLE_NETWORK 9', 'DISABLE_NETWORK 9',
                        'REMOVE_NETWORK 9'):
            self.assertEqual(self.ask(command), 'FAIL', command)

    def test_remove_all_and_signal_poll_without_a_connection(self):
        self.ask('ADD_NETWORK')
        self.assertEqual(self.ask('REMOVE_NETWORK all'), 'OK')
        self.assertEqual(self.ask('LIST_NETWORKS').splitlines(), [EMPTY_LIST])
        self.assertEqual(self.ask('SIGNAL_POLL'), 'FAIL')

    def test_reconfigure_reloads_the_saved_networks(self):
        self.control.connect('Garden', GARDEN_PASSPHRASE)
        self.ask('ADD_NETWORK')  # not saved
        self.assertEqual(self.ask('RECONFIGURE'), 'OK')
        self.let_time_pass(5.0)
        self.assertEqual(self.stored_ssids(), ['Garden'])

    def test_the_air_holds_the_five_networks_the_page_lists(self):
        self.assertEqual([network.ssid for network in AIR],
                         ['Garden', 'House 5G', 'Susedia', 'Cafe open', FAR_SSID])
        self.assertEqual([network.passphrase for network in AIR],
                         [GARDEN_PASSPHRASE, 'correct horse', None, None, 'dazdnik88'])


def short_temporary_directory(test):
    # A Unix socket path is limited to about 100 bytes.
    directory = tempfile.TemporaryDirectory()
    if len(directory.name) > MAX_SOCKET_DIRECTORY_CHARACTERS:
        directory.cleanup()
        test.skipTest('the temporary directory is too long for a Unix socket path')
    return directory


class DatagramRoundTripTest(unittest.TestCase):
    def new_server(self, directory):
        control_path = os.path.join(directory, 'wlan0')
        supplicant = FakeSupplicant(os.path.join(directory, 'state.json'), lambda: 0.0)
        server = FakeWifiServer(supplicant, control_path)
        self.addCleanup(server.close)
        return server, control_path

    def test_a_ping_over_a_real_unix_datagram_socket_is_answered_with_pong(self):
        with short_temporary_directory(self) as directory:
            server, control_path = self.new_server(directory)
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as client:
                client.settimeout(2.0)
                client.bind(os.path.join(directory, 'client'))
                client.sendto(b'PING', control_path)
                server.serve_one()
                self.assertEqual(client.recv(4096), b'PONG')

    def test_a_datagram_from_an_unbound_sender_is_dropped_without_stopping_the_server(self):
        with short_temporary_directory(self) as directory:
            server, control_path = self.new_server(directory)
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as client:
                client.sendto(b'PING', control_path)
                server.serve_one()


if __name__ == '__main__':
    unittest.main()
