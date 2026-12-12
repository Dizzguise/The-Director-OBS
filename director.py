"""Local, trigger-only OBS voice controller. Audio never leaves memory."""
from __future__ import annotations

import argparse
import collections
import ctypes
import hmac
import json
import logging
import math
import os
import queue
import secrets
import socket
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from inline_cues import CueBuffer, CueRecognizer, CueWindow, RecognitionQueue, cue_matches, normalize, segments_confident
from microphone_audio import hardware_inputs, open_microphone
from microphone_access import MicrophoneAccessRequired, request_microphone_access
from obs_inputs import MicrophoneCatalog, SUBSCRIPTIONS, source_uuid
from voice_diagnostics import VoiceDiagnostics

ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))


def data_directory():
    """Keep packaged settings and model downloads outside the installed app."""
    if not getattr(sys, "frozen", False):
        return Path(__file__).resolve().parent
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "The Director"
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "The Director"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "The Director"


DATA_ROOT = data_directory()


def speech_model_path(name):
    if getattr(sys, "frozen", False) and name in {"small.en", "tiny.en"}:
        directory = ROOT / "models" / name
        if not all((directory / file).is_file() for file in ("model.bin", "config.json", "tokenizer.json", "vocabulary.txt")):
            raise ValueError(f"The {name} speech model is missing files. Extract the complete application archive.")
        return str(directory)
    return name


DEFAULT = {"mappings": [], "cooldown_seconds": 3.0, "override_seconds": 10.0,
           "wake_phrase": "director", "require_wake_phrase": True, "min_avg_logprob": -0.8,
           "max_no_speech_prob": 0.5, "input_device": None}
MAX_COMMAND_AGE = 10.0
OBS_IO_TIMEOUT = 2.0
WORKER_STOP_TIMEOUT = 3.0
DOCK_MAX_CONNECTIONS = 16
DOCK_IO_TIMEOUT = 3.0
DOCK_REQUEST_DEADLINE = 8.0


class DispatchCancelled(Exception):
    """A queued action was invalidated before it was admitted to the transport."""


class StartupCleanupPending(Exception):
    """Startup failed and the prior service still needs to be stopped."""
    def __init__(self, service):
        super().__init__("Controller startup cleanup is still pending")
        self.service = service


def matched_mapping(text, mappings, wake_phrase, require_wake_phrase):
    phrase = normalize(text)
    if not require_wake_phrase:
        return next((m for m, _ in cue_matches(phrase.split(), mappings, final=True)), None)
    prefix = normalize(wake_phrase) + " "
    for mapping in mappings:
        if phrase and phrase == prefix + normalize(mapping["phrase"]):
            return mapping
    return None


def match_trigger(text, mappings, wake_phrase="director", *, require_wake_phrase=True):
    match = matched_mapping(text, mappings, wake_phrase, require_wake_phrase)
    return match["scene"] if match else None


def validate_config(data):
    if not isinstance(data, dict) or not isinstance(data.get("mappings"), list):
        raise ValueError("Mappings must be a list")
    mappings, seen = [], set()
    if len(data["mappings"]) > 100:
        raise ValueError("At most 100 mappings are allowed")
    for item in data["mappings"]:
        if not isinstance(item, dict) or not isinstance(item.get("phrase"), str) or not isinstance(item.get("scene"), str):
            raise ValueError("Each mapping needs a phrase and scene")
        phrase, scene = item["phrase"].strip(), item["scene"].strip()
        key = normalize(phrase)
        existing_target = item.get("targets") or source_uuid(item.get("scene_uuid"))
        if len(phrase) > 120 or (len(scene) > 120 and not existing_target) or not key or not scene or key in seen:
            raise ValueError("Phrases and scene names must be nonempty; phrases must be unique")
        seen.add(key)
        mapping = {"phrase": phrase, "scene": scene}
        targets = item.get("targets", {})
        if not isinstance(targets, dict):
            raise ValueError("Invalid saved scene targets")
        for collection, target in targets.items():
            if (not collection or not isinstance(target, dict) or not source_uuid(target.get("uuid"))
                    or not isinstance(target.get("name"), str) or not target["name"]):
                raise ValueError("Invalid saved scene target")
        if targets:
            mapping["targets"] = targets
        mappings.append(mapping)
    result = {"mappings": mappings}
    for name, upper in (("cooldown_seconds", 120), ("override_seconds", 3600)):
        value = data.get(name, DEFAULT[name])
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= upper:
            raise ValueError(f"Invalid {name}")
        result[name] = float(value)
    require_wake = data.get("require_wake_phrase", DEFAULT["require_wake_phrase"])
    if type(require_wake) is not bool:
        raise ValueError("require_wake_phrase must be a boolean")
    result["require_wake_phrase"] = require_wake
    wake = data.get("wake_phrase", DEFAULT["wake_phrase"])
    if not isinstance(wake, str) or len(wake) > 80:
        raise ValueError("Wake phrase must be text up to 80 characters")
    if require_wake and not normalize(wake):
        raise ValueError("Enter a wake phrase when Require wake phrase is on")
    result["wake_phrase"] = wake.strip()
    for name, low, high in (("min_avg_logprob", -5, 0), ("max_no_speech_prob", 0, 1)):
        value = data.get(name, DEFAULT[name])
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
            raise ValueError(f"Invalid {name}")
        result[name] = float(value)
    source = data.get("input_device")
    if source is not None:
        if not isinstance(source, dict) or not isinstance(source.get("name"), str) or not source["name"].strip() or type(source.get("channel")) is not int or not 0 <= source["channel"] < 64:
            raise ValueError("Invalid input device or channel")
        if "uuid" in source:
            key = source_uuid(source.get("uuid"))
            if (not key or source.get("mode") not in ("obs", "device") or "hostapi" in source or
                    "endpoint_id" in source or (source["mode"] == "obs" and source["channel"] >= 8)):
                raise ValueError("Invalid OBS microphone or capture method")
            source = {"uuid": key, "mode": source["mode"], "name": source["name"], "channel": source["channel"]}
        elif isinstance(source.get("hostapi"), str) and source["hostapi"].strip() and source.get("mode", "device") == "device":
            hardware = {"name": source["name"], "hostapi": source["hostapi"], "channel": source["channel"]}
            if "mode" in source:
                hardware["mode"] = "device"
                if hardware["hostapi"] == "Windows WASAPI" or "endpoint_id" in source:
                    endpoint = source.get("endpoint_id")
                    if not isinstance(endpoint, str) or not endpoint.strip() or len(endpoint) > 1024:
                        raise ValueError("Select a named microphone endpoint in the dock")
                    hardware["endpoint_id"] = endpoint.strip().casefold()
            source = hardware
        else:
            raise ValueError("Invalid input device")
    result["input_device"] = source
    return result


class ConfigStore:
    def __init__(self, path):
        self.path = Path(path)
        self.data = validate_config(json.loads(self.path.read_text(encoding="utf-8"))) if self.path.exists() else validate_config(DEFAULT)

    def save(self, data, *, scenes=None):
        validated = validate_config(data)
        if scenes is not None:
            for mapping in validated["mappings"]:
                if mapping["scene"] not in scenes and mapping not in self.data["mappings"]:
                    raise ValueError(f'Scene "{mapping["scene"]}" is unavailable. Select a scene from the current OBS collection.')
        self.write(validated)

    def write(self, validated):
        """Commit validated settings, including OBS identity updates that require no audio restart."""
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(validated, indent=2, ensure_ascii=False), encoding="utf-8")
        temp.replace(self.path)
        self.data = validated


