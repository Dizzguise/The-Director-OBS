"""Audio-generation boundaries with scripted input and no microphone access."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from director import AudioEngine, Controller, validate_config


class EndOfAudio(Exception):
    """Stop capture after the last scripted frame."""


class EndOfTranscription(BaseException):
    """Stop the worker outside its ordinary transcription-error handler."""


class LifecycleStream:
    def __init__(self):
        self.frames = []
        self.position = 0
        self.now = 100.0
        self.read_available = 0

    def add(self, count, amplitude, *, action=None, elapsed=0.03,
            overflow=False, rows=None, backlog=0):
        for index in range(count):
            self.frames.append((amplitude, action if index == 0 else None,
                                elapsed, overflow if index == 0 else False,
                                rows, backlog))

    def read(self, frame_size):
        if self.position == len(self.frames):
            raise EndOfAudio()
        amplitude, action, elapsed, overflow, rows, backlog = self.frames[self.position]
        self.position += 1
        self.now += elapsed
        self.read_available = backlog
        if action is not None:
            action()
        block = np.zeros((frame_size if rows is None else rows, 2), dtype=np.float32)
        block[:, 1] = amplitude
        return block, overflow


class AudioLifecycleTests(unittest.TestCase):
    def make_capture(self):
        source = {"name": "Test input", "hostapi": "Test host", "channel": 1}
        controller = Controller(SimpleNamespace(data=validate_config({
            "mappings": [{"phrase": "camera", "scene": "Camera"}],
            "input_device": source,
            "cooldown_seconds": 0,
            "override_seconds": 0,
        })))
        controller.connection(True, "")
        controller.set_enabled(True)
        controller.obs = Mock()
        engine = AudioEngine(controller, "unused", "cpu", "int8", threshold=0.05)
        return source, controller, engine, LifecycleStream()

    def capture_to_end(self, engine, stream, source):
        with self.assertRaises(EndOfAudio):
            engine.capture(stream, source, np)

    @staticmethod
    def add_discontinuity(stream, engine, kind):
        options = {
            "overflow": {"overflow": True},
            "short frame": {"rows": engine.FRAME - 1},
            "nonfinite frame": {},
            "delayed read": {"elapsed": engine.MAX_READ_GAP + 0.1},
            "backlog": {"backlog": engine.MAX_BACKLOG_SAMPLES + engine.FRAME},
        }
        stream.add(1, float("nan") if kind == "nonfinite frame" else 0.0,
                   **options[kind])

    def transcribe_one(self, engine, model):
        job = engine.jobs.get_nowait()
        # The real worker completes task_done for this job; the second get
        # exits its infinite loop without becoming a transcription error.
        with patch.object(engine.jobs, "get", side_effect=[job, EndOfTranscription()]):
            with self.assertRaises(EndOfTranscription):
                engine.transcribe(model)

    def assert_stale_work_rejected(self, controller, old_generation, now):
        self.assertTrue(controller.enabled, "Audio loss must leave the user's enable state intact")
        self.assertTrue(controller.connected)
        self.assertGreater(controller.generation, old_generation)
        controller.obs.send_request.assert_not_called()
        self.assertIsNone(controller.pending_scene)
        self.assertEqual(controller.transcript, "")
        self.assertEqual(controller.error, "")
        # Prove that rejection came from the old generation, not a disabled
        # controller, command age, cooldown, or invalid command configuration.
        with patch("director.threading.Timer"):
            controller.process("director camera", controller.generation, now)
        controller.obs.send_request.assert_called_once()

    def test_discontinuity_invalidates_a_job_already_queued_while_enabled(self):
        for kind in ("overflow", "short frame", "nonfinite frame", "delayed read", "backlog"):
            with self.subTest(discontinuity=kind):
                source, controller, engine, stream = self.make_capture()
                old_generation = controller.generation
                stream.add(21, 0.0)  # Drop the startup boundary frame, then rearm.
                stream.add(12, 0.2)
                stream.add(20, 0.0)

                def confirm_queued():
                    self.assertEqual(engine.jobs.qsize(), 1)

                stream.add(1, 0.0, action=confirm_queued)
                self.add_discontinuity(stream, engine, kind)
                model = Mock()
                with patch("director.time.monotonic", side_effect=lambda: stream.now):
                    self.capture_to_end(engine, stream, source)
                    self.assertEqual(engine.jobs.qsize(), 1)
                    self.transcribe_one(engine, model)
                    model.transcribe.assert_not_called()
                    self.assert_stale_work_rejected(controller, old_generation, stream.now)

    def test_discontinuity_invalidates_transcription_already_in_progress(self):
        for kind in ("overflow", "short frame", "nonfinite frame", "delayed read", "backlog"):
            with self.subTest(discontinuity=kind):
                source, controller, engine, stream = self.make_capture()
                old_generation = controller.generation
                engine.jobs.put_nowait((np.zeros(engine.FRAME, dtype=np.float32),
                                       old_generation, stream.now))
                stream.add(1, 0.0)
                self.add_discontinuity(stream, engine, kind)

                def finish_after_audio_loss(*args, **kwargs):
                    # The worker admitted this generation before entering the
                    # model. Capture then discovers audio loss before text returns.
                    self.assertEqual(controller.generation, old_generation)
                    self.capture_to_end(engine, stream, source)
                    segment = SimpleNamespace(text="director camera", avg_logprob=0.0,
                                              no_speech_prob=0.0)
                    return [segment], None

                model = Mock()
                model.transcribe.side_effect = finish_after_audio_loss
                with patch("director.time.monotonic", side_effect=lambda: stream.now):
                    self.transcribe_one(engine, model)
                    model.transcribe.assert_called_once()
                    self.assert_stale_work_rejected(controller, old_generation, stream.now)

    def test_generation_transition_inside_read_requires_twenty_fresh_silent_frames(self):
        for transition in ("disable and enable", "manual override", "reconnect"):
            with self.subTest(transition=transition):
                source, controller, engine, stream = self.make_capture()
                old_generation = controller.generation

                def change_generation():
                    if transition == "disable and enable":
                        controller.set_enabled(False)
                        controller.set_enabled(True)
                    elif transition == "manual override":
                        controller.event("CurrentProgramSceneChanged", {"sceneName": "Operator"})
                    else:
                        controller.connection(False, "")
                        controller.connection(True, "")
                        controller.set_enabled(True)
                    self.assertTrue(controller.enabled)
                    self.assertTrue(controller.connected)
                    self.assertGreater(controller.generation, old_generation)

                stream.add(21, 0.0)  # Rearm before recording the old-generation prefix.
                stream.add(12, 0.3)  # Partial audio in the previous generation.
                # This silent frame straddles the generation boundary. Counting
                # it toward rearming would accept the following clipped tail.
                stream.add(1, 0.0, action=change_generation)
                stream.add(19, 0.0)
                stream.add(12, 0.4)
                stream.add(20, 0.0)

                def no_clipped_tail():
                    self.assertTrue(engine.jobs.empty(), "Boundary-crossing frame rearmed capture early")

                stream.add(12, 0.2, action=no_clipped_tail)
                stream.add(20, 0.0)
                with patch("director.time.monotonic", side_effect=lambda: stream.now):
                    self.capture_to_end(engine, stream, source)
                self.assertEqual(engine.jobs.qsize(), 1)
                audio, generation, _ended = engine.jobs.get_nowait()
                self.assertEqual(generation, controller.generation)
                self.assertEqual(np.count_nonzero(audio), 12 * engine.FRAME)
                np.testing.assert_allclose(audio[audio != 0], 0.2)

    def test_invalidation_clears_unsent_pending_and_its_timer_cannot_stop_new_command(self):
        _source, controller, _engine, stream = self.make_capture()
        with patch("director.time.monotonic", side_effect=lambda: stream.now), \
                patch("director.threading.Timer") as timer:
            # The fake transport leaves the first request awaiting admission.
            controller.process("director camera", controller.generation, stream.now)
            old_id = controller.pending_id
            old_expiration = timer.call_args.args[1]
            old_admission = controller.obs.send_request.call_args.kwargs["admit"]
            self.assertIsNotNone(old_id)
            self.assertFalse(controller.pending_dispatched)
            old_generation = controller.generation

            controller.invalidate_audio()
            self.assertGreater(controller.generation, old_generation)
            self.assertTrue(controller.enabled)
            self.assertIsNone(controller.pending_id)
            self.assertIsNone(controller.pending_scene)
            self.assertIsNone(controller.pending_ended)
            self.assertFalse(controller.pending_dispatched)
            self.assertFalse(old_admission(), "Invalidated unsent action was still admitted")
            old_expiration()
            self.assertTrue(controller.enabled, "Invalidated command's timer disabled automation")

            controller.obs.send_request.side_effect = lambda *args, **kwargs: kwargs["admit"]()
            controller.process("director camera", controller.generation, stream.now)
            new_id = controller.pending_id
            self.assertIsNotNone(new_id)
            self.assertNotEqual(old_id, new_id)
            self.assertTrue(controller.pending_dispatched)
            old_expiration()
            self.assertTrue(controller.enabled)
            self.assertEqual(controller.pending_id, new_id)
            self.assertEqual(controller.pending_scene, "Camera")
            self.assertEqual(controller.error, "")

    def test_invalidation_preserves_admitted_pending_until_confirmation(self):
        _source, controller, _engine, stream = self.make_capture()
        controller.obs.send_request.side_effect = lambda *args, **kwargs: kwargs["admit"]()
        with patch("director.time.monotonic", side_effect=lambda: stream.now), \
                patch("director.threading.Timer") as timer:
            controller.process("director camera", controller.generation, stream.now)
            pending = (controller.pending_id, controller.pending_scene, controller.pending_ended)
            expiration = timer.call_args.args[1]
            self.assertTrue(controller.pending_dispatched)

            controller.invalidate_audio()
            self.assertTrue(controller.enabled)
            self.assertTrue(controller.pending_dispatched)
            self.assertEqual((controller.pending_id, controller.pending_scene,
                              controller.pending_ended), pending)

            generation = controller.generation
            controller.obs.send_request.call_args.args[2]({"requestStatus": {"result": True}})
            controller.event("CurrentProgramSceneChanged", {"sceneName": "Camera"})
            self.assertEqual(controller.scene, "Camera")
            self.assertEqual(controller.generation, generation,
                             "Confirmation of an admitted request became an operator override")
            self.assertEqual(controller.override_until, 0.0)
            self.assertIsNone(controller.pending_id)
            self.assertFalse(controller.pending_dispatched)
            expiration()
            self.assertTrue(controller.enabled, "Confirmed command's timer disabled automation")
            self.assertEqual(controller.error, "")

    def test_invalidation_keeps_timeout_protection_for_unconfirmed_admitted_request(self):
        _source, controller, _engine, stream = self.make_capture()
        controller.obs.send_request.side_effect = lambda *args, **kwargs: kwargs["admit"]()
        with patch("director.time.monotonic", side_effect=lambda: stream.now), \
                patch("director.threading.Timer") as timer:
            controller.process("director camera", controller.generation, stream.now)
            expiration = timer.call_args.args[1]
            controller.invalidate_audio()
            self.assertTrue(controller.pending_dispatched)
            expiration()
            self.assertFalse(controller.enabled)
            self.assertIsNone(controller.pending_id)
            self.assertIn("did not confirm", controller.error)


if __name__ == "__main__":
    unittest.main()
