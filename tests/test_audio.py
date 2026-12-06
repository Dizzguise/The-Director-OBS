"""Deterministic microphone framing tests without hardware or wall-clock waits."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from director import AudioEngine, Controller, validate_config


class EndOfAudio(Exception):
    """Stop the otherwise continuous capture loop after scripted input."""


class FakeStream:
    def __init__(self):
        self.frames = []
        self.position = 0
        self.now = 100.0

    def add(self, count, amplitude, action=None, overflow=False):
        for number in range(count):
            self.frames.append((amplitude, action if number == 0 else None,
                                overflow if number == 0 else False))

    def read(self, frame_size):
        if self.position == len(self.frames):
            raise EndOfAudio()
        amplitude, action, overflow = self.frames[self.position]
        self.position += 1
        self.now = 100.0 + self.position * 0.03
        if action:
            action()
        # Continuous loud audio on the other channel must never enter a job.
        block = np.full((frame_size, 2), 0.9, dtype=np.float32)
        block[:, 1] = amplitude
        return block, overflow


class AudioCaptureTests(unittest.TestCase):
    def setUp(self):
        self.source = {"name": "Test input", "hostapi": "Test host", "channel": 1}
        self.controller = Controller(SimpleNamespace(data=validate_config({
            "mappings": [], "input_device": self.source,
        })))
        self.controller.connection(True, "")
        self.controller.set_enabled(True)
        self.engine = AudioEngine(self.controller, "unused", "cpu", "int8", threshold=0.05)
        self.stream = FakeStream()

    def capture_to_end(self):
        with patch("director.time.monotonic", side_effect=lambda: self.stream.now):
            with self.assertRaises(EndOfAudio):
                self.engine.capture(self.stream, self.source, np)

    def assert_no_job_yet(self):
        self.assertTrue(self.engine.jobs.empty(), "A clipped or interrupted utterance was queued")

    def add_fresh_command(self):
        self.stream.add(12, 0.2, action=self.assert_no_job_yet)
        self.fresh_ended = 100.0 + len(self.stream.frames) * 0.03
        self.stream.add(19, 0.0)
        self.stream.add(1, 0.0, action=self.assert_no_job_yet)
        self.stream.add(4, 0.0)

    def assert_only_fresh_command_was_queued(self):
        self.assertEqual(self.engine.jobs.qsize(), 1)
        audio, generation, ended = self.engine.jobs.get_nowait()
        self.assertEqual(generation, self.controller.generation)
        self.assertAlmostEqual(ended, self.fresh_ended)
        self.assertEqual(audio.ndim, 1)
        # Every voiced sample of the fresh utterance survives, and neither
        # discarded speech nor the loud unselected channel appears in the job.
        self.assertEqual(np.count_nonzero(audio), 12 * self.engine.FRAME)
        np.testing.assert_allclose(audio[audio != 0], 0.2)

    def test_complete_selected_channel_utterance_is_queued_once_after_silence(self):
        self.stream.add(30, 0.0)
        self.add_fresh_command()
        self.stream.add(30, 0.0)
        self.capture_to_end()
        self.assert_only_fresh_command_was_queued()

    def test_overflow_discards_partial_and_tail_until_sustained_silence(self):
        self.stream.add(30, 0.0)
        self.stream.add(12, 0.3)
        self.stream.add(13, 0.4, overflow=True)
        self.stream.add(10, 0.0)  # A short pause must not rearm capture.
        self.stream.add(12, 0.4)
        self.stream.add(24, 0.0)
        self.add_fresh_command()
        self.capture_to_end()
        self.assert_only_fresh_command_was_queued()

    def test_enabling_mid_speech_waits_for_sustained_silence(self):
        self.controller.set_enabled(False)
        self.stream.add(12, 0.4)
        self.stream.add(13, 0.4, action=lambda: self.controller.set_enabled(True))
        self.stream.add(10, 0.0)
        self.stream.add(12, 0.4)
        self.stream.add(24, 0.0)
        self.add_fresh_command()
        self.capture_to_end()
        self.assert_only_fresh_command_was_queued()

    def test_generation_change_discards_partial_and_cannot_capture_its_tail(self):
        self.stream.add(30, 0.0)
        self.stream.add(12, 0.3)

        def change_settings_generation():
            self.controller.generation += 1

        self.stream.add(13, 0.4, action=change_settings_generation)
        self.stream.add(24, 0.0)
        self.add_fresh_command()
        self.capture_to_end()
        self.assert_only_fresh_command_was_queued()

    def test_source_change_exits_without_queuing_partial_audio(self):
        self.stream.add(30, 0.0)
        self.stream.add(12, 0.3)

        def change_source():
            self.controller.store.data["input_device"] = {**self.source, "channel": 0}

        self.stream.add(1, 0.0, action=change_source)
        self.stream.add(24, 0.0)
        with patch("director.time.monotonic", side_effect=lambda: self.stream.now):
            self.engine.capture(self.stream, self.source, np)
        self.assertEqual(self.stream.position, 43, "Capture kept reading the previous source")
        self.assertTrue(self.engine.jobs.empty())
        self.assertEqual(self.controller.source_status, "Changing input")
        self.assertEqual(self.controller.model_status, "Ready")


if __name__ == "__main__":
    unittest.main()