class OBSClient:
    """Single receive loop; responses and events remain ordered on the socket."""
    def __init__(self, host, port, password, on_event, on_connection, *, require_auth=False, stop_event=None):
        self.url, self.password = f"ws://{host}:{port}", password
        self.address = (host, port)
        self.on_event, self.on_connection = on_event, on_connection
        self.require_auth = require_auth
        self.stop_event = stop_event
        self.ws = None
        self.transport_socket = None  # Includes HTTP upgrade and OBS authentication.
        self.send_lock = threading.Lock()
        self.state_lock = threading.Lock()
        self.pending = {}
        self.catalog = None
        self.scene_revision = 0
        self.scene_collection = ""
        self.scene_uuids = False

    def publish_scenes(self, data):
        scenes = data.get("scenes")
        if isinstance(scenes, list):
            self.scene_uuids = self.scene_uuids or any(
                isinstance(row, dict) and row.get("sceneUuid") for row in scenes
            )
            self.on_event("SceneListChanged", {"scenes": scenes, "collectionName": self.scene_collection})

    def refresh_scenes(self):
        self.scene_revision += 1
        revision = self.scene_revision

        def received(response):
            if self.scene_revision == revision:
                self.publish_scenes(response.get("responseData", {}))
        self.send_request("GetSceneList", callback=received)

    def send_request(self, name, data=None, callback=None, *, admit=None):
        request_id = uuid.uuid4().hex
        with self.send_lock:
            with self.state_lock:
                ws = self.ws
                if ws is None:
                    raise ConnectionError("OBS is disconnected")
                # Keep the exact transport socket: WebSocket.close() marks the
                # wrapper disconnected before it can acquire its write lock.
                write_socket = ws.sock
                if write_socket is None:
                    raise ConnectionError("OBS socket is disconnected")
            # Only a short state check is performed here. No controller lock is
            # held during the socket write, and stop never waits on send_lock.
            if admit is not None and not admit():
                raise DispatchCancelled()
            with self.state_lock:
                if self.ws is not ws:
                    raise ConnectionError("OBS disconnected before send")
                if callback:
                    self.pending[request_id] = callback
            if name == "SetCurrentProgramScene" and data and data.get("sceneUuid") and data.get("sceneName"):
                data = data.copy()
                data.pop("sceneName" if self.scene_uuids else "sceneUuid")
            deadline_lock = threading.Lock()
            completed = False
            expired = False
            def interrupt_write():
                try:
                    write_socket.shutdown(socket.SHUT_RDWR)
                except (OSError, AttributeError):
                    # Already closed or unavailable; the old socket must never
                    # be replaced by a possibly newer connection here.
                    pass
            def abort_stalled_write():
                nonlocal expired
                with deadline_lock:
                    if not completed:
                        expired = True
                        # A socket timeout alone is per operation; a series of
                        # partial/zero writes can otherwise retry indefinitely.
                        interrupt_write()
            watchdog = threading.Timer(OBS_IO_TIMEOUT, abort_stalled_write)
            watchdog.daemon = True
            try:
                watchdog.start()
                ws.send(json.dumps({"op": 6, "d": {"requestType": name, "requestId": request_id, "requestData": data or {}}}))
                with deadline_lock:
                    completed = True
                    if expired:
                        raise TimeoutError("OBS write deadline exceeded")
            except Exception:
                with self.state_lock:
                    self.pending.pop(request_id, None)
                # A partial frame is unsafe to reuse; also wake the receive loop.
                interrupt_write()
                raise
            finally:
                with deadline_lock:
                    completed = True
                watchdog.cancel()
        return request_id

    def request_data(self, name, data):
        """Bounded metadata lookup from the audio worker, never the receiver."""
        done = threading.Event()
        response = {}

        def received(payload):
            response.update(payload)
            done.set()

        request_id = self.send_request(name, data, received)
        if not done.wait(OBS_IO_TIMEOUT):
            with self.state_lock:
                self.pending.pop(request_id, None)
            raise ValueError(f"OBS timed out checking {name}")
        if not response.get("requestStatus", {}).get("result"):
            raise ValueError(f"OBS could not verify this microphone ({name})")
        return response.get("responseData", {})

    def run(self):
        import base64
        import hashlib
        import websocket
        while self.stop_event is None or not self.stop_event.is_set():
            ws = None
            transport = None
            connection_error = "OBS disconnected; check WebSocket settings and password"
            try:
                # Own the loopback socket before asking either protocol to
                # respond. Stop can interrupt a silent HTTP or OBS peer.
                transport = socket.create_connection(self.address, timeout=OBS_IO_TIMEOUT)
                transport.settimeout(5)
                with self.state_lock:
                    if self.stop_event is not None and self.stop_event.is_set():
                        raise ConnectionError("Controller is stopping")
                    self.transport_socket = transport
                ws = websocket.create_connection(self.url, socket=transport, timeout=5,
                                                 enable_multithread=True, redirect_limit=0)
                hello = json.loads(ws.recv())
                if hello.get("op") != 0:
                    raise RuntimeError("Unexpected OBS greeting")
                identify = {"rpcVersion": 1, "eventSubscriptions": SUBSCRIPTIONS if self.catalog else 2 | 4}
                auth = hello["d"].get("authentication")
                if self.require_auth and not auth:
                    connection_error = "Enable authentication in OBS WebSocket settings before connecting"
                    raise RuntimeError(connection_error)
                if auth:
                    secret = base64.b64encode(hashlib.sha256((self.password + auth["salt"]).encode()).digest()).decode()
                    identify["authentication"] = base64.b64encode(hashlib.sha256((secret + auth["challenge"]).encode()).digest()).decode()
                ws.send(json.dumps({"op": 1, "d": identify}))
                if json.loads(ws.recv()).get("op") != 2:
                    raise RuntimeError("OBS authentication failed")
                if self.stop_event is not None and self.stop_event.is_set():
                    raise ConnectionError("Controller is stopping")
                # websocket-client uses the socket timeout for both reads and
                # writes. Idle read timeouts are normal; writes stay bounded.
                ws.settimeout(OBS_IO_TIMEOUT)
                with self.state_lock:
                    if self.stop_event is not None and self.stop_event.is_set():
                        raise ConnectionError("Controller is stopping")
                    self.ws = ws
                self.on_connection(True, "")
                changing_collection = False
                collection_revision = 0
                awaiting_collection_program = False
                awaiting_collection_name = True

                def finish_collection(data, name_field, uuid_field):
                    nonlocal awaiting_collection_program
                    scene = data.get(name_field)
                    if awaiting_collection_program and isinstance(scene, str) and scene:
                        awaiting_collection_program = False
                        self.on_event("CurrentSceneCollectionChanged", {
                            "currentProgramSceneName": scene,
                            "currentProgramSceneUuid": data.get(uuid_field),
                            "collectionName": self.scene_collection,
                        })
                        if not awaiting_collection_name:
                            self.refresh_scenes()

                def read_collection(revision):
                    nonlocal awaiting_collection_name
                    awaiting_collection_name = True

                    def received(response):
                        nonlocal awaiting_collection_name
                        if collection_revision != revision:
                            return
                        self.scene_collection = response.get("responseData", {}).get("currentSceneCollectionName") or ""
                        awaiting_collection_name = False
                        if not awaiting_collection_program:
                            self.refresh_scenes()

                    self.send_request("GetSceneCollectionList", callback=received)

                def initial_program(response):
                    if collection_revision == 0:
                        self.on_event("initial", response.get("responseData", {}))

                self.send_request("GetCurrentProgramScene", callback=initial_program)
                read_collection(collection_revision)
                if self.catalog:
                    self.catalog.start()
                while self.stop_event is None or not self.stop_event.is_set():
                    try:
                        msg = json.loads(ws.recv())
                    except websocket.WebSocketTimeoutException:
                        continue
                    if msg.get("op") == 5:
                        kind = msg["d"].get("eventType")
                        event_data = msg["d"].get("eventData", {})
                        if kind == "CurrentSceneCollectionChanging":
                            changing_collection = True
                            collection_revision += 1
                            self.scene_revision += 1
                            self.scene_collection = ""
                            awaiting_collection_program = False
                        elif kind == "CurrentSceneCollectionChanged":
                            changing_collection = False
                            collection_revision += 1
                            self.scene_revision += 1
                            self.scene_collection = event_data.get("sceneCollectionName") or ""
                            awaiting_collection_name = False
                        elif changing_collection and kind in ("SceneListChanged", "SceneCreated", "SceneRemoved", "SceneNameChanged",
                                                                "CurrentProgramSceneChanged"):
                            continue
                        if self.catalog:
                            self.catalog.event(kind, event_data)
                        if kind == "CurrentSceneCollectionChanged":
                            awaiting_collection_program = True
                            if not self.scene_collection:
                                read_collection(collection_revision)

                            def collection_ready(response, revision=collection_revision):
                                if collection_revision == revision:
                                    finish_collection(response.get("responseData", {}),
                                                      "currentProgramSceneName", "currentProgramSceneUuid")

                            self.send_request("GetCurrentProgramScene", callback=collection_ready)
                        elif kind == "CurrentProgramSceneChanged" and awaiting_collection_program:
                            finish_collection(event_data, "sceneName", "sceneUuid")
                        elif kind == "SceneListChanged":
                            self.scene_revision += 1
                            if not awaiting_collection_name and not awaiting_collection_program:
                                self.publish_scenes(event_data)
                        else:
                            self.on_event(kind, event_data)
                        if (kind in ("SceneCreated", "SceneRemoved", "SceneNameChanged")
                                and not awaiting_collection_name and not awaiting_collection_program):
                            self.refresh_scenes()
                    elif msg.get("op") == 7:
                        d = msg["d"]
                        with self.state_lock:
                            cb = self.pending.pop(d.get("requestId"), None)
                        if cb:
                            cb(d)
            except Exception:
                # Transport exceptions may contain sensitive input. Keep
                # diagnostics generic and never print the OBS password.
                logging.warning("OBS connection failed; check WebSocket settings")
            finally:
                self.scene_revision += 1
                collection_revision = -1
                self.scene_collection = ""
                self.scene_uuids = False
                with self.state_lock:
                    self.ws = None
                    pending, self.pending = self.pending, {}
                try:
                    if ws is not None:
                        ws.close()
                finally:
                    with self.state_lock:
                        self.transport_socket = None
                    if transport is not None:
                        transport.close()
                for cb in pending.values():
                    cb({"requestStatus": {"result": False, "comment": "OBS disconnected"}})
                self.on_connection(False, connection_error)
            if self.stop_event is not None:
                self.stop_event.wait(2)
            else:
                time.sleep(2)


