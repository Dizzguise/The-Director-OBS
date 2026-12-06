"""Offline regression for websocket-client close racing a partial scene write."""
import json
import socket
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from websocket import ABNF, WebSocket

from director import OBS_IO_TIMEOUT, Controller, OBSClient, validate_config


class ManualTimer:
    """Keep deadline ordering explicit without starting any timer threads."""
    instances = []

    def __init__(self, interval, function):
        self.interval, self.function = interval, function
        self.daemon = False
        self.started = False
        self.cancelled = False
        self.instances.append(self)

    def start(self):
        self.started = True

    def cancel(self):
        self.cancelled = True

    def fire(self):
        self.function()


class PartialWriteSocket:
    """Accept one byte, then stall until shutdown; no network is involved."""
    def __init__(self):
        self._closed = False
        self.timeout = None
        self.armed = False
        self.partial_sent = False
        self.stalled = threading.Event()
        self.release = threading.Event()
        self.shutdown_called = threading.Event()
        self.shutdown_modes = []

    def gettimeout(self):
        return self.timeout

    def settimeout(self, timeout):
        self.timeout = timeout

    def send(self, data):
        if self._closed or self.shutdown_called.is_set():
            raise ConnectionError("Mock socket has been shut down")
        if not self.armed:
            return len(data)
        if not self.partial_sent:
            self.partial_sent = True
            return 1
        self.stalled.set()
        if not self.release.wait(3):
            raise TimeoutError("Test did not release the partial write")
        raise ConnectionError("Mock socket write interrupted")

    def shutdown(self, how):
        self.shutdown_modes.append(how)
        self.shutdown_called.set()
        self.release.set()

    def close(self):
        self._closed = True
        self.release.set()


class ClosingWebSocket(WebSocket):
    """Use the installed library's actual send and close implementations."""
    def __init__(self, raw_socket):
        super().__init__(enable_multithread=True)
        self.sock = raw_socket
        self.connected = True
        self.ready = threading.Event()
        self.close_entered = threading.Event()
        self.reads = 0
        self.raw_socket = raw_socket

    def send(self, payload, opcode=ABNF.OPCODE_TEXT):
        if opcode == ABNF.OPCODE_CLOSE:
            # websocket-client.close() has already cleared connected here,
            # before send_frame() can acquire the stalled writer's lock.
            self.close_entered.set()
        return super().send(payload, opcode)

    def recv(self):
        self.reads += 1
        if self.reads == 1:
            return json.dumps({"op": 0, "d": {}})
        if self.reads == 2:
            return json.dumps({"op": 2, "d": {}})
        self.raw_socket.armed = True
        self.ready.set()
        if not self.raw_socket.stalled.wait(3):
            raise TimeoutError("Test did not start the scene write")
        raise ConnectionError("Mock receive failure while scene write stalls")


class CloseDeadlineTests(unittest.TestCase):
    def test_close_cannot_disable_write_deadline_and_reconnect_cannot_reenable(self):
        class StopDriver(BaseException):
            pass

        ManualTimer.instances = []
        raw_socket = PartialWriteSocket()
        ws = ClosingWebSocket(raw_socket)
        replacement = Mock()
        replacement.recv.side_effect = [
            json.dumps({"op": 0, "d": {}}),
            json.dumps({"op": 2, "d": {}}),
        ]
        controller = Controller(SimpleNamespace(data=validate_config({
            "mappings": [{"phrase": "camera", "scene": "Camera"}],
            "cooldown_seconds": 0,
        })))
        connections = []
        reconnected = threading.Event()
        driver_done, writer_done = threading.Event(), threading.Event()
        failures = []

        def on_connection(connected, error):
            controller.connection(connected, error)
            connections.append((connected, controller.enabled))
            if connected and sum(state for state, _ in connections) == 2:
                reconnected.set()
                raise StopDriver()

        client = OBSClient("127.0.0.1", 4455, "", controller.event, on_connection)
        controller.obs = client

        def drive_connection():
            try:
                client.run()
            except StopDriver:
                pass
            except BaseException as exc:
                failures.append(exc)
            finally:
                driver_done.set()

        def dispatch_scene():
            try:
                controller.process("director camera", controller.generation,
                                   time.monotonic() - 0.1)
            except BaseException as exc:
                failures.append(exc)
            finally:
                writer_done.set()

        driver = threading.Thread(target=drive_connection, daemon=True)
        writer = threading.Thread(target=dispatch_scene, daemon=True)
        with patch("director.threading.Timer", ManualTimer), \
                patch("director.socket.create_connection", side_effect=[raw_socket, Mock()]), \
                patch("websocket.create_connection", side_effect=[ws, replacement]) as connect, \
                patch("director.time.sleep"), patch("director.logging.warning"):
            driver.start()
            try:
                self.assertTrue(ws.ready.wait(1), "Initial OBS handshake did not finish")
                controller.set_enabled(True)
                writer.start()
                self.assertTrue(raw_socket.stalled.wait(1), "Scene write did not stall")
                self.assertTrue(ws.close_entered.wait(1), "Receive failure did not enter close")
                self.assertFalse(ws.connected,
                                 "Regression requires close to clear connected before deadline")
                self.assertTrue(writer.is_alive(), "Write exited before deadline was fired")
                self.assertTrue(driver.is_alive(), "Close must still wait on the send lock")

                watchdog = ManualTimer.instances[-1]
                self.assertEqual(watchdog.interval, OBS_IO_TIMEOUT)
                self.assertTrue(watchdog.started)
                watchdog.fire()

                self.assertTrue(raw_socket.shutdown_called.wait(1),
                                "Deadline skipped the original socket after close cleared connected")
                self.assertTrue(writer_done.wait(1), "Deadline did not release the stalled writer")
                self.assertTrue(reconnected.wait(1), "Close did not release the reconnect loop")
                self.assertTrue(driver_done.wait(1), "Mock reconnect driver did not exit")
                self.assertTrue(watchdog.cancelled)
                shutdown_count = len(raw_socket.shutdown_modes)
                watchdog.fire()
                self.assertEqual(len(raw_socket.shutdown_modes), shutdown_count,
                                 "A late watchdog must not abort a completed write")
            finally:
                raw_socket.release.set()
                driver.join(3)
                if writer.ident is not None:
                    writer.join(3)

        self.assertFalse(writer.is_alive(), "Writer retained its transport lock")
        self.assertFalse(driver.is_alive(), "Close/reconnect driver did not exit")
        self.assertEqual(failures, [])
        self.assertTrue(raw_socket.partial_sent)
        self.assertTrue(raw_socket.shutdown_modes)
        self.assertTrue(all(mode == socket.SHUT_RDWR for mode in raw_socket.shutdown_modes))
        self.assertEqual(connect.call_count, 2)
        self.assertIn((False, False), connections)
        self.assertEqual([enabled for connected, enabled in connections if connected],
                         [False, False], "Reconnect must leave automatic switching disabled")
        self.assertFalse(controller.enabled)
        self.assertIsNone(controller.pending_scene)
        self.assertIsNone(controller.pending_id)
        self.assertEqual(client.pending, {})
        self.assertIsNone(client.ws)
        acquired = client.send_lock.acquire(blocking=False)
        self.assertTrue(acquired, "Failed partial write retained send serialization")
        if acquired:
            client.send_lock.release()
        replacement.send.assert_called_once()
        identify = json.loads(replacement.send.call_args.args[0])
        self.assertEqual(identify["op"], 1,
                         "Reconnect must not emit a new scene request")


if __name__ == "__main__":
    unittest.main()
