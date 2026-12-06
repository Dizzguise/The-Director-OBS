"""Local speech worker owned by one OBS plugin instance through inherited pipes."""
import base64
import hmac
import json
import logging
import os
from pathlib import Path
import queue
import secrets
import sys
import threading
import time
import uuid

import director
from microphone_audio import BridgePackets


class PluginConfig(director.ConfigStore):
    def __init__(self, path, send):
        super().__init__(path)
        self.send = send

    def publish_source(self):
        source = self.data.get("input_device") or {}
        selected = source if source.get("mode") == "obs" else {}
        self.send({"type": "source", "uuid": selected.get("uuid", ""), "channel": selected.get("channel", -1)})

    def save(self, data, *, scenes=None):
        super().save(data, scenes=scenes)
        self.publish_source()


class Host:
    def __init__(self, controller, output):
        self.controller = controller
        self.output = output
        self.revision = 0
        self.current_uuid = None
        self.pending = {}

    def send_request(self, name, data, callback, *, admit):
        if name != "SetCurrentProgramScene":
            raise ValueError("Unknown native OBS action")
        with self.controller.lock:
            if not admit():
                raise director.DispatchCancelled()
            request = uuid.uuid4().hex
            self.pending.clear()  # Controller admits one pending scene change.
            self.pending[request] = callback
            message = {"type": "switch", "id": request, "from": self.controller.scene,
                       "revision": self.revision, "issued": int(time.time() * 1000)}
            if "sceneName" in data:
                message["scene"] = data["sceneName"]
            if data.get("sceneUuid"):
                message["sceneUuid"] = data["sceneUuid"]
            if self.current_uuid:
                message["fromUuid"] = self.current_uuid
            self.output(message)
        return request

    def request_data(self, name, data):
        if name == "GetInputSettings":
            row = self.controller.inputs.selected(data["inputUuid"])
            return {"inputSettings": {"device_id": row.get("device_id")}}
        raise ValueError("Choose the physical microphone in Settings > Listening.")

    def update(self, message):
        c = self.controller
        with c.lock:
            if message["type"] == "emergency_ack":
                c.confirm_emergency(message.get("id"))
                return
            if message["type"] == "result":
                callback = self.pending.pop(message["id"], None)
                if callback:
                    callback({"requestStatus": {"result": message["ok"], "comment": message.get("reason", "")},
                              "native_transition_duration_ms": message.get("transition_duration_ms")})
                return
            if message["type"] != "snapshot":
                raise ValueError("Unknown plugin message")
            self.revision = message["revision"]
            if message.get("changing"):
                self.current_uuid = None
                c.event("CurrentSceneCollectionChanging", {})
                c.inputs.reset("OBS is changing scene collections.")
                return
            collection_was_changing = c.collection_changing
            if not c.connected:
                c.connection(True, "")
            if collection_was_changing:
                c.event("CurrentSceneCollectionChanged", {})
            previous_scene = c.scene
            rows = [row if isinstance(row, dict) else {"sceneName": row} for row in message["scenes"]]
            inventory = {"scenes": rows}
            if "collectionName" in message:
                inventory["collectionName"] = message["collectionName"]
            c.event("SceneListChanged", inventory)
            current = message["current"]
            current_uuid = message.get("currentUuid")
            if not previous_scene:
                initial = {"currentProgramSceneName": current}
                if current_uuid:
                    initial["currentProgramSceneUuid"] = current_uuid
                c.event("initial", initial)
            elif current != previous_scene or (current_uuid and current_uuid != self.current_uuid):
                program = {"sceneName": current, "origin": message.get("origin")}
                if current_uuid:
                    program["sceneUuid"] = current_uuid
                c.event("CurrentProgramSceneChanged", program)
            self.current_uuid = current_uuid
            rows = {r["uuid"]: r for r in message["inputs"]}
            old = c.inputs.rows
            c.inputs.rows = rows
            c.inputs.message = ""
            selected = c.store.data.get("input_device") or {}
            key = selected.get("uuid")
            if key in old and (key not in rows or any(
                old[key].get(k) != rows[key].get(k) for k in ("active", "muted", "device_id")
            )):
                c.audio_route_changed(key, "Selected OBS microphone changed.")


class PluginController(director.Controller):
    native_transition_timing = True
    emergency_requires_confirmation = True

    def __init__(self, store, send):
        super().__init__(store)
        self.send = send

    def emergency_stop(self):
        with self.lock:
            super().emergency_stop()
            self.send({"type": "emergency", "active": True, "id": self.emergency_id})

    def confirm_emergency(self, emergency_id):
        with self.lock:
            if self.emergency_latched and not self.emergency_confirmed and emergency_id == self.emergency_id:
                self.emergency_confirmed = True
                self.last_event = "Emergency stop confirmed by OBS; reset before enabling"
                self.diagnostics.record("Control", self.last_event)

    def rearm(self, emergency_id):
        with self.lock:
            super().rearm(emergency_id)
            self.send({"type": "emergency", "active": False})


