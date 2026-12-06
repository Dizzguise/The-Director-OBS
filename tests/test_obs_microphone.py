"""Active-source discovery, exact device fallback and real local PCM with fixtures."""
import ctypes
import os
import sys
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from director import Controller, validate_config
from microphone_audio import BridgePackets, DevicePackets, PcmStream, direct_device, hardware_inputs, open_microphone, resolve_input_device


KEY = "0f0f0f0f-0000-4000-8000-000000000001"
SOURCE = {"uuid": KEY, "name": "Voice", "mode": "obs", "channel": 1}
TRANSPORT_DLL = Path(__file__).resolve().parents[1] / "The Director Plugin/build/33.0.3/director-pcm-test.dll"


class InventoryTests(unittest.TestCase):
    def setUp(self):
        permissions = patch("microphone_audio.check_mac_microphone_access")
        permissions.start()
        self.addCleanup(permissions.stop)
        self.controller = Controller(SimpleNamespace(data=validate_config({"mappings": [], "input_device": SOURCE})))
        self.controller.connection(True, "")
        self.catalog = self.controller.inputs
        self.mic = {"inputUuid": KEY, "inputName": "Voice", "inputKind": "wasapi_input_capture"}
        self.responses = {"GetInputList": {"inputs": [self.mic]}, "GetSourceActive": {"videoActive": True},
                          "GetInputMute": {"inputMuted": False}}
        self.controller.obs = Mock()
        self.controller.obs.send_request.side_effect = self.respond

    def respond(self, name, data=None, callback=None):
        callback({"requestStatus": {"result": True}, "responseData": self.responses[name]})

    def test_only_active_capture_sources_appear_once(self):
        self.responses["GetInputList"]["inputs"] += [
            self.mic, {**self.mic, "inputUuid": str(uuid.uuid4()), "inputKind": "wasapi_output_capture"},
            {**self.mic, "inputUuid": str(uuid.uuid4()), "inputKind": "ffmpeg_source"}]
        self.catalog.start()
        self.responses["GetSourceActive"]["videoActive"] = False
        self.catalog.event("InputCreated", {**self.mic, "inputUuid": str(uuid.uuid4()), "inputName": "Inactive"})
        self.assertEqual(self.catalog.snapshot()["devices"], [{"uuid": KEY, "name": "Voice", "muted": False}])

    def test_selected_source_loss_stops_and_invalidates_audio(self):
        for event, fields in [("InputActiveStateChanged", {"videoActive": False}),
                              ("InputMuteStateChanged", {"inputMuted": True}), ("InputRemoved", {}),
                              ("InputSettingsChanged", {}), ("CurrentSceneCollectionChanging", {})]:
            with self.subTest(event=event):
                self.catalog.start()
                self.controller.set_enabled(True)
                epoch = self.controller.audio_epoch
                self.catalog.event(event, {"inputUuid": KEY, **fields})
                self.assertFalse(self.controller.enabled)
                self.assertGreater(self.controller.audio_epoch, epoch)

    def test_rename_and_unrelated_changes_do_not_retarget(self):
        self.catalog.start()
        self.controller.set_enabled(True)
        self.catalog.event("InputNameChanged", {"inputUuid": KEY, "inputName": "Renamed"})
        self.catalog.event("InputRemoved", {"inputUuid": str(uuid.uuid4())})
        self.assertEqual(self.catalog.selected(KEY)["name"], "Renamed")
        self.assertTrue(self.controller.enabled)
        self.controller.connection(False, "")
        self.assertEqual(self.catalog.snapshot()["devices"], [])
        with self.assertRaisesRegex(ValueError, "inactive"):
            self.catalog.selected(KEY)

    def test_old_hardware_selection_requires_explicit_obs_choice(self):
        with self.assertRaisesRegex(ValueError, "replace the saved system device"):
            with open_microphone(self.controller, {"name": "Voice", "hostapi": "MME", "channel": 0}):
                self.fail("Unexpected capture")

    def test_fallback_resolves_only_explicit_unique_obs_device(self):
        obs = Mock()
        settings = {"inputSettings": {"device_id": "endpoint-1"}}
        item = {"itemName": "Studio USB", "itemValue": "endpoint-1", "itemEnabled": True}
        props = {"propertyItems": [item]}
        device = {"name": "Studio USB", "hostapi": "Windows WASAPI", "max_input_channels": 2, "index": 3}
        def resolve(devices):
            obs.request_data.side_effect = [settings, props]
            return direct_device(obs, SOURCE, "wasapi_input_capture", devices)
        self.assertEqual(resolve([{**device, "hostapi": "MME"}, device]), 3)
        for devices in ([], [device, device], [{**device, "max_input_channels": 1}]):
            with self.assertRaises(ValueError):
                resolve(devices)
        props["propertyItems"].append({**item, "itemValue": "endpoint-2"})
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            resolve([device])
        settings["inputSettings"]["device_id"] = "default"
        with self.assertRaisesRegex(ValueError, "default"):
            resolve([device])

    def test_resampling_preserves_duration_and_selected_channel_at_common_rates(self):
        for rate in (44100, 48000):
            with self.subTest(rate=rate):
                packets = Mock(buffered_seconds=0)
                samples = np.sin(2 * np.pi * 440 * np.arange(rate) / rate).astype("float32")
                # Deliberately unrelated to the 480-sample recognition frame size.
                packets.packet.side_effect = [(chunk, rate, False) for chunk in np.array_split(samples, 97)]
                stream = PcmStream(packets, "fixture")
                blocks = [stream.read(480)[0] for _ in range(32)]
                actual = np.concatenate(blocks).ravel()
                reference = np.sin(2 * np.pi * 440 * np.arange(actual.size) / 16000)
                np.testing.assert_allclose(actual[50:], reference[50:], atol=0.0004)

    def test_direct_capture_opens_native_format_and_resamples_only_selected_channel(self):
        self.catalog.start()
        source = {**SOURCE, "mode": "device"}
        self.controller.store.data["input_device"] = source
        native = {"name": "USB Mic", "hostapi": 0, "max_input_channels": 2, "default_samplerate": 48000.0}
        block = np.full((1440, 2), .75, dtype=np.float32)
        block[:, 1] = 0.125
        fake_stream = SimpleNamespace(read=lambda n: (block, False), read_available=1440, active=True)
        import contextlib
        sd = SimpleNamespace(query_devices=lambda index=None: [native] if index is None else native,
                             query_hostapis=lambda: [{"name": "Windows WASAPI"}],
                             InputStream=Mock(return_value=contextlib.nullcontext(fake_stream)),
                             PortAudioError=RuntimeError)
        self.controller.obs.request_data.side_effect = [
            {"inputSettings": {"device_id": "fixed-id"}},
            {"propertyItems": [{"itemValue": "fixed-id", "itemName": "USB Mic", "itemEnabled": True}]}]
        with patch.dict(sys.modules, {"sounddevice": sd}), patch("microphone_audio.sys.platform", "darwin"):
            with open_microphone(self.controller, source) as stream:
                frame, lost = stream.read(480)
        sd.InputStream.assert_called_once_with(device=0, channels=2, samplerate=48000, dtype="float32", blocksize=1440)
        self.assertFalse(lost)
        np.testing.assert_allclose(frame, 0.125, atol=0.0001)

    def test_hardware_selection_is_independent_of_obs_activity_and_mute(self):
        self.catalog.start()
        hardware = {"mode": "device", "hostapi": "Windows WASAPI", "name": "Operator",
                    "endpoint_id": "capture-b", "channel": 1}
        self.controller.store.data["input_device"] = hardware
        self.controller.set_enabled(True)
        epoch = self.controller.audio_epoch
        for name, fields in [("InputMuteStateChanged", {"inputMuted": True}),
                             ("InputActiveStateChanged", {"videoActive": False}), ("InputRemoved", {})]:
            self.catalog.event(name, {"inputUuid": KEY, **fields})
        self.catalog.reset("OBS contains no microphones.")
        self.assertTrue(self.controller.enabled)
        self.assertEqual(self.controller.audio_epoch, epoch)
        packets = Mock(buffered_seconds=0.0)
        packets.packet.return_value = (np.full(1440, 0.25, dtype="float32"), 48000, False)
        import contextlib
        with patch("microphone_audio.sys.platform", "win32"), patch(
            "windows_microphone.open_endpoint", return_value=contextlib.nullcontext(packets)
        ) as open_endpoint:
            with open_microphone(self.controller, hardware, epoch) as direct:
                samples, lost = direct.read(480)
        self.controller.obs.request_data.assert_not_called()
        open_endpoint.assert_called_once_with(hardware)
        packets.start.assert_called_once_with()
        np.testing.assert_allclose(samples, 0.25, atol=0.0001)
        self.assertFalse(lost)
        self.controller.connection(False, "")
        self.assertFalse(self.controller.enabled)

    def test_windows_picker_preserves_independent_endpoints_with_identical_names(self):
        rows = [dict(name="USB Mic", hostapi="Windows WASAPI", endpoint_id=ident, max_input_channels=2)
                for ident in ("capture-b", "capture-a")]
        with patch("microphone_audio.sys.platform", "win32"), patch("windows_microphone.inputs", return_value=rows), \
                patch("windows_microphone.open_endpoint") as opened:
            self.assertEqual([r["endpoint_id"] for r in hardware_inputs()], ["capture-a", "capture-b"])
        opened.assert_not_called()

    def test_legacy_windows_selection_uses_the_exact_obs_endpoint(self):
        self.catalog.start()
        source = {**SOURCE, "mode": "device"}
        self.controller.store.data["input_device"] = source
        self.controller.obs.request_data.return_value = {"inputSettings": {"device_id": "fixed-id"}}
        import contextlib
        with patch("microphone_audio.sys.platform", "win32"), patch(
            "windows_microphone.open_endpoint", return_value=contextlib.nullcontext(Mock())
        ) as opened:
            with open_microphone(self.controller, source):
                pass
        opened.assert_called_once_with({**source, "endpoint_id": "fixed-id"})

    def test_direct_capture_reports_stopped_or_stalled_hardware(self):
        stream = SimpleNamespace(active=False, read_available=0, read=Mock())
        packets = DevicePackets(stream, 48000, 0)
        with self.assertRaisesRegex(ValueError, "stream stopped"):
            packets.packet()
        stream.active = True
        with patch("microphone_audio.time.monotonic", side_effect=[10, 11.1]), self.assertRaisesRegex(ValueError, "No audio frames"):
            packets.packet()
        stream.read.assert_not_called()


