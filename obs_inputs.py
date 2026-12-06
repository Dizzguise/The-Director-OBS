"""OBS microphone inventory. These requests carry metadata only."""
from __future__ import annotations

import uuid


MIC_KINDS = {
    "wasapi_input_capture": "Windows WASAPI", "coreaudio_input_capture": "Core Audio",
    "pulse_input_capture": "PulseAudio", "alsa_input_capture": "ALSA",
}
# Config, scenes, inputs, and InputActiveStateChanged.
SUBSCRIPTIONS = 2 | 4 | 8 | (1 << 17)


def source_uuid(value):
    try:
        return str(uuid.UUID(value)) if isinstance(value, str) else ""
    except ValueError:
        return ""


class MicrophoneCatalog:
    """The single OBS receiver orders all updates. Dock and capture take snapshots."""
    def __init__(self, controller):
        self.controller = controller
        self.rows = {}
        self.message = "Connect to OBS to list active microphones."
        self.revision = 0

    def reset(self, message):
        with self.controller.lock:
            self.revision += 1
            self.rows.clear()
            self.message = message
            self.controller.audio_route_changed(reason=message)

    def snapshot(self):
        with self.controller.lock:
            devices = [{"name": row["name"], "uuid": key, "muted": row["muted"]}
                       for key, row in self.rows.items() if row["active"]]
            return {"devices": sorted(devices, key=lambda d: d["name"].casefold()),
                    "message": self.message, "default_mode": "device"}

    def start(self):
        self.reset("Checking active OBS microphones.")
        revision = self.revision

        def listed(response):
            if revision != self.revision:
                return
            inputs = response.get("responseData", {}).get("inputs")
            if not isinstance(inputs, list):
                self.message = "OBS could not list inputs. Check the WebSocket connection."
                return
            missing_uuid = False
            for item in inputs:
                if item.get("unversionedInputKind", item.get("inputKind")) in MIC_KINDS:
                    if not source_uuid(item.get("inputUuid")):
                        missing_uuid = True
                    elif item["inputUuid"] not in self.rows:
                        self.add(item)
            self.message = ("This OBS WebSocket version does not supply source UUIDs. Update OBS."
                            if missing_uuid else "")
        self.controller.obs.send_request("GetInputList", callback=listed)

    def add(self, item):
        key = source_uuid(item.get("inputUuid"))
        kind = item.get("unversionedInputKind", item.get("inputKind"))
        name = item.get("inputName")
        if not key or kind not in MIC_KINDS or not isinstance(name, str) or not name:
            return
        row = {"kind": kind, "name": name, "active": None, "muted": None}
        with self.controller.lock:
            self.rows[key] = row

        def initial(field, obs_field):
            def received(response):
                value = response.get("responseData", {}).get(obs_field)
                with self.controller.lock:
                    # An event since the request is more recent than this snapshot.
                    if self.rows.get(key) is row and row[field] is None and type(value) is bool:
                        row[field] = value
            return received
        self.controller.obs.send_request("GetSourceActive", {"sourceUuid": key},
                                         initial("active", "videoActive"))
        self.controller.obs.send_request("GetInputMute", {"inputUuid": key},
                                         initial("muted", "inputMuted"))

    def event(self, name, data):
        if name == "CurrentSceneCollectionChanging":
            self.reset("OBS is changing scene collections.")
        elif name == "CurrentSceneCollectionChanged":
            self.start()
        elif name == "InputCreated":
            self.add(data)
        else:
            key = source_uuid(data.get("inputUuid"))
            with self.controller.lock:
                row = self.rows.get(key)
                if row is None:
                    return
                if name == "InputNameChanged":
                    row["name"] = data.get("inputName") or row["name"]
                elif name == "InputRemoved":
                    del self.rows[key]
                elif name == "InputMuteStateChanged":
                    row["muted"] = data.get("inputMuted") is not False
                    if not row["muted"]:
                        return
                elif name == "InputActiveStateChanged":
                    row["active"] = data.get("videoActive") is True
                    if row["active"]:
                        return
                elif name != "InputSettingsChanged":
                    return
                if name != "InputNameChanged":
                    reasons = {"InputRemoved": "Selected microphone was removed from OBS.",
                               "InputMuteStateChanged": "Selected microphone was muted in OBS.",
                               "InputActiveStateChanged": "Selected microphone became inactive.",
                               "InputSettingsChanged": "Selected microphone settings changed in OBS."}
                    self.controller.audio_route_changed(key, reasons[name])

    def selected(self, key):
        with self.controller.lock:
            row = self.rows.get(key)
            if not self.controller.connected or not row or not row["active"]:
                raise ValueError("Selected OBS microphone is offline or inactive")
            if row["muted"] is not False:
                raise ValueError("Selected OBS microphone is muted or its mute state is unknown")
            return dict(row)
