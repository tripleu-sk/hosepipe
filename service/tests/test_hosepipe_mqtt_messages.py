import json
import unittest

from hosepipe import mqtt_messages as m
from hosepipe.contract import MAX_ZONE_MINUTES, ZONE_COUNT, Program, Zone
from hosepipe.mqtt_config import MqttConfig
from hosepipe.update_status import IDLE, UpdatePhase, UpdateStatus

CONFIG = MqttConfig(host='b')


def program(program_id: int, name: str | None = None) -> Program:
    return Program(program_id, name, True, 360, frozenset({0}), ((1, 5),))


def status(active=None, upcoming=None, **overrides) -> dict:
    body = {'active': active, 'upcoming': upcoming, 'automatic_allowed': True, 'valves_reachable': True,
            'store_failed': False, 'close_pending': False}
    return {**body, **overrides}


def parse(topic, payload=b'', retained=False, duplicate=False):
    return m.parse_command(CONFIG, topic, payload, retained, duplicate)


class TopicTest(unittest.TestCase):
    def test_topics(self):
        self.assertEqual('hosepipe/status', m.availability_topic('hosepipe'))
        self.assertEqual('hosepipe/state', m.state_topic('hosepipe'))
        self.assertEqual('hosepipe/zone/3/state', m.zone_state_topic('hosepipe', 3))
        self.assertEqual('hosepipe/zone/3/set', m.zone_command_topic('hosepipe', 3))
        self.assertEqual('hosepipe/stop/set', m.stop_command_topic('hosepipe'))
        self.assertEqual('hosepipe/program/7/run', m.program_command_topic('hosepipe', 7))
        self.assertEqual(['hosepipe/zone/+/set', 'hosepipe/stop/set', 'hosepipe/program/+/run',
                          'hosepipe/software/install'],
                         m.command_subscriptions('hosepipe'))


    def test_the_client_id_differs_per_base_topic_and_stays_short(self):
        base_topics = ('hosepipe', 'garden/front', 'garden_front', 'garden/back', 'x' * 200, 'x' * 201)
        ids = [m.client_id(base) for base in base_topics]
        self.assertEqual(len(set(ids)), len(ids))
        self.assertTrue(all(len(client_id) < 64 and client_id.startswith('hosepipe-') for client_id in ids))
        self.assertEqual(m.client_id('garden/front'), m.client_id('garden/front'))

    def test_topic_classes(self):
        config = MqttConfig(host='b', weather_temperature_topic='w/t')
        cases = {
            'hosepipe/zone/1/set': 'zone command', 'hosepipe/zone/x/set': 'zone command',
            'hosepipe/stop/set': 'stop', 'hosepipe/program/4/run': 'program run', 'w/t': 'weather',
            'homeassistant/button/anything/config': 'discovery', 'hosepipe/other': 'other', 'elsewhere': 'other',
        }
        for topic, expected in cases.items():
            with self.subTest(topic=topic):
                self.assertEqual(expected, m.topic_class(config, topic))


