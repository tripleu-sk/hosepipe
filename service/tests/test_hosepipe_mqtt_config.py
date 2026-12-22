import os
import tempfile
import unittest

from hosepipe.contract import MAX_ZONE_MINUTES
from hosepipe.mqtt_config import ConfigError, MqttConfig, load_mqtt_config


OWN_USER_IDS = (os.getuid(),)  # the files are created by the user running the tests


class LoadMqttConfigTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = os.path.join(directory.name, 'mqtt.toml')

    def load(self, text: str, mode: int = 0o640) -> MqttConfig:
        with open(self.path, 'w') as config_file:
            config_file.write(text)
        os.chmod(self.path, mode)
        return load_mqtt_config(self.path, OWN_USER_IDS)

    def assertRejects(self, text: str, key: str, mode: int = 0o640):
        with self.assertRaises(ConfigError) as caught:
            self.load(text, mode)
        self.assertIn(key, str(caught.exception))

    def test_defaults(self):
        config = self.load('host = "broker"')
        self.assertEqual(('broker', 8883, True, '', '', 'hosepipe', 'homeassistant', 10),
                         (config.host, config.port, config.tls, config.username, config.password,
                          config.base_topic, config.discovery_prefix, config.default_zone_minutes))
        self.assertEqual((None, None, None), config.weather_topics)

    def test_every_key(self):
        with self.assertLogs('hosepipe.mqtt_config', 'WARNING'):  # password with tls = false
            config = self.load('''
host = "broker"
port = 1883
tls = false
username = "u"
password = "p"
base_topic = "garden/irrigation"
discovery_prefix = "ha"
weather_temperature_topic = "w/t"
weather_rain_24h_topic = "w/r"
weather_forecast_24h_topic = "w/f"
default_zone_minutes = 15
''')
        self.assertEqual((1883, False, 'u', 'p', 'garden/irrigation', 'ha', 15),
                         (config.port, config.tls, config.username, config.password,
                          config.base_topic, config.discovery_prefix, config.default_zone_minutes))
        self.assertEqual(('w/t', 'w/r', 'w/f'), config.weather_topics)

    def test_missing_file(self):
        with self.assertRaises(ConfigError):
            load_mqtt_config(self.path, OWN_USER_IDS)

    def test_invalid_toml(self):
        self.assertRejects('host = ', 'cannot read')

    def test_file_that_is_not_utf8_names_the_file(self):
        with open(self.path, 'wb') as config_file:
            config_file.write(b'host = "br\xffoker"\n')
        os.chmod(self.path, 0o640)
        with self.assertRaises(ConfigError) as caught:
            load_mqtt_config(self.path, OWN_USER_IDS)
        self.assertIn(self.path, str(caught.exception))
        self.assertIn('UTF-8', str(caught.exception))

    def test_a_file_of_another_owner_is_refused_with_the_fix(self):
        with open(self.path, 'w') as config_file:
            config_file.write('host = "broker"')
        os.chmod(self.path, 0o640)
        with self.assertRaises(ConfigError) as caught:
            load_mqtt_config(self.path, (os.getuid() + 1,))
        self.assertIn(f'user id {os.getuid()}', str(caught.exception))
        self.assertIn(f'chown root:hosepipe-mqtt {self.path}', str(caught.exception))

    @unittest.skipIf(os.getuid() == 0, 'run as root, the test user is the allowed owner')
    def test_by_default_only_root_may_own_the_file(self):
        with open(self.path, 'w') as config_file:
            config_file.write('host = "broker"')
        os.chmod(self.path, 0o640)
        with self.assertRaisesRegex(ConfigError, 'only root may own it'):
            load_mqtt_config(self.path)

    def test_host_is_required(self):
        self.assertRejects('port = 1', 'host')
        self.assertRejects('host = ""', 'host')
        self.assertRejects('host = 5', 'host')

    def test_unknown_key(self):
        self.assertRejects('host = "b"\nhots = 1', 'hots')

    def test_wrong_types_and_ranges(self):
        for text, key in [('port = "1"', 'port'), ('port = true', 'port'), ('port = 0', 'port'),
                          ('port = 65536', 'port'), ('tls = "yes"', 'tls'), ('username = 1', 'username'),
                          ('password = 1', 'password'), ('default_zone_minutes = 0', 'default_zone_minutes'),
                          (f'default_zone_minutes = {MAX_ZONE_MINUTES + 1}', 'default_zone_minutes'),
                          ('default_zone_minutes = 1.5', 'default_zone_minutes'),
                          ('default_zone_minutes = true', 'default_zone_minutes')]:
            with self.subTest(text=text):
                self.assertRejects(f'host = "b"\n{text}', key)

    def test_topics(self):
        for key in ('base_topic', 'discovery_prefix', 'weather_rain_24h_topic'):
            for bad in ('a/#', 'a/+', 'a b', '/a', 'a/', '', 'a\\u0000b'):
                with self.subTest(key=key, bad=bad):
                    self.assertRejects(f'host = "b"\n{key} = "{bad}"', key)

    def test_base_topic_and_discovery_prefix_levels(self):
        for key in ('base_topic', 'discovery_prefix'):
            for bad in ('a//b', '$SYS', 'a/$b', '$'):
                with self.subTest(key=key, bad=bad):
                    self.assertRejects(f'host = "b"\n{key} = "{bad}"', key)
        self.assertEqual('a/b$', self.load('host = "b"\nbase_topic = "a/b$"').base_topic)

    def test_weather_topic_inside_base_topic_is_refused(self):
        self.assertRejects('host = "b"\nweather_rain_24h_topic = "hosepipe/zone/1/set"', 'weather_rain_24h_topic')
        self.assertRejects('host = "b"\nweather_rain_24h_topic = "hosepipe"', 'weather_rain_24h_topic')

    def test_weather_topics_must_differ(self):
        self.assertRejects('host = "b"\nweather_temperature_topic = "w"\nweather_rain_24h_topic = "w"', 'different')

    def test_password_in_world_readable_file_is_refused(self):
        self.assertRejects('host = "b"\nusername = "u"\npassword = "secret"', 'chmod 640', mode=0o644)
        self.assertRejects('host = "b"\nusername = "u"\npassword = "secret"', 'chmod 640', mode=0o604)
        self.assertRejects('host = "b"\nusername = "u"\npassword = "secret"', 'root:hosepipe-mqtt', mode=0o644)

    def test_group_or_world_writable_file_is_refused_even_without_password(self):
        for mode in (0o660, 0o620, 0o602, 0o666, 0o642):
            with self.subTest(mode=oct(mode)):
                self.assertRejects('host = "b"', 'chown root:hosepipe-mqtt', mode=mode)

    def test_password_without_username_is_refused(self):
        self.assertRejects('host = "b"\npassword = "secret"', 'username')

    def test_password_without_tls_loads_with_one_warning(self):
        with self.assertLogs('hosepipe.mqtt_config', 'WARNING') as logs:
            config = self.load('host = "b"\ntls = false\nusername = "u"\npassword = "s3cret"')
        self.assertEqual('s3cret', config.password)
        self.assertEqual(1, len(logs.output))
        self.assertIn('unencrypted', logs.output[0])
        self.assertNotIn('s3cret', logs.output[0])

    def test_error_never_contains_the_password(self):
        with self.assertRaises(ConfigError) as caught:
            self.load('host = "b"\nusername = "u"\npassword = "s3cret"', 0o644)
        self.assertNotIn('s3cret', str(caught.exception))

    def test_world_readable_file_without_password_is_fine(self):
        self.assertEqual('b', self.load('host = "b"', 0o644).host)

    def test_group_readable_file_with_password_is_fine(self):
        self.assertEqual('s', self.load('host = "b"\nusername = "u"\npassword = "s"', 0o640).password)

    def test_password_is_not_in_repr(self):
        self.assertNotIn('s3cret', repr(MqttConfig(host='b', password='s3cret')))