class Controller:
    native_transition_timing = False
    emergency_requires_confirmation = False

    def __init__(self, store):
        self.store, self.lock = store, threading.RLock()
        self.enabled = False
        self.connected = False
        self.scene = ""
        self.scene_uuid = None
        self.scene_collection = None
        self.scene_uuids = {}
        self.unsaved_scene_names = False
        self.scenes = None
        self.scene_list_status = "Connect to OBS to load scenes."
        self.collection_changing = False
        self.diagnostics = VoiceDiagnostics()
        self.diagnostics.record("Control", "Service started with automatic switching paused.")
        self.capture_phase = "Waiting for microphone audio"
        self.rms_db = self.threshold_db = None
        self.model_status = "Starting"
        self.last_event = "Automatic switching is disabled"
        self.latency_ms = None
        self.connection_error = ""
        self.model_error = ""
        self.transcription_error = ""
        self.switch_error = ""
        self.resume_until = 0.0
        self.override_until = 0.0
        self.cooldown_until = 0.0
        self.generation = 0
        self.pending_scene = None
        self.pending_uuid = None
        self.pending_ended = None
        self.pending_id = None
        self.pending_dispatched = False
        self.pending_accepted = False
        self.pending_observed_at = None
        self.transcript = ""
        self.hotkey_error = ""
        self.hotkey_status = "Registering Ctrl+Alt+F12" if os.name == "nt" else "Global emergency hotkey unavailable; use dock or launcher stop"
        self.source_status = "No input selected"
        self.microphone_access_needed = False
        self.audio_epoch = 0
        self.capture_detail = ""
        self.last_signal = None
        self.inputs = MicrophoneCatalog(self)
        self.emergency_latched = False
        self.emergency_id = None
        self.emergency_confirmed = True
        self.obs = None

    @property
    def error(self):
        settings_error = ("Could not save updated scene names. Check the settings folder before enabling."
                          if self.unsaved_scene_names else "")
        return self.connection_error or self.model_error or settings_error or self.transcription_error or self.switch_error

    def resuming(self):
        # Called under the controller lock. Never arm a microphone that comes
        # online long after the operator saved the change.
        if self.resume_until and time.monotonic() >= self.resume_until:
            self.resume_until = 0.0
            self.last_event = "Input restart timed out. Check the microphone and enable switching again."
            self.diagnostics.record("Input", self.last_event)
        return bool(self.resume_until)

    def set_enabled(self, enabled):
        with self.lock:
            if enabled and self.emergency_latched:
                raise ValueError("Reset emergency stop before enabling")
            if enabled and self.collection_changing:
                raise ValueError("Wait for OBS to finish changing scene collections")
            self.resume_until = 0.0
            changed = self.enabled != enabled
            self.enabled = enabled
            self.generation += 1
            if not enabled:
                self.clear_pending()
            self.last_event = "Automatic switching enabled" if enabled else "Automatic switching disabled"
            self.capture_phase = "Waiting for 0.6 s of quiet" if enabled else "Automatic switching paused"
            if changed:
                message = (f'{self.last_event}. {len(self.store.data["mappings"])} saved trigger(s).'
                           if enabled else self.last_event)
                self.diagnostics.record("Control", message)

    def emergency_stop(self):
        with self.lock:
            self.set_enabled(False)
            self.emergency_latched = True
            self.emergency_id = uuid.uuid4().hex
            self.emergency_confirmed = not self.emergency_requires_confirmation
            self.last_event = ("Emergency stop active; reset before enabling" if self.emergency_confirmed else
                               "Voice switching paused; waiting for OBS to confirm the emergency stop")
            self.diagnostics.record("Control", self.last_event)

    def invalidate_audio(self):
        """Reject audio and unsent actions captured before a discontinuity."""
        with self.lock:
            self.generation += 1
            if not self.pending_dispatched:
                self.clear_pending()
            return self.generation

    def rearm(self, emergency_id):
        with self.lock:
            if not self.emergency_latched or not emergency_id or emergency_id != self.emergency_id:
                raise ValueError("Emergency stop changed; refresh status and try again")
            if not self.emergency_confirmed:
                raise ValueError("Wait for OBS to confirm the emergency stop before resetting it")
            self.emergency_latched = False
            self.emergency_id = None
            self.last_event = "Emergency stop reset; automatic switching remains disabled"
            self.diagnostics.record("Control", self.last_event)

    def audio_route_changed(self, key=None, reason="Checking selected microphone"):
        with self.lock:
            selected = self.store.data["input_device"]
            if not selected or not selected.get("uuid") or (key and selected["uuid"] != key):
                return
            self.audio_epoch += 1
            self.diagnostics.record("Input", reason, throttle=reason)
            self.set_enabled(False)
            self.capture_detail = ""
            self.last_signal = None
            self.rms_db = None
            self.source_status = "Checking selected microphone"
            self.microphone_access_needed = False
            if self.model_status == "Listening":
                self.model_status = "Ready"

    def connection(self, connected, error):
        with self.lock:
            self.resume_until = 0.0
            self.switch_error = ""
            self.connected = connected
            self.connection_error = error
            self.scene_list_status = "Loading OBS scenes." if connected else "Connect to OBS to load scenes."
            self.scenes = None
            self.scene_collection = self.scene_uuid = None
            self.scene_uuids = {}
            self.collection_changing = False
            self.diagnostics.record("OBS", "Connected." if connected else "Disconnected. Switching is paused.",
                                    throttle=None if connected else "disconnect")
            if not connected:
                self.inputs.reset("Connect to OBS to list active microphones.")
                self.enabled = False
                self.generation += 1
                self.clear_pending()

    def clear_pending(self):
        self.pending_uuid = None
        self.pending_scene = self.pending_ended = self.pending_id = self.pending_observed_at = None
        self.pending_dispatched = self.pending_accepted = False

    def visible_mapping(self, mapping):
        target = mapping.get("targets", {}).get(self.scene_collection)
        if target:
            return {"phrase": mapping["phrase"], "scene": target["name"], "scene_uuid": target["uuid"]}
        return {"phrase": mapping["phrase"], "scene": mapping["scene"]}

    def settings(self):
        with self.lock:
            result = {**self.store.data, "mappings": [self.visible_mapping(m) for m in self.store.data["mappings"]]}
            if self.scene_collection:
                result["scene_collection"] = self.scene_collection
            return result

    def scene_available(self, mapping):
        if self.scenes is None:
            return None
        if mapping.get("targets"):
            target = mapping["targets"].get(self.scene_collection)
            return bool(target and self.scene_uuids.get(target["name"]) == target["uuid"])
        return mapping["scene"] in self.scenes

    def save_config(self, data):
        """Merge the dock's current collection view without overwriting other collections' targets."""
        with self.lock:
            config = validate_config(data)
            if self.collection_changing:
                raise ValueError("Wait for OBS to finish changing scene collections before saving.")
            if "scene_collection" in data and data["scene_collection"] != self.scene_collection:
                raise ValueError("The OBS scene collection changed. Refresh the scene selection and save again.")
            saved = {normalize(m["phrase"]): m for m in self.store.data["mappings"]}
            # Editing only a phrase keeps the bindings the scene already had in other collections.
            saved_by_id = {m["targets"][self.scene_collection]["uuid"]: m for m in saved.values()
                           if self.scene_collection in m.get("targets", {})}
            names = {uid: name for name, uid in self.scene_uuids.items()}
            for row, submitted in zip(config["mappings"], data["mappings"]):
                row.pop("targets", None)
                uid = submitted.get("scene_uuid")
                if uid is not None and not source_uuid(uid):
                    raise ValueError("Invalid OBS scene identifier")
                old = saved.get(normalize(row["phrase"])) or saved_by_id.get(uid, {})
                previous = old.get("targets", {}).get(self.scene_collection, {})
                if not uid and previous:
                    if row["scene"] in (previous["name"], old["scene"]):
                        uid = previous["uuid"]
                    else:
                        # A stale name-only editor cannot distinguish an intentional
                        # reassignment from a replacement that reused an old name.
                        raise ValueError("Refresh the dock and select the new OBS scene before saving.")
                if not uid and self.scene_collection:
                    uid = self.scene_uuids.get(row["scene"])
                if uid and (not self.scene_collection or (uid not in names and uid != previous.get("uuid"))):
                    raise ValueError("Scene is unavailable. Select a scene from the current OBS collection.")
                if not uid and self.scenes is not None and row["scene"] not in self.scenes and row["scene"] != old.get("scene"):
                    raise ValueError(f'Scene "{row["scene"]}" is unavailable. Select a scene from the current OBS collection.')
                targets = dict(old.get("targets", {}))
                if uid:
                    label = names.get(uid) or previous["name"]
                    targets[self.scene_collection] = {"uuid": uid, "name": label}
                    row["scene"] = old["scene"] if previous.get("uuid") == uid else label
                if targets:
                    row["targets"] = targets
            self.store.save(config)
            self.unsaved_scene_names = False

    def remember_scene_names(self, mappings):
        if mappings == self.store.data["mappings"] and not self.unsaved_scene_names:
            return
        config = {**self.store.data, "mappings": mappings}
        try:
            self.store.write(config)
            self.unsaved_scene_names = False
        except OSError:
            # Keep the known identity for this session even if the original name is reused.
            self.store.data = config
            self.unsaved_scene_names = True
            self.set_enabled(False)

    def update_scene_inventory(self, rows, collection):
        self.scene_collection = collection or None
        self.scenes = list(dict.fromkeys(row["sceneName"] for row in rows if isinstance(row, dict)
                                         and isinstance(row.get("sceneName"), str) and row["sceneName"]))
        names = {uid: row["sceneName"] for row in rows if isinstance(row, dict)
                 and (uid := source_uuid(row.get("sceneUuid"))) and row.get("sceneName") in self.scenes}
        self.scene_uuids = {name: uid for uid, name in names.items()}
        self.scene = names.get(self.scene_uuid, self.scene)
        self.pending_scene = names.get(self.pending_uuid, self.pending_scene)
        if not self.scene_collection or not names:
            return
        # Legacy cues keep their original name as a default for new collections.
        # Once bound here, only the same OBS source may follow a rename.
        mappings = []
        for mapping in self.store.data["mappings"]:
            targets = mapping.get("targets", {})
            prior = targets.get(collection, {})
            uid = prior.get("uuid")
            if not uid:
                # A collection itself can also be renamed while the worker is stopped.
                known = {target["uuid"] for target in targets.values() if target["uuid"] in names}
                uid = known.pop() if len(known) == 1 else self.scene_uuids.get(mapping["scene"])
            if uid in names and names[uid] != prior.get("name"):
                target = {"name": names[uid], "uuid": uid}
                mapping = {**mapping, "targets": {**targets, collection: target}}
            mappings.append(mapping)
        self.remember_scene_names(mappings)

    def operator_change(self, scene, observed_at):
        self.resume_until = 0.0
        self.clear_pending()
        self.generation += 1
        duration = self.store.data["override_seconds"]
        self.override_until = observed_at + duration
        self.last_event = "Operator scene change: automatic switching paused"
        self.diagnostics.record("Control", f"Program scene changed to {scene}. Manual override: {duration:g} s.")

    def confirm_pending(self):
        if not self.pending_accepted or self.pending_observed_at is None:
            return
        scene = self.pending_scene
        self.latency_ms = round((self.pending_observed_at - self.pending_ended) * 1000)
        self.switch_error = ""
        self.last_event = f"OBS switched to {scene}"
        self.diagnostics.record("OBS", f"Program scene confirmed: {scene} ({self.latency_ms} ms).")
        self.clear_pending()

    def event(self, kind, data):
        if kind == "SceneNameChanged":
            with self.lock:
                old, new = data.get("oldSceneName"), data.get("sceneName")
                if self.collection_changing or not old or not isinstance(new, str) or not new:
                    return
                uid = source_uuid(data.get("sceneUuid")) or self.scene_uuids.get(old)
                if self.scene == old and (not uid or not self.scene_uuid or self.scene_uuid == uid):
                    self.scene = new
                if self.pending_scene == old and (not self.pending_uuid or self.pending_uuid == uid):
                    self.pending_scene = new
                if self.scenes is not None and old in self.scenes:
                    rows = [{"sceneName": new if name == old else name,
                             "sceneUuid": uid if name == old else self.scene_uuids.get(name)} for name in self.scenes]
                    self.update_scene_inventory(rows, self.scene_collection)
                # Older WebSocket versions expose names alone. Their explicit rename
                # event is still authoritative while the service is connected.
                if not uid:
                    mappings = [{**m, "scene": new} if not m.get("targets") and m["scene"] == old else m
                                for m in self.store.data["mappings"]]
                    self.remember_scene_names(mappings)
            return
        if kind in ("SceneListChanged", "CurrentSceneCollectionChanging", "CurrentSceneCollectionChanged"):
            with self.lock:
                rows = data.get("scenes")
                if kind == "CurrentSceneCollectionChanging":
                    self.collection_changing = True
                    self.set_enabled(False)
                    self.scene = ""
                    self.scenes = None
                    self.scene_collection = self.scene_uuid = None
                    self.scene_uuids = {}
                    self.scene_list_status = "OBS is changing scene collections."
                elif kind == "CurrentSceneCollectionChanged":
                    self.collection_changing = False
                    self.set_enabled(False)
                    self.scene = data.get("currentProgramSceneName", "")
                    self.scene_uuid = source_uuid(data.get("currentProgramSceneUuid")) or None
                    self.scene_collection = data.get("collectionName") or None
                    if self.scenes is None:
                        self.scene_list_status = "Loading OBS scenes."
                elif self.collection_changing:
                    return
                elif isinstance(rows, list):
                    self.update_scene_inventory(rows, data.get("collectionName", self.scene_collection))
                    self.scene_list_status = "" if self.scenes else "No scenes in this collection."
                else:
                    self.scenes = None
                    self.scene_uuids = {}
                    self.scene_list_status = "OBS could not return its scene list."
                    self.diagnostics.record("OBS", self.scene_list_status, throttle="scene-list")
            return
        if kind not in ("initial", "CurrentProgramSceneChanged"):
            return
        scene = data.get("sceneName") or data.get("currentProgramSceneName")
        if not scene:
            return
        with self.lock:
            if self.collection_changing:
                return
            uid = source_uuid(data.get("sceneUuid") or data.get("currentProgramSceneUuid")) or self.scene_uuids.get(scene)
            same_program = uid and uid == self.scene_uuid
            self.scene, self.scene_uuid = scene, uid
            if kind == "CurrentProgramSceneChanged":
                if self.emergency_latched:
                    return
                if data.get("origin") == "media":
                    self.clear_pending()
                    self.generation += 1
                    self.last_event = f"Media switched to {scene}"
                elif self.pending_dispatched and (uid == self.pending_uuid if self.pending_uuid else scene == self.pending_scene):
                    self.pending_scene = scene
                    if self.pending_observed_at is None:
                        self.pending_observed_at = time.monotonic()
                    self.confirm_pending()
                elif not same_program:
                    self.operator_change(scene, time.monotonic())

    def status(self):
        with self.lock:
            return {"enabled": self.enabled, "resuming": self.resuming(), "connected": self.connected, "scene": self.scene,
                    "scenes": self.scenes, "scene_list_status": self.scene_list_status,
                    "scene_uuids": self.scene_uuids, "scene_collection": self.scene_collection,
                    "model_status": self.model_status, "last_event": self.last_event,
                    "latency_ms": self.latency_ms, "error": self.error or self.hotkey_error,
                    "source_status": self.source_status, "capture_detail": self.capture_detail,
                    "microphone_access_needed": self.microphone_access_needed,
                    "voice_signal": self.last_signal is not None and time.monotonic() - self.last_signal < 1.5,
                    "hotkey_error": self.hotkey_error,
                    "hotkey_status": self.hotkey_status,
                    "emergency_latched": self.emergency_latched, "emergency_id": self.emergency_id,
                    "emergency_confirmed": self.emergency_confirmed, "collection_changing": self.collection_changing,
                    "generation": self.generation,
                    "transcript": self.transcript,
                    "mappings": self.settings()["mappings"],
                    "override_remaining": max(0, round(self.override_until - time.monotonic(), 1))}

    def request_microphone_permission(self):
        with self.lock:
            if not self.microphone_access_needed:
                raise ValueError("The selected microphone has no pending permission request.")
        return request_microphone_access()

    def invalid_audio_reason(self, generation, ended_at, now):
        if not self.connected:
            return "OBS is disconnected."
        if self.collection_changing:
            return "OBS is changing scene collections."
        if not self.enabled:
            return "Automatic switching is paused."
        if generation != self.generation:
            return "Audio was invalidated by a control, source or timing change."
        if ended_at > now or now - ended_at > MAX_COMMAND_AGE:
            return "Audio timestamp is stale or invalid."
        return ""

    def process(self, transcript, generation, ended_at, confident=True, *, heard=None):
        with self.lock:
            now = time.monotonic()
            reason = self.invalid_audio_reason(generation, ended_at, now)
            if not reason:
                self.transcription_error = ""
                # Last heard describes valid recognition, even if switching is on cooldown.
                words = transcript if heard is None else heard
                if words:
                    self.transcript = words
            if not reason and heard is not None and not transcript:
                detail = ("No complete scene cue in the recognized words." if confident else
                          "Ignored uncertain speech while listening for a scene cue.")
                self.diagnostics.record("Decision", detail, throttle=detail)
                return
            if not reason:
                if self.pending_scene is not None:
                    reason = "Waiting for confirmation of the previous scene request."
                elif ended_at < self.override_until:
                    reason = "Command fell inside the manual override period."
                elif ended_at < self.cooldown_until:
                    reason = "Command fell inside the trigger cooldown."
            if reason:
                self.diagnostics.record("Decision", reason)
                return
            if not confident:
                self.last_event = "Ignored uncertain speech"
                self.diagnostics.record("Decision", self.last_event)
                return
            config = self.store.data
            wake = config["wake_phrase"]
            require_wake = config["require_wake_phrase"]
            matched = matched_mapping(transcript, config["mappings"], wake, require_wake)
            if not matched:
                self.last_event = "No trigger match"
                if not config["mappings"]:
                    reason = "No saved triggers."
                elif not require_wake:
                    reason = "No complete scene cue in the recognized words."
                elif not normalize(transcript).startswith(normalize(wake) + " "):
                    reason = f'Expected wake phrase "{wake}" followed by a trigger.'
                else:
                    reason = "Wake phrase matched. The remaining words did not exactly match a saved trigger."
                self.diagnostics.record("Decision", reason)
                return
            mapping = self.visible_mapping(matched)
            scene, uid = mapping["scene"], mapping.get("scene_uuid")
            if heard is not None:
                self.diagnostics.record("Decision", f"Matched a spoken cue for {scene}.")
            available = self.scene_available(matched)
            if available is False or (matched.get("targets") and available is None):
                self.last_event = f'Scene "{scene}" is missing from this OBS collection. Update the mapping.'
                self.diagnostics.record("Decision", self.last_event)
                return
            if (uid == self.scene_uuid if uid and self.scene_uuid else scene == self.scene):
                self.last_event = "Already on requested scene"
                self.diagnostics.record("Decision", f"Already on {scene}.")
                return
            self.cooldown_until = now + self.store.data["cooldown_seconds"]
            self.pending_scene = scene
            self.pending_uuid = uid
            self.pending_ended = ended_at
            command_id = uuid.uuid4().hex
            self.pending_id = command_id
            self.pending_dispatched = False

        expiry_revision = 0

        def expire_pending(revision):
            with self.lock:
                if self.pending_id == command_id and revision == expiry_revision:
                    if self.pending_observed_at is not None:
                        self.operator_change(scene, self.pending_observed_at)
                    self.set_enabled(False)
                    self.switch_error = "OBS did not confirm the scene change; automation disabled"
                    self.diagnostics.record("OBS", f"Confirmation timed out for {scene}; switching paused.")

        def schedule_expiry(seconds):
            nonlocal expiry_revision
            expiry_revision += 1
            revision = expiry_revision
            timer = threading.Timer(seconds, lambda: expire_pending(revision))
            timer.daemon = True
            timer.start()

        def admit():
            # Admission is the dispatch boundary. A stop after admission cannot
            # retract a write already in flight, even if the socket is stalled.
            with self.lock:
                now = time.monotonic()
                if (self.pending_id != command_id or self.generation != generation or
                        not self.enabled or not self.connected or self.collection_changing or self.emergency_latched or
                        now < self.override_until or now - ended_at > MAX_COMMAND_AGE or ended_at > now):
                    return False
                self.pending_dispatched = True
                self.diagnostics.record("OBS", f"Requesting program scene {scene}.")
                return True

        def done(response):
            with self.lock:
                if self.pending_id != command_id:
                    return
                status = response.get("requestStatus") if isinstance(response, dict) else None
                if not isinstance(status, dict) or type(status.get("result")) is not bool:
                    if self.pending_observed_at is not None:
                        self.operator_change(scene, self.pending_observed_at)
                    self.set_enabled(False)
                    self.last_event = "Invalid OBS response; automatic switching disabled"
                    self.switch_error = "OBS returned a malformed scene switch response"
                    self.diagnostics.record("OBS", self.switch_error)
                elif not status["result"]:
                    if self.pending_observed_at is None:
                        self.clear_pending()
                        self.last_event = "OBS rejected scene switch"
                    else:
                        self.operator_change(scene, self.pending_observed_at)
                    comment = status.get("comment")
                    self.switch_error = comment if isinstance(comment, str) and comment else "Unknown OBS error"
                    code = status.get("code")
                    self.diagnostics.record("OBS", f"Rejected scene {scene} (code {code if type(code) is int else 'unknown'}). See the dock error.")
                else:
                    self.pending_accepted = True
                    duration = response.get("native_transition_duration_ms")
                    if self.native_transition_timing and type(duration) is int and duration > 3000:
                        schedule_expiry(min(118000, duration) / 1000 + 2.0)
                    if self.pending_observed_at is None:
                        self.diagnostics.record("OBS", f"Accepted the request for {scene}. Waiting for the program scene event.")
                    self.confirm_pending()

        schedule_expiry(5.0)
        try:
            target = {"sceneName": scene}
            if uid:
                target["sceneUuid"] = uid
            self.obs.send_request("SetCurrentProgramScene", target, done, admit=admit)
        except DispatchCancelled:
            # Stop, override, timeout or newer settings invalidated this action.
            with self.lock:
                self.diagnostics.record("Decision", "Scene request cancelled after controller state changed.")
                if self.pending_id == command_id:
                    self.clear_pending()
        except Exception as exc:
            with self.lock:
                if self.pending_id == command_id:
                    if self.pending_observed_at is not None:
                        self.operator_change(scene, self.pending_observed_at)
                    self.set_enabled(False)
                    self.switch_error = str(exc)
                    self.last_event = "Scene switch failed; automatic switching disabled"
                    self.diagnostics.record("OBS", f"Scene request failed ({type(exc).__name__}); switching paused.")


