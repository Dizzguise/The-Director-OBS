"""Offline dispatch races; every thread is controlled by explicit test gates."""
import json
import socket
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from director import (OBS_IO_TIMEOUT, Controller, DispatchCancelled, OBSClient,
                      validate_config)


class GatedTransport:
    """Pause either before admission or during an already admitted write."""
    def __init__(self, before_admission=False, fail=False):
        self.before_admission = before_admission
        self.fail = fail
        self.entered = threading.Event()
        self.release = threading.Event()
        self.writes = []
        self.admitted = None

    def send_request(self, name, data=None, callback=None, *, admit=None):
        def wait_for_release():
            self.entered.set()
            if not self.release.wait(3):
                raise TimeoutError("Test did not release transport")

        if self.before_admission:
            wait_for_release()
        self.admitted = admit is None or admit()
        if not self.admitted:
            raise DispatchCancelled()
        if not self.before_admission:
            wait_for_release()
        if self.fail:
            raise TimeoutError("OBS send timed out")
        self.writes.append((name, data))
        if callback:
            callback({"requestStatus": {"result": False, "comment": "late response"}})


class ControllerDispatchSafetyTests(unittest.TestCase):
    def setUp(self):
        timer_patch = patch("director.threading.Timer")
        timer_patch.start()
        self.addCleanup(timer_patch.stop)
        self.controller = Controller(SimpleNamespace(data=validate_config({
            "mappings": [{"phrase": "camera", "scene": "Camera"}],
            "cooldown_seconds": 0,
        })))
        self.controller.connection(True, "")
        self.controller.set_enabled(True)
        self.failures = []
        self.workers = []
        self.gates = []
        self.addCleanup(self.finish_workers)

    def finish_workers(self):
        for gate in self.gates:
            gate.set()
        for worker in self.workers:
            worker.join(3)
            self.assertFalse(worker.is_alive(), "Dispatch worker did not finish")
        self.assertEqual(self.failures, [])

    def start_worker(self, action):
        completed = threading.Event()

        def run():
            try:
                action()
            except BaseException as exc:
                self.failures.append(exc)
            finally:
                completed.set()

        worker = threading.Thread(target=run, daemon=True)
        self.workers.append(worker)
        worker.start()
        return completed

    def start_dispatch(self, transport):
        self.controller.obs = transport
        self.gates.append(transport.release)
        generation = self.controller.generation
        ended = time.monotonic() - 0.1
        completed = self.start_worker(
            lambda: self.controller.process("director camera", generation, ended))
        self.assertTrue(transport.entered.wait(1), "Dispatch never reached transport")
        return completed

    def test_emergency_stop_returns_during_admitted_stalled_send(self):
        transport = GatedTransport()
        completed = self.start_dispatch(transport)
        stopped = self.start_worker(self.controller.emergency_stop)
        self.assertTrue(stopped.wait(0.5), "Emergency stop waited on OBS send")
        self.assertFalse(self.controller.enabled)
        self.assertTrue(self.controller.emergency_latched)
        self.assertIsNone(self.controller.pending_scene)
        transport.release.set()
        self.assertTrue(completed.wait(1))
        # Admission commits the request as in flight; it cannot be retracted.
        self.assertTrue(transport.admitted)
        self.assertEqual(len(transport.writes), 1)
        self.assertEqual(self.controller.last_event,
                         "Emergency stop active; reset before enabling")
        self.assertEqual(self.controller.error, "")

    def test_manual_override_returns_during_admitted_stalled_send(self):
        transport = GatedTransport()
        completed = self.start_dispatch(transport)
        overridden = self.start_worker(lambda: self.controller.event(
            "CurrentProgramSceneChanged", {"sceneName": "Operator"}))
        self.assertTrue(overridden.wait(0.5), "Operator event waited on OBS send")
        self.assertEqual(self.controller.scene, "Operator")
        self.assertGreater(self.controller.override_until, time.monotonic())
        transport.release.set()
        self.assertTrue(completed.wait(1))
        self.assertIsNone(self.controller.pending_scene)
        self.assertEqual(self.controller.last_event,
                         "Operator scene change: automatic switching paused")
        self.assertEqual(self.controller.error, "")

    def test_stop_rejects_dispatch_waiting_for_transport_admission(self):
        transport = GatedTransport(before_admission=True)
        completed = self.start_dispatch(transport)
        stopped = self.start_worker(self.controller.emergency_stop)
        self.assertTrue(stopped.wait(0.5), "Queued dispatch blocked emergency stop")
        transport.release.set()
        self.assertTrue(completed.wait(1))
        self.assertFalse(transport.admitted)
        self.assertEqual(transport.writes, [])

    def test_manual_override_rejects_dispatch_waiting_for_admission(self):
        transport = GatedTransport(before_admission=True)
        completed = self.start_dispatch(transport)
        overridden = self.start_worker(lambda: self.controller.event(
            "CurrentProgramSceneChanged", {"sceneName": "Operator"}))
        self.assertTrue(overridden.wait(0.5), "Queued dispatch blocked operator event")
        transport.release.set()
        self.assertTrue(completed.wait(1))
        self.assertFalse(transport.admitted)
        self.assertEqual(transport.writes, [])

    def test_same_target_manual_event_before_admission_is_operator_override(self):
        transport = GatedTransport(before_admission=True)
        completed = self.start_dispatch(transport)
        overridden = self.start_worker(lambda: self.controller.event(
            "CurrentProgramSceneChanged", {"sceneName": "Camera"}))
        self.assertTrue(overridden.wait(0.5))
        transport.release.set()
        self.assertTrue(completed.wait(1))
        self.assertFalse(transport.admitted)
        self.assertGreater(self.controller.override_until, time.monotonic())
        self.assertEqual(self.controller.last_event,
                         "Operator scene change: automatic switching paused")

    def test_disable_reenable_cannot_revive_queued_dispatch(self):
        transport = GatedTransport(before_admission=True)
        completed = self.start_dispatch(transport)

        def toggle():
            self.controller.set_enabled(False)
            self.controller.set_enabled(True)

        toggled = self.start_worker(toggle)
        self.assertTrue(toggled.wait(0.5), "Queued dispatch blocked disable")
        transport.release.set()
        self.assertTrue(completed.wait(1))
        self.assertTrue(self.controller.enabled)
        self.assertFalse(transport.admitted)
        self.assertEqual(transport.writes, [])

    def test_late_timeout_does_not_overwrite_emergency_stop(self):
        transport = GatedTransport(fail=True)
        completed = self.start_dispatch(transport)
        stopped = self.start_worker(self.controller.emergency_stop)
        self.assertTrue(stopped.wait(0.5), "Emergency stop waited on OBS timeout")
        transport.release.set()
        self.assertTrue(completed.wait(1))
        self.assertTrue(self.controller.emergency_latched)
        self.assertIsNone(self.controller.pending_scene)
        self.assertEqual(self.controller.last_event,
                         "Emergency stop active; reset before enabling")
        self.assertEqual(self.controller.error, "")

    def test_late_timeout_cannot_clear_a_newer_pending_command(self):
        transport = GatedTransport(fail=True)
        completed = self.start_dispatch(transport)

        def replace_pending():
            self.controller.set_enabled(False)
            self.controller.set_enabled(True)
            self.controller.obs = Mock()
            self.controller.obs.send_request.side_effect = (
                lambda *args, **kwargs: kwargs["admit"]())
            self.controller.process("director camera", self.controller.generation,
                                    time.monotonic())

        replaced = self.start_worker(replace_pending)
        self.assertTrue(replaced.wait(0.5), "Stalled send blocked fresh controller state")
        pending_id = self.controller.pending_id
        self.assertIsNotNone(pending_id)
        transport.release.set()
        self.assertTrue(completed.wait(1))
        self.assertEqual(self.controller.pending_id, pending_id)
        self.assertEqual(self.controller.pending_scene, "Camera")
        self.assertEqual(self.controller.error, "")