class DiscoveryTest(unittest.TestCase):
    def by_topic(self, messages):
        return {topic: json.loads(payload) if payload else payload for topic, payload in messages}

    def test_switch_only_for_used_zones_with_name_or_default(self):
        zones = [Zone(1, True, 'Lawn'), Zone(2, True), Zone(3, False, 'Unused')]
        found = self.by_topic(m.discovery_messages(CONFIG, zones, []))
        self.assertEqual('Lawn', found['homeassistant/switch/hosepipe_zone_1/config']['name'])
        self.assertEqual('Zone 2', found['homeassistant/switch/hosepipe_zone_2/config']['name'])
        self.assertNotIn('homeassistant/switch/hosepipe_zone_3/config', found)
        switch = found['homeassistant/switch/hosepipe_zone_1/config']
        self.assertEqual('hosepipe/zone/1/set', switch['command_topic'])
        self.assertEqual('hosepipe/zone/1/state', switch['state_topic'])
        self.assertEqual('hosepipe/status', switch['availability_topic'])
        self.assertEqual('Hosepipe', switch['device']['name'])

    def test_program_and_fixed_entities(self):
        found = self.by_topic(m.discovery_messages(CONFIG, [], [program(4, 'Morning'), program(5)]))
        self.assertEqual('Run Morning', found['homeassistant/button/hosepipe_program_4/config']['name'])
        self.assertEqual('Run Program 5', found['homeassistant/button/hosepipe_program_5/config']['name'])
        self.assertEqual('hosepipe/program/4/run', found['homeassistant/button/hosepipe_program_4/config']['command_topic'])
        self.assertEqual('Stop watering', found['homeassistant/button/hosepipe_stop/config']['name'])
        self.assertEqual('duration', found['homeassistant/sensor/hosepipe_remaining_seconds/config']['device_class'])
        self.assertEqual('timestamp', found['homeassistant/sensor/hosepipe_next_start/config']['device_class'])
        self.assertIn('homeassistant/sensor/hosepipe_active_zone/config', found)
        self.assertEqual('connectivity', found['homeassistant/binary_sensor/hosepipe_valves_reachable/config']['device_class'])
        self.assertEqual('problem', found['homeassistant/binary_sensor/hosepipe_store_failed/config']['device_class'])

    def test_buttons_announce_the_only_payload_they_accept(self):
        found = self.by_topic(m.discovery_messages(CONFIG, [], [program(4)]))
        self.assertEqual('PRESS', found['homeassistant/button/hosepipe_program_4/config']['payload_press'])
        self.assertEqual('PRESS', found['homeassistant/button/hosepipe_stop/config']['payload_press'])
        self.assertEqual(m.StopAll(), parse('hosepipe/stop/set', b'PRESS'))
        self.assertEqual(m.RunProgram(4), parse('hosepipe/program/4/run', b'PRESS'))

    def test_every_possible_zone_topic(self):
        topics = m.zone_discovery_topics(CONFIG)
        self.assertEqual(ZONE_COUNT, len(topics))
        self.assertIn('homeassistant/switch/hosepipe_zone_1/config', topics)
        self.assertIn(f'homeassistant/switch/hosepipe_zone_{ZONE_COUNT}/config', topics)
        announced = m.announced_topics(m.discovery_messages(CONFIG, [Zone(i, True) for i in range(1, ZONE_COUNT + 1)], []))
        self.assertLessEqual(topics, announced)

    def test_own_program_discovery_topic(self):
        self.assertEqual('homeassistant/button/+/config', m.program_discovery_scan_topic(CONFIG))
        own = 'homeassistant/button/hosepipe_program_7/config'
        self.assertTrue(m.is_discovery_scan_topic(CONFIG, own))
        self.assertTrue(m.is_own_program_discovery_topic(CONFIG, own))
        self.assertTrue(m.is_own_program_discovery_topic(CONFIG, 'homeassistant/button/hosepipe_program_2147483647/config'))
        for topic in ('homeassistant/button/hosepipe_program_07/config',
                      'homeassistant/button/hosepipe_program_0/config',
                      'homeassistant/button/hosepipe_program_12345678901/config',
                      'homeassistant/button/hosepipe_program_x/config',
                      'homeassistant/button/hosepipe_x_program_7/config',
                      'homeassistant/button/xhosepipe_program_7/config',
                      'homeassistant/button/hosepipe_stop/config',
                      'homeassistant/switch/hosepipe_program_7/config',
                      'homeassistant/button/hosepipe_program_7/config/x',
                      'homeassistantx/button/hosepipe_program_7/config'):
            with self.subTest(topic=topic):
                self.assertFalse(m.is_own_program_discovery_topic(CONFIG, topic))
        for topic in ('homeassistant/button/a/b/config', 'homeassistant/button/config', 'hosepipe/stop/set',
                      'homeassistant/switch/x/config'):
            with self.subTest(topic=topic):
                self.assertFalse(m.is_discovery_scan_topic(CONFIG, topic))

    def test_unique_ids_are_unique(self):
        messages = m.discovery_messages(CONFIG, [Zone(i, True) for i in range(1, 4)], [program(1), program(2)])
        ids = [json.loads(payload)['unique_id'] for _, payload in messages]
        self.assertEqual(len(ids), len(set(ids)))

    def test_discovery_prefix_and_base_topic_with_slash_make_a_valid_object_id(self):
        config = MqttConfig(host='b', base_topic='garden/main', discovery_prefix='ha')
        topics = [topic for topic, _ in m.discovery_messages(config, [Zone(1, True)], [])]
        self.assertIn('ha/switch/garden_main_zone_1/config', topics)

    def test_vanished_entities_are_removed_with_an_empty_payload(self):
        first = m.discovery_messages(CONFIG, [Zone(1, True), Zone(2, True)], [program(1), program(2)])
        second = m.discovery_messages(CONFIG, [Zone(1, True), Zone(2, False)], [program(1)],
                                      m.announced_topics(first))
        removals = [topic for topic, payload in second if payload == '']
        self.assertEqual(['homeassistant/button/hosepipe_program_2/config',
                          'homeassistant/switch/hosepipe_zone_2/config'], removals)
        self.assertEqual(set(removals), set(m.announced_topics(first)) - m.announced_topics(second))

    def test_no_removal_when_nothing_vanished(self):
        first = m.discovery_messages(CONFIG, [Zone(1, True)], [program(1)])
        second = m.discovery_messages(CONFIG, [Zone(1, True)], [program(1)], m.announced_topics(first))
        self.assertEqual(first, second)