class AudioEngine:
    RATE = 16000
    FRAME = 480
    SILENCE_SAMPLES = int(RATE * 0.6)
    MIN_VOICED_SAMPLES = int(RATE * 0.3)
    MAX_UTTERANCE_SAMPLES = RATE * 8
    MAX_READ_GAP = 0.18
    MAX_BACKLOG_SAMPLES = FRAME * 4
    def __init__(self, controller, model, device, compute_type, threshold=0.012, stop_event=None):
        self.controller, self.model_name, self.device, self.compute_type = controller, model, device, compute_type
        self.threshold = threshold
        self.controller.threshold_db = round(20 * math.log10(threshold), 1)
        self.stop_event = stop_event
        self.transcription_thread = None
        self.jobs = RecognitionQueue()

    def run(self):
        try:
            import numpy as np
            from faster_whisper import WhisperModel
            self.controller.diagnostics.record("Model", f"Loading {self.model_name} on {self.device}.")
            model = WhisperModel(speech_model_path(self.model_name), device=self.device, compute_type=self.compute_type,
                                 download_root=str(DATA_ROOT / ".models"))
            transcription_thread = threading.Thread(target=self.transcribe, args=(model,), daemon=True)
            transcription_thread.start()
            self.transcription_thread = transcription_thread
            with self.controller.lock:
                self.controller.model_status = "Ready"
                self.controller.diagnostics.record("Model", "Speech model ready.")
            while self.stop_event is None or not self.stop_event.is_set():
                with self.controller.lock:
                    source = self.controller.store.data["input_device"]
                    epoch = self.controller.audio_epoch
                if source is None:
                    with self.controller.lock:
                        self.controller.source_status = "No input selected"
                        self.controller.microphone_access_needed = False
                        self.controller.model_status = "Ready"
                    if self.stop_event is not None:
                        self.stop_event.wait(0.5)
                    else:
                        time.sleep(0.5)
                    continue
                try:
                    with open_microphone(self.controller, source, epoch) as stream:
                        self.capture(stream, source, np, epoch)
                except Exception as exc:
                    with self.controller.lock:
                        if self.controller.store.data["input_device"] != source or self.controller.audio_epoch != epoch:
                            continue
                        self.controller.source_status = f"Input unavailable: {exc}"
                        self.controller.microphone_access_needed = isinstance(exc, MicrophoneAccessRequired)
                        self.controller.diagnostics.record("Input", self.controller.source_status, throttle="input-unavailable")
                        self.controller.capture_detail = ""
                        self.controller.last_signal = None
                        self.controller.rms_db = None
                        self.controller.model_status = "Ready"
                        if self.controller.enabled or self.controller.resume_until:
                            self.controller.set_enabled(False)
                    if self.stop_event is not None:
                        self.stop_event.wait(2)
                    else:
                        time.sleep(2)
        except Exception as exc:
            logging.exception("Audio engine stopped")
            with self.controller.lock:
                self.controller.model_status = "Stopped"
                self.controller.model_error = f"Audio/model error: {exc}"
                self.controller.diagnostics.record("Model", f"Audio worker stopped ({type(exc).__name__}). See the dock error.")
                self.controller.set_enabled(False)

    def capture(self, stream, source, np, epoch=None):
        pre = collections.deque(maxlen=10)
        cues = CueBuffer(self, np)
        frames, last_voice, voiced, generation = [], 0, 0, 0
        silence_samples, utterance_samples = 0, 0
        discarding, was_accepting, capture_generation = True, False, None
        previous_read = None
        first_pcm = True
        while True:
            if self.stop_event is not None and self.stop_event.is_set():
                return
            # A blocking read can span a disable/re-enable, override, settings
            # change, or reconnect. Its samples cannot be assigned safely to
            # either side of that boundary.
            with self.controller.lock:
                read_generation = self.controller.generation
                if epoch is not None and (self.controller.audio_epoch != epoch or
                                          self.controller.store.data["input_device"] != source):
                    return
            block, overflow = stream.read(self.FRAME)
            if self.stop_event is not None and self.stop_event.is_set():
                return
            now = time.monotonic()
            read_gap = None if previous_read is None else now - previous_read
            previous_read = now
            try:
                backlog = getattr(stream, "read_available", 0)
                delayed = ((read_gap is not None and (read_gap < 0 or read_gap > self.MAX_READ_GAP)) or
                           backlog > self.MAX_BACKLOG_SAMPLES)
            except Exception:
                # If the buffered sample count cannot be established, do not
                # act on audio that might have been delivered late.
                delayed = True
                backlog = None
            channel = getattr(stream, "selected_channel", source["channel"])
            valid = (getattr(block, "ndim", 0) == 2 and block.shape[0] == self.FRAME and
                     block.shape[1] > channel)
            samples = block[:, channel].copy() if valid else None
            valid = valid and bool(np.isfinite(samples).all())
            rms = float(np.sqrt(np.mean(samples * samples))) if valid else 0.0
            loud = valid and rms >= self.threshold
            with self.controller.lock:
                if self.controller.store.data["input_device"] != source or (epoch is not None and self.controller.audio_epoch != epoch):
                    self.controller.source_status = "Changing input"
                    self.controller.model_status = "Ready"
                    return
                if valid and not delayed and not overflow and epoch is not None:
                    self.controller.source_status = "Ready"
                    self.controller.microphone_access_needed = False
                    self.controller.model_status = "Listening"
                    if (self.controller.resuming() and self.controller.connected
                            and not self.controller.emergency_latched and not self.controller.collection_changing):
                        self.controller.set_enabled(True)
                    name = getattr(stream, "name", None) or self.controller.inputs.rows.get(source.get("uuid"), {}).get("name", source["name"])
                    self.controller.capture_detail = f'{stream.route} · {stream.rate} Hz · {name}'
                    self.controller.rms_db = round(20 * math.log10(max(rms, 0.00001)), 1)
                    if first_pcm:
                        self.controller.diagnostics.record("Input", f'PCM received on channel {source["channel"] + 1}. {self.controller.capture_detail}')
                        first_pcm = False
                    if loud:
                        if not self.controller.enabled and (self.controller.last_signal is None or now - self.controller.last_signal > 1):
                            self.controller.diagnostics.record("Input", "Voice-level audio arrived while switching was paused.", throttle="paused-signal")
                        self.controller.last_signal = now
                accepting = self.controller.enabled and self.controller.connected and now >= self.controller.override_until
                current_generation = self.controller.generation
                inline = not self.controller.store.data["require_wake_phrase"]
                if accepting:
                    self.controller.capture_phase = ("Waiting for 0.6 s of quiet" if discarding else
                                                     "Listening for cues in ongoing speech" if inline else
                                                     "Capturing speech; waiting for trailing silence" if frames else "Armed for a command")
                elif self.controller.enabled and now < self.controller.override_until:
                    self.controller.capture_phase = "Manual scene override is active"
                if first_pcm and epoch is not None and (not valid or delayed or overflow):
                    self.controller.source_status = "Waiting for uninterrupted microphone audio"
            if not valid:
                self.controller.diagnostics.record("Input", "Invalid audio frame. Waiting for fresh silence.", throttle="invalid-frame")
            elif overflow or delayed:
                if overflow:
                    reason = "Audio overflow"
                elif backlog is None:
                    reason = "Buffered sample count unavailable"
                elif backlog > self.MAX_BACKLOG_SAMPLES:
                    reason = f"Buffered audio exceeded 120 ms ({backlog / self.RATE * 1000:.0f} ms)"
                else:
                    reason = f"Audio read gap ({read_gap * 1000:.0f} ms)"
                self.controller.diagnostics.record("Input", f"{reason}. Discarding interrupted audio.", throttle="timing")
            if not accepting:
                cues.reset()
                frames, voiced, discarding, was_accepting = [], 0, True, False
                silence_samples, utterance_samples = 0, 0
                pre.clear()
                continue
            if current_generation != read_generation:
                cues.reset()
                frames, voiced, discarding, was_accepting = [], 0, True, True
                silence_samples, utterance_samples = 0, 0
                capture_generation = current_generation
                pre.clear()
                continue
            if not valid:
                cues.reset()
                current_generation = self.controller.invalidate_audio()
                frames, voiced, discarding, was_accepting = [], 0, True, True
                silence_samples, utterance_samples = 0, 0
                capture_generation = current_generation
                pre.clear()
                continue
            if overflow or delayed:
                current_generation = self.controller.invalidate_audio()
            if not was_accepting or overflow or delayed or capture_generation != current_generation:
                cues.reset()
                frames, voiced, discarding = [], 0, True
                silence_samples, utterance_samples = 0, 0
                pre.clear()
                was_accepting = True
                capture_generation = current_generation
                # The boundary frame may include samples captured before the
                # new state or after a discontinuity; it cannot prove silence.
                continue
            if discarding:
                if loud:
                    silence_samples = 0
                else:
                    silence_samples += len(samples)
                if silence_samples >= self.SILENCE_SAMPLES:
                    discarding = False
                    silence_samples = 0
                    self.controller.diagnostics.record("Input", "Quiet interval complete. Armed for a command.", throttle="armed")
                continue
            if inline:
                cues.feed(samples, loud, current_generation, now)
                continue
            if not frames:
                pre.append(samples)
                if loud:
                    self.controller.diagnostics.record("Input", "Speech crossed the voice threshold.", throttle="speech-start")
                    generation = current_generation
                    frames = list(pre)
                    utterance_samples = sum(len(frame) for frame in frames)
                    pre.clear()
                    last_voice, voiced, silence_samples = now, len(samples), 0
            else:
                frames.append(samples)
                utterance_samples += len(samples)
                if loud:
                    last_voice, voiced, silence_samples = now, voiced + len(samples), 0
                else:
                    silence_samples += len(samples)
                if utterance_samples >= self.MAX_UTTERANCE_SAMPLES:
                    self.controller.diagnostics.record("Input", "Discarded an eight-second utterance. Pause between commands.")
                    frames, voiced, discarding = [], 0, True
                    silence_samples, utterance_samples = 0, 0
                    pre.clear()
                elif silence_samples >= self.SILENCE_SAMPLES:
                    if voiced >= self.MIN_VOICED_SAMPLES:
                        try:
                            self.jobs.put_nowait((np.concatenate(frames), generation, last_voice))
                            self.controller.diagnostics.record("Speech", f"Queued {utterance_samples / self.RATE:.2f} s for recognition.")
                        except queue.Full:
                            self.controller.diagnostics.record("Speech", "Recognition queue full. Dropped this utterance.")
                    else:
                        self.controller.diagnostics.record("Input", f"Too little voiced audio ({voiced / self.RATE:.2f} s; minimum 0.30 s).", throttle="too-short")
                    frames, voiced = [], 0
                    silence_samples, utterance_samples = 0, 0

    def load_cue_recognizer(self, main_model):
        from faster_whisper import WhisperModel
        model = main_model
        if self.model_name != "tiny.en":
            options = dict(device=self.device, compute_type=self.compute_type, download_root=str(DATA_ROOT / ".models"))
            try:
                try:
                    model = WhisperModel(speech_model_path("tiny.en"), local_files_only=True, **options)
                except FileNotFoundError:
                    self.controller.diagnostics.record("Model", "Preparing the tiny.en model for cues in ongoing speech.")
                    model = WhisperModel(speech_model_path("tiny.en"), **options)
            except Exception as exc:
                self.controller.diagnostics.record("Model", f"Fast cue model unavailable ({type(exc).__name__}). Using {self.model_name}.")
        name = self.model_name if model is main_model else "tiny.en"
        self.controller.diagnostics.record("Model", f"Listening for inline cues with {name}.")
        return CueRecognizer(self.controller, model, self.RATE)

    def transcribe(self, model):
        cues = None
        while self.stop_event is None or not self.stop_event.is_set():
            with self.controller.lock:
                config = self.controller.store.data
            if cues is None and not config["require_wake_phrase"] and config["mappings"]:
                cues = self.load_cue_recognizer(model)
            try:
                job = self.jobs.get(timeout=0.25) if self.stop_event is not None else self.jobs.get()
            except queue.Empty:
                continue
            try:
                if isinstance(job, CueWindow):
                    audio, generation, ended = job.audio, job.generation, job.captured_at
                else:
                    audio, generation, ended = job
                with self.controller.lock:
                    reason = self.controller.invalid_audio_reason(generation, ended, time.monotonic())
                    if reason:
                        self.controller.diagnostics.record("Speech", f"Skipped recognition. {reason}")
                        continue
                    config = self.controller.store.data
                if isinstance(job, CueWindow):
                    if cues is None:
                        cues = self.load_cue_recognizer(model)
                    cues.recognize(job, config)
                    continue
                segments, _ = model.transcribe(audio, language="en", beam_size=5, vad_filter=False, condition_on_previous_text=False)
                segments = list(segments)
                text = " ".join(s.text.strip() for s in segments)
                with self.controller.lock:
                    config = self.controller.store.data
                    confident = segments_confident(segments, config)
                    summary = (f'{len(segments)} segment(s). Lowest log probability {min(s.avg_logprob for s in segments):.2f} '
                               f'(minimum {config["min_avg_logprob"]:g}); highest no-speech probability '
                               f'{max(s.no_speech_prob for s in segments):.2f} (maximum {config["max_no_speech_prob"]:g}).'
                               if segments else "The model returned no speech segments.")
                    self.controller.diagnostics.record("Speech", summary)
                self.controller.process(text, generation, ended, confident)
            except Exception as exc:
                with self.controller.lock:
                    if generation != self.controller.generation:
                        continue
                    self.controller.transcription_error = f"Transcription error: {exc}"
                    self.controller.diagnostics.record("Speech", f"Recognition failed ({type(exc).__name__}). See the dock error.")
            finally:
                del audio, job
                self.jobs.task_done()


