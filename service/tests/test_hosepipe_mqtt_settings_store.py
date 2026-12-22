import os
import shutil
import stat
import subprocess
import tempfile
import tomllib
import unittest
from types import SimpleNamespace

from hosepipe import mqtt_link
from hosepipe.mqtt_settings_store import MqttSettingsError, MqttSettingsStore

# Two real self-signed certificates (test-broker-one, test-broker-two), committed as fixtures.
FIXTURES = os.path.join(os.path.dirname(__file__), 'fixtures', 'mqtt_settings')
PASSWORD = 'hunter2-secret'


def fixture(name: str) -> str:
    with open(os.path.join(FIXTURES, name), encoding='ascii') as certificate_file:
        return certificate_file.read()


FINGERPRINT_ONE = mqtt_link.pem_fingerprint(fixture('broker-one.crt'))
FINGERPRINT_TWO = mqtt_link.pem_fingerprint(fixture('broker-two.crt'))


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory)
        self.config = os.path.join(self.directory, 'mqtt.toml')
        self.status = os.path.join(self.directory, 'status.json')
        self.offered = os.path.join(self.directory, 'offered.pem')
        self.pinned = os.path.join(self.directory, 'broker-certificate.pem')
        # New files get their directory's group (on the device: hosepipe-mqtt, through set-group-id).
        self.directory_group_id = os.stat(self.directory).st_gid
        self.store = self.make_store(self.directory_group_id)

    def make_store(self, group_id):
        return MqttSettingsStore(self.config, self.status, self.offered, self.pinned, bridge_group_id=group_id)

    def write(self, path, text):
        with open(path, 'w', encoding='utf-8') as target:
            target.write(text)

    def saved(self):
        with open(self.config, 'rb') as config_file:
            return tomllib.load(config_file)

    def save(self, **overrides):
        arguments = dict(enabled=True, broker_url='mqtts://ha.local', username='', password=None,
                         pin_certificate=False, certificate_fingerprint=None)
        arguments.update(overrides)
        self.store.save_settings(**arguments)


class ReadSettingsTest(StoreTestCase):
    def test_no_file_is_not_configured(self):
        settings = self.store.read_settings()
        self.assertEqual((settings.configured, settings.enabled, settings.broker_url, settings.username,
                          settings.has_password, settings.pin_certificate, settings.certificate_fingerprint),
                         (False, False, None, '', False, False, None))

    def test_the_connection_keys_are_read(self):
        self.write(self.config, f'enabled = false\nbroker_url = "mqtts://ha.local:8883"\nusername = "bridge"\n'
                                f'password = "{PASSWORD}"\npin_certificate = true\n'
                                f'certificate_fingerprint = "{FINGERPRINT_ONE}"\n')
        settings = self.store.read_settings()
        self.assertEqual((settings.configured, settings.enabled, settings.broker_url, settings.username,
                          settings.has_password, settings.pin_certificate, settings.certificate_fingerprint),
                         (True, False, 'mqtts://ha.local:8883', 'bridge', True, True, FINGERPRINT_ONE))
        self.assertNotIn(PASSWORD, repr(settings))

    def test_the_legacy_address_keys_become_a_url(self):
        self.write(self.config, 'host = "10.0.0.2"\nport = 1884\ntls = false\n')
        settings = self.store.read_settings()
        self.assertEqual(settings.broker_url, 'mqtt://10.0.0.2:1884')
        self.assertTrue(settings.enabled)

    def test_the_legacy_defaults_are_tls_on_the_standard_port(self):
        self.write(self.config, 'host = "ha.local"\n')
        self.assertEqual(self.store.read_settings().broker_url, 'mqtts://ha.local:8883')

    def test_a_broken_file_is_an_error_without_its_content(self):
        self.write(self.config, f'password = "{PASSWORD}\n')
        with self.assertRaises(MqttSettingsError) as caught:
            self.store.read_settings()
        self.assertNotIn(PASSWORD, str(caught.exception))

    def test_a_value_of_the_wrong_type_is_an_error(self):
        self.write(self.config, 'enabled = "yes"\n')
        with self.assertRaises(MqttSettingsError):
            self.store.read_settings()


