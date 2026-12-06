"""Captured synthetic frames through recognition and controller, without I/O."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from director import AudioEngine, Controller, MAX_COMMAND_AGE, validate_config


class EndCapture(Exception):
    pass


class EndWorker(BaseException):
    pass


class SyntheticStream:
    def __init__(self, amplitudes):
        self.amplitudes = iter(amplitudes)
        self.now = 100.0
        self.read_available = 0

    def read(self, frame_size):
        try:
            amplitude = next(self.amplitudes)
        except StopIteration:
            raise EndCapture()
        self.now += frame_size / AudioEngine.RATE
        return np.full((frame_size, 1), amplitude, dtype=np.float32), False


class FakeOBS:
    def __init__(self):
        self.requests = []
        self.callback = None

    def send_request(self, name, data, callback, *, admit):
        if admit():
            self.requests.append((name, data))
            self.callback = callback

    def reply(self, payload):
        self.callback(payload)


class Recognition:
    def __init__(self, text, *, avg_logprob=-0.2, no_speech_prob=0.01, hook=None):
        self.text, self.avg_logprob, self.no_speech_prob, self.hook = text, avg_logprob, no_speech_prob, hook
        self.received = None

    def transcribe(self, audio, **kwargs):
        self.received = audio.copy()
        if self.hook:
            self.hook()
        return [SimpleNamespace(text=self.text, avg_logprob=self.avg_logprob,
                                no_speech_prob=self.no_speech_prob)], None


class OfflineAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.source = {"name": "Synthetic", "hostapi": "Test", "channel": 0}
        self.controller = Controller(SimpleNamespace(data=validate_config({
            "mappings": [{"phrase": "camera", "scene": "Camera"}],
            "input_device": self.source, "cooldown_seconds": 0, "override_seconds": 0,
        })))
        self.obs = FakeOBS()
        self.controller.obs = self.obs
        self.controller.connection(True, "")
        self.controller.set_enabled(True)
        self.engine = AudioEngine(self.controller, "unused", "cpu", "int8", threshold=0.05)
        # The first frame is discarded; 20 quiet frames rearm, then a complete
        # 360 ms synthetic command is followed by 600 ms of actual silence.
        self.stream = SyntheticStream([0.0] * 21 + [0.2] * 12 + [0.0] * 20)
        self.clock = patch("director.time.monotonic", side_effect=lambda: self.stream.now)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.timer = patch("director.threading.Timer")
        self.timer.start()
        self.addCleanup(self.timer.stop)

    def capture_job(self):
        with self.assertRaises(EndCapture):
            self.engine.capture(self.stream, self.source, np)
        self.assertEqual(self.engine.jobs.qsize(), 1)

    def recognize(self, recognizer):
        job = self.engine.jobs.get_nowait()
        with patch.object(self.engine.jobs, "get", side_effect=[job, EndWorker()]):
            with self.assertRaises(EndWorker):
                self.engine.transcribe(recognizer)
        self.assertEqual(np.count_nonzero(recognizer.received), 12 * AudioEngine.FRAME)

    def test_complete_command_requires_obs_scene_event_to_confirm(self):
        self.capture_job()
        self.recognize(Recognition("director camera"))
        self.assertEqual(self.obs.requests, [("SetCurrentProgramScene", {"sceneName": "Camera"})])
        self.obs.reply({"requestStatus": {"result": True}})
        self.assertIsNone(self.controller.latency_ms)
        self.stream.now += 0.2
        self.controller.event("CurrentProgramSceneChanged", {"sceneName": "Camera"})
        self.assertEqual(self.controller.scene, "Camera")
        self.assertIsNone(self.controller.pending_id)
        self.assertGreaterEqual(self.controller.latency_ms, 800)

    def test_unrelated_or_uncertain_recognition_never_dispatches(self):
        self.capture_job()
        self.recognize(Recognition("we could say director camera later"))
        self.assertEqual(self.obs.requests, [])
        self.assertEqual(self.controller.last_event, "No trigger match")

    def test_low_confidence_recognition_never_dispatches(self):
        self.capture_job()
        self.recognize(Recognition("director camera", avg_logprob=-1.0))
        self.assertEqual(self.obs.requests, [])
        self.assertEqual(self.controller.last_event, "Ignored uncertain speech")

    def test_emergency_stop_during_recognition_blocks_old_command(self):
        self.capture_job()
        self.recognize(Recognition("director camera", hook=self.controller.emergency_stop))
        self.assertEqual(self.obs.requests, [])
        self.assertTrue(self.controller.emergency_latched)
        self.assertFalse(self.controller.enabled)

    def test_manual_override_during_recognition_blocks_old_command(self):
        self.capture_job()
        self.recognize(Recognition("director camera", hook=lambda: self.controller.event(
            "CurrentProgramSceneChanged", {"sceneName": "Operator"})))
        self.assertEqual(self.obs.requests, [])
        self.assertEqual(self.controller.scene, "Operator")

    def test_reconnect_during_recognition_does_not_enable_or_dispatch(self):
        self.capture_job()
        def reconnect():
            self.controller.connection(False, "lost")
            self.controller.connection(True, "")
        self.recognize(Recognition("director camera", hook=reconnect))
        self.assertEqual(self.obs.requests, [])
        self.assertTrue(self.controller.connected)
        self.assertFalse(self.controller.enabled)
        self.controller.set_enabled(True)
        self.stream = SyntheticStream([0.0] * 21 + [0.2] * 12 + [0.0] * 20)
        self.capture_job()
        self.recognize(Recognition("director camera"))
        self.assertEqual(self.obs.requests, [("SetCurrentProgramScene", {"sceneName": "Camera"})])

    def test_stop_during_lazy_segment_iteration_blocks_old_command(self):
        self.capture_job()
        class LazyRecognition(Recognition):
            def transcribe(inner_self, audio, **kwargs):
                inner_self.received = audio.copy()
                def segments():
                    self.controller.emergency_stop()
                    yield SimpleNamespace(text="director camera", avg_logprob=-0.2,
                                          no_speech_prob=0.01)
                return segments(), None
        self.recognize(LazyRecognition("director camera"))
        self.assertEqual(self.obs.requests, [])
        self.assertTrue(self.controller.emergency_latched)

    def test_slow_recognition_expires_command_before_dispatch(self):
        self.capture_job()
        def delay():
            self.stream.now += MAX_COMMAND_AGE + 1
        self.recognize(Recognition("director camera", hook=delay))
        self.assertEqual(self.obs.requests, [])

    def test_negative_obs_response_does_not_confirm_scene(self):
        self.capture_job()
        self.recognize(Recognition("director camera"))
        self.obs.reply({"requestStatus": {"result": False, "comment": "Scene missing"}})
        self.assertIsNone(self.controller.pending_id)
        self.assertNotEqual(self.controller.scene, "Camera")
        self.assertIsNone(self.controller.latency_ms)
        self.assertEqual(self.controller.error, "Scene missing")
        self.assertTrue(self.controller.enabled)

    def assert_malformed_obs_result_is_rejected(self, payload):
        self.capture_job()
        self.recognize(Recognition("director camera"))
        self.obs.reply(payload)
        self.assertIsNone(self.controller.pending_id)
        self.assertNotEqual(self.controller.scene, "Camera")
        self.assertIsNone(self.controller.latency_ms)
        self.assertTrue(self.controller.error)
        self.assertFalse(self.controller.enabled)

    def test_malformed_obs_string_result_is_rejected(self):
        self.assert_malformed_obs_result_is_rejected({"requestStatus": {"result": "true"}})

    def test_malformed_obs_null_status_is_rejected(self):
        self.assert_malformed_obs_result_is_rejected({"requestStatus": None})

    def test_malformed_obs_null_response_is_rejected(self):
        self.assert_malformed_obs_result_is_rejected(None)

    def test_malformed_obs_numeric_result_is_rejected(self):
        self.assert_malformed_obs_result_is_rejected({"requestStatus": {"result": 1}})

    def test_stale_malformed_callback_cannot_cancel_newer_command(self):
        self.capture_job()
        self.recognize(Recognition("director camera"))
        old_callback = self.obs.callback
        self.controller.set_enabled(False)
        self.controller.set_enabled(True)
        previous_time = self.stream.now
        self.stream = SyntheticStream([0.0] * 21 + [0.2] * 12 + [0.0] * 20)
        self.stream.now = previous_time
        self.capture_job()
        self.recognize(Recognition("director camera"))
        new_id = self.controller.pending_id
        self.assertIsNotNone(new_id)
        old_callback(None)
        self.assertTrue(self.controller.enabled)
        self.assertEqual(self.controller.pending_id, new_id)
        self.assertFalse(self.controller.error)
        self.obs.reply({"requestStatus": {"result": True}})
        self.controller.event("CurrentProgramSceneChanged", {"sceneName": "Camera"})
        self.assertIsNone(self.controller.pending_id)
        self.assertEqual(self.controller.scene, "Camera")


if __name__ == "__main__":
    unittest.main()
