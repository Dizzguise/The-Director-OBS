"""Offline behavior tests; no audio hardware, model, or OBS instance required."""
import json
import runpy
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from director import ConfigStore, Controller, OBSClient, match_trigger, normalize, validate_config


class TriggerTests(unittest.TestCase):
    def test_normalization_handles_case_unicode_spacing_and_punctuation(self):
        self.assertEqual(normalize("  ＧＯ, to\n CAMERA!  "), "go to camera")

    def test_matching_requires_the_whole_utterance(self):
        mappings = [{"phrase": "Switch camera", "scene": "Camera"}]
        self.assertEqual(match_trigger("DIRECTOR, SWITCH CAMERA!", mappings), "Camera")
        for text in ("switch camera", "please director switch camera", "director don't switch camera", "director switch camera later", "director switch", ""):
            with self.subTest(text=text):
                self.assertIsNone(match_trigger(text, mappings))

    def test_punctuation_only_never_matches(self):
        self.assertIsNone(match_trigger("!!!", [{"phrase": "...", "scene": "Camera"}]))


class ConfigTests(unittest.TestCase):
    def test_defaults_and_trimmed_mapping(self):
        self.assertEqual(validate_config({"mappings": [{"phrase": "  camera  ", "scene": " Camera "}]}),
                         {"mappings": [{"phrase": "camera", "scene": "Camera"}],
                          "cooldown_seconds": 3.0, "override_seconds": 10.0,
                          "wake_phrase": "director", "require_wake_phrase": True, "min_avg_logprob": -0.8,
                          "max_no_speech_prob": 0.5, "input_device": None})

    def test_invalid_mappings_are_rejected(self):
        invalid = [None, {}, {"mappings": "camera"}, {"mappings": [None]},
                   {"mappings": [{"phrase": 1, "scene": "Camera"}]},
                   {"mappings": [{"phrase": "...", "scene": "Camera"}]},
                   {"mappings": [{"phrase": "camera", "scene": " "}]},
                   {"mappings": [{"phrase": "x" * 121, "scene": "Camera"}]},
                   {"mappings": [{"phrase": "camera", "scene": "x" * 121}]},
                   {"mappings": [{"phrase": str(i), "scene": "Camera"} for i in range(101)]},
                   {"mappings": [{"phrase": "Camera!", "scene": "A"}, {"phrase": "ＣＡＭＥＲＡ", "scene": "B"}]}]
        for data in invalid:
            with self.subTest(data=data):
                with self.assertRaises(ValueError):
                    validate_config(data)

    def test_timing_rejects_wrong_types_nonfinite_and_out_of_range(self):
        for key, upper in (("cooldown_seconds", 120), ("override_seconds", 3600)):
            for value in (True, False, "3", None, -1, upper + 1, float("nan"), float("inf")):
                with self.subTest(key=key, value=value):
                    with self.assertRaises(ValueError):
                        validate_config({"mappings": [], key: value})

    def test_store_round_trip_and_invalid_save_preserves_previous_file(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "config.json"
            store = ConfigStore(path)
            self.assertEqual(store.data["mappings"], [])
            store.save({"mappings": [{"phrase": "camera", "scene": "Cámara"}]})
            original = path.read_bytes()
            self.assertEqual(ConfigStore(path).data, store.data)
            with self.assertRaises(ValueError):
                store.save({"mappings": [{"phrase": "", "scene": "A"}]})
            self.assertEqual(path.read_bytes(), original)
            self.assertFalse(path.with_suffix(".tmp").exists())

    def test_malformed_persisted_config_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "config.json"
            path.write_text('{"mappings": "invalid"}', encoding="utf-8")
            with self.assertRaises(ValueError):
                ConfigStore(path)


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.clock = patch("director.time.monotonic", return_value=100.0)
        self.now = self.clock.start()
        self.addCleanup(self.clock.stop)
        self.timer = patch("director.threading.Timer")
        self.timer_mock = self.timer.start()
        self.addCleanup(self.timer.stop)
        self.controller = Controller(SimpleNamespace(data=validate_config({
            "mappings": [{"phrase": "camera", "scene": "Camera"}, {"phrase": "desktop", "scene": "Desktop"}]
        })))
        self.controller.obs = Mock()
        self.controller.obs.send_request.side_effect = lambda name, data, callback, *, admit: admit()
        self.controller.connection(True, "")
        self.controller.set_enabled(True)

    def process(self, text="director camera", generation=None, confident=True):
        self.controller.process(text, self.controller.generation if generation is None else generation, self.now.return_value - 0.5, confident)

    def test_allowed_trigger_sends_only_configured_scene(self):
        self.process("DIRECTOR, CAMERA!")
        args = self.controller.obs.send_request.call_args.args
        self.assertEqual(args[:2], ("SetCurrentProgramScene", {"sceneName": "Camera"}))
        self.assertTrue(callable(args[2]))

    def test_disabled_disconnected_stale_and_uncertain_speech_cannot_send(self):
        for gate in ("disabled", "disconnected", "stale", "uncertain"):
            with self.subTest(gate=gate):
                self.controller.enabled = gate != "disabled"
                self.controller.connected = gate != "disconnected"
                self.process(generation=self.controller.generation - (gate == "stale"), confident=gate != "uncertain")
        self.controller.obs.send_request.assert_not_called()

    def test_nonmatching_and_current_scene_are_ignored(self):
        self.process("director please camera")
        self.controller.event("initial", {"currentProgramSceneName": "Camera"})
        self.process()
        self.controller.obs.send_request.assert_not_called()

    def test_disable_then_reenable_invalidates_in_flight_transcription(self):
        generation = self.controller.generation
        self.controller.set_enabled(False)
        self.controller.set_enabled(True)
        self.process(generation=generation)
        self.controller.obs.send_request.assert_not_called()

    def test_disconnect_disables_and_does_not_auto_resume_on_reconnect(self):
        self.process()
        self.controller.connection(False, "lost")
        self.assertFalse(self.controller.enabled)
        self.assertIsNone(self.controller.pending_scene)
        self.controller.connection(True, "")
        self.now.return_value = 200
        self.process("director desktop")
        self.assertEqual(self.controller.obs.send_request.call_count, 1)

    def test_manual_scene_change_pauses_switching_and_invalidates_prior_audio(self):
        generation = self.controller.generation
        self.controller.event("CurrentProgramSceneChanged", {"sceneName": "Operator"})
        self.assertEqual(self.controller.status()["override_remaining"], 10.0)
        self.process()
        self.now.return_value = 111
        self.process(generation=generation)
        self.controller.obs.send_request.assert_not_called()
        self.process()
        self.controller.obs.send_request.assert_called_once()

    def test_own_scene_event_does_not_pause(self):
        self.process()
        generation = self.controller.generation
        self.controller.event("CurrentProgramSceneChanged", {"sceneName": "Camera"})
        self.assertIsNone(self.controller.latency_ms)
        self.controller.obs.send_request.call_args.args[2]({"requestStatus": {"result": True}})
        self.assertEqual(self.controller.generation, generation)
        self.assertEqual(self.controller.override_until, 0)
        self.assertIsNone(self.controller.pending_scene)

    def test_matching_program_event_is_operator_override_if_obs_rejects_request(self):
        self.process()
        done = self.controller.obs.send_request.call_args.args[2]
        generation = self.controller.generation
        self.controller.event("CurrentProgramSceneChanged", {"sceneName": "Camera"})
        self.assertIsNone(self.controller.latency_ms)
        self.now.return_value += 2
        done({"requestStatus": {"result": False, "comment": "Scene changed"}})
        self.assertEqual(self.controller.scene, "Camera")
        self.assertEqual(self.controller.last_event, "Operator scene change: automatic switching paused")
        self.assertEqual(self.controller.status()["override_remaining"], 8)
        self.assertGreater(self.controller.generation, generation)
        self.assertIsNone(self.controller.pending_scene)

    def test_collection_remains_paused_after_same_name_handoff(self):
        controller = self.controller
        controller.event("initial", {"currentProgramSceneName": "Intro"})
        controller.event("CurrentSceneCollectionChanging", {})
        generation = controller.generation
        with self.assertRaisesRegex(ValueError, "finish changing scene collections"):
            controller.set_enabled(True)
        controller.event("CurrentProgramSceneChanged", {"sceneName": "Intermediate"})
        self.assertEqual(controller.scene, "")
        controller.event("CurrentSceneCollectionChanged", {"currentProgramSceneName": "Intro"})
        self.assertEqual(controller.scene, "Intro")
        self.assertFalse(controller.enabled)
        controller.set_enabled(True)
        self.process(generation=generation)
        controller.obs.send_request.assert_not_called()

    def test_cooldown_suppresses_repeated_and_different_triggers(self):
        self.process()
        self.process()
        self.process("director desktop")
        self.assertEqual(self.controller.obs.send_request.call_count, 1)
        done = self.controller.obs.send_request.call_args.args[2]
        done({"requestStatus": {"result": True}})
        self.controller.event("CurrentProgramSceneChanged", {"sceneName": "Camera"})
        self.now.return_value = 104
        self.process("director desktop")
        self.assertEqual(self.controller.obs.send_request.call_count, 2)

    def test_audio_finished_during_pause_is_not_executed_after_pause(self):
        self.controller.event("CurrentProgramSceneChanged", {"sceneName": "Operator"})
        generation = self.controller.generation
        self.now.return_value = 111
        self.controller.process("director camera", generation, 105.0)
        self.controller.obs.send_request.assert_not_called()

    def test_pending_request_cannot_be_duplicated_after_cooldown(self):
        self.process()
        self.now.return_value = 104
        self.process()
        self.assertEqual(self.controller.obs.send_request.call_count, 1)

    def test_native_six_second_fade_extends_confirmation_without_expiring_at_five_seconds(self):
        self.controller.native_transition_timing = True
        self.process()
        done = self.controller.obs.send_request.call_args.args[2]
        original_timeout = self.timer_mock.call_args
        self.assertEqual(original_timeout.args[0], 5.0)
        done({"requestStatus": {"result": True}, "native_transition_duration_ms": 6000})
        native_timeout = self.timer_mock.call_args
        self.assertEqual(native_timeout.args[0], 8.0)

        self.now.return_value = 105
        original_timeout.args[1]()
        self.assertTrue(self.controller.enabled)
        self.assertEqual(self.controller.pending_scene, "Camera")

        self.now.return_value = 106
        self.controller.event("CurrentProgramSceneChanged", {"sceneName": "Camera"})
        native_timeout.args[1]()
        self.assertTrue(self.controller.enabled)
        self.assertIsNone(self.controller.pending_scene)
        self.assertEqual(self.controller.last_event, "OBS switched to Camera")

    def test_standalone_keeps_five_second_confirmation_timeout(self):
        self.process()
        done = self.controller.obs.send_request.call_args.args[2]
        done({"requestStatus": {"result": True}, "native_transition_duration_ms": 6000})
        self.timer_mock.assert_called_once()
        self.assertEqual(self.timer_mock.call_args.args[0], 5.0)

    def test_latency_is_recorded_only_when_obs_reports_scene_change(self):
        self.process()
        done = self.controller.obs.send_request.call_args.args[2]
        self.now.return_value = 100.25
        done({"requestStatus": {"result": True}})
        self.assertIsNone(self.controller.latency_ms)
        self.controller.event("CurrentProgramSceneChanged", {"sceneName": "Camera"})
        self.assertEqual(self.controller.latency_ms, 750)
        self.assertEqual(self.controller.last_event, "OBS switched to Camera")

    def test_disable_ignores_late_request_callback(self):
        self.process()
        done = self.controller.obs.send_request.call_args.args[2]
        self.controller.set_enabled(False)
        done({"requestStatus": {"result": False, "comment": "late response"}})
        self.assertEqual(self.controller.last_event, "Automatic switching disabled")
        self.assertFalse(self.controller.enabled)
        self.assertIsNone(self.controller.pending_scene)

    def test_manual_override_clears_pending_request_and_ignores_late_callback(self):
        self.process()
        done = self.controller.obs.send_request.call_args.args[2]
        self.controller.event("CurrentProgramSceneChanged", {"sceneName": "Operator"})
        done({"requestStatus": {"result": False, "comment": "late response"}})
        self.assertIsNone(self.controller.pending_scene)
        self.assertEqual(self.controller.last_event, "Operator scene change: automatic switching paused")
        self.assertEqual(self.controller.status()["override_remaining"], 10.0)

    def test_rejected_response_and_send_failure_are_reported(self):
        self.process()
        done = self.controller.obs.send_request.call_args.args[2]
        done({"requestStatus": {"result": False, "comment": "Scene missing"}})
        self.assertEqual(self.controller.error, "Scene missing")
        self.assertIsNone(self.controller.pending_scene)
        self.now.return_value = 104
        self.controller.obs.send_request.side_effect = ConnectionError("socket closed")
        self.process()
        self.assertEqual(self.controller.error, "socket closed")
        self.assertIsNone(self.controller.pending_scene)

    def test_last_heard_reports_cooldown_without_switching_or_showing_stale_words(self):
        self.controller.cooldown_until = 105
        self.process("director desktop")
        self.process("director camera", generation=self.controller.generation - 1)
        self.assertEqual(self.controller.status()["transcript"], "director desktop")
        self.controller.obs.send_request.assert_not_called()

    def test_rejection_warning_clears_when_retry_is_confirmed(self):
        self.process()
        done = self.controller.obs.send_request.call_args.args[2]
        done({"requestStatus": {"result": False, "comment": "Scene missing"}})
        self.assertEqual(self.controller.status()["error"], "Scene missing")

        self.now.return_value = 104
        self.process()
        self.assertEqual(self.controller.obs.send_request.call_count, 2)
        done = self.controller.obs.send_request.call_args.args[2]
        done({"requestStatus": {"result": True}})
        self.assertEqual(self.controller.status()["error"], "Scene missing")

        self.controller.event("CurrentProgramSceneChanged", {"sceneName": "Camera"})
        state = self.controller.status()
        self.assertEqual(state["scene"], "Camera")
        self.assertEqual(state["last_event"], "OBS switched to Camera")
        self.assertEqual(state["error"], "")


class NativeEmergencyTests(unittest.TestCase):
    def test_only_matching_obs_ack_allows_reset(self):
        worker = runpy.run_path(str(Path(__file__).resolve().parents[1] / "The Director Plugin/engine/worker.py"))
        sent = []
        controller = worker["PluginController"](SimpleNamespace(data=validate_config({"mappings": []})), sent.append)
        host = worker["Host"](controller, sent.append)
        controller.emergency_stop()
        old = controller.emergency_id
        controller.emergency_stop()
        current = controller.emergency_id
        self.assertEqual(sent[-1], {"type": "emergency", "active": True, "id": current})
        host.update({"type": "emergency_ack", "id": old})
        self.assertFalse(controller.status()["emergency_confirmed"])
        with self.assertRaisesRegex(ValueError, "Wait for OBS"):
            controller.rearm(current)
        host.update({"type": "emergency_ack", "id": current})
        self.assertTrue(controller.status()["emergency_confirmed"])
        controller.rearm(current)
        self.assertFalse(controller.enabled)
        self.assertEqual(sent[-1], {"type": "emergency", "active": False})


class OBSRequestTests(unittest.TestCase):
    def test_collection_handoff_ignores_program_response_from_earlier_collection(self):
        controller = Controller(SimpleNamespace(data=validate_config({"mappings": []})))
        stop = threading.Event()
        ws = Mock()
        client = OBSClient("127.0.0.1", 4455, "", controller.event, controller.connection, stop_event=stop)

        def event(kind):
            return json.dumps({"op": 5, "d": {"eventType": kind}})

        def program_reply(scene, request_id):
            return json.dumps({"op": 7, "d": {"requestId": request_id,
                "responseData": {"currentProgramSceneName": scene}}})

        def program_request_id():
            payload = json.loads(ws.send.call_args.args[0])["d"]
            self.assertEqual(payload["requestType"], "GetCurrentProgramScene")
            return payload["requestId"]

        def responses():
            yield json.dumps({"op": 0, "d": {}})
            yield json.dumps({"op": 2})
            yield event("CurrentSceneCollectionChanging")
            yield event("CurrentSceneCollectionChanged")
            old = program_request_id()
            yield event("CurrentSceneCollectionChanging")
            yield event("CurrentSceneCollectionChanged")
            current = program_request_id()
            yield program_reply("Stale Program", old)
            self.assertTrue(controller.collection_changing)
            self.assertEqual(controller.scene, "")
            yield program_reply("Fresh Program", current)
            self.assertFalse(controller.collection_changing)
            self.assertEqual(controller.scene, "Fresh Program")
            self.assertFalse(controller.enabled)
            stop.set()
            yield json.dumps({"op": 5, "d": {}})

        mock_websocket = SimpleNamespace(create_connection=Mock(return_value=ws),
                                        WebSocketTimeoutException=TimeoutError)
        iterator = responses()
        # Preserve assertion failures outside OBSClient's transport error handler.
        failures = []

        def receive():
            try:
                return next(iterator)
            except (AssertionError, StopIteration) as error:
                failures.append(error)
                stop.set()
                raise

        ws.recv.side_effect = receive
        with (patch("director.socket.create_connection"),
              patch.dict("sys.modules", {"websocket": mock_websocket}),
              patch("director.logging.warning")):
            client.run()
        self.assertEqual(failures, [])
        self.assertTrue(stop.is_set())

    def test_request_envelope_and_pending_callback(self):
        client = OBSClient("127.0.0.1", 4455, "", Mock(), Mock())
        client.ws = Mock()
        callback = Mock()
        client.send_request("SetCurrentProgramScene", {"sceneName": "Camera"}, callback)
        message = json.loads(client.ws.send.call_args.args[0])
        self.assertEqual(message["op"], 6)
        self.assertEqual(message["d"]["requestType"], "SetCurrentProgramScene")
        self.assertEqual(message["d"]["requestData"], {"sceneName": "Camera"})
        self.assertIs(client.pending[message["d"]["requestId"]], callback)

    def test_disconnected_and_failed_send_do_not_leak_callbacks(self):
        client = OBSClient("127.0.0.1", 4455, "", Mock(), Mock())
        with self.assertRaises(ConnectionError):
            client.send_request("GetSceneList", callback=Mock())
        self.assertEqual(client.pending, {})
        client.ws = Mock()
        client.ws.send.side_effect = OSError("closed")
        with self.assertRaises(OSError):
            client.send_request("GetSceneList", callback=Mock())
        self.assertEqual(client.pending, {})


if __name__ == "__main__":
    unittest.main()
