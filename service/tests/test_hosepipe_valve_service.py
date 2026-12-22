import unittest

from hosepipe import valve_protocol
from hosepipe.valve_protocol import Operation, ValveRequest
from hosepipe.valve_service import REMEMBERED_REQUEST_COUNT, ValveService
from hosepipe.hardware.contract import ZONE_TO_BIT, Settings, ZoneError, ZoneRun
from hosepipe.hardware.simulator import SimulatedRegisterLines
from hosepipe.hardware.valve_bank import ValveBank
from hosepipe.hardware.zone_controller import ZoneController


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def open_line(request_id, zone=1, seconds=60):
    return valve_protocol.encode_request(ValveRequest(request_id, Operation.OPEN, zone, seconds))


def close_line(request_id):
    return valve_protocol.encode_request(ValveRequest(request_id, Operation.CLOSE))


def state_line(request_id):
    return valve_protocol.encode_request(ValveRequest(request_id, Operation.STATE))


class SimulatedHardwareCase(unittest.TestCase):
    def setUp(self):
        self.lines = SimulatedRegisterLines()
        self.bank = ValveBank(self.lines)
        self.bank.start()
        self.clock = FakeClock()
        self.controller = ZoneController(
            self.bank, Settings(max_zone_seconds=600), self.clock)
        self.service = ValveService(self.controller)

    def handle(self, line):
        return valve_protocol.decode_reply(self.service.handle_line(line))