def emergency_hotkey(controller, stop_event=None):
    """Windows global Ctrl+Alt+F12, independent of OBS and the dock."""
    if os.name != "nt":
        return
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    if not user32.RegisterHotKey(None, 1, 0x0002 | 0x0001 | 0x4000, 0x7B):
        with controller.lock:
            controller.hotkey_error = "Could not register Ctrl+Alt+F12 emergency hotkey; use dock stop"
            controller.hotkey_status = "Could not register Ctrl+Alt+F12; use dock or launcher stop"
        return
    with controller.lock:
        controller.hotkey_status = "Ctrl+Alt+F12 available"
    msg = wintypes.MSG()
    try:
        if stop_event is None:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == 0x0312:
                    controller.emergency_stop()
        else:
            while not stop_event.is_set():
                while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                    if msg.message == 0x0312:
                        controller.emergency_stop()
                stop_event.wait(0.1)
    finally:
        user32.UnregisterHotKey(None, 1)


class DockHTTPServer(ThreadingHTTPServer):
    """Limit the resources reserved by partially received local requests."""

    request_queue_size = DOCK_MAX_CONNECTIONS

    def __init__(self, address):
        self.connections = threading.BoundedSemaphore(DOCK_MAX_CONNECTIONS)
        super().__init__(address, None)

    def process_request(self, request, client_address):
        if not self.connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            request.settimeout(DOCK_IO_TIMEOUT)
            super().process_request(request, client_address)
        except BaseException:
            self.connections.release()
            raise

    def process_request_thread(self, request, client_address):
        def expire():
            try:
                request.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        deadline = threading.Timer(DOCK_REQUEST_DEADLINE, expire)
        deadline.daemon = True
        deadline.start()
        try:
            super().process_request_thread(request, client_address)
        finally:
            deadline.cancel()
            self.connections.release()


