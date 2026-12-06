"""Operator-visible explanations and current-collection mapping regressions."""
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from director import ConfigStore, Controller, OBSClient, validate_config
from voice_diagnostics import VoiceDiagnostics


class VoiceDiagnosticsTests(unittest.TestCase):
    def test_console_reports_a_denial_once_even_if_file_write_retries(self):
        log = VoiceDiagnostics()
        log.record("Input", "Windows denied microphone access (0x80070005).")
        with tempfile.TemporaryDirectory() as tmp, self.assertLogs("voice_diagnostics", "INFO") as console:
            log.flush(Path(tmp) / "missing" / "voice-debug.log")
            log.flush(Path(tmp) / "voice-debug.log")
        self.assertEqual(len(console.output), 1)
        self.assertIn("[Input] Windows denied microphone access (0x80070005)", console.output[0])

    def test_matching_reports_gate_and_preserves_speech_privacy_on_disk(self):
        config = validate_config({"mappings": [{"phrase": "guest", "scene": "Guest"}]})
        controller = Controller(SimpleNamespace(data=config))
        controller.connection(True, "")
        controller.set_enabled(True)

        def attempt(words, confident=True):
            controller.process(words, controller.generation, time.monotonic(), confident)
            return controller.diagnostics.snapshot()["entries"][-1]["message"]
        self.assertIn("wake phrase", attempt("private fixture speech"))
        self.assertIn("remaining words", attempt("director private fixture speech"))
        self.assertIn("uncertain", attempt("director guest", False))
        controller.event("SceneListChanged", {"scenes": [{"sceneName": "Other"}]})
        self.assertIn("missing", attempt("director guest"))
        controller.override_until = time.monotonic() + 10
        self.assertIn("manual override", attempt("director guest"))
        controller.override_until = 0
        controller.cooldown_until = time.monotonic() + 5
        self.assertIn("cooldown", attempt("director guest"))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "voice-debug.log"
            controller.diagnostics.flush(path)
            content = path.read_text(encoding="utf-8")
            self.assertIn("[Decision]", content)
            self.assertNotIn("private fixture speech", content)
            controller.diagnostics.flush(path)
            self.assertEqual(path.read_text(encoding="utf-8"), content)

    def test_history_is_bounded_throttled_and_rotates(self):
        log = VoiceDiagnostics()
        for _ in range(100):
            log.record("Input", "Overflow", throttle="overflow")
        self.assertEqual(len(log.snapshot()["entries"]), 1)
        for i in range(150):
            log.record("Speech", f"Attempt {i}")
        self.assertEqual(len(log.snapshot()["entries"]), 120)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "voice-debug.log"
            path.write_bytes(b"x" * (256 * 1024))
            log.flush(path)
            self.assertEqual(path.with_suffix(".log.1").stat().st_size, 256 * 1024)
            self.assertIn("Attempt 149", path.read_text(encoding="utf-8"))
            log.record("Input", "Timing gap")
            log.flush(Path(tmp) / "missing-directory" / "voice-debug.log")
            self.assertTrue(log.snapshot()["file_error"])
            log.flush(path)
            self.assertFalse(log.snapshot()["file_error"])

    def test_stale_scene_response_cannot_replace_newer_inventory(self):
        controller = Controller(SimpleNamespace(data=validate_config({"mappings": []})))
        client = OBSClient("127.0.0.1", 1, "", controller.event, controller.connection)
        client.send_request = Mock()
        client.refresh_scenes()
        old = client.send_request.call_args.kwargs["callback"]
        client.refresh_scenes()
        new = client.send_request.call_args.kwargs["callback"]
        new({"responseData": {"scenes": [{"sceneName": "Guest"}, {"sceneName": "Guest"}]}})
        old({"responseData": {"scenes": [{"sceneName": "Stale"}]}})
        self.assertEqual(controller.status()["scenes"], ["Guest"])
        controller.event("CurrentSceneCollectionChanging", {})
        self.assertIsNone(controller.status()["scenes"])
        controller.event("SceneListChanged", {"scenes": [{"sceneName": "Finish"}]})
        controller.connection(False, "")
        self.assertIsNone(controller.status()["scenes"])

    def test_save_preserves_missing_legacy_target_but_rejects_a_new_missing_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = ConfigStore(Path(tmp) / "config.json")
            original = {"phrase": "old", "scene": "Old collection"}
            config.save({"mappings": [original]})
            config.save({"mappings": [original, {"phrase": "guest", "scene": "04 Guest"}]}, scenes=["04 Guest"])
            previous = config.path.read_bytes()
            with self.assertRaisesRegex(ValueError, "unavailable"):
                config.save({"mappings": [{"phrase": "camera", "scene": "Deleted scene"}]}, scenes=["04 Guest"])
            self.assertEqual(config.path.read_bytes(), previous)
