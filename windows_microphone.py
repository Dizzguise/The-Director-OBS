"""Windows capture endpoint inventory and shared-mode PCM for the desktop app."""
import contextlib
import ctypes as ct
from functools import lru_cache
from pathlib import Path
import time

from microphone_access import MicrophoneAccessRequired, windows_permission_help


UInt = ct.c_uint32
Visit = ct.CFUNCTYPE(None, ct.c_wchar_p, ct.c_wchar_p, UInt)


@lru_cache(maxsize=1)
def library():
    dll = ct.CDLL(str(Path(__file__).resolve().parent / "native" / "windows_microphone.dll"))
    ptr = ct.POINTER
    signatures = {
        "mic_list": [Visit],
        "mic_open": [ct.c_wchar_p, UInt, ptr(ct.c_void_p), ptr(UInt), ptr(UInt), ptr(UInt), ptr(ct.c_char_p)],
        "mic_start": [ct.c_void_p],
        "mic_pending": [ct.c_void_p, ptr(UInt)],
        "mic_read": [ct.c_void_p, ct.c_void_p, UInt, ptr(UInt), ptr(ct.c_int)],
        "mic_close": [ct.c_void_p],
    }
    for name, arguments in signatures.items():
        function = getattr(dll, name)
        function.argtypes = arguments
        function.restype = None if name == "mic_close" else ct.c_int32
    return dll


def check(result, stage, name):
    if result >= 0:
        return
    code = result & 0xffffffff
    detail = f'{name}: WASAPI could not {stage} (0x{code:08X}).'
    if code == 0x80070005:
        raise MicrophoneAccessRequired(f"{detail} {windows_permission_help()}")
    hints = {0x8889000A: "Another app has the device in exclusive mode.",
             0x88890004: "The device was disconnected or changed.",
             0x80070490: "The selected endpoint is unavailable.",
             0x88890008: "The device rejected the requested shared audio format."}
    raise ValueError(f"{detail} {hints.get(code, '')}".rstrip())


def inputs():
    rows = []

    @Visit
    def add(endpoint, name, channels):
        rows.append({"name": name, "hostapi": "Windows WASAPI", "endpoint_id": endpoint.casefold(),
                     "max_input_channels": channels or None})

    check(library().mic_list(add), "list active capture endpoints", "Microphones")
    return rows


class WindowsPackets:
    def __init__(self, dll, handle, source, rate, channels, capacity):
        import numpy as np
        self.dll, self.handle, self.name = dll, handle, source["name"]
        self.rate, self.channels = rate, channels
        self.buffer = np.empty(capacity, dtype=np.float32)

    def start(self):
        check(self.dll.mic_start(self.handle), "start capture", self.name)

    @property
    def buffered_seconds(self):
        count = UInt()
        check(self.dll.mic_pending(self.handle, ct.byref(count)), "check the capture buffer", self.name)
        return count.value / self.rate

    def packet(self):
        frames, lost = UInt(), ct.c_int()
        deadline = time.monotonic() + 1.0
        while True:
            result = self.dll.mic_read(self.handle, self.buffer.ctypes.data, self.buffer.size,
                                       ct.byref(frames), ct.byref(lost))
            check(result, "read microphone samples", self.name)
            if frames.value:
                return self.buffer[:frames.value], self.rate, bool(lost.value)
            if time.monotonic() >= deadline:
                raise ValueError(f"{self.name}: The microphone opened but delivered no audio frames.")
            time.sleep(0.003)


@contextlib.contextmanager
def open_endpoint(source):
    """Prepare only the explicitly selected capture endpoint. Starting is separate."""
    dll = library()
    handle, stage = ct.c_void_p(), ct.c_char_p()
    rate, channels, capacity = UInt(), UInt(), UInt()
    result = dll.mic_open(source["endpoint_id"], source["channel"], ct.byref(handle), ct.byref(rate),
                          ct.byref(channels), ct.byref(capacity), ct.byref(stage))
    check(result, stage.value.decode("ascii"), source["name"])
    try:
        yield WindowsPackets(dll, handle, source, rate.value, channels.value, capacity.value)
    finally:
        dll.mic_close(handle)
