"""Selected-source PCM transports and streaming sample-rate conversion."""
from __future__ import annotations

import contextlib
import ctypes
import os
import struct
import sys
import time

import windows_microphone
from microphone_access import check_mac_microphone_access


class BridgePackets:
    PIPE = r"\\.\pipe\TheDirector-OBS-PCM-v1"
    SETUP_HINT = "Check the selected OBS source and restart Director in the dock"
    SIGNAL_HINT = "Check its mixer meter and bridge script."
    HEADER = struct.Struct("<IIIIQ")
    ERRORS = {1: "OBS microphone is muted", 2: "Channel is unavailable in OBS audio settings",
              3: "OBS source is inactive or no longer exists", 4: "OBS audio format changed"}

    def __init__(self, source):
        self.source = source
        self.sequence = None
        self.rate = 0

    def __enter__(self):
        if os.name != "nt":
            raise ValueError("The OBS PCM bridge needs Windows x64. Select direct device capture.")
        import _winapi as win
        try:
            # Identification only: the pipe server cannot impersonate the client.
            self.handle = win.CreateFile(self.PIPE, win.GENERIC_READ | win.GENERIC_WRITE,
                                         0, 0, win.OPEN_EXISTING, 0x110000, 0)
        except OSError as exc:
            if exc.winerror == 231:
                raise ValueError("OBS audio bridge is in use. Close the other Director session and retry.") from exc
            raise ValueError(f"{self.SETUP_HINT} (Windows error {exc.winerror})") from exc
        try:
            win.WriteFile(self.handle, self.source["uuid"].encode("ascii") + bytes([self.source["channel"]]))
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *args):
        import _winapi as win
        win.CloseHandle(self.handle)

    @property
    def buffered_seconds(self):
        import _winapi as win
        return win.PeekNamedPipe(self.handle)[0] / (4 * max(1, self.rate))

    def packet(self):
        import _winapi as win
        import numpy as np
        deadline = time.monotonic() + 1.0
        while win.PeekNamedPipe(self.handle)[0] < self.HEADER.size:
            if time.monotonic() >= deadline:
                raise ValueError(f"No PCM arrived from the selected OBS source. {self.SIGNAL_HINT}")
            time.sleep(0.003)
        header, _ = win.ReadFile(self.handle, self.HEADER.size)
        seq, rate, frames, status, tick = self.HEADER.unpack(header)
        if status:
            raise ValueError(self.ERRORS.get(status, "OBS bridge reported an audio error"))
        if not 8000 <= rate <= 384000 or not 0 < frames <= 8192:
            raise ValueError("Invalid OBS bridge audio format")
        # Each complete packet is written atomically. Never block on a bad length.
        if win.PeekNamedPipe(self.handle)[0] < 4 * frames:
            raise ValueError("Incomplete OBS audio packet")
        payload, _ = win.ReadFile(self.handle, frames * 4)
        if len(payload) != frames * 4:
            raise ValueError("Incomplete OBS audio samples")
        kernel_tick = ctypes.windll.kernel32.GetTickCount64
        kernel_tick.restype = ctypes.c_ulonglong
        if not 0 <= kernel_tick() - tick <= 120:
            raise ValueError("OBS audio is delayed. Check system load and enable again.")
        lost = self.sequence is not None and seq != (self.sequence + 1) % (2**32)
        self.sequence, self.rate = seq, rate
        return np.frombuffer(payload, dtype="<f4"), rate, lost


class PcmStream:
    """Continuously resample one chosen channel, returning exact recognition frames."""
    selected_channel = 0

    def __init__(self, packets, route, name=None):
        import av
        self.av = av
        self.packets, self.route, self.name = packets, route, name
        self.rate = 0
        self.fifo = av.AudioFifo()

    @property
    def read_available(self):
        return self.fifo.samples + int(self.packets.buffered_seconds * 16000)

    def read(self, frames):
        lost = False
        deadline = time.monotonic() + 1.2
        while self.fifo.samples < frames:
            if time.monotonic() >= deadline:
                raise ValueError("Microphone packets are interrupted. Check the source and system load.")
            samples, rate, interrupted = self.packets.packet()
            if rate != self.rate or interrupted:
                lost |= interrupted or bool(self.rate)
                self.rate = rate
                self.resampler = self.av.AudioResampler(format="flt", layout="mono", rate=16000)
                self.fifo = self.av.AudioFifo()
            frame = self.av.AudioFrame.from_ndarray(samples.reshape(1, -1).copy(), format="flt", layout="mono")
            frame.sample_rate = rate
            for output in self.resampler.resample(frame):
                self.fifo.write(output)
        return self.fifo.read(frames).to_ndarray().reshape(-1, 1), lost


class DevicePackets:
    def __init__(self, stream, rate, channel):
        self.stream, self.rate, self.channel = stream, rate, channel

    @property
    def buffered_seconds(self):
        return self.stream.read_available / self.rate

    def packet(self):
        frames = round(self.rate * 0.03)
        deadline = time.monotonic() + 1.0
        while self.stream.active:
            if self.stream.read_available >= frames:
                break
            if time.monotonic() >= deadline:
                raise ValueError("No audio frames from the selected microphone. Check the device connection.")
            time.sleep(0.003)
        else:
            raise ValueError("The selected microphone stream stopped. Check the device connection.")
        block, overflow = self.stream.read(frames)
        return block[:, self.channel], self.rate, overflow