def create_dock_server(controller, port, token, stop_event=None):
    if not token:
        raise ValueError("A dock session token is required")
    server = DockHTTPServer(("127.0.0.1", port))
    server.RequestHandlerClass = make_handler(controller, server.server_address[1], token, stop_event)
    return server


def make_handler(controller, port, token, stop_event=None):
    expected_authorization = f"Bearer {token}".encode("ascii")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def valid_host(self):
            hosts = self.headers.get_all("Host", [])
            return len(hosts) == 1 and hosts[0].lower() in (f"127.0.0.1:{port}", f"localhost:{port}")

        def authorized(self):
            values = self.headers.get_all("Authorization", [])
            return len(values) == 1 and hmac.compare_digest(values[0].encode(), expected_authorization)

        def reply(self, code, data, kind="application/json; charset=utf-8"):
            raw = json.dumps(data, ensure_ascii=False).encode() if kind.startswith("application/json") else data
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'self'; connect-src 'self'; style-src 'self'; script-src 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if not self.valid_host():
                return self.reply(403, {"error": "Invalid host"})
            path = urlsplit(self.path).path
            if path.startswith("/api/") and not self.authorized():
                return self.reply(401, {"error": "Open the dock from the current Director session."})
            if path == "/api/status":
                return self.reply(200, controller.status())
            if path == "/api/diagnostics":
                with controller.lock:
                    details = controller.diagnostics.snapshot()
                    details.update(phase=controller.capture_phase if controller.source_status == "Ready" else controller.source_status,
                                   rms_db=controller.rms_db, threshold_db=controller.threshold_db,
                                   log_path=str(DATA_ROOT / "voice-debug.log"))
                return self.reply(200, details)
            if path == "/api/config":
                with controller.lock:
                    return self.reply(200, controller.settings())
            if path == "/api/devices":
                return self.reply(200, controller.inputs.snapshot())
            if path == "/api/microphones":
                try:
                    devices = [{k: v for k, v in row.items() if k != "index"} for row in hardware_inputs()]
                except Exception as exc:
                    return self.reply(503, {"error": f"Could not list direct microphones: {exc}"})
                # Some hosts identify devices only by friendly name. Never offer
                # two indistinguishable inputs as individually selectable mics.
                counts = collections.Counter((d["hostapi"], d["name"]) for d in devices if "endpoint_id" not in d)
                choices = [d for d in devices if "endpoint_id" in d or counts[d["hostapi"], d["name"]] == 1]
                message = "" if len(choices) == len(devices) else "Some microphones share a device name. Give them distinct names to select them."
                return self.reply(200, {"devices": choices, "message": message})
            files = {"/": ("index.html", "text/html; charset=utf-8"), "/static/app.js": ("app.js", "text/javascript; charset=utf-8"), "/static/style.css": ("style.css", "text/css; charset=utf-8")}
            if path in files:
                name, kind = files[path]
                try:
                    return self.reply(200, (ROOT / "static" / name).read_bytes(), kind)
                except OSError:
                    pass
            self.reply(404, {"error": "Not found"})

        def do_POST(self):
            if (
                not self.valid_host()
                or self.headers.get_all("Origin", []) != [f"http://{self.headers.get('Host')}"]
                or self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json"
            ):
                return self.reply(403, {"error": "Same-origin JSON requests only"})
            if not self.authorized():
                return self.reply(401, {"error": "Open the dock from the current Director session."})
            try:
                lengths = self.headers.get_all("Content-Length", [])
                if len(lengths) != 1 or self.headers.get("Transfer-Encoding") is not None:
                    raise ValueError("Invalid request length")
                length = int(lengths[0])
                if not 0 < length <= 65536:
                    raise ValueError("Invalid request length")
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ValueError("Incomplete request body")
                data = json.loads(raw)
                path = urlsplit(self.path).path
                if path == "/api/microphone-access":
                    if stop_event is not None and stop_event.is_set():
                        return self.reply(503, {"error": "Controller is stopping"})
                    if data != {}:
                        raise ValueError("Microphone access takes no parameters")
                    try:
                        message = controller.request_microphone_permission()
                    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                        return self.reply(503, {"error": f"Could not open microphone permissions: {exc}"})
                    return self.reply(200, {"message": message})
                if path == "/api/voice-cue-check":
                    phrase = data.get("phrase") if isinstance(data, dict) else None
                    if not isinstance(phrase, str) or not phrase.strip() or len(phrase) > 500:
                        return self.reply(400, {"error": "Enter a phrase of 1 to 500 characters."})
                # Shutdown and every mutation share the controller lock. A
                # request body may finish after server_close because HTTP
                # request threads are daemons; it must not alter old settings
                # or revive the prior controller during a reconnect.
                with controller.lock:
                    stopping = stop_event is not None and stop_event.is_set()
                    if stopping:
                        result = None
                    elif path == "/api/voice-cue-check":
                        config = controller.store.data
                        match = matched_mapping(phrase, config["mappings"], config["wake_phrase"], config["require_wake_phrase"])
                        mapping = controller.visible_mapping(match) if match else None
                        scene = mapping["scene"] if mapping else None
                        available = controller.scene_available(match) if match else None
                        result = {"scene": scene, "available": available}
                    elif path == "/api/config":
                        previous_source = controller.store.data["input_device"]
                        controller.save_config(data)
                        controller.invalidate_audio()
                        config = controller.store.data
                        mode = "Wake phrase required." if config["require_wake_phrase"] else "Listen for cues in ongoing speech."
                        controller.diagnostics.record("Settings", f'Saved {len(config["mappings"])} trigger mapping(s). {mode}')
                        source = config["input_device"]
                        if previous_source != source or (source and controller.source_status != "Ready"):
                            resume = (source is not None and not controller.pending_dispatched
                                      and (controller.enabled or controller.resuming()))
                            controller.set_enabled(False)
                            if resume:
                                controller.resume_until = time.monotonic() + 5.0
                            controller.audio_epoch += 1
                            controller.capture_detail = ""
                            controller.last_signal = None
                            controller.rms_db = None
                            controller.source_status = "Changing input" if controller.store.data["input_device"] else "No input selected"
                            controller.microphone_access_needed = False
                            if controller.model_status == "Listening":
                                controller.model_status = "Ready"
                            controller.last_event = ("Settings saved. Waiting for fresh audio to resume switching."
                                                     if resume else "Settings saved. Voice switching is paused.")
                        else:
                            controller.last_event = "Settings saved"
                    elif path == "/api/enabled":
                        if not isinstance(data, dict) or type(data.get("enabled")) is not bool:
                            raise ValueError("enabled must be a boolean")
                        if data["enabled"] and controller.emergency_latched:
                            raise ValueError("Reset emergency stop before enabling")
                        if data["enabled"] and (type(data.get("generation")) is not int or data["generation"] != controller.generation):
                            raise ValueError("Controller state changed; refresh status before enabling")
                        if data["enabled"] and (not controller.connected or controller.model_status != "Listening" or controller.source_status != "Ready" or controller.store.data["input_device"] is None):
                            raise ValueError("OBS and the microphone must be ready before enabling")
                        controller.set_enabled(data["enabled"])
                    elif path == "/api/stop":
                        controller.emergency_stop()
                    elif path == "/api/rearm":
                        if not isinstance(data, dict):
                            raise ValueError("Invalid reset request")
                        controller.rearm(data.get("emergency_id"))
                    else:
                        result = "not_found"
                    if not stopping and path in ("/api/config", "/api/enabled", "/api/stop", "/api/rearm"):
                        result = controller.status()
                if stopping:
                    return self.reply(503, {"error": "Controller is stopping"})
                if result == "not_found":
                    return self.reply(404, {"error": "Not found"})
                self.reply(200, result)
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                controller.diagnostics.record("Dock", "Invalid dock request. See the message beside the control.", throttle="invalid-request")
                self.reply(400, {"error": str(exc)})
            except (TimeoutError, ConnectionError):
                self.close_connection = True
            except OSError:
                self.reply(500, {"error": "Unable to save settings"})
    return Handler