class TransportAdmissionSafetyTests(unittest.TestCase):
    def test_rejected_admission_sends_nothing_and_registers_no_callback(self):
        client = OBSClient("127.0.0.1", 4455, "", Mock(), Mock())
        client.ws = Mock()
        callback = Mock()
        admit = Mock(return_value=False)
        with self.assertRaises(DispatchCancelled):
            client.send_request("SetCurrentProgramScene", {"sceneName": "Camera"},
                                callback, admit=admit)
        admit.assert_called_once_with()
        client.ws.send.assert_not_called()
        callback.assert_not_called()
        self.assertEqual(client.pending, {})

    def test_admission_waits_for_send_serialization_and_uses_current_state(self):
        client = OBSClient("127.0.0.1", 4455, "", Mock(), Mock())
        client.ws = Mock()
        started, admission_called, completed = (threading.Event() for _ in range(3))
        allowed = [True]
        failures = []

        def admit():
            admission_called.set()
            return allowed[0]

        def dispatch():
            started.set()
            try:
                client.send_request("SetCurrentProgramScene", {"sceneName": "Camera"},
                                    Mock(), admit=admit)
            except DispatchCancelled:
                pass
            except BaseException as exc:
                failures.append(exc)
            finally:
                completed.set()

        client.send_lock.acquire()
        worker = threading.Thread(target=dispatch, daemon=True)
        worker.start()
        try:
            self.assertTrue(started.wait(1))
            self.assertFalse(admission_called.wait(0.05),
                             "Admission ran before acquiring transport serialization")
            allowed[0] = False
        finally:
            client.send_lock.release()
            worker.join(2)
        self.assertTrue(completed.is_set())
        self.assertEqual(failures, [])
        self.assertTrue(admission_called.is_set())
        client.ws.send.assert_not_called()
        self.assertEqual(client.pending, {})

    def test_send_timeout_does_not_leak_pending_callback_or_transport_lock(self):
        client = OBSClient("127.0.0.1", 4455, "", Mock(), Mock())
        client.ws = Mock()
        client.ws.send.side_effect = TimeoutError("OBS write deadline")
        with self.assertRaises(TimeoutError):
            client.send_request("SetCurrentProgramScene", {"sceneName": "Camera"},
                                Mock(), admit=lambda: True)
        self.assertEqual(client.pending, {})
        acquired = client.send_lock.acquire(blocking=False)
        self.assertTrue(acquired, "Send failure retained transport lock")
        if acquired:
            client.send_lock.release()

    def test_write_deadline_aborts_socket_and_removes_pending_callback(self):
        client = OBSClient("127.0.0.1", 4455, "", Mock(), Mock())
        client.ws = Mock()
        with patch("director.threading.Timer") as timer:
            # Fire the watchdog while send is still on the stack. No real timer
            # or blocked socket is required to exercise deadline expiry.
            client.ws.send.side_effect = lambda *args: timer.call_args.args[1]()
            with self.assertRaisesRegex(TimeoutError, "deadline"):
                client.send_request("SetCurrentProgramScene", {"sceneName": "Camera"},
                                    Mock(), admit=lambda: True)
            self.assertEqual(timer.call_args.args[0], OBS_IO_TIMEOUT)
            self.assertTrue(timer.return_value.daemon)
            timer.return_value.start.assert_called_once_with()
            timer.return_value.cancel.assert_called_once_with()
            client.ws.sock.shutdown.assert_called_with(socket.SHUT_RDWR)
            self.assertEqual(client.pending, {})
            aborts = client.ws.sock.shutdown.call_count
            timer.call_args.args[1]()
            self.assertEqual(client.ws.sock.shutdown.call_count, aborts,
                             "Completed deadline callback must not abort again")

    def test_completed_write_cancels_watchdog_and_late_callback_cannot_abort(self):
        client = OBSClient("127.0.0.1", 4455, "", Mock(), Mock())
        client.ws = Mock()
        with patch("director.threading.Timer") as timer:
            client.send_request("SetCurrentProgramScene", {"sceneName": "Camera"},
                                Mock(), admit=lambda: True)
            timer.return_value.cancel.assert_called_once_with()
            timer.call_args.args[1]()
            client.ws.sock.shutdown.assert_not_called()

    def test_run_bounds_socket_io_and_keeps_connection_through_idle_read_timeout(self):
        class IdleReadTimeout(Exception):
            pass

        class StopDriver(BaseException):
            pass

        ws = Mock()
        ws.recv.side_effect = [
            json.dumps({"op": 0, "d": {}}),
            json.dumps({"op": 2, "d": {}}),
            IdleReadTimeout(),
            json.dumps({"op": 5, "d": {
                "eventType": "CurrentProgramSceneChanged",
                "eventData": {"sceneName": "Operator"},
            }}),
            ConnectionError("end mocked connection"),
        ]
        events, connections = [], []

        def on_connection(connected, error):
            connections.append(connected)
            if not connected:
                raise StopDriver()

        websocket = SimpleNamespace(create_connection=Mock(return_value=ws),
                                    WebSocketTimeoutException=IdleReadTimeout)
        client = OBSClient("127.0.0.1", 4455, "",
                           lambda kind, data: events.append((kind, data)), on_connection)
        with patch.dict("sys.modules", {"websocket": websocket}), \
                patch("director.socket.create_connection"), \
                patch("director.logging.warning"):
            with self.assertRaises(StopDriver):
                client.run()
        self.assertGreater(OBS_IO_TIMEOUT, 0)
        self.assertLessEqual(OBS_IO_TIMEOUT, 5)
        ws.settimeout.assert_called_once_with(OBS_IO_TIMEOUT)
        self.assertEqual(connections, [True, False], "Idle reads must not reconnect")
        self.assertIn(("CurrentProgramSceneChanged", {"sceneName": "Operator"}), events)
        self.assertIsNone(client.ws)
        self.assertEqual(client.pending, {})


if __name__ == "__main__":
    unittest.main()