def dock_token(profile, port):
    root = os.environ.get("DIRECTOR_REHEARSAL_ROOT")
    seed = os.environ.pop("DIRECTOR_REHEARSAL_DOCK_SEED", "")
    if sys.platform == "win32" and root and seed:
        fixture = Path(root).resolve()
        if (fixture / "rehearsal.only").is_file() and profile.resolve().is_relative_to(fixture / "config"):
            # The external rehearsal runner owns this random seed and the disposable profile.
            key = bytes.fromhex(seed)
            if len(key) != 32:
                raise ValueError("Invalid rehearsal configuration.")
            identity = f"{os.getpid()}:{port}".encode("ascii")
            digest = hmac.digest(key, identity, "sha256")
            return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return secrets.token_urlsafe(32)


def serve(control):
    # The dock forwards this stream into the normal OBS session log.
    logging.basicConfig(stream=sys.stderr, format="%(message)s")
    logging.getLogger("voice_diagnostics").setLevel(logging.INFO)
    init = json.loads(control.readline(65536))
    if init.get("protocol") != 2 or init.get("type") != "init":
        raise ValueError("Incompatible Director plugin and speech engine.")
    if sys.platform == "darwin":
        os.set_inheritable(int(init["pipe"]), False)
    profile = Path(init["profile"])
    profile.mkdir(parents=True, exist_ok=True)
    if getattr(sys, "frozen", False):
        os.environ["HF_HUB_OFFLINE"] = "1"
        os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    if getattr(sys, "frozen", False) and sys.platform == "win32":
        # Resolve FFmpeg and its dependencies from the same OBS installation as the parent.
        import ctypes
        obs_bin = Path(init["obsBin"])
        if not obs_bin.is_absolute() or not (obs_bin / "obs64.exe").is_file():
            raise ValueError("Cannot locate the OBS 33.0.3 media libraries.")
        try:
            obs_media = [ctypes.WinDLL(str(obs_bin / (name + ".dll")), winmode=0x900)
                         for name in ("avutil-60", "swresample-6", "swscale-9", "avcodec-62",
                                      "avformat-62", "avfilter-11", "avdevice-62")]
        except OSError as exc:
            raise ValueError(f"Could not load the OBS 33.0.3 media libraries from {obs_bin}: {exc}") from exc
    # NumPy and CTranslate2 initialize native runtimes and start Windows threads.
    # Finish those imports before starting the HTTP, audio and IPC threads.
    import numpy
    from faster_whisper import WhisperModel
    stop = threading.Event()
    output = queue.Queue(maxsize=128)

    def send(message):
        try:
            output.put_nowait(message)
        except queue.Full:
            os._exit(2)  # Host is no longer consuming control messages.

    def write():
        try:
            while True:
                row = output.get()
                sys.stdout.buffer.write(json.dumps(row, ensure_ascii=True).encode("ascii") + b"\n")
                sys.stdout.buffer.flush()
        except OSError:
            os._exit(2)

    threading.Thread(target=write, daemon=True).start()
    store = PluginConfig(profile / "config.json", send)
    previous = director.DATA_ROOT / "config.json"
    if not store.path.exists() and previous.is_file():
        store.save(director.ConfigStore(previous).data)
    director.DATA_ROOT = profile
    BridgePackets.PIPE = init["pipe"]
    BridgePackets.SETUP_HINT = "The native OBS audio connection is unavailable. Check the selected source and restart Director in the dock"
    BridgePackets.SIGNAL_HINT = "Check that this source is active and its mixer meter moves."
    c = PluginController(store, send)
    if sys.platform == "darwin":
        from posix_pcm import PosixPackets
        c.obs_packets = PosixPackets
    store.publish_source()
    host = c.obs = Host(c, send)
    server = director.DockHTTPServer(("127.0.0.1", 0))
    port = server.server_address[1]
    token = dock_token(profile, port)
    server.RequestHandlerClass = director.make_handler(c, port, token, stop)
    compute = "int8"
    if sys.platform == "darwin":
        import ctranslate2
        if compute not in ctranslate2.get_supported_compute_types("cpu"):
            compute = "float32"
    audio = director.AudioEngine(c, "small.en", "cpu", compute, 0.012, stop)
    log = threading.Thread(target=c.diagnostics.run, args=(profile / "voice-debug.log", stop), daemon=True)
    log.start()
    for target in (server.serve_forever, audio.run, lambda: director.emergency_hotkey(c, stop)):
        threading.Thread(target=target, daemon=True).start()
    send({"type": "ready", "protocol": 2, "port": port, "session": token})
    try:
        for raw in control:
            if len(raw) > 4 * 1024 * 1024:
                raise ValueError("Oversized plugin message")
            message = json.loads(raw)
            if message["type"] == "stop":
                break
            host.update(message)
    finally:
        with c.lock:
            c.emergency_stop()
            stop.set()
        server.shutdown()
        server.server_close()
        log.join(timeout=1)


if __name__ == "__main__":
    from multiprocessing import freeze_support
    freeze_support()
    try:
        # Windows' CRT keeps the descriptor locked for the duration of a pipe read.
        # Native libraries may inspect stdin while loading on another thread.
        with os.fdopen(os.dup(sys.stdin.fileno()), "rb") as control:
            serve(control)
    except Exception as error:
        print(f"Director engine: {error}", file=sys.stderr, flush=True)
        sys.exit(1)