class ValveServiceOnSimulatedHardwareTest(SimulatedHardwareCase):
    def test_open_reports_the_state_after_opening(self):
        reply = self.handle(open_line('a', zone=3, seconds=60))
        self.assertTrue(reply.ok)
        self.assertEqual((reply.state.zone, reply.state.remaining_seconds), (3, 60))
        self.assertEqual(self.bank.open_zone_number, 3)

    def test_state_changes_nothing(self):
        self.handle(open_line('a', zone=3, seconds=60))
        self.clock.now += 10
        reply = self.handle(state_line('s'))
        self.assertEqual((reply.state.zone, reply.state.remaining_seconds), (3, 50))

    def test_close_closes(self):
        self.handle(open_line('a'))
        reply = self.handle(close_line('b'))
        self.assertTrue(reply.ok)
        self.assertEqual((reply.state.zone, reply.state.remaining_seconds), (0, 0))
        self.assertIsNone(self.bank.open_zone_number)

    def test_seconds_are_clamped_to_the_configured_maximum(self):
        reply = self.handle(open_line('a', seconds=99999))
        self.assertEqual(reply.state.remaining_seconds, 600)

    def test_switching_zones_leaves_only_the_new_one_open(self):
        self.handle(open_line('a', zone=1))
        reply = self.handle(open_line('b', zone=2))
        self.assertEqual(reply.state.zone, 2)
        self.assertEqual(self.lines.valve_outputs, 1 << ZONE_TO_BIT[2])

    def test_zone_error_gives_ok_false_with_the_text(self):
        class Refusing:
            current_run = None

            def open_zone(self, zone, seconds):
                raise ZoneError('refused')

            def remaining_seconds(self):
                return 0

        reply = valve_protocol.decode_reply(ValveService(Refusing()).handle_line(open_line('a')))
        self.assertEqual((reply.ok, reply.error), (False, 'refused'))

    def test_garbage_line_gives_ok_false_with_id_question_mark(self):
        for line in (b'not json\n', b'{"id":"x","op":"explode"}\n', b'\xff\xfe\n', b'[]\n'):
            with self.subTest(line=line):
                reply = self.handle(line)
                self.assertFalse(reply.ok)
                self.assertEqual(reply.request_id, '?')
                self.assertNotEqual(reply.error, '')

    def test_garbage_reply_carries_the_current_state(self):
        self.handle(open_line('a', zone=4, seconds=60))
        self.assertEqual(self.handle(b'junk\n').state.zone, 4)

    def test_retried_open_does_not_restart_the_run(self):
        self.handle(open_line('a', seconds=60))
        self.clock.now += 20
        reply = self.handle(open_line('a', seconds=60))
        self.assertTrue(reply.ok)
        self.assertEqual(reply.state.remaining_seconds, 40)  # refreshed, not restarted
        self.assertEqual(self.controller.current_run.ends_at, 1060.0)

    def test_a_late_duplicate_close_closes_a_later_run(self):
        self.handle(open_line('a', zone=1))
        self.handle(close_line('c'))
        self.handle(open_line('b', zone=2))
        reply = self.handle(close_line('c'))  # closing is always safe, so every close is executed
        self.assertTrue(reply.ok)
        self.assertEqual(reply.state.zone, 0)
        self.assertIsNone(self.bank.open_zone_number)

    def test_an_open_that_reuses_the_id_of_a_close_is_refused(self):
        self.handle(close_line('c'))
        reply = self.handle(open_line('c', zone=2))
        self.assertFalse(reply.ok)
        self.assertIsNone(self.bank.open_zone_number)

    def test_a_close_that_reuses_the_id_of_an_open_still_closes(self):
        self.handle(open_line('a', zone=1, seconds=900))
        reply = self.handle(close_line('a'))
        self.assertTrue(reply.ok)
        self.assertEqual(reply.state.zone, 0)
        self.assertIsNone(self.controller.current_run)

    def test_an_open_that_reuses_an_id_for_another_request_is_refused_without_acting(self):
        self.handle(open_line('a', zone=1, seconds=60))
        for label, line in (('other zone', open_line('a', zone=2, seconds=60)), ('other duration', open_line('a', zone=1, seconds=900))):
            with self.subTest(label):
                reply = self.handle(line)
                self.assertFalse(reply.ok)
                self.assertIn('already used', reply.error)
                self.assertEqual((reply.state.zone, self.controller.current_run.ends_at), (1, 1060.0))

    def test_state_requests_are_not_remembered(self):
        self.handle(state_line('s'))
        self.handle(open_line('s', zone=2))  # same id, but the state request was not remembered
        self.assertEqual(self.bank.open_zone_number, 2)

    def test_the_65th_request_id_evicts_the_first(self):
        self.handle(open_line('first', zone=1))
        for number in range(REMEMBERED_REQUEST_COUNT):
            self.handle(close_line(f'close-{number}'))
        self.handle(open_line('first', zone=5))  # forgotten, so it acts again
        self.assertEqual(self.bank.open_zone_number, 5)

    def test_the_64th_request_id_is_still_remembered(self):
        self.handle(open_line('first', zone=1))
        for number in range(REMEMBERED_REQUEST_COUNT - 1):
            self.handle(close_line(f'close-{number}'))
        self.handle(open_line('first', zone=5))
        self.assertIsNone(self.bank.open_zone_number)

    def test_tick_closes_an_expired_zone_only(self):
        self.handle(open_line('a', seconds=30))
        self.clock.now += 29
        self.service.tick()
        self.assertEqual(self.bank.open_zone_number, 1)
        self.clock.now += 1
        self.service.tick()
        self.assertIsNone(self.bank.open_zone_number)
        self.assertEqual(self.lines.valve_outputs, 0)


class BrokenController:
    def __init__(self, close_error=None):
        self.current_run = ZoneRun(2, 0.0, 10.0)
        self.close_calls = 0
        self.close_error = close_error

    def open_zone(self, zone, seconds):
        raise OSError('gpio gone')

    def close_zone(self):
        self.close_calls += 1
        if self.close_error:
            raise self.close_error
        self.current_run = None

    def remaining_seconds(self):
        return 0


class UnexpectedFailureTest(unittest.TestCase):
    def test_unexpected_exception_forces_a_close_and_reports_it(self):
        controller = BrokenController()
        with self.assertLogs('hosepipe.valve_service', 'ERROR'):
            reply = valve_protocol.decode_reply(ValveService(controller).handle_line(open_line('a')))
        self.assertFalse(reply.ok)
        self.assertIn('gpio gone', reply.error)
        self.assertEqual(controller.close_calls, 1)
        self.assertEqual(reply.state.zone, 0)

    def test_a_failing_forced_close_still_gets_a_reply(self):
        controller = BrokenController(close_error=OSError('still gone'))
        with self.assertLogs('hosepipe.valve_service', 'ERROR'):
            reply = valve_protocol.decode_reply(ValveService(controller).handle_line(open_line('a')))
        self.assertFalse(reply.ok)
        self.assertIn('gpio gone', reply.error)


if __name__ == '__main__':
    unittest.main()