FINGERPRINT = 'ab' * 32
GROUPED_FINGERPRINT = ':'.join(('AB',) * 32)


class ConnectionKeysTest(LoadMqttConfigTest):
    """The keys the display edits; inherits the helpers (and so runs the older tests once more, harmlessly)."""

    def test_broker_url_gives_host_port_and_tls(self):
        config = self.load('broker_url = "mqtts://broker.lan:8884"')
        self.assertEqual(('broker.lan', 8884, True), (config.host, config.port, config.tls))
        self.assertEqual('mqtts://broker.lan:8884', config.broker_url)

    def test_default_ports_follow_the_scheme(self):
        secure, plain = self.load('broker_url = "mqtts://b"'), self.load('broker_url = "mqtt://b"')
        self.assertEqual((8883, True, 1883, False), (secure.port, secure.tls, plain.port, plain.tls))

    def test_legacy_keys_still_work_and_give_a_url(self):
        config = self.load('host = "b"\nport = 1884\ntls = false')
        self.assertEqual('mqtt://b:1884', config.broker_url)
        self.assertEqual('mqtts://b:8883', self.load('host = "b"').broker_url)

    def test_broker_url_together_with_a_legacy_key_is_refused(self):
        for legacy in ('host = "b"', 'port = 1883', 'tls = false'):
            with self.subTest(legacy=legacy):
                self.assertRejects(f'broker_url = "mqtts://b"\n{legacy}', 'broker_url')

    def test_bad_urls_are_refused_without_echoing_a_password(self):
        self.assertRejects('broker_url = "http://b"', 'broker_url')
        self.assertRejects('broker_url = 5', 'broker_url')
        with self.assertRaises(ConfigError) as caught:
            self.load('broker_url = "mqtts://user:s3cret@b"')
        self.assertNotIn('s3cret', str(caught.exception))

    def test_defaults_of_the_new_keys(self):
        config = self.load('broker_url = "mqtts://b"')
        self.assertEqual((True, False, None), (config.enabled, config.pin_certificate, config.certificate_fingerprint))

    def test_enabled_must_be_a_boolean(self):
        self.assertFalse(self.load('broker_url = "mqtts://b"\nenabled = false').enabled)
        self.assertRejects('broker_url = "mqtts://b"\nenabled = "no"', 'enabled')

    def test_pinning_with_a_fingerprint_in_any_form_is_stored_normalised(self):
        for written in (FINGERPRINT, GROUPED_FINGERPRINT):
            with self.subTest(written=written):
                config = self.load(f'broker_url = "mqtts://b"\npin_certificate = true\n'
                                   f'certificate_fingerprint = "{written}"')
                self.assertEqual((True, FINGERPRINT), (config.pin_certificate, config.certificate_fingerprint))

    def test_pinning_without_a_fingerprint_is_allowed(self):
        self.assertTrue(self.load('broker_url = "mqtts://b"\npin_certificate = true').pin_certificate)

    def test_pinning_needs_tls(self):
        self.assertRejects('broker_url = "mqtt://b"\npin_certificate = true', 'pin_certificate')
        self.assertRejects('host = "b"\ntls = false\npin_certificate = true', 'pin_certificate')

    def test_a_fingerprint_needs_pinning(self):
        self.assertRejects(f'broker_url = "mqtts://b"\ncertificate_fingerprint = "{FINGERPRINT}"',
                           'certificate_fingerprint')

    def test_a_bad_fingerprint_is_refused_without_echoing_it(self):
        with self.assertRaises(ConfigError) as caught:
            self.load('broker_url = "mqtts://b"\npin_certificate = true\ncertificate_fingerprint = "zz12"')
        self.assertIn('certificate_fingerprint', str(caught.exception))
        self.assertNotIn('zz12', str(caught.exception))

    def test_unknown_keys_are_still_refused(self):
        self.assertRejects('broker_url = "mqtts://b"\nbroker = "x"', 'broker')

    def test_the_password_is_never_in_an_error(self):
        for text in ('broker_url = "mqtt://b"\npin_certificate = true', 'broker_url = "mqtts://b"\nport = 1',
                     'broker_url = "mqtts://b"\nenabled = 3'):
            with self.subTest(text=text), self.assertRaises(ConfigError) as caught:
                self.load(text + '\nusername = "u"\npassword = "s3cret"')
            self.assertNotIn('s3cret', str(caught.exception))


if __name__ == '__main__':
    unittest.main()
