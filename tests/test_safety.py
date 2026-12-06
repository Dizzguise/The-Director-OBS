"""Regression cases for intentional commands and fail-closed audio handling."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from microphone_audio import list_input_devices, resolve_input_device
from director import (MAX_COMMAND_AGE, Controller, match_trigger,
                      segments_confident, validate_config)


class IntentionalCommandTests(unittest.TestCase):
    def setUp(self):
        self.mappings = [{"phrase": "switch camera", "scene": "Camera"}]

    def test_wake_phrase_is_required_and_normalized(self):
        self.assertEqual(match_trigger("DIRECTOR, switch CAMERA!", self.mappings), "Camera")
        self.assertEqual(match_trigger("ＤＩＲＥＣＴＯＲ switch camera", self.mappings), "Camera")
        self.assertIsNone(match_trigger("switch camera", self.mappings))

    def test_partial_embedded_quoted_and_negated_commands_are_rejected(self):
        examples = (
            "director switch", "director", "switch camera director",
            "please director switch camera", "director switch camera later",
            "don't director switch camera", "director don't switch camera",
            'I said "director switch camera" as an example',
            'the command is "director switch camera"',
            "directors switch camera", "superdirector switch camera",
            "director switch cameraman", "director switch camera director switch camera",
        )
        for text in examples:
            with self.subTest(text=text):
                self.assertIsNone(match_trigger(text, self.mappings))

    def test_custom_multiword_wake_phrase_replaces_default(self):
        self.assertEqual(match_trigger("Hey, director! Switch camera.", self.mappings,
                                       wake_phrase="hey director"), "Camera")
        for text in ("director switch camera", "hey switch camera", "hey director switch"):
            with self.subTest(text=text):
                self.assertIsNone(match_trigger(text, self.mappings, wake_phrase="hey director"))

    def test_wake_off_matches_consecutive_whole_words_anywhere(self):
        for words in ("ＳＷＩＴＣＨ, CAMERA!", "please switch camera", "switch camera later"):
            self.assertEqual(match_trigger(words, self.mappings, require_wake_phrase=False), "Camera")
        for words in ("switch", "switch cameraman", "switch the camera", "switching camera", ""):
            with self.subTest(words=words):
                self.assertIsNone(match_trigger(words, self.mappings, require_wake_phrase=False))


class SafetyConfigTests(unittest.TestCase):
    def test_wake_requirement_needs_an_explicit_boolean(self):
        self.assertTrue(validate_config({"mappings": []})["require_wake_phrase"])
        disabled = validate_config({"mappings": [], "require_wake_phrase": False, "wake_phrase": ""})
        self.assertFalse(disabled["require_wake_phrase"])
        for value in (0, 1, None, "false", "true"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_config({"mappings": [], "require_wake_phrase": value})

    def test_wake_phrase_defaults_to_director(self):
        self.assertEqual(validate_config({"mappings": []})["wake_phrase"], "director")

    def test_custom_wake_phrase_and_confidence_are_preserved(self):
        config = validate_config({"mappings": [], "wake_phrase": "Hey Director",
                                  "min_avg_logprob": -0.4, "max_no_speech_prob": 0.2})
        self.assertEqual(config["wake_phrase"], "Hey Director")
        self.assertEqual(config["min_avg_logprob"], -0.4)
        self.assertEqual(config["max_no_speech_prob"], 0.2)

    def test_invalid_wake_phrases_are_rejected(self):
        for value in (None, True, 4, "", "   ", "!!!"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    validate_config({"mappings": [], "wake_phrase": value})

    def test_confidence_values_reject_nonfinite_and_wrong_types(self):
        for key in ("min_avg_logprob", "max_no_speech_prob"):
            for value in (True, None, "0.5", float("nan"), float("inf"), -float("inf")):
                with self.subTest(key=key, value=value):
                    with self.assertRaises(ValueError):
                        validate_config({"mappings": [], key: value})

    def test_source_selection_preserves_identity_and_zero_based_channel(self):
        selection = {"name": "USB Microphone", "hostapi": "Windows WASAPI", "channel": 1}
        self.assertEqual(validate_config({"mappings": [], "input_device": selection})["input_device"], selection)

    def test_invalid_source_selection_is_rejected(self):
        valid = {"name": "USB Microphone", "hostapi": "Windows WASAPI", "channel": 0}
        invalid = ("default", {}, {**valid, "name": ""}, {**valid, "hostapi": " "},
                   {**valid, "channel": -1}, {**valid, "channel": 64},
                   {**valid, "channel": True}, {**valid, "channel": "0"})
        for selection in invalid:
            with self.subTest(selection=selection):
                with self.assertRaises(ValueError):
                    validate_config({"mappings": [], "input_device": selection})


class ConfidenceGateTests(unittest.TestCase):
    def setUp(self):
        self.config = validate_config({"mappings": [], "min_avg_logprob": -0.4,
                                       "max_no_speech_prob": 0.2})

    def segment(self, logprob=-0.3, no_speech=0.1):
        return SimpleNamespace(avg_logprob=logprob, no_speech_prob=no_speech)

    def test_empty_or_any_uncertain_segment_rejects_entire_utterance(self):
        self.assertFalse(segments_confident([], self.config))
        for uncertain in (self.segment(logprob=-0.5), self.segment(no_speech=0.3)):
            with self.subTest(segment=uncertain):
                self.assertFalse(segments_confident([self.segment(), uncertain], self.config))

    def test_configured_thresholds_and_inclusive_boundaries_are_used(self):
        self.assertTrue(segments_confident([self.segment(-0.4, 0.2)], self.config))
        speech = [self.segment(-0.6, 0.3)]
        self.assertFalse(segments_confident(speech, self.config))
        self.assertTrue(segments_confident(speech, validate_config({"mappings": []})))


class SourceResolutionTests(unittest.TestCase):
    def setUp(self):
        self.selection = {"name": "USB Microphone", "hostapi": "Windows WASAPI", "channel": 1}
        self.devices = [
            {"index": 3, "name": "USB Microphone", "hostapi": "MME", "max_input_channels": 1},
            {"index": 8, "name": "USB Microphone", "hostapi": "Windows WASAPI", "max_input_channels": 2},
        ]

    def test_resolution_uses_both_name_and_host_api(self):
        self.assertEqual(resolve_input_device(self.selection, self.devices), 8)

    def test_device_index_changes_do_not_change_selected_identity(self):
        devices = [{**device, "index": device["index"] + 10} for device in reversed(self.devices)]
        self.assertEqual(resolve_input_device(self.selection, devices), 18)

    def test_missing_or_duplicate_identity_fails_closed(self):
        for devices in ([], [self.devices[0]], [self.devices[1], {**self.devices[1], "index": 9}]):
            with self.subTest(devices=devices):
                with self.assertRaises(ValueError):
                    resolve_input_device(self.selection, devices)
        with self.assertRaises(ValueError):
            resolve_input_device(None, self.devices)

    def test_channel_must_exist_on_selected_device(self):
        with self.assertRaises(ValueError):
            resolve_input_device({**self.selection, "channel": 2}, self.devices)


class InputDeviceListingTests(unittest.TestCase):
    def list_devices(self, raw_devices):
        audio = SimpleNamespace(
            query_hostapis=Mock(return_value=[{"name": "MME"}, {"name": "Windows WASAPI"}]),
            query_devices=Mock(return_value=raw_devices),
        )
        with patch.dict("sys.modules", {"sounddevice": audio}):
            devices = list_input_devices()
        audio.query_devices.assert_called_once_with()
        return devices

    def test_windows_default_aliases_and_output_only_devices_are_omitted(self):
        devices = self.list_devices([
            {"name": "Microsoft Sound Mapper - Input", "hostapi": 0, "max_input_channels": 2},
            {"name": "USB Microphone", "hostapi": 1, "max_input_channels": 2},
            {"name": "PRIMARY SOUND CAPTURE DRIVER", "hostapi": 0, "max_input_channels": 2},
            {"name": "Speakers", "hostapi": 1, "max_input_channels": 0},
            {"name": "Line In", "hostapi": 0, "max_input_channels": 1},
        ])
        self.assertEqual(devices, [
            {"index": 1, "name": "USB Microphone", "hostapi": "Windows WASAPI", "max_input_channels": 2},
            {"index": 4, "name": "Line In", "hostapi": "MME", "max_input_channels": 1},
        ])

    def test_named_sources_remain_selectable_when_default_aliases_exist(self):
        devices = self.list_devices([
            {"name": "Microsoft Sound Mapper - Input", "hostapi": 0, "max_input_channels": 2},
            {"name": "Primary Sound Capture Driver", "hostapi": 0, "max_input_channels": 2},
            {"name": "Microphone (USB Audio)", "hostapi": 0, "max_input_channels": 2},
            {"name": "Microphone (USB Audio)", "hostapi": 1, "max_input_channels": 2},
        ])
        selection = {"name": "Microphone (USB Audio)", "hostapi": "Windows WASAPI", "channel": 1}
        self.assertEqual(resolve_input_device(selection, devices), 3)
        for alias in ("Microsoft Sound Mapper - Input", "Primary Sound Capture Driver"):
            with self.subTest(alias=alias), self.assertRaises(ValueError):
                resolve_input_device({"name": alias, "hostapi": "MME", "channel": 0}, devices)

    def test_reenumeration_resolves_saved_identity_at_new_native_index(self):
        alias = {"name": "Microsoft Sound Mapper - Input", "hostapi": 0, "max_input_channels": 2}
        microphone = {"name": "USB Microphone", "hostapi": 1, "max_input_channels": 2}
        unrelated = {"name": "Line In", "hostapi": 0, "max_input_channels": 1}
        selection = {"name": "USB Microphone", "hostapi": "Windows WASAPI", "channel": 0}
        first = self.list_devices([alias, microphone])
        later = self.list_devices([unrelated, alias, microphone])
        self.assertEqual(resolve_input_device(selection, first), 1)
        self.assertEqual(resolve_input_device(selection, later), 2)


class FreshCommandTests(unittest.TestCase):
    def setUp(self):
        self.clock = patch("director.time.monotonic", return_value=100.0)
        self.now = self.clock.start()
        self.addCleanup(self.clock.stop)
        self.timer = patch("director.threading.Timer")
        self.timer_mock = self.timer.start()
        self.addCleanup(self.timer.stop)
        self.controller = Controller(SimpleNamespace(data=validate_config({
            "mappings": [{"phrase": "switch camera", "scene": "Camera"}],
        })))
        self.controller.obs = Mock()
        self.controller.connection(True, "")
        self.controller.set_enabled(True)

    def test_old_recognition_cannot_act_even_when_generation_is_current(self):
        self.assertEqual(MAX_COMMAND_AGE, 10)
        self.controller.process("director switch camera", self.controller.generation, 100.0 - MAX_COMMAND_AGE - 0.1)
        self.controller.obs.send_request.assert_not_called()

    def test_future_audio_timestamp_is_rejected(self):
        self.controller.process("director switch camera", self.controller.generation, 100.1)
        self.controller.obs.send_request.assert_not_called()

    def test_recent_recognition_can_act(self):
        self.controller.process("director switch camera", self.controller.generation, 99.0)
        self.controller.obs.send_request.assert_called_once()

    def test_send_failure_clears_pending_timeout_identity(self):
        self.controller.obs.send_request.side_effect = OSError("socket closed")
        self.controller.process("director switch camera", self.controller.generation, 99.0)
        self.assertIsNone(self.controller.pending_scene)
        self.assertIsNone(self.controller.pending_ended)
        self.timer_mock.call_args.args[1]()
        self.assertEqual(self.controller.error, "socket closed")
        self.assertFalse(self.controller.enabled)

    def test_disconnect_clears_both_pending_fields(self):
        self.controller.process("director switch camera", self.controller.generation, 99.0)
        self.controller.connection(False, "disconnected")
        self.assertIsNone(self.controller.pending_scene)
        self.assertIsNone(self.controller.pending_ended)
        self.assertFalse(self.controller.enabled)

    def test_core_emergency_stop_blocks_direct_enable_and_clears_pending_audio(self):
        self.controller.process("director switch camera", self.controller.generation, 99.0)
        old_generation = self.controller.generation
        self.controller.emergency_stop()
        token = self.controller.emergency_id
        self.assertTrue(self.controller.emergency_latched)
        self.assertFalse(self.controller.enabled)
        self.assertIsNone(self.controller.pending_scene)
        self.assertIsNone(self.controller.pending_ended)
        self.assertGreater(self.controller.generation, old_generation)
        with self.assertRaises(ValueError):
            self.controller.set_enabled(True)
        self.controller.rearm(token)
        self.assertFalse(self.controller.enabled)
        self.controller.set_enabled(True)
        self.now.return_value = 104
        self.controller.process("director switch camera", old_generation, 103.0)
        self.assertEqual(self.controller.obs.send_request.call_count, 1,
                         "Recognition from before the emergency stop must stay invalid after reset")


if __name__ == "__main__":
    unittest.main()
