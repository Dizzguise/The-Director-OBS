"""Real loopback WebSocket exchange against a small, scripted OBS 5 peer."""
import base64
import hashlib
import json
import os
import queue
import socket
import struct
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from director import Controller, DirectorService, OBSClient, validate_config
from obs_inputs import SUBSCRIPTIONS


class StopClient(BaseException):
    """End the reconnecting driver after its tested disconnect callback."""


def read_exact(connection, size):
    result = bytearray()
    while len(result) < size:
        chunk = connection.recv(size - len(result))
        if not chunk:
            raise ConnectionError("Peer closed an incomplete WebSocket frame")
        result.extend(chunk)
    return bytes(result)


def receive_json(connection):
    flags, length = read_exact(connection, 2)
    if flags != 0x81 or not length & 0x80:
        raise AssertionError("Expected a final masked client text frame")
    length &= 0x7F
    if length == 126:
        length = struct.unpack("!H", read_exact(connection, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", read_exact(connection, 8))[0]
    if length > 65536:
        raise AssertionError("Unexpectedly large client message")
    mask = read_exact(connection, 4)
    payload = read_exact(connection, length)
    return json.loads(bytes(value ^ mask[index % 4] for index, value in enumerate(payload)))


def send_json(connection, message):
    payload = json.dumps(message).encode("utf-8")
    length = len(payload)
    header = bytes((0x81, length)) if length < 126 else b"\x81\x7e" + struct.pack("!H", length)
    connection.sendall(header + payload)


def read_upgrade(connection):
    handshake = bytearray()
    while not handshake.endswith(b"\r\n\r\n"):
        handshake.extend(read_exact(connection, 1))
        if len(handshake) > 8192:
            raise AssertionError("Oversized upgrade request")
    return handshake


def complete_upgrade(connection, handshake):
    headers = dict(line.split(":", 1) for line in handshake.decode("ascii").split("\r\n")[1:] if ":" in line)
    headers = {key.lower(): value.strip() for key, value in headers.items()}
    accept = base64.b64encode(hashlib.sha1((headers["sec-websocket-key"] +
                                           "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
    connection.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                        "Connection: Upgrade\r\nSec-WebSocket-Accept: " + accept + "\r\n\r\n").encode())


class OBSWireIntegrationTests(unittest.TestCase):
    def test_scene_inventory_tracks_collection_and_rejects_stale_refresh(self):
        events = queue.Queue()
        stop = threading.Event()
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(3)
            client = OBSClient(*listener.getsockname(), "", lambda *event: events.put(event),
                               Mock(), stop_event=stop)
            thread = threading.Thread(target=client.run, daemon=True)
            thread.start()
            try:
                connection, _ = listener.accept()
                with connection:
                    connection.settimeout(3)
                    complete_upgrade(connection, read_upgrade(connection))
                    send_json(connection, {"op": 0, "d": {"rpcVersion": 1}})
                    self.assertEqual(receive_json(connection)["d"]["eventSubscriptions"], 2 | 4)
                    send_json(connection, {"op": 2, "d": {"negotiatedRpcVersion": 1}})

                    def request(kind):
                        data = receive_json(connection)["d"]
                        self.assertEqual(data["requestType"], kind)
                        return data

                    def answer(data, response):
                        send_json(connection, {"op": 7, "d": {
                            "requestId": data["requestId"], "requestStatus": {"result": True, "code": 100},
                            "responseData": response,
                        }})

                    def event(kind, data):
                        send_json(connection, {"op": 5, "d": {"eventType": kind, "eventData": data}})

                    first = "ddbab6af-a78a-4021-9444-0c28252580c1"
                    second = "a2743230-19cb-4451-8976-76ff5b43cd21"
                    studio = [{"sceneName": "Camera", "sceneUuid": first}]
                    backup = [{"sceneName": "Camera", "sceneUuid": second}]
                    answer(request("GetCurrentProgramScene"), {"currentProgramSceneName": "Starting"})
                    answer(request("GetSceneCollectionList"), {"currentSceneCollectionName": "Studio"})
                    answer(request("GetSceneList"), {"scenes": studio})
                    self.assertEqual(events.get(timeout=3)[0], "initial")
                    self.assertEqual(events.get(timeout=3), (
                        "SceneListChanged", {"collectionName": "Studio", "scenes": studio},
                    ))

                    event("SceneNameChanged", {"oldSceneName": "Camera", "sceneName": "Wide", "sceneUuid": first})
                    stale = request("GetSceneList")
                    event("CurrentSceneCollectionChanging", {"sceneCollectionName": "Backup"})
                    event("SceneListChanged", {"scenes": studio})
                    event("CurrentSceneCollectionChanged", {"sceneCollectionName": "Backup"})
                    program = request("GetCurrentProgramScene")
                    answer(stale, {"scenes": studio})
                    answer(program, {"currentProgramSceneName": "Camera", "currentProgramSceneUuid": second})
                    snapshot = request("GetSceneList")
                    event("SceneListChanged", {"scenes": backup})
                    answer(snapshot, {"scenes": studio})
                    event("Fence", {})
                    self.assertEqual(events.get(timeout=3)[0], "SceneNameChanged")
                    self.assertEqual(events.get(timeout=3)[0], "CurrentSceneCollectionChanging")
                    self.assertEqual(events.get(timeout=3), ("CurrentSceneCollectionChanged", {
                        "collectionName": "Backup", "currentProgramSceneName": "Camera",
                        "currentProgramSceneUuid": second,
                    }))
                    self.assertEqual(events.get(timeout=3), (
                        "SceneListChanged", {"collectionName": "Backup", "scenes": backup},
                    ))
                    self.assertEqual(events.get(timeout=3), ("Fence", {}))
                    client.send_request("SetCurrentProgramScene", {"sceneName": "Camera", "sceneUuid": second})
                    self.assertEqual(request("SetCurrentProgramScene")["requestData"], {"sceneUuid": second})
                    stop.set()
                    connection.shutdown(socket.SHUT_RDWR)
            finally:
                stop.set()
                thread.join(3)
            self.assertFalse(thread.is_alive())

    def test_stop_interrupts_upgrade_and_identification(self):
        for phase in ("http_upgrade", "obs_identification"):
            with self.subTest(phase=phase), socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen(1)
                listener.settimeout(3)
                stop = threading.Event()
                controller = Controller(SimpleNamespace(data=validate_config({"mappings": []})))
                client = OBSClient(*listener.getsockname(), "test-password", controller.event,
                                   controller.connection, require_auth=True, stop_event=stop)
                controller.obs = client
                thread = threading.Thread(target=client.run, daemon=True)
                service = DirectorService(controller, Mock(), "unused", stop, [thread])
                with patch("director.logging.warning"), patch("director.WORKER_STOP_TIMEOUT", 1):
                    thread.start()
                    try:
                        connection, _ = listener.accept()
                        with connection:
                            connection.settimeout(3)
                            handshake = read_upgrade(connection)
                            if phase == "obs_identification":
                                complete_upgrade(connection, handshake)
                                send_json(connection, {"op": 0, "d": {"rpcVersion": 1, "authentication":
                                                                      {"salt": "salt", "challenge": "challenge"}}})
                                self.assertEqual(receive_json(connection)["op"], 1)
                            with self.assertRaises(ConnectionError):
                                client.send_request("GetCurrentProgramScene")
                            service.stop()
                            self.assertFalse(thread.is_alive())
                            self.assertIsNone(client.transport_socket)
                            self.assertFalse(controller.connected)
                    finally:
                        stop.set()
                        thread.join(3)

    def test_authenticated_scene_switch_confirmation_and_disconnect(self):
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(3)
        port = listener.getsockname()[1]
        self.addCleanup(listener.close)
        allow_scene = threading.Event()
        allow_disconnect = threading.Event()
        initial_received = threading.Event()
        response_processed = threading.Event()
        scene_received = threading.Event()
        disconnected = threading.Event()
        failures = []
        observed = {}
        active = []
        controller = Controller(SimpleNamespace(data=validate_config({
            "mappings": [{"phrase": "camera", "scene": "Camera"}],
        })))
        self.addCleanup(controller.set_enabled, False)
        password = "local-integration-test-password"
        salt, challenge = "test-salt", "test-challenge"
        mic_uuid = "00f57f65-250d-4e13-aa04-25c89034f6ec"
        inventory_ready = threading.Event()

        def response(connection, request, data):
            send_json(connection, {"op": 7, "d": {
                "requestType": request["requestType"], "requestId": request["requestId"],
                "requestStatus": {"result": True, "code": 100}, "responseData": data,
            }})

        def peer():
            try:
                connection, _ = listener.accept()
                active.append(connection)
                with connection:
                    connection.settimeout(3)
                    complete_upgrade(connection, read_upgrade(connection))
                    send_json(connection, {"op": 0, "d": {"obsWebSocketVersion": "5.0.0", "rpcVersion": 1,
                                                          "authentication": {"salt": salt, "challenge": challenge}}})
                    observed["identify"] = receive_json(connection)
                    secret = base64.b64encode(hashlib.sha256((password + salt).encode()).digest()).decode()
                    expected_auth = base64.b64encode(hashlib.sha256((secret + challenge).encode()).digest()).decode()
                    self.assertEqual(observed["identify"], {"op": 1, "d": {
                        "rpcVersion": 1, "eventSubscriptions": SUBSCRIPTIONS, "authentication": expected_auth,
                    }})
                    send_json(connection, {"op": 2, "d": {"negotiatedRpcVersion": 1}})
                    request = receive_json(connection)
                    self.assertEqual(request["op"], 6)
                    self.assertEqual(request["d"]["requestType"], "GetCurrentProgramScene")
                    response(connection, request["d"], {"currentProgramSceneName": "Starting"})
                    for name, query, result in [
                        ("GetSceneCollectionList", {}, {"currentSceneCollectionName": "Studio"}),
                        ("GetInputList", {}, {"inputs": [{"inputName": "Operator", "inputUuid": mic_uuid,
                                                         "inputKind": "wasapi_input_capture"}]}),
                        ("GetSceneList", {}, {"scenes": [{"sceneName": "Starting"}, {"sceneName": "Camera"}]}),
                        ("GetSourceActive", {"sourceUuid": mic_uuid}, {"videoActive": True}),
                        ("GetInputMute", {"inputUuid": mic_uuid}, {"inputMuted": False}),
                    ]:
                        request = receive_json(connection)["d"]
                        self.assertEqual((request["requestType"], request["requestData"]), (name, query))
                        response(connection, request, result)
                    send_json(connection, {"op": 5, "d": {"eventType": "InventoryFence", "eventData": {}}})
                    request = receive_json(connection)
                    self.assertEqual(request["op"], 6)
                    self.assertEqual(request["d"]["requestType"], "SetCurrentProgramScene")
                    self.assertEqual(request["d"]["requestData"], {"sceneName": "Camera"})
                    observed["switch_request"] = request
                    response(connection, request["d"], {})
                    # This ordered event proves the client processed the request
                    # response before assertions about the still-pending scene.
                    send_json(connection, {"op": 5, "d": {"eventType": "TestResponseFence", "eventData": {}}})
                    if not allow_scene.wait(3):
                        raise AssertionError("Test did not permit scene confirmation")
                    send_json(connection, {"op": 5, "d": {"eventType": "CurrentProgramSceneChanged",
                                                          "eventData": {"sceneName": "Camera"}}})
                    if not allow_disconnect.wait(3):
                        raise AssertionError("Test did not permit socket closure")
                    connection.shutdown(socket.SHUT_RDWR)
            except BaseException as exc:
                failures.append(exc)

        def event(kind, data):
            if kind == "CurrentProgramSceneChanged":
                observed["confirmation_time"] = time.monotonic()
            controller.event(kind, data)
            if kind == "initial":
                initial_received.set()
            elif kind == "SceneListChanged":
                observed["collection"] = data["collectionName"]
            elif kind == "InventoryFence":
                inventory_ready.set()
            elif kind == "TestResponseFence":
                response_processed.set()
            elif kind == "CurrentProgramSceneChanged":
                scene_received.set()

        def connection(connected, error):
            controller.connection(connected, error)
            if not connected:
                disconnected.set()
                raise StopClient()

        client = OBSClient("127.0.0.1", port, password, event, connection)
        client.catalog = controller.inputs
        controller.obs = client

        def drive_client():
            try:
                client.run()
            except StopClient:
                pass
            except BaseException as exc:
                failures.append(exc)

        peer_thread = threading.Thread(target=peer, daemon=True)
        client_thread = threading.Thread(target=drive_client, daemon=True)

        def cleanup_threads():
            allow_scene.set()
            allow_disconnect.set()
            for connection_socket in active:
                try:
                    connection_socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            listener.close()
            peer_thread.join(timeout=3)
            client_thread.join(timeout=3)

        self.addCleanup(cleanup_threads)
        with patch.dict(os.environ, {"NO_PROXY": "127.0.0.1,localhost"}), patch("director.logging.warning"):
            peer_thread.start()
            client_thread.start()
            self.assertTrue(initial_received.wait(3), f"No initial scene; peer errors: {failures}")
            self.assertTrue(controller.connected)
            self.assertTrue(inventory_ready.wait(3), failures)
            self.assertEqual(observed["collection"], "Studio")
            self.assertEqual(controller.status()["scenes"], ["Starting", "Camera"])
            self.assertEqual(controller.inputs.selected(mic_uuid)["name"], "Operator")
            self.assertEqual(controller.scene, "Starting")
            controller.set_enabled(True)
            generation = controller.generation
            ended = time.monotonic() - 0.4
            controller.process("director camera", generation, ended)
            self.assertTrue(response_processed.wait(3), f"No scene request response; peer errors: {failures}")
            self.assertEqual(controller.scene, "Starting")
            self.assertEqual(controller.pending_scene, "Camera")
            self.assertIsNone(controller.latency_ms, "A request response alone must not confirm activation")
            allow_scene.set()
            self.assertTrue(scene_received.wait(3))
            self.assertEqual(controller.scene, "Camera")
            self.assertIsNone(controller.pending_scene)
            self.assertIsNone(controller.pending_ended)
            self.assertEqual(controller.last_event, "OBS switched to Camera")
            self.assertAlmostEqual(controller.latency_ms, (observed["confirmation_time"] - ended) * 1000, delta=25)
            self.assertGreaterEqual(controller.latency_ms, 400)
            self.assertTrue(controller.enabled)
            allow_disconnect.set()
            self.assertTrue(disconnected.wait(3))
            self.assertFalse(controller.connected)
            self.assertFalse(controller.enabled)
            self.assertGreater(controller.generation, generation)
            client_thread.join(timeout=3)
            peer_thread.join(timeout=3)
            self.assertFalse(client_thread.is_alive())
            self.assertFalse(peer_thread.is_alive())
            self.assertEqual(failures, [])


if __name__ == "__main__":
    unittest.main()