def list_input_devices():
    import sounddevice as sd
    hosts = sd.query_hostapis()
    devices = []
    for index, item in enumerate(sd.query_devices()):
        # These Windows aliases follow the current system default and may change
        # to a different physical source without a settings change.
        is_default_alias = item["name"].casefold() in {"microsoft sound mapper - input", "primary sound capture driver"}
        if item["max_input_channels"] > 0 and not is_default_alias:
            devices.append({"index": index, "name": item["name"], "hostapi": hosts[item["hostapi"]]["name"],
                            "max_input_channels": item["max_input_channels"]})
    return devices


def resolve_input_device(selection, devices):
    if not selection:
        raise ValueError("Select a microphone or input channel in the dock")
    identity = "endpoint_id" if selection.get("endpoint_id") else "name"
    matches = [d for d in devices if d["hostapi"] == selection["hostapi"]
               and d.get(identity) == selection[identity]]
    if len(matches) != 1:
        raise ValueError("Selected input is unavailable or ambiguous; select another input")
    if selection["channel"] >= matches[0]["max_input_channels"]:
        raise ValueError("Selected input channel is unavailable")
    return matches[0]["index"]


def hardware_inputs():
    devices = windows_microphone.inputs() if sys.platform == "win32" else list_input_devices()
    return sorted(devices, key=lambda d: (d["name"].casefold(), d.get("endpoint_id", ""), d["hostapi"]))


def obs_device_id(obs, source):
    settings = obs.request_data("GetInputSettings", {"inputUuid": source["uuid"]}).get("inputSettings", {})
    endpoint = settings.get("device_id")
    if not isinstance(endpoint, str) or not endpoint or endpoint.casefold() in {"default", "default_input"}:
        raise ValueError("This older selection points to the OBS default. In Settings > Listening, "
                         "choose Direct microphone and select the microphone by name.")
    return endpoint


def direct_device(obs, source, kind, devices):
    from obs_inputs import MIC_KINDS
    query = {"inputUuid": source["uuid"]}
    endpoint = obs_device_id(obs, source)
    properties = obs.request_data("GetInputPropertiesListPropertyItems", {**query, "propertyName": "device_id"})
    items = [item for item in properties.get("propertyItems", []) if item.get("itemEnabled") is True]
    names = [item.get("itemName") for item in items if item.get("itemValue") == endpoint]
    if len(names) != 1 or not names[0] or sum(item.get("itemName") == names[0] for item in items) != 1:
        raise ValueError("OBS microphone device identity is missing or ambiguous. Use the OBS bridge.")
    selection = {"name": names[0], "hostapi": MIC_KINDS[kind], "channel": source["channel"]}
    return resolve_input_device(selection, devices)


@contextlib.contextmanager
def open_microphone(controller, source, epoch=None):
    if source.get("mode") == "obs":
        controller.inputs.selected(source["uuid"])
        try:
            with getattr(controller, "obs_packets", BridgePackets)(source) as packets:
                yield PcmStream(packets, "OBS source PCM")
        except OSError as exc:
            raise ValueError(f"OBS audio bridge disconnected ({exc}). {BridgePackets.SETUP_HINT}.") from exc
        return
    if not source.get("mode"):
        raise ValueError("Select a named Direct microphone in Settings to replace the saved system device")
    row = None
    if source.get("uuid"):
        try:
            row = controller.inputs.selected(source["uuid"])
        except ValueError as exc:
            raise ValueError(f"{exc}. Choose the physical microphone in Settings > Listening for direct capture.") from exc
    if sys.platform == "win32":
        selection = source
        if row and row["kind"] == "wasapi_input_capture":
            selection = {**source, "endpoint_id": obs_device_id(controller.obs, source)}
        if not selection.get("endpoint_id"):
            raise ValueError("Choose a named Windows microphone in Settings > Listening.")
        with windows_microphone.open_endpoint(selection) as packets:
            with controller.lock:
                if controller.store.data["input_device"] != source or (epoch is not None and controller.audio_epoch != epoch):
                    raise ValueError("Microphone selection changed while opening the device")
            packets.start()
            yield PcmStream(packets, "Direct device PCM", selection["name"])
        return
    if sys.platform == "darwin":
        check_mac_microphone_access()
    import sounddevice as sd
    if row:
        index = direct_device(controller.obs, source, row["kind"], list_input_devices())
    else:
        index = resolve_input_device(source, hardware_inputs())
    device = sd.query_devices(index)
    rate = int(device["default_samplerate"])
    channels = device["max_input_channels"]
    with controller.lock:
        if controller.store.data["input_device"] != source or (epoch is not None and controller.audio_epoch != epoch):
            raise ValueError("Microphone selection changed while checking its device")
    try:
        with sd.InputStream(device=index, channels=channels, samplerate=rate, dtype="float32",
                            blocksize=round(rate * 0.03)) as stream:
            yield PcmStream(DevicePackets(stream, rate, source["channel"]), "Direct device PCM", device["name"])
    except sd.PortAudioError as exc:
        raise ValueError(f'{device["name"]}, {rate} Hz, {channels} ch: {exc}') from exc