class StateTest(unittest.TestCase):
    def test_idle(self):
        messages = m.state_messages(CONFIG, status(), [Zone(1, True), Zone(2, False)])
        self.assertEqual(2, len(messages))
        topic, payload, retain = messages[0]
        self.assertEqual('hosepipe/state', topic)
        self.assertTrue(retain)
        self.assertEqual({'active_zone': 0, 'remaining_seconds': 0, 'automatic_allowed': True,
                          'valves_reachable': True, 'store_failed': False, 'close_pending': False,
                          'next_program_id': None, 'next_start': None, 'next_decision_percent': None},
                         json.loads(payload))
        self.assertEqual(('hosepipe/zone/1/state', 'OFF', True), messages[1])

    def test_running_and_upcoming(self):
        upcoming = {'program_id': 3, 'starts_at': '2027-05-01T04:00:00+00:00', 'decision': {'percent': 80}}
        messages = m.state_messages(CONFIG, status({'zone': 2, 'remaining_seconds': 90}, upcoming),
                                    [Zone(1, True), Zone(2, True)])
        document = json.loads(messages[0][1])
        self.assertEqual((2, 90, 3, '2027-05-01T04:00:00+00:00', 80),
                         (document['active_zone'], document['remaining_seconds'], document['next_program_id'],
                          document['next_start'], document['next_decision_percent']))
        self.assertEqual(['OFF', 'ON'], [payload for _, payload, _ in messages[1:]])

    def test_malformed_status(self):
        for bad in ({}, {'active': None}, status({'zone': 1}), status(upcoming={'program_id': 1})):
            with self.subTest(bad=bad), self.assertRaises(m.StatusError):
                m.state_messages(CONFIG, bad, [])


