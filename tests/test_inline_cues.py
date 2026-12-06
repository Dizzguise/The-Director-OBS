"""Streaming cue regressions. All audio and OBS requests are fixtures."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from director import AudioEngine, Controller, validate_config
from inline_cues import CueRecognizer, CueWindow, cue_matches
from test_audio import EndOfAudio, FakeStream


class InlineCueTests(unittest.TestCase):
    def setUp(self):
        self.mapping = {"phrase": "our guest tonight", "scene": "Guest"}
        self.source = {"name": "Fixture", "hostapi": "Test", "channel": 1}
        self.config = validate_config({"require_wake_phrase": False, "mappings": [self.mapping],
                                       "input_device": self.source, "cooldown_seconds": 0})
        self.controller = Controller(SimpleNamespace(data=self.config))
        self.controller.connection(True, "")
        self.controller.set_enabled(True)
        self.controller.obs = Mock()
        self.engine = AudioEngine(self.controller, "tiny.en", "cpu", "int8")

    def test_longest_cue_at_same_position_waits_for_complete_words(self):
        short = {"phrase": "our guest", "scene": "Short"}
        nested = {"phrase": "guest", "scene": "Mention"}
        mappings = [short, nested, self.mapping]
        def scenes(text, final=False):
            return [m["scene"] for m, _ in cue_matches(text.split(), mappings, final=final)]
        self.assertEqual(scenes("welcome our guest to"), [])
        self.assertEqual(scenes("welcome our guest tonight"), [])
        self.assertEqual(scenes("welcome our guest tonight is"), ["Guest"])
        self.assertEqual(scenes("welcome our guest is joining"), ["Short"])
        self.assertEqual(scenes("welcome our guest", final=True), ["Short"])
        self.assertEqual(scenes("the guesthouse tonight"), [])
        self.assertEqual(scenes("a guest joins our guest tonight here"), ["Mention", "Guest"])

    def test_long_continuous_speech_survives_the_eight_second_boundary(self):
        stream = FakeStream()
        stream.add(32, 0)
        stream.add(250, 0.2)
        stream.add(90, 0.4)
        with patch("director.time.monotonic", side_effect=lambda: stream.now), self.assertRaises(EndOfAudio):
            self.engine.capture(stream, self.source, np)
        window = self.engine.jobs.get_nowait()
        self.assertFalse(window.final, "A cue must be available before trailing silence.")
        self.assertGreater(window.first_sample, 0)
        self.assertLessEqual(len(window.audio), self.engine.MAX_UTTERANCE_SAMPLES)
        self.assertEqual(set(window.audio), {np.float32(0.2), np.float32(0.4)})
        self.assertLess(stream.now - window.captured_at, 0.36)
        self.engine.jobs.task_done()
        self.assertEqual(self.engine.jobs.unfinished_tasks, 0)

    def test_capture_gap_invalidates_queued_preview_and_drops_clipped_tail(self):
        stream = FakeStream()
        generation = self.controller.generation
        stream.add(32, 0)
        stream.add(20, 0.2)
        stream.add(38, 0.3, overflow=True)
        def check_interrupted():
            self.assertLess(generation, self.controller.generation)
            self.assertEqual(self.engine.jobs.qsize(), 1)
        stream.add(24, 0, action=check_interrupted)
        stream.add(20, 0.4)
        stream.add(20, 0)
        with patch("director.time.monotonic", side_effect=lambda: stream.now), self.assertRaises(EndOfAudio):
            self.engine.capture(stream, self.source, np)
        fresh = self.engine.jobs.get_nowait()
        self.assertTrue(fresh.final)
        self.assertEqual(fresh.generation, self.controller.generation)
        self.assertEqual(set(fresh.audio), {np.float32(0), np.float32(0.4)})

    def recognize(self, *, uncertain=False, interrupt=False):
        rate = self.engine.RATE
        samples = np.arange(rate * 2, dtype=np.float32)
        model = Mock()
        def decode(audio, **kwargs):
            self.assertTrue(kwargs["word_timestamps"])
            if interrupt:
                self.controller.emergency_stop()
            if audio[0] == 0:
                words = [("our", 0.2), ("guest", 0.4), ("tonight", 0.6), ("is", 0.8)]
            else:
                self.assertEqual(audio[0], round(0.6 * rate))
                words = [("is", 0.2), ("joining", 0.4), ("us", 0.6)]
            return [SimpleNamespace(text=" ".join(w for w, _ in words),
                                    words=[SimpleNamespace(word=w, end=t) for w, t in words],
                                    avg_logprob=-2 if uncertain else -0.2, no_speech_prob=0.1)], None
        model.transcribe.side_effect = decode
        recognizer = CueRecognizer(self.controller, model, rate)
        generation, utterance = self.controller.generation, object()
        with patch("director.time.monotonic", return_value=103), patch("director.threading.Timer"):
            recognizer.recognize(CueWindow(samples[:rate], generation, utterance, 0, 101, False), self.config)
            if not uncertain and not interrupt:
                # A rejected request leaves neither cooldown nor a current-scene
                # guard. Only the consumed audio can prevent another dispatch.
                self.controller.obs.send_request.call_args.args[2]({"requestStatus": {"result": False}})
                recognizer.recognize(CueWindow(samples, generation, utterance, 0, 102, True), self.config)

    def test_final_overlap_cannot_replay_a_cue_even_after_obs_rejects_it(self):
        self.recognize()
        self.controller.obs.send_request.assert_called_once()
        self.assertEqual(self.controller.transcript, "is joining us")

    def test_confidence_and_emergency_stop_gate_partial_results(self):
        self.recognize(uncertain=True)
        self.controller.obs.send_request.assert_not_called()
        self.recognize(interrupt=True)
        self.controller.obs.send_request.assert_not_called()

    def test_unavailable_fast_model_falls_back_to_selected_local_model(self):
        self.engine.model_name = "small.en"
        model = Mock()
        with patch("faster_whisper.WhisperModel", side_effect=[FileNotFoundError(), OSError("offline")]) as load:
            recognizer = self.engine.load_cue_recognizer(model)
        self.assertIs(recognizer.model, model)
        self.assertTrue(load.call_args_list[0].kwargs["local_files_only"])
        self.assertEqual(load.call_count, 2)
        self.assertIn("Using small.en", str(self.controller.diagnostics.snapshot()))
