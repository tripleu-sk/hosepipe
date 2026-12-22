import unittest
from datetime import datetime, timezone

from hosepipe.api_client import ApiError, ApiUnavailableError
from hosepipe.contract import StoreBusyError, StoreError, ValidationError, ValveError, Weather
from hosepipe.simulator.actions import ActionError, ActionResource, needed_resource, run_action
from hosepipe.simulator.device_control import DeviceControlError
from hosepipe.display.input_events import Key
from hosepipe.simulator.touch_panel import TouchPanelError, TouchSequenceError

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
ZONE = {'id': 3, 'used': True, 'name': 'Lawn', 'photo': None}
PROGRAM = {'id': 0, 'name': 'Morning', 'enabled': True, 'start_minute': 360, 'weekdays': [0, 2],
           'zones': [{'zone': 1, 'minutes': 5}]}


class Recorder:
    """Records every call as (name, arguments); `failure` is raised by every call."""

    def __init__(self, failure=None):
        self.calls = []
        self.failure = failure

    def __getattr__(self, name):
        def call(*arguments, **keywords):
            self.calls.append((name, arguments, keywords))
            if self.failure is not None:
                raise self.failure
        return call


class ActionTest(unittest.TestCase):
    def setUp(self):
        self.api = Recorder()
        self.device = Recorder()
        self.panel = Recorder()

    def run_body(self, **body):
        run_action(body, self.api, self.device, self.panel, NOW)

    def assert_refused(self, **body):
        with self.assertRaises(ActionError) as raised:
            self.run_body(**body)
        self.assertEqual(raised.exception.status_code, 400)
        self.assertEqual(self.api.calls + self.device.calls + self.panel.calls, [])

    def test_api_actions_reach_the_client(self):
        self.run_body(action='start_zone', zone=3, minutes=10)
        self.run_body(action='stop')
        self.run_body(action='skip_step')
        self.run_body(action='run_program', program_id=7)
        self.run_body(action='delete_program', program_id=7)
        self.run_body(action='save_settings', settings={'language': 'sk'})
        self.assertEqual(self.api.calls, [
            ('start_zone', (3, 600), {}), ('stop', (), {}), ('skip_step', (), {}), ('run_program', (7,), {}),
            ('delete_program', (7,), {}), ('save_settings', (), {'language': 'sk'})])

    def test_touch_phases_reach_the_panel(self):
        self.run_body(action='touch', phase='down', x=0, y=271)
        self.run_body(action='touch', phase='move', x=479, y=0)
        self.run_body(action='touch', phase='up', x=5, y=6)
        self.assertEqual(self.panel.calls, [('down', (0, 271), {}), ('move', (479, 0), {}), ('up', (), {})])

    def test_only_the_touch_and_key_actions_need_the_panel_alone(self):
        self.assertIs(needed_resource({'action': 'touch'}), ActionResource.PANEL)
        self.assertIs(needed_resource({'action': 'key'}), ActionResource.PANEL)
        for name in ('stop', 'start_zone', 'power_cut', 'shift_clock', 'no such action', None):
            self.assertIs(needed_resource({'action': name}), ActionResource.DAEMON, name)

    def test_a_key_reaches_the_panel(self):
        for key in Key:
            self.run_body(action='key', key=key.value)
        self.assertEqual(self.panel.calls, [('press_key', (key,), {}) for key in Key])

    def test_bad_key_arguments_are_refused(self):
        self.assert_refused(action='key', key='menu')
        self.assert_refused(action='key', key='HOME')
        self.assert_refused(action='key', key=1)
        self.assert_refused(action='key')
        self.assert_refused(action='key', key='home', extra=1)

    def test_a_failing_touch_device_fails_a_key_too(self):
        self.panel.failure = TouchPanelError('no uinput')
        with self.assertRaises(ActionError) as raised:
            self.run_body(action='key', key='home')
        self.assertEqual(raised.exception.status_code, 500)

    def test_bad_touch_arguments_are_refused(self):
        self.assert_refused(action='touch', phase='tap', x=1, y=1)
        self.assert_refused(action='touch', phase='down', x=480, y=1)
        self.assert_refused(action='touch', phase='down', x=1, y=272)
        self.assert_refused(action='touch', phase='down', x=-1, y=1)
        self.assert_refused(action='touch', phase='down', x=1.5, y=1)
        self.assert_refused(action='touch', phase='down', x=True, y=1)
        self.assert_refused(action='touch', phase='down', x=1)
        self.assert_refused(action='touch', phase='up')

    def test_a_touch_out_of_sequence_is_a_bad_request(self):
        self.panel.failure = TouchSequenceError('move without a finger down')
        with self.assertRaises(ActionError) as raised:
            self.run_body(action='touch', phase='move', x=1, y=1)
        self.assertEqual((raised.exception.status_code, str(raised.exception)), (400, 'move without a finger down'))

    def test_a_failing_touch_device_is_an_internal_error(self):
        self.panel.failure = TouchPanelError('cannot open /dev/uinput (is the uinput module loaded?)\nno such file')
        with self.assertRaises(ActionError) as raised:
            self.run_body(action='touch', phase='down', x=1, y=1)
        self.assertEqual(raised.exception.status_code, 500)
        self.assertNotIn('\n', str(raised.exception))

    def test_a_number_too_large_for_a_float_is_refused(self):
        self.assert_refused(action='set_weather', outdoor_celsius=10 ** 400, rain_24h_mm=0, forecast_24h_mm=0)

    def test_a_setting_named_like_the_method_receiver_is_refused(self):
        self.assert_refused(action='save_settings', settings={'self': 1})

    def test_save_zone_and_program_are_converted(self):
        self.run_body(action='save_zone', zone=ZONE)
        self.run_body(action='save_program', program=PROGRAM)
        (zone_name, (zone,), _), (program_name, (program,), _) = self.api.calls
        self.assertEqual((zone_name, zone.id, zone.name), ('save_zone', 3, 'Lawn'))
        self.assertEqual((program_name, program.id, program.start_minute), ('save_program', 0, 360))

    def test_weather_is_stamped_with_now_and_sent_as_station(self):
        self.run_body(action='set_weather', outdoor_celsius=12, rain_24h_mm=0.5, forecast_24h_mm=0)
        self.run_body(action='clear_weather')
        self.assertEqual(self.api.calls, [
            ('set_weather', (Weather(12.0, 0.5, 0.0, NOW), 'station'), {}),
            ('set_weather', (None, 'station'), {})])

    def test_device_actions_reach_the_device(self):
        self.run_body(action='shift_clock', seconds=-3600)
        self.run_body(action='set_network_time', enabled=True)
        self.run_body(action='set_network_time', enabled=False)
        self.run_body(action='restart_unit', unit='hosepipe-valved')
        self.run_body(action='kill_unit', unit='hosepipe-irrigationd')
        self.run_body(action='set_network', up=True)
        self.run_body(action='set_network', up=False)
        self.run_body(action='power_cut')
        self.assertEqual([call[:2] for call in self.device.calls], [
            ('shift_clock', (-3600,)), ('start_network_time', ()), ('stop_network_time', ()),
            ('restart_unit', ('hosepipe-valved',)), ('kill_unit', ('hosepipe-irrigationd',)),
            ('bring_network_up', ()), ('bring_network_down', ()), ('power_cut', ())])
        self.assertEqual(self.api.calls, [])

    def test_refusals_call_nothing(self):
        self.assert_refused(action='no_such_action')
        self.assert_refused()
        self.assert_refused(action=['stop'])
        self.assert_refused(action='stop', extra=1)
        self.assert_refused(action='start_zone', zone=3)
        self.assert_refused(action='start_zone', zone='3', minutes=5)
        self.assert_refused(action='start_zone', zone=True, minutes=5)
        self.assert_refused(action='start_zone', zone=3.0, minutes=5)
        self.assert_refused(action='start_zone', zone=0, minutes=5)
        self.assert_refused(action='start_zone', zone=13, minutes=5)
        self.assert_refused(action='start_zone', zone=1, minutes=61)
        self.assert_refused(action='run_program', program_id=0)
        self.assert_refused(action='save_zone', zone='x')
        self.assert_refused(action='save_settings', settings=[])
        self.assert_refused(action='set_weather', outdoor_celsius=float('nan'), rain_24h_mm=0, forecast_24h_mm=0)
        self.assert_refused(action='set_weather', outdoor_celsius=float('inf'), rain_24h_mm=0, forecast_24h_mm=0)
        self.assert_refused(action='set_weather', outdoor_celsius=True, rain_24h_mm=0, forecast_24h_mm=0)
        self.assert_refused(action='shift_clock', seconds=0)
        self.assert_refused(action='shift_clock', seconds=31536001)
        self.assert_refused(action='shift_clock', seconds=-31536001)
        self.assert_refused(action='set_network_time', enabled=1)
        self.assert_refused(action='set_network', up='yes')
        self.assert_refused(action='restart_unit', unit='sshd')
        self.assert_refused(action='kill_unit', unit='hosepipe-mqtt')

    def test_shift_clock_limits_are_accepted(self):
        self.run_body(action='shift_clock', seconds=31536000)
        self.run_body(action='shift_clock', seconds=-31536000)
        self.assertEqual(len(self.device.calls), 2)

    def test_daemon_validation_is_a_bad_request(self):
        self.api.failure = ValidationError('program.name is too long')
        with self.assertRaises(ActionError) as raised:
            self.run_body(action='stop')
        self.assertEqual((raised.exception.status_code, str(raised.exception)), (400, 'program.name is too long'))

    def test_invalid_zone_json_is_a_bad_request(self):
        with self.assertRaises(ActionError) as raised:
            self.run_body(action='save_zone', zone={'id': 99, 'used': True})
        self.assertEqual(raised.exception.status_code, 400)

    def test_daemon_trouble_is_unavailable(self):
        for failure in (ApiUnavailableError('no socket'), ApiError('internal'), StoreError('disk'),
                        StoreBusyError('busy'), ValveError('stuck')):
            self.api.failure = failure
            with self.assertRaises(ActionError) as raised:
                self.run_body(action='stop')
            self.assertEqual(raised.exception.status_code, 503, failure)

    def test_device_failure_is_an_internal_error(self):
        self.device.failure = DeviceControlError('systemctl restart failed\nsecond line')
        with self.assertRaises(ActionError) as raised:
            self.run_body(action='restart_unit', unit='hosepipe-valved')
        self.assertEqual((raised.exception.status_code, str(raised.exception)),
                         (500, 'systemctl restart failed second line'))


if __name__ == '__main__':
    unittest.main()