class ParseCommandTest(unittest.TestCase):
    def test_zone_commands(self):
        self.assertEqual(m.StartZone(3, None), parse('hosepipe/zone/3/set', b'ON'))
        self.assertEqual(m.StartZone(3, None), parse('hosepipe/zone/3/set', b' ON\n'))
        self.assertEqual(m.StopZone(12), parse('hosepipe/zone/12/set', b'OFF'))
        self.assertEqual(m.StartZone(1, 25), parse('hosepipe/zone/1/set', b'{"minutes": 25}'))
        self.assertEqual(m.StartZone(1, MAX_ZONE_MINUTES), parse('hosepipe/zone/1/set', b'{"minutes": 60}'))

    def test_stop_and_program(self):
        self.assertEqual(m.StopAll(), parse('hosepipe/stop/set', b'PRESS'))
        self.assertEqual(m.StopAll(), parse('hosepipe/stop/set', b' PRESS\n'))
        self.assertEqual(m.RunProgram(9), parse('hosepipe/program/9/run', b'PRESS'))

    def test_buttons_accept_only_press(self):
        for payload in (b'', b'\xff\xfe', b'press', b'ON', b'PRESS PRESS', b'"PRESS"', b'PRESS' * 20):
            for topic in ('hosepipe/stop/set', 'hosepipe/program/9/run'):
                with self.subTest(topic=topic, payload=payload):
                    self.rejected(topic, payload)

    def rejected(self, *arguments, **keywords):
        with self.assertRaises(m.CommandError):
            parse(*arguments, **keywords)

    def test_retained_is_rejected_for_every_command(self):
        for topic in ('hosepipe/zone/1/set', 'hosepipe/stop/set', 'hosepipe/program/1/run'):
            with self.subTest(topic=topic):
                self.rejected(topic, b'ON', retained=True)

    def test_duplicate_is_rejected(self):
        self.rejected('hosepipe/zone/1/set', b'ON', duplicate=True)
        self.rejected('hosepipe/program/1/run', b'', duplicate=True)

    def test_unknown_topics(self):
        for topic in ('other/zone/1/set', 'hosepipe', 'hosepipe/zone/1', 'hosepipe/zone/1/state',
                      'hosepipe/zone/1/set/x', 'hosepipe/zone/+/set', 'hosepipe/restart', 'hosepipe/stop/run',
                      'hosepipeX/zone/1/set', ''):
            with self.subTest(topic=topic):
                self.rejected(topic, b'ON')

    def test_zone_out_of_range_or_not_decimal(self):
        for zone in ('0', str(ZONE_COUNT + 1), '-1', '1.5', 'x', '', '²', '٣', '01x', '01', '001', '00', '100',
                     ' 1', '1 ', '+1'):
            with self.subTest(zone=zone):
                self.rejected(f'hosepipe/zone/{zone}/set', b'ON')

    def test_program_id_out_of_range(self):
        for program_id in ('0', '-1', str(2**31), 'x', '', '01', '9' * 11, '1' + '0' * 10):
            with self.subTest(program_id=program_id):
                self.rejected(f'hosepipe/program/{program_id}/run', b'PRESS')

    def test_huge_numbers_are_rejected_not_raised(self):
        # int() refuses more than 4300 digits with a plain ValueError, which once escaped to the bridge.
        huge = '9' * 5000
        for topic, payload in ((f'hosepipe/zone/{huge}/set', b'ON'), (f'hosepipe/program/{huge}/run', b'PRESS'),
                               ('hosepipe/zone/1/set', b'{"minutes": ' + huge.encode() + b'}')):
            with self.subTest(topic=topic[:30], payload=payload[:30]):
                self.rejected(topic, payload)
        with self.assertRaises(m.CommandError):
            m.parse_weather_number(huge.encode())

    def test_bad_zone_payloads(self):
        for payload in (b'on', b'1', b'', b'{"minutes": 0}', b'{"minutes": 61}', b'{"minutes": true}',
                        b'{"minutes": 10.0}', b'{"minutes": 5.5}', b'{"minutes": "5"}', b'{"minutes": null}',
                        b'{"seconds": 5}', b'{"minutes": 5, "x": 1}', b'[5]', b'{', b'\xff', b'"ON"',
                        b'[' * 100000, b'{"minutes": 05}', b'{"minutes": 100}', b'{"minutes": -5}',
                        b'{"minutes": 5, "minutes": 6}'):
            with self.subTest(payload=payload):
                self.rejected('hosepipe/zone/1/set', payload)