class ReadStatusTest(StoreTestCase):
    def status_of(self):
        return self.store.read_status(self.store.read_settings())

    def test_without_a_file_it_is_not_configured(self):
        self.assertEqual(self.status_of().state, mqtt_link.LinkState.NOT_CONFIGURED)

    def test_the_bridge_status_is_passed_on(self):
        self.write(self.config, 'broker_url = "mqtts://ha.local:8883"\n')
        with open(self.status, 'wb') as status_file:
            status_file.write(mqtt_link.encode_status(mqtt_link.LinkStatus(
                mqtt_link.LinkState.CERTIFICATE_UNCONFIRMED, 'mqtts://ha.local:8883', FINGERPRINT_ONE)))
        self.assertEqual(self.status_of(), mqtt_link.LinkStatus(
            mqtt_link.LinkState.CERTIFICATE_UNCONFIRMED, 'mqtts://ha.local:8883', FINGERPRINT_ONE))

    def test_a_missing_or_broken_status_is_connecting(self):
        self.write(self.config, 'broker_url = "mqtts://ha.local:8883"\n')
        expected = mqtt_link.LinkStatus(mqtt_link.LinkState.CONNECTING, 'mqtts://ha.local:8883')
        self.assertEqual(self.status_of(), expected)
        self.write(self.status, '{not json')
        self.assertEqual(self.status_of(), expected)

    def test_a_fifo_or_symlink_planted_by_the_bridge_is_not_read(self):
        # The bridge user owns the status directory: a FIFO would block the root helper's only thread for good.
        self.write(self.config, 'broker_url = "mqtts://ha.local:8883"\n')
        os.mkfifo(self.status)
        expected = mqtt_link.LinkStatus(mqtt_link.LinkState.CONNECTING, 'mqtts://ha.local:8883')
        self.assertEqual(self.status_of(), expected)
        os.unlink(self.status)
        os.symlink(self.config, self.status)
        self.assertEqual(self.status_of(), expected)

    def test_a_broken_config_file_is_a_config_error_status(self):
        self.write(self.config, 'broker_url = \n')
        self.assertEqual(self.store.read_status_safely().state, mqtt_link.LinkState.CONFIG_ERROR)

    def test_a_missing_status_of_a_disabled_bridge_is_disabled(self):
        self.write(self.config, 'enabled = false\nbroker_url = "mqtts://ha.local:8883"\n')
        self.assertEqual(self.status_of(), mqtt_link.LinkStatus(mqtt_link.LinkState.DISABLED,
                                                                'mqtts://ha.local:8883'))


class SaveSettingsTest(StoreTestCase):
    def test_a_stored_password_without_a_username_is_refused(self):
        # The bridge refuses such a file and stays off (exit 78): the save must not claim success.
        self.write(self.config, 'broker_url = "mqtts://ha.local"\nusername = "bridge"\npassword = "x"\n')
        with self.assertRaises(MqttSettingsError):
            self.save(username='', password=None)
        self.assertEqual(self.saved()['username'], 'bridge')

    def test_a_broken_file_is_replaced_by_a_save(self):
        self.write(self.config, 'broker_url = \n')
        self.save(broker_url='mqtt://ha.local')
        self.assertEqual(self.saved()['broker_url'], 'mqtt://ha.local:1883')

    def test_a_hand_written_fingerprint_is_read_in_the_protocols_form(self):
        written = ':'.join(FINGERPRINT_ONE.upper()[index:index + 2] for index in range(0, 64, 2))
        self.write(self.config, f'broker_url = "mqtts://ha.local"\npin_certificate = true\n'
                                f'certificate_fingerprint = "{written}"\n')
        self.assertEqual(self.store.read_settings().certificate_fingerprint, FINGERPRINT_ONE)

    def test_a_first_save_writes_the_connection_keys_in_order_with_mode_0640(self):
        self.save(username='bridge', password=PASSWORD, broker_url=' MQTTS://ha.local ')
        self.assertEqual(list(self.saved()), ['enabled', 'broker_url', 'username', 'password', 'pin_certificate'])
        self.assertEqual(self.saved()['broker_url'], 'mqtts://ha.local:8883')
        self.assertEqual(stat.S_IMODE(os.stat(self.config).st_mode), 0o640)
        self.assertEqual(os.listdir(self.directory), ['mqtt.toml'])  # no temporary file left

    def test_other_keys_are_kept_and_legacy_address_keys_replaced(self):
        self.write(self.config, 'host = "old"\nport = 1883\ntls = false\nbase_topic = "garden"\n'
                                'default_zone_minutes = 7\nweather_temperature_topic = "w/t"\n')
        self.save()
        values = self.saved()
        self.assertEqual(list(values), ['enabled', 'broker_url', 'username', 'password', 'pin_certificate',
                                        'base_topic', 'default_zone_minutes', 'weather_temperature_topic'])
        self.assertEqual((values['base_topic'], values['default_zone_minutes']), ('garden', 7))

    def test_a_missing_password_keeps_the_stored_one_and_an_empty_one_clears_it(self):
        self.save(username='bridge', password=PASSWORD)
        self.save(username='bridge', password=None)
        self.assertEqual(self.saved()['password'], PASSWORD)
        self.save(username='bridge', password='')
        self.assertEqual(self.saved()['password'], '')
        self.assertFalse(self.store.read_settings().has_password)

    def test_special_characters_survive_the_round_trip(self):
        self.save(username='a"b\\c', password='p"w\né')
        self.assertEqual((self.saved()['username'], self.saved()['password']), ('a"b\\c', 'p"w\né'))

    def test_a_wrong_group_is_refused_and_the_old_file_stays(self):
        self.save(username='bridge', password=PASSWORD)
        self.store = self.make_store(self.directory_group_id + 12345)
        with self.assertRaises(MqttSettingsError) as caught:
            self.save(username='bridge', broker_url='mqtts://other.local')
        self.assertIn('set-group-id', str(caught.exception))
        self.assertNotIn(PASSWORD, str(caught.exception))
        self.assertEqual(self.saved()['broker_url'], 'mqtts://ha.local:8883')
        self.assertEqual(sorted(os.listdir(self.directory)), ['mqtt.toml'])

    def test_a_bad_url_is_an_error_and_writes_nothing(self):
        with self.assertRaises(MqttSettingsError):
            self.save(broker_url='ha.local')
        self.assertFalse(os.path.exists(self.config))

    def test_no_password_reaches_the_log(self):
        with self.assertLogs('hosepipe.mqtt_settings_store', level='DEBUG') as logs:
            self.save(username='bridge', password=PASSWORD)
        self.assertNotIn(PASSWORD, '\n'.join(logs.output))