class DirectorService:
    """A single local controller instance, owned by the launcher or CLI."""
    def __init__(self, controller, server, address, stop_event=None, workers=None, audio_engine=None):
        self.controller, self.server, self.address = controller, server, address
        self.stop_event = stop_event
        self.workers = workers if workers is not None else []
        self.audio_engine = audio_engine
        self._stop_lock = threading.Lock()
        self._stopped = False
        self.log_path = None

    def stop(self):
        with self._stop_lock:
            if self._stopped:
                return
            with self.controller.lock:
                self.controller.emergency_stop()
                if self.stop_event is not None:
                    self.stop_event.set()
            if self.stop_event is not None:
                obs = self.controller.obs
                if obs is not None:
                    with obs.state_lock:
                        raw_socket = obs.transport_socket
                    if raw_socket is not None:
                        try:
                            raw_socket.shutdown(socket.SHUT_RDWR)
                        except (OSError, AttributeError):
                            pass
                        # Winsock can keep a timed recv waiting in select()
                        # after shutdown. Closing this socket also wakes it.
                        raw_socket.close()
            self.server.shutdown()
            self.server.server_close()
            # The launcher may only create another service after every old
            # worker has stopped. Model loading or transcription can outlive
            # the timeout; in that case keep the old service and allow retry.
            deadline = time.monotonic() + WORKER_STOP_TIMEOUT
            for worker in self.workers:
                worker.join(max(0.0, deadline - time.monotonic()))
            transcription = self.audio_engine.transcription_thread if self.audio_engine is not None else None
            if transcription is not None:
                transcription.join(max(0.0, deadline - time.monotonic()))
            if any(worker.is_alive() for worker in self.workers) or (transcription is not None and transcription.is_alive()):
                raise TimeoutError("Waiting for the previous controller to stop")
            if self.log_path is not None:
                self.controller.diagnostics.record("Control", "Service stopped.")
                self.controller.diagnostics.flush(self.log_path)
            if self.controller.obs is not None:
                self.controller.obs.password = ""
            self._stopped = True


