"""Capture-time regression checks with scripted audio and no hardware access."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from director import AudioEngine, Controller, validate_config


class EndOfAudio(Exception):
    """Finish a scripted capture without waiting on real audio."""


class ScriptedStream:
    """Keep the consumer clock independent of the captured sample count."""

    def __init__(self):
        self.frames = []
        self.position = 0
        self.now = 100.0
        self.read_available = 0

    def add(self, count, amplitude, *, elapsed=0.03, action=None,
            overflow=False, rows=None, backlog=0):
        for index in range(count):
            self.frames.append({
                "amplitude": amplitude,
                "elapsed": elapsed,
                "action": action if index == 0 else None,
                "overflow": overflow if index == 0 else False,
                "rows": rows,
                "backlog": backlog,
            })

    def read(self, frame_size):
        if self.position == len(self.frames):
            raise EndOfAudio()
        frame = self.frames[self.position]
        self.position += 1
        self.now += frame["elapsed"]
        self.read_available = frame["backlog"]
        if frame["action"]:
            frame["action"]()
        rows = frame_size if frame["rows"] is None else frame["rows"]
        block = np.zeros((rows, 2), dtype=np.float32)
        block[:, 1] = frame["amplitude"]
        return block, frame["overflow"]


class AudioTimingTests(unittest.TestCase):
    def setUp(self):
        self.source = {"name": "Test input", "hostapi": "Test host", "channel": 1}
        self.controller = Controller(SimpleNamespace(data=validate_config({
            "mappings": [], "input_device": self.source,
        })))
        self.controller.connection(True, "")
        self.controller.set_enabled(True)
        self.engine = AudioEngine(self.controller, "unused", "cpu", "int8", threshold=0.05)
        self.stream = ScriptedStream()

    def capture_to_end(self):
        with patch("director.time.monotonic", side_effect=lambda: self.stream.now):
            with self.assertRaises(EndOfAudio):
                self.engine.capture(self.stream, self.source, np)

    def assert_no_job(self):
        self.assertTrue(self.engine.jobs.empty(), "Incomplete or uncertain audio was queued")

    def test_paused_capture_explains_backlog_without_queuing_speech(self):
        self.controller.set_enabled(False)
        self.stream.add(3, 0.3, backlog=self.engine.MAX_BACKLOG_SAMPLES + 1)
        self.capture_to_end()
        messages = [entry["message"] for entry in self.controller.diagnostics.snapshot()["entries"]]
        self.assertTrue(any("Buffered audio exceeded" in message for message in messages))
        self.assert_no_job()

    def add_fresh_command(self):
        self.stream.add(12, 0.2, action=self.assert_no_job)
        self.stream.add(19, 0.0)
        # This callback runs before the twentieth quiet frame is delivered.
        self.stream.add(1, 0.0, action=self.assert_no_job)

    def assert_fresh_command(self):
        self.assertEqual(self.engine.jobs.qsize(), 1)
        audio, generation, _ended = self.engine.jobs.get_nowait()
        self.assertEqual(generation, self.controller.generation)
        self.assertEqual(audio.ndim, 1)
        self.assertEqual(np.count_nonzero(audio), 12 * self.engine.FRAME)
        np.testing.assert_allclose(audio[audio != 0], 0.2)

    def test_twenty_captured_quiet_frames_end_utterance_without_wall_time(self):
        self.stream.add(24, 0.0)
        self.stream.add(12, 0.2)
        # Buffered reads return immediately; they still contain 570ms of silence.
        self.stream.add(19, 0.0, elapsed=0.0)
        self.stream.add(1, 0.0, elapsed=0.0, action=self.assert_no_job)
        self.capture_to_end()
        self.assert_fresh_command()

    def test_one_quiet_frame_delayed_730ms_never_splits_two_voiced_halves(self):
        self.stream.add(24, 0.0)
        self.stream.add(12, 0.3)
        self.stream.add(1, 0.0, elapsed=0.73)
        self.stream.add(12, 0.4, action=self.assert_no_job)
        self.stream.add(19, 0.0)
        self.stream.add(1, 0.0, action=self.assert_no_job)
        self.add_fresh_command()
        self.capture_to_end()
        self.assert_fresh_command()

    def test_delayed_startup_quiet_frame_cannot_rearm_capture(self):
        self.stream.add(1, 0.0)
        self.stream.add(1, 0.0, elapsed=0.73)
        self.stream.add(12, 0.4)
        self.stream.add(20, 0.0)
        self.add_fresh_command()
        self.capture_to_end()
        self.assert_fresh_command()

    def test_short_frame_discards_utterance_and_tail_until_full_quiet_boundary(self):
        self.stream.add(24, 0.0)
        self.stream.add(12, 0.3)
        self.stream.add(1, 0.4, rows=self.engine.FRAME - 1)
        self.stream.add(12, 0.4)
        self.stream.add(10, 0.0)
        self.stream.add(12, 0.4)
        self.stream.add(20, 0.0)
        self.add_fresh_command()
        self.capture_to_end()
        self.assert_fresh_command()

    def test_nonfinite_frame_discards_utterance_and_tail(self):
        self.stream.add(24, 0.0)
        self.stream.add(12, 0.3)
        self.stream.add(1, float("nan"))
        self.stream.add(12, 0.4)
        self.stream.add(20, 0.0)
        self.add_fresh_command()
        self.capture_to_end()
        self.assert_fresh_command()

    def test_backlog_discards_utterance_and_tail(self):
        self.stream.add(24, 0.0)
        self.stream.add(12, 0.3)
        self.stream.add(1, 0.4, backlog=5 * self.engine.FRAME)
        self.stream.add(12, 0.4)
        self.stream.add(20, 0.0)
        self.add_fresh_command()
        self.capture_to_end()
        self.assert_fresh_command()

    def test_overflow_needs_twenty_captured_quiet_frames_to_rearm(self):
        self.stream.add(24, 0.0)
        self.stream.add(12, 0.3)
        self.stream.add(1, 0.4, overflow=True)
        self.stream.add(12, 0.4)
        # A pause one frame short cannot make the remaining tail a new command.
        self.stream.add(19, 0.0)
        self.stream.add(12, 0.4)
        self.stream.add(20, 0.0)
        self.add_fresh_command()
        self.capture_to_end()
        self.assert_fresh_command()


if __name__ == "__main__":
    unittest.main()