class PinnedCertificateTest(StoreTestCase):
    def pin(self, fingerprint=FINGERPRINT_ONE):
        self.save(pin_certificate=True, certificate_fingerprint=fingerprint)

    def test_the_offered_certificate_is_copied_when_its_fingerprint_matches(self):
        self.write(self.offered, fixture('broker-one.crt'))
        self.pin()
        self.assertEqual(mqtt_link.pem_fingerprint(open(self.pinned).read()), FINGERPRINT_ONE)
        self.assertEqual(stat.S_IMODE(os.stat(self.pinned).st_mode), 0o644)
        self.assertEqual(self.saved()['certificate_fingerprint'], FINGERPRINT_ONE)

    def test_another_offered_certificate_is_refused_and_nothing_is_written(self):
        self.write(self.offered, fixture('broker-two.crt'))
        with self.assertRaises(MqttSettingsError) as caught:
            self.pin()
        self.assertIn('changed meanwhile', str(caught.exception))
        self.assertFalse(os.path.exists(self.pinned))
        self.assertFalse(os.path.exists(self.config))

    def test_an_offered_fifo_is_refused_without_blocking(self):
        os.mkfifo(self.offered)
        with self.assertRaises(MqttSettingsError):
            self.pin()

    def test_a_missing_offered_certificate_is_an_error(self):
        with self.assertRaises(MqttSettingsError):
            self.pin()

    def test_an_oversized_offered_certificate_is_an_error(self):
        self.write(self.offered, fixture('broker-one.crt') + ' ' * mqtt_link.MAX_CERTIFICATE_BYTES)
        with self.assertRaises(MqttSettingsError):
            self.pin()

    def test_an_already_pinned_certificate_is_kept_without_an_offer(self):
        self.write(self.pinned, fixture('broker-one.crt'))
        self.pin()
        self.assertEqual(mqtt_link.pem_fingerprint(open(self.pinned).read()), FINGERPRINT_ONE)

    def test_another_pinned_certificate_is_replaced_by_the_offered_one(self):
        self.write(self.pinned, fixture('broker-two.crt'))
        self.write(self.offered, fixture('broker-one.crt'))
        self.pin()
        self.assertEqual(mqtt_link.pem_fingerprint(open(self.pinned).read()), FINGERPRINT_ONE)

    def test_unpinning_removes_the_certificate(self):
        self.write(self.pinned, fixture('broker-one.crt'))
        self.save(pin_certificate=False)
        self.assertFalse(os.path.exists(self.pinned))
        self.assertNotIn('certificate_fingerprint', self.saved())

    def test_pinning_without_a_fingerprint_removes_the_certificate(self):
        self.write(self.pinned, fixture('broker-one.crt'))
        self.save(pin_certificate=True, certificate_fingerprint=None)
        self.assertFalse(os.path.exists(self.pinned))

    def test_unpinning_without_a_certificate_is_fine(self):
        self.save(pin_certificate=False)


class RestartBridgeTest(StoreTestCase):
    def runner(self, returncode=0, stderr='', error=None):
        calls = []

        def run(command, **options):
            calls.append((command, options))
            if error:
                raise error
            return SimpleNamespace(returncode=returncode, stderr=stderr)
        run.calls = calls
        return run

    def test_it_asks_systemctl_not_to_wait(self):
        run = self.runner()
        self.store.restart_bridge(run)
        self.assertEqual(run.calls[0][0], ['/usr/bin/systemctl', '--no-block', 'restart', 'hosepipe-mqtt.service'])
        self.assertIn('timeout', run.calls[0][1])

    def test_a_failing_systemctl_is_an_error_with_its_message(self):
        with self.assertRaises(MqttSettingsError) as caught:
            self.store.restart_bridge(self.runner(returncode=1, stderr='Failed to connect\nto bus\n'))
        self.assertIn('Failed to connect to bus', str(caught.exception))

    def test_a_missing_or_slow_systemctl_is_an_error(self):
        for error in (FileNotFoundError('systemctl'), subprocess.TimeoutExpired('systemctl', 10)):
            with self.assertRaises(MqttSettingsError):
                self.store.restart_bridge(self.runner(error=error))


if __name__ == '__main__':
    unittest.main()