def start_service(password, port=8765, obs_port=4455, model="small.en", device="cpu", compute_type="int8", threshold=0.012):
    if not isinstance(password, str) or not password:
        raise ValueError("Enter the OBS WebSocket authentication password")
    if type(port) is not int or not 1 <= port <= 65535 or type(obs_port) is not int or not 1 <= obs_port <= 65535:
        raise ValueError("Port must be between 1 and 65535")
    if not 0 < threshold < 1:
        raise ValueError("Speech threshold must be between 0 and 1")
    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    stop_event = threading.Event()
    controller = Controller(ConfigStore(DATA_ROOT / "config.json"))
    controller.obs = OBSClient("127.0.0.1", obs_port, password, controller.event, controller.connection, require_auth=True, stop_event=stop_event)
    controller.obs.catalog = controller.inputs
    dock_token = secrets.token_urlsafe(32)
    server = create_dock_server(controller, port, dock_token, stop_event)
    try:
        audio_engine = AudioEngine(controller, model, device, compute_type, threshold, stop_event)
    except Exception:
        server.server_close()
        raise
    workers = []
    service = DirectorService(controller, server, f"http://127.0.0.1:{port}/", stop_event, workers, audio_engine)
    service.dock_url = f"{service.address}#session={dock_token}"
    service.log_path = DATA_ROOT / "voice-debug.log"
    try:
        # Start the server first so partial startup can use normal shutdown.
        for target in (server.serve_forever, controller.obs.run, audio_engine.run,
                       lambda: emergency_hotkey(controller, stop_event),
                       lambda: controller.diagnostics.run(service.log_path, stop_event)):
            worker = threading.Thread(target=target, daemon=True)
            worker.start()
            workers.append(worker)
    except Exception:
        if workers:
            try:
                service.stop()
            except Exception:
                raise StartupCleanupPending(service) from None
        else:
            controller.emergency_stop()
            stop_event.set()
            server.server_close()
        raise
    return service


def main():
    import webbrowser

    parser = argparse.ArgumentParser(description="The Director: local OBS voice triggers")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--obs-port", type=int, default=4455)
    parser.add_argument("--model", default="small.en")
    parser.add_argument("--device", choices=["cpu", "cuda"], default="cpu")
    parser.add_argument("--compute-type", default="int8")
    parser.add_argument("--threshold", type=float, default=0.012, help="speech endpoint RMS threshold")
    args = parser.parse_args()
    if not 0 < args.threshold < 1:
        parser.error("--threshold must be between 0 and 1")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    service = start_service(os.environ.get("DIRECTOR_OBS_PASSWORD", ""), args.port, args.obs_port,
                            args.model, args.device, args.compute_type, args.threshold)
    try:
        print("Opening The Director dock in the local browser.", flush=True)
        try:
            opened = webbrowser.open(service.dock_url)
        except (OSError, webbrowser.Error):
            opened = False
        if not opened:
            raise SystemExit("Could not open the local browser. Start Director from its native OBS dock.")
        print("Emergency disable: use the dock" + (" or Ctrl+Alt+F12" if os.name == "nt" else "") + ". Press Ctrl+C to quit.", flush=True)
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        service.stop()


if __name__ == "__main__":
    main()
