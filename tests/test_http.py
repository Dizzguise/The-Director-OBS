"""Exercise the real loopback HTTP API with isolated temporary settings."""
import http.client
import json
import secrets
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

from director import AudioEngine, ConfigStore, Controller, create_dock_server, make_handler


class EndOfAudio(Exception):
    """End a scripted capture without opening a microphone."""


class HTTPIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config_path = Path(self.temp.name) / "config.json"
        self.controller = Controller(ConfigStore(self.config_path))
        self.input_device = {"name": "Test microphone", "hostapi": "Test audio", "channel": 0}
        self.token = secrets.token_urlsafe(32)
        self.authorization = f"Bearer {self.token}"
        self.server = create_dock_server(self.controller, 0, self.token)
        self.addCleanup(self.server.server_close)
        self.port = self.server.server_address[1]
        self.host = f"127.0.0.1:{self.port}"
        self.origin = f"http://{self.host}"
        self.thread = threading.Thread(target=lambda: self.server.serve_forever(poll_interval=0.01), daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)

    def stop_server(self):
        self.server.shutdown()
        self.thread.join(timeout=2)
        self.assertFalse(self.thread.is_alive(), "HTTP server thread did not stop")

    def ready_controller(self):
        # The real audio worker establishes readiness after opening this source.
        self.controller.store.data["input_device"] = dict(self.input_device)
        self.controller.connection(True, "")
        self.controller.model_status = "Listening"
        self.controller.source_status = "Ready"

    def enable_payload(self):
        return {"enabled": True, "generation": self.controller.generation}

    def test_collection_handoff_refuses_fresh_enable_until_program_is_known(self):
        self.ready_controller()
        self.controller.event("CurrentSceneCollectionChanging", {})
        status, _, body = self.request("POST", "/api/enabled", self.enable_payload())
        self.assertEqual(status, 400)
        self.assertIn("finish changing scene collections", json.loads(body)["error"])
        self.controller.event("CurrentSceneCollectionChanged", {"currentProgramSceneName": "Intro"})
        status, _, body = self.request("GET", "/api/status")
        self.assertEqual(status, 200)
        state = json.loads(body)
        self.assertFalse(state["collection_changing"])
        self.assertFalse(state["enabled"])
        self.assertEqual(state["scene"], "Intro")
        self.assertEqual(self.request("POST", "/api/enabled", self.enable_payload())[0], 200)

    def request(self, method, path, data=None, headers=None, *, authenticated=True):
        request_headers = {"Host": self.host}
        if authenticated:
            request_headers["Authorization"] = self.authorization
        body = None
        if method == "POST":
            request_headers.update({"Origin": self.origin, "Content-Type": "application/json"})
            body = json.dumps({} if data is None else data).encode()
        request_headers.update(headers or {})
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            connection.request(method, path, body=body, headers=request_headers)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def test_assets_are_served_with_restrictive_headers(self):
        for path, mime, marker in (("/", "text/html", b"<html"),
                                   ("/static/app.js", "text/javascript", b"fetch"),
                                   ("/static/style.css", "text/css", b"{")):
            with self.subTest(path=path):
                status, headers, body = self.request("GET", path, authenticated=False)
                self.assertEqual(status, 200)
                self.assertIn(mime, headers["Content-Type"])
                self.assertIn(marker, body)
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
                self.assertEqual(headers["Referrer-Policy"], "no-referrer")
                self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
                self.assertNotIn(self.token.encode(), body)

    def test_session_auth_protects_all_dock_data_and_controls(self):
        self.ready_controller()
        gets = ("status", "diagnostics", "config", "devices", "microphones")
        posts = ("config", "enabled", "stop", "rearm", "microphone-access", "voice-cue-check")
        for method, routes in (("GET", gets), ("POST", posts)):
            for route in routes:
                with self.subTest(method=method, route=route):
                    path = f"/api/{route}"
                    self.assertEqual(self.request(method, path, authenticated=False)[0], 401)
                    self.assertEqual(self.request(method, path, headers={"Authorization": "Bearer invalid"})[0], 401)
        self.assertFalse(self.controller.emergency_latched)
        self.assertFalse(self.controller.enabled)
        self.assertFalse(self.config_path.exists())

    def test_previous_session_capability_is_rejected(self):
        next_token = secrets.token_urlsafe(32)
        self.server.RequestHandlerClass = make_handler(self.controller, self.port, next_token)
        self.assertEqual(self.request("GET", "/api/status")[0], 401)
        self.assertEqual(self.request("GET", "/api/status", headers={"Authorization": f"Bearer {next_token}"})[0], 200)

    def test_idle_connection_expires_without_blocking_operator_requests(self):
        with patch("director.DOCK_IO_TIMEOUT", 0.1):
            with socket.create_connection(("127.0.0.1", self.port), timeout=2) as idle:
                self.assertEqual(idle.recv(1), b"")
        self.assertEqual(self.request("GET", "/api/status")[0], 200)

    def test_status_and_settings_are_readable_without_creating_file(self):
        status, _, body = self.request("GET", "/api/status")
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)["enabled"])
        status, _, body = self.request("GET", "/api/config")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["mappings"], [])
        self.assertFalse(self.config_path.exists())

    def test_same_origin_save_persists_only_to_temporary_config(self):
        config = {"mappings": [{"phrase": "camera", "scene": "Camera"}], "cooldown_seconds": 4}
        status, _, body = self.request("POST", "/api/config", config)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["mappings"], config["mappings"])
        self.assertEqual(ConfigStore(self.config_path).data["cooldown_seconds"], 4)
        status, _, body = self.request("GET", "/api/config")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["mappings"], config["mappings"])

    def test_voice_cue_check_uses_saved_wake_phrase_without_affecting_program(self):
        config = {"mappings": [{"phrase": "guest", "scene": "Guest"}], "wake_phrase": "studio"}
        self.assertEqual(self.request("POST", "/api/config", config)[0], 200)
        self.controller.obs = Mock()
        self.controller.scenes = ["Intro", "Guest"]
        self.controller.scene = "Intro"
        before = self.controller.status()
        saved = self.config_path.read_bytes()

        for phrase, expected in (("Studio, guest!", {"scene": "Guest", "available": True}),
                                 ("Director, guest", {"scene": None, "available": None}),
                                 ("Studio, guest please", {"scene": None, "available": None})):
            with self.subTest(phrase=phrase):
                status, _, body = self.request("POST", "/api/voice-cue-check", {"phrase": phrase})
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body), expected)

        self.assertEqual(self.controller.status(), before)
        self.assertEqual(self.config_path.read_bytes(), saved)
        self.assertEqual(self.controller.obs.mock_calls, [])

    def test_voice_cue_check_reports_inline_priority_and_scene_availability(self):
        config = {"mappings": [{"phrase": "guest", "scene": "Guest"},
                               {"phrase": "guest tonight", "scene": "Interview"}],
                  "require_wake_phrase": False}
        self.assertEqual(self.request("POST", "/api/config", config)[0], 200)
        for scenes, available in ((None, None), (["Intro", "Guest"], False)):
            with self.subTest(scenes=scenes):
                self.controller.scenes = scenes
                status, _, body = self.request("POST", "/api/voice-cue-check",
                                               {"phrase": "Our guest tonight is Alex."})
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body), {"scene": "Interview", "available": available})

    def test_voice_cue_check_rejects_invalid_input(self):
        for payload in ([], {}, {"phrase": 42}, {"phrase": "   "}, {"phrase": "a" * 501}):
            with self.subTest(payload=payload):
                self.assertEqual(self.request("POST", "/api/voice-cue-check", payload)[0], 400)

    def test_direct_picker_and_saved_endpoint_do_not_need_an_obs_input(self):
        hardware = {"mode": "device", "name": "Studio USB", "channel": 1,
                    "hostapi": "Windows WASAPI", "endpoint_id": "fixed-capture-id"}
        row = {"name": hardware["name"], "hostapi": hardware["hostapi"], "endpoint_id": hardware["endpoint_id"],
               "index": 17, "max_input_channels": 2}
        with patch("director.hardware_inputs", return_value=[row]):
            status, _, body = self.request("GET", "/api/microphones")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["devices"], [{k: v for k, v in row.items() if k != "index"}])
        self.assertEqual(self.controller.inputs.snapshot()["devices"], [])
        config = {"mappings": [{"phrase": "our guest tonight", "scene": "Guest"}], "input_device": hardware}
        status, _, _ = self.request("POST", "/api/config", config)
        self.assertEqual(status, 200)
        self.assertEqual(ConfigStore(self.config_path).data["input_device"], hardware)
        self.controller.connection(True, "")
        status, _, body = self.request("POST", "/api/enabled", self.enable_payload())
        self.assertEqual(status, 400)
        self.assertIn("microphone must be ready", json.loads(body)["error"])
        self.controller.model_status, self.controller.source_status = "Listening", "Ready"
        self.assertEqual(self.request("POST", "/api/enabled", self.enable_payload())[0], 200)

    def test_direct_picker_reports_indistinguishable_name_only_devices(self):
        row = {"name": "USB", "hostapi": "Core Audio", "max_input_channels": 1}
        with patch("director.hardware_inputs", return_value=[{**row, "index": 1}, {**row, "index": 2}]):
            status, _, body = self.request("GET", "/api/microphones")
        self.assertEqual(status, 200)
        result = json.loads(body)
        self.assertEqual(result["devices"], [])
        self.assertIn("share a device name", result["message"])

    def test_permission_action_needs_a_denial_and_a_same_origin_click(self):
        with patch("director.request_microphone_access", return_value="Choose in Settings") as request:
            self.assertEqual(self.request("POST", "/api/microphone-access", {})[0], 400)
            self.controller.microphone_access_needed = True
            self.assertTrue(json.loads(self.request("GET", "/api/status")[2])["microphone_access_needed"])
            self.assertEqual(self.request("GET", "/api/microphone-access")[0], 404)
            self.assertEqual(self.request("POST", "/api/microphone-access", {}, {"Origin": "https://example.org"})[0], 403)
            self.assertEqual(self.request("POST", "/api/microphone-access", {"url": "custom"})[0], 400)
            request.assert_not_called()
            status, _, body = self.request("POST", "/api/microphone-access", {})
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["message"], "Choose in Settings")
            request.assert_called_once_with()
            self.assertFalse(self.controller.enabled)
            self.assertTrue(self.controller.microphone_access_needed)

    def test_enable_and_emergency_stop_invalidate_in_flight_audio(self):
        self.ready_controller()
        status, _, body = self.request("POST", "/api/enabled", self.enable_payload())
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["enabled"])
        generation = self.controller.generation
        status, _, body = self.request("POST", "/api/stop")
        self.assertEqual(status, 200)
        state = json.loads(body)
        self.assertFalse(state["enabled"])
        self.assertTrue(state["emergency_latched"])
        self.assertIsInstance(state["emergency_id"], str)
        self.assertTrue(state["emergency_id"])
        self.assertGreater(self.controller.generation, generation)
        self.assertFalse(self.config_path.exists())

    def test_switching_wake_mode_preserves_wake_text_and_invalidates_old_audio(self):
        self.ready_controller()
        self.controller.obs = Mock()
        self.controller.set_enabled(True)
        config = dict(self.controller.store.data, wake_phrase="hey studio",
                      mappings=[{"phrase": "bring in the guest", "scene": "Guest"}])
        for required in (False, True):
            with self.subTest(required=required):
                generation = self.controller.generation
                status, _, _ = self.request("POST", "/api/config", dict(config, require_wake_phrase=required))
                self.assertEqual(status, 200)
                saved = ConfigStore(self.config_path).data
                self.assertIs(saved["require_wake_phrase"], required)
                self.assertEqual(saved["wake_phrase"], "hey studio")
                self.assertTrue(self.controller.enabled)
                with patch("director.time.monotonic", return_value=100):
                    self.controller.process("bring in the guest", generation, 99)
                    self.controller.obs.send_request.assert_not_called()
                    wrong = "bring in the guest" if required else "we bring in another guest tonight"
                    self.controller.process(wrong, self.controller.generation, 99)
                    self.controller.obs.send_request.assert_not_called()
                    reason = self.controller.diagnostics.snapshot()["entries"][-1]["message"]
                    self.assertIn("Expected wake phrase" if required else "No complete scene cue", reason)
                    right = "hey studio bring in the guest" if required else "time to bring in the guest now"
                    with patch("director.threading.Timer"):
                        self.controller.process(right, self.controller.generation, 99)
                    self.controller.obs.send_request.assert_called_once()
                self.controller.set_enabled(False)
                self.controller.set_enabled(True)
                self.controller.cooldown_until = 0
                self.controller.obs.reset_mock()

    def test_stop_rejects_an_enable_request_already_sent_but_not_fully_received(self):
        self.ready_controller()
        payload = json.dumps(self.enable_payload()).encode()
        pending = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            # Send an enable request before stop, withholding its final body
            # byte so the threaded handler cannot apply it until afterward.
            pending.putrequest("POST", "/api/enabled", skip_host=True)
            for name, value in {"Host": self.host, "Origin": self.origin,
                                "Authorization": self.authorization,
                                "Content-Type": "application/json", "Content-Length": str(len(payload))}.items():
                pending.putheader(name, value)
            pending.endheaders()
            pending.send(payload[:-1])
            status, _, body = self.request("POST", "/api/stop")
            self.assertEqual(status, 200)
            stopped = json.loads(body)
            pending.send(payload[-1:])
            response = pending.getresponse()
            self.assertEqual(response.status, 400)
            self.assertIn("Reset emergency stop", json.loads(response.read())["error"])
            self.assertFalse(self.controller.enabled)
            self.assertTrue(self.controller.emergency_latched)
            self.assertEqual(self.controller.emergency_id, stopped["emergency_id"])
        finally:
            pending.close()

    def test_rearm_requires_the_current_stop_identity(self):
        self.ready_controller()
        status, _, body = self.request("POST", "/api/stop")
        self.assertEqual(status, 200)
        current_id = json.loads(body)["emergency_id"]
        for token in (None, "", "wrong-stop-id", True, 123):
            with self.subTest(token=token):
                status, _, _ = self.request("POST", "/api/rearm", {"emergency_id": token})
                self.assertEqual(status, 400)
                self.assertFalse(self.controller.enabled)
                self.assertTrue(self.controller.emergency_latched)
                self.assertEqual(self.controller.emergency_id, current_id)

    def test_pre_stop_enable_delayed_past_reset_is_rejected_but_fresh_enable_succeeds(self):
        self.ready_controller()
        payload = json.dumps(self.enable_payload()).encode()
        stale_generation = self.controller.generation
        pending = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            pending.putrequest("POST", "/api/enabled", skip_host=True)
            for name, value in {"Host": self.host, "Origin": self.origin,
                                "Authorization": self.authorization,
                                "Content-Type": "application/json", "Content-Length": str(len(payload))}.items():
                pending.putheader(name, value)
            pending.endheaders()
            pending.send(payload[:-1])
            status, _, body = self.request("POST", "/api/stop")
            self.assertEqual(status, 200)
            token = json.loads(body)["emergency_id"]
            status, _, body = self.request("POST", "/api/rearm", {"emergency_id": token})
            self.assertEqual(status, 200)
            self.assertFalse(json.loads(body)["emergency_latched"])
            self.assertGreater(self.controller.generation, stale_generation)
            pending.send(payload[-1:])
            response = pending.getresponse()
            self.assertEqual(response.status, 400)
            response.read()
            self.assertFalse(self.controller.enabled)
            status, _, body = self.request("POST", "/api/enabled", self.enable_payload())
            self.assertEqual(status, 200)
            self.assertTrue(json.loads(body)["enabled"])
        finally:
            pending.close()

    def test_enable_requires_an_integer_current_generation(self):
        self.ready_controller()
        for generation in (None, True, "0", self.controller.generation - 1):
            with self.subTest(generation=generation):
                status, _, _ = self.request("POST", "/api/enabled", {"enabled": True, "generation": generation})
                self.assertEqual(status, 400)
                self.assertFalse(self.controller.enabled)

    def test_second_stop_invalidates_an_earlier_reset_request(self):
        self.ready_controller()
        status, _, body = self.request("POST", "/api/stop")
        self.assertEqual(status, 200)
        first_id = json.loads(body)["emergency_id"]
        status, _, body = self.request("POST", "/api/stop")
        self.assertEqual(status, 200)
        second_id = json.loads(body)["emergency_id"]
        self.assertNotEqual(first_id, second_id)
        status, _, _ = self.request("POST", "/api/rearm", {"emergency_id": first_id})
        self.assertEqual(status, 400)
        self.assertTrue(self.controller.emergency_latched)
        self.assertEqual(self.controller.emergency_id, second_id)
        self.assertFalse(self.controller.enabled)
        status, _, body = self.request("POST", "/api/rearm", {"emergency_id": second_id})
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)["emergency_latched"])
        self.assertFalse(json.loads(body)["enabled"])

    def test_valid_reset_remains_disabled_until_explicit_enable(self):
        self.ready_controller()
        status, _, _ = self.request("POST", "/api/enabled", self.enable_payload())
        self.assertEqual(status, 200)
        status, _, body = self.request("POST", "/api/stop")
        self.assertEqual(status, 200)
        current_id = json.loads(body)["emergency_id"]
        status, _, body = self.request("POST", "/api/rearm", {"emergency_id": current_id})
        self.assertEqual(status, 200)
        state = json.loads(body)
        self.assertFalse(state["enabled"])
        self.assertFalse(state["emergency_latched"])
        self.assertIsNone(state["emergency_id"])
        status, _, _ = self.request("POST", "/api/rearm", {"emergency_id": current_id})
        self.assertEqual(status, 400, "A consumed stop token must not be reusable")
        self.assertFalse(self.controller.enabled)
        status, _, body = self.request("POST", "/api/enabled", self.enable_payload())
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["enabled"])

    def test_foreign_origin_and_bad_host_cannot_change_state(self):
        cases = [{"Origin": "https://attacker.example"},
                 {"Origin": "null"},
                 {"Origin": ""},
                 {"Host": f"attacker.example:{self.port}", "Origin": f"http://attacker.example:{self.port}"},
                 {"Host": "127.0.0.1:1"},
                 {"Content-Type": "text/plain"}]
        for headers in cases:
            with self.subTest(headers=headers):
                status, _, _ = self.request("POST", "/api/enabled", self.enable_payload(), headers)
                self.assertEqual(status, 403)
                self.assertFalse(self.controller.enabled)
        status, _, _ = self.request("GET", "/api/status", headers={"Host": "attacker.example"})
        self.assertEqual(status, 403)

    def test_localhost_alias_requires_matching_origin(self):
        self.ready_controller()
        localhost = f"localhost:{self.port}"
        status, _, body = self.request("POST", "/api/enabled", self.enable_payload(),
                                       {"Host": localhost, "Origin": f"http://{localhost}"})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["enabled"])

    def test_enable_requires_both_obs_and_microphone_ready(self):
        for connected, model_status in ((False, "Starting"), (True, "Starting"), (False, "Listening")):
            with self.subTest(connected=connected, model_status=model_status):
                self.ready_controller()
                self.controller.connection(connected, "")
                self.controller.model_status = model_status
                status, _, _ = self.request("POST", "/api/enabled", self.enable_payload())
                self.assertEqual(status, 400)
                self.assertFalse(self.controller.enabled)

    def test_enable_requires_explicit_selection_and_ready_source(self):
        for selected, source_status in ((False, "Ready"), (True, "No input selected"),
                                        (True, "Changing input"), (True, "Input unavailable")):
            with self.subTest(selected=selected, source_status=source_status):
                self.ready_controller()
                self.controller.store.data["input_device"] = dict(self.input_device) if selected else None
                self.controller.source_status = source_status
                status, _, _ = self.request("POST", "/api/enabled", self.enable_payload())
                self.assertEqual(status, 400)
                self.assertFalse(self.controller.enabled)

    def change_channel_while_enabled(self):
        self.ready_controller()
        self.controller.obs = Mock()
        self.controller.store.data["mappings"] = [{"phrase": "camera", "scene": "Camera"}]
        status, _, _ = self.request("POST", "/api/enabled", self.enable_payload())
        self.assertEqual(status, 200)
        generation = self.controller.generation
        new_source = {**self.input_device, "channel": 1}
        config = {**self.controller.store.data, "input_device": new_source}
        status, _, body = self.request("POST", "/api/config", config)
        state = json.loads(body)
        self.assertEqual(status, 200)
        self.assertFalse(state["enabled"])
        self.assertEqual(state["source_status"], "Changing input")
        self.assertEqual(state["model_status"], "Ready")
        self.assertGreater(self.controller.generation, generation)
        self.assertEqual(ConfigStore(self.config_path).data["input_device"], new_source)
        status, _, _ = self.request("POST", "/api/enabled", self.enable_payload())
        self.assertEqual(status, 400)
        return new_source, generation

    def capture_new_channel(self, source, *, healthy=True):
        engine = AudioEngine(self.controller, "unused", "cpu", "int8", threshold=0.05)
        # Silent PCM can establish capture readiness without creating a cue.
        block = np.zeros((engine.FRAME, 2), dtype=np.float32)
        stream = Mock(route="Test audio", rate=16000, name=source["name"],
                      selected_channel=source["channel"], read_available=0)
        stream.read.side_effect = [(block, not healthy), EndOfAudio()]
        with self.assertRaises(EndOfAudio):
            engine.capture(stream, source, np, self.controller.audio_epoch)

    def test_channel_change_resumes_on_first_healthy_pcm_and_invalidates_old_audio(self):
        new_source, generation = self.change_channel_while_enabled()
        self.capture_new_channel(new_source, healthy=False)
        self.assertFalse(self.controller.enabled)
        self.capture_new_channel(new_source)
        state = json.loads(self.request("GET", "/api/status")[2])
        self.assertTrue(state["enabled"])
        self.assertEqual(state["source_status"], "Ready")
        self.assertEqual(state["model_status"], "Listening")
        with patch("director.time.monotonic", return_value=100):
            self.controller.process("director camera", generation, 99)
        self.controller.obs.send_request.assert_not_called()

    def test_late_audio_cannot_resume_switching(self):
        new_source, _ = self.change_channel_while_enabled()
        self.assertTrue(self.controller.status()["resuming"])
        with patch("director.time.monotonic", return_value=self.controller.resume_until + 1):
            self.capture_new_channel(new_source)
        self.assertFalse(self.controller.status()["resuming"])
        self.assertFalse(self.controller.enabled)

    def test_manual_disable_cancels_channel_change_resume(self):
        new_source, _ = self.change_channel_while_enabled()
        self.assertEqual(self.request("POST", "/api/enabled", {"enabled": False})[0], 200)
        self.capture_new_channel(new_source)
        self.assertEqual(self.controller.source_status, "Ready")
        self.assertFalse(self.controller.enabled)

    def test_emergency_stop_and_reset_cancel_channel_change_resume(self):
        new_source, _ = self.change_channel_while_enabled()
        status, _, body = self.request("POST", "/api/stop")
        self.assertEqual(status, 200)
        token = json.loads(body)["emergency_id"]
        self.assertEqual(self.request("POST", "/api/rearm", {"emergency_id": token})[0], 200)
        self.capture_new_channel(new_source)
        self.assertEqual(self.controller.source_status, "Ready")
        self.assertFalse(self.controller.enabled)

    def test_disconnect_and_reconnect_cancel_channel_change_resume(self):
        new_source, _ = self.change_channel_while_enabled()
        self.controller.connection(False, "Disconnected")
        self.controller.connection(True, "")
        self.capture_new_channel(new_source)
        self.assertEqual(self.controller.source_status, "Ready")
        self.assertFalse(self.controller.enabled)

    def test_removing_source_disables_and_clears_pending_switch(self):
        self.ready_controller()
        status, _, _ = self.request("POST", "/api/enabled", self.enable_payload())
        self.assertEqual(status, 200)
        self.controller.pending_scene = "Camera"
        self.controller.pending_ended = 99
        config = {**self.controller.store.data, "input_device": None}
        status, _, body = self.request("POST", "/api/config", config)
        self.assertEqual(status, 200)
        state = json.loads(body)
        self.assertFalse(state["enabled"])
        self.assertEqual(state["source_status"], "No input selected")
        self.assertIsNone(self.controller.pending_scene)
        self.assertIsNone(self.controller.pending_ended)

    def test_save_replaces_live_cues_without_a_disable_enable_cycle(self):
        self.ready_controller()
        self.controller.obs = Mock()
        self.controller.set_enabled(True)
        before = self.controller.generation
        config = {**self.controller.store.data, "wake_phrase": "studio",
                  "mappings": [{"phrase": "close up", "scene": "Detail"}]}
        status, _, body = self.request("POST", "/api/config", config)
        self.assertEqual(status, 200)
        state = json.loads(body)
        self.assertTrue(state["enabled"])
        with patch("director.time.monotonic", return_value=100), patch("director.threading.Timer"):
            self.controller.process("studio close up", before, 99)
            self.controller.process("director close up", state["generation"], 99)
            self.controller.obs.send_request.assert_not_called()
            self.controller.process("studio close up", state["generation"], 99)
        self.controller.obs.send_request.assert_called_once()
        self.assertEqual(self.controller.obs.send_request.call_args.args[1], {"sceneName": "Detail"})

    def test_saving_same_source_retains_readiness_and_invalidates_old_audio(self):
        self.ready_controller()
        status, _, _ = self.request("POST", "/api/enabled", self.enable_payload())
        self.assertEqual(status, 200)
        generation = self.controller.generation
        config = {**self.controller.store.data, "cooldown_seconds": 4}
        status, _, body = self.request("POST", "/api/config", config)
        self.assertEqual(status, 200)
        state = json.loads(body)
        self.assertTrue(state["enabled"])
        self.assertEqual(state["source_status"], "Ready")
        self.assertEqual(state["model_status"], "Listening")
        self.assertGreater(self.controller.generation, generation)

    def test_invalid_api_payload_does_not_enable_or_write_config(self):
        for value in ("true", 1, None):
            with self.subTest(value=value):
                status, _, _ = self.request("POST", "/api/enabled", {"enabled": value})
                self.assertEqual(status, 400)
                self.assertFalse(self.controller.enabled)
        status, _, _ = self.request("POST", "/api/config", {"mappings": "invalid"})
        self.assertEqual(status, 400)
        self.assertFalse(self.config_path.exists())

    def test_unknown_routes_and_path_traversal_cannot_read_project_files(self):
        for path in ("/director.py", "/static/../director.py", "/static/%2e%2e/director.py", "/api/missing"):
            with self.subTest(path=path):
                status, _, _ = self.request("GET", path)
                self.assertEqual(status, 404)
        status, _, _ = self.request("POST", "/api/missing")
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main()