class WeatherNumberTest(unittest.TestCase):
    def test_numbers(self):
        for payload, expected in ((b'12.5', 12.5), (b'-3', -3.0), (b' 0 ', 0.0), (b'1e2', 100.0), (b'.5', 0.5),
                                  (b'+4', 4.0)):
            with self.subTest(payload=payload):
                self.assertEqual(expected, m.parse_weather_number(payload))

    def test_unknown_states(self):
        for payload in (b'', b'  ', b'unknown', b'unavailable'):
            with self.subTest(payload=payload):
                self.assertIsNone(m.parse_weather_number(payload))

    def test_rain_amount_must_not_be_negative(self):
        self.assertEqual(0.0, m.parse_weather_amount(b'0'))
        self.assertEqual(2.5, m.parse_weather_amount(b'2.5'))
        self.assertIsNone(m.parse_weather_amount(b'unknown'))
        for payload in (b'-0.1', b'-3', b'nan'):
            with self.subTest(payload=payload), self.assertRaises(m.CommandError):
                m.parse_weather_amount(payload)

    def test_everything_else_is_refused(self):
        for payload in (b'nan', b'inf', b'-inf', b'1e999', b'abc', b'1,5', b'1_0', b'true', b'12 mm', b'\xff',
                        b'{"v": 1}', b'\xd9\xa3'):
            with self.subTest(payload=payload), self.assertRaises(m.CommandError):
                m.parse_weather_number(payload)


class SoftwareEntityTest(unittest.TestCase):
    def state(self, installed, status):
        topic, payload, retain = m.software_state_message(CONFIG, installed, status)
        self.assertEqual('hosepipe/software/state', topic)
        self.assertTrue(retain)
        return json.loads(payload)

    def test_discovery(self):
        found = {topic: json.loads(payload) for topic, payload in m.discovery_messages(CONFIG, [], []) if payload}
        entity = found['homeassistant/update/hosepipe_software/config']
        self.assertEqual('hosepipe_software', entity['unique_id'])
        self.assertEqual('Software', entity['name'])
        self.assertEqual('firmware', entity['device_class'])
        self.assertEqual('config', entity['entity_category'])
        self.assertEqual('hosepipe/software/state', entity['state_topic'])
        self.assertEqual('hosepipe/software/install', entity['command_topic'])
        self.assertEqual('install', entity['payload_install'])

    def test_discovery_is_removed_with_the_other_entities(self):
        topic = 'homeassistant/update/hosepipe_software/config'
        announced = m.announced_topics(m.discovery_messages(CONFIG, [], []))
        self.assertIn(topic, announced)
        # Once the bridge no longer announces anything else, a stale entity is emptied again.
        removals = m.discovery_messages(CONFIG, [], [], announced | {'homeassistant/button/hosepipe_program_9/config'})
        self.assertIn(('homeassistant/button/hosepipe_program_9/config', ''), removals)

    def test_idle(self):
        self.assertEqual({'installed_version': 'v1', 'latest_version': 'v1', 'in_progress': False,
                          'update_percentage': None, 'title': 'Hosepipe'}, self.state('v1', IDLE))

    def test_writing_reports_percent(self):
        state = self.state('v1', UpdateStatus(UpdatePhase.WRITING, 'v2', percent=42))
        self.assertTrue(state['in_progress'])
        self.assertEqual(42, state['update_percentage'])
        self.assertEqual('v1', state['latest_version'])

    def test_staged_offers_the_new_version(self):
        state = self.state('v1', UpdateStatus(UpdatePhase.STAGED, 'v2'))
        self.assertEqual(('v1', 'v2', False), (state['installed_version'], state['latest_version'], state['in_progress']))

    def test_applying_and_verifying_are_in_progress(self):
        for phase in (UpdatePhase.APPLYING, UpdatePhase.VERIFYING):
            with self.subTest(phase=phase):
                state = self.state('v1', UpdateStatus(phase, 'v2', percent=5))
                self.assertTrue(state['in_progress'])
                self.assertIsNone(state['update_percentage'])
                self.assertEqual('v1', state['latest_version'])

    def test_unknown_release(self):
        self.assertEqual('unknown', self.state(None, IDLE)['installed_version'])

    def test_install_command(self):
        self.assertEqual(m.InstallUpdate(), parse('hosepipe/software/install', b'install'))
        self.assertEqual('software install', m.topic_class(CONFIG, 'hosepipe/software/install'))

    def test_install_rejects_other_payloads_and_retained(self):
        for payload in (b'', b'INSTALL', b'PRESS', b'\xff'):
            with self.subTest(payload=payload), self.assertRaises(m.CommandError):
                parse('hosepipe/software/install', payload)
        with self.assertRaises(m.CommandError):
            parse('hosepipe/software/install', b'install', retained=True)


if __name__ == '__main__':
    unittest.main()