@unittest.skipUnless(os.name == "nt" and ctypes.sizeof(ctypes.c_void_p) == 8, "Windows x64 bridge")
class NativeTransportTests(unittest.TestCase):
    class Audio(ctypes.Structure):
        _fields_ = [("data", ctypes.c_void_p * 8), ("frames", ctypes.c_uint32), ("timestamp", ctypes.c_uint64)]

    def test_compiled_callback_sends_only_requested_channel_and_reports_mute(self):
        if not TRANSPORT_DLL.is_file():
            self.skipTest("Build the native test driver to exercise the PCM transport")
        bridge = ctypes.CDLL(str(TRANSPORT_DLL))
        bridge.director_audio.argtypes = (ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(self.Audio), ctypes.c_bool)
        test_pipe = rf"\\.\pipe\TheDirector-fixture-{uuid.uuid4()}"
        source_id, channel = ctypes.create_string_buffer(37), ctypes.c_uint32()
        def poll():
            return bridge.director_request(test_pipe.encode(), source_id, ctypes.byref(channel))
        self.addCleanup(bridge.director_close)
        self.assertEqual(poll(), 0)
        with patch.object(BridgePackets, "PIPE", test_pipe), BridgePackets(SOURCE) as packets:
            self.assertEqual(poll(), 1)
            self.assertEqual(source_id.value.decode(), KEY)
            self.assertEqual(channel.value, 1)
            active = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p)(lambda _: True)
            bridge.director_format(48000, 2, channel.value, active)
            left = np.ones(1024, dtype="float32")
            right = np.linspace(-0.5, 0.5, 1024, dtype="float32")
            frame = self.Audio((ctypes.c_void_p * 8)(left.ctypes.data, right.ctypes.data), 1024, 0)
            bridge.director_audio(None, None, ctypes.byref(frame), False)
            received, rate, lost = packets.packet()
            np.testing.assert_array_equal(received, right)
            self.assertEqual((rate, lost), (48000, False))
            bridge.director_audio(None, None, ctypes.byref(frame), True)
            with self.assertRaisesRegex(ValueError, "muted"):
                packets.packet()
        self.assertFalse(bridge.director_alive())
