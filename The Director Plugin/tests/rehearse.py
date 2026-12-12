"""Run the shipped plugin with a synthetic speech WAV on a private Windows desktop."""
import argparse
from array import array
import base64
import ctypes as ct
from ctypes import wintypes as w
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from urllib.request import build_opener, ProxyHandler, Request
import uuid
import wave
from zipfile import ZipFile

VOICE_RENAME_WORKFLOWS = ("voice-rename-live", "voice-rename-restart")


class Startup(ct.Structure):
    _fields_ = ([("cb", w.DWORD)] + [(s, w.LPWSTR) for s in ("reserved", "desktop", "title")]
                + [(s, w.DWORD) for s in ("x", "y", "width", "height", "charsX", "charsY", "fill", "flags")]
                + [("show", w.WORD), ("reservedSize", w.WORD), ("reservedData", ct.c_void_p)]
                + [(s, w.HANDLE) for s in ("stdin", "stdout", "stderr")])


class Proc(ct.Structure):
    _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE), ("pid", w.DWORD), ("tid", w.DWORD)]


def api(dll, name, result, *args):
    fn = getattr(dll, name)
    fn.argtypes, fn.restype = args, result
    return fn


class PrivateProcess:
    def __init__(self, exe, command_line):
        k, u = ct.WinDLL("kernel32", use_last_error=True), ct.WinDLL("user32", use_last_error=True)
        desktop = "DirectorTest-" + uuid.uuid4().hex
        self.close_desktop = api(u, "CloseDesktop", w.BOOL, w.HANDLE)
        self.close = api(k, "CloseHandle", w.BOOL, w.HANDLE)
        self.wait = api(k, "WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)
        self.terminate = api(k, "TerminateJobObject", w.BOOL, w.HANDLE, w.UINT)
        ptr = ct.c_void_p
        self.desktop = api(u, "CreateDesktopW", w.HANDLE, w.LPCWSTR, ptr, ptr, w.DWORD, w.DWORD, ptr)(
            desktop, None, None, 0, 0x1ff, None)
        self.job = api(k, "CreateJobObjectW", w.HANDLE, ptr, w.LPCWSTR)(None, None)
        self.proc = Proc()
        if not self.desktop or not self.job:
            raise ct.WinError(ct.get_last_error())
        si = Startup()
        si.cb, si.desktop = ct.sizeof(si), desktop
        create = api(k, "CreateProcessW", w.BOOL, w.LPCWSTR, w.LPWSTR, ptr, ptr, w.BOOL,
                     w.DWORD, ptr, w.LPCWSTR, ct.POINTER(Startup), ct.POINTER(Proc))
        if not create(str(exe), ct.create_unicode_buffer(command_line), None, None, False,
                      4, None, str(exe.parent), ct.byref(si), ct.byref(self.proc)):
            self.finish()
            raise ct.WinError(ct.get_last_error())
        assign = api(k, "AssignProcessToJobObject", w.BOOL, w.HANDLE, w.HANDLE)
        if not assign(self.job, self.proc.process):
            error = ct.WinError(ct.get_last_error())
            api(k, "TerminateProcess", w.BOOL, w.HANDLE, w.UINT)(self.proc.process, 1)
            self.finish()
            raise error
        if api(k, "ResumeThread", w.DWORD, w.HANDLE)(self.proc.thread) == 0xffffffff:
            self.finish()
            raise ct.WinError(ct.get_last_error())

    def finish(self):
        self.terminate(self.job, 1)
        for handle in (self.proc.thread, self.proc.process, self.job):
            if handle:
                self.close(handle)
        self.close_desktop(self.desktop)


def legacy_engine(root):
    return root / "data/obs-plugins/the-director/engine"


def prepare(root, obs, archive, driver, wav, direct, media, workflow=None, *, legacy_layout=False):
    # An existing MSI installation would shadow the staged engine in the legacy layout.
    ignored = shutil.ignore_patterns("*.pdb", "the-director")
    for path in ("bin/64bit", "data", "core/obs-browser", "core/obs-transitions", "core/image-source",
                 "core/obs-outputs", "core/rtmp-services", "core/obs-x264", "core/obs-ffmpeg"):
        shutil.copytree(obs / path, root / path, ignore=ignored)
    for module in (obs / "core").iterdir():
        target = root / "core" / module.name
        if module.is_dir() and not target.exists():
            (target / "data").mkdir(parents=True)
            shutil.copyfile(driver.with_name("empty-core.dll"), target / (module.name + ".dll"))
    with ZipFile(archive) as package:
        package.extractall(root / "unpacked")
    engine = root / "unpacked/the-director/data/engine"
    if legacy_layout:
        plugin_bin = root / "obs-plugins/64bit"
        plugin_bin.mkdir(parents=True)
        shutil.move(engine.parents[1] / "the-director.dll", plugin_bin)
        legacy_data = legacy_engine(root).parent
        legacy_data.parent.mkdir(parents=True, exist_ok=True)
        if legacy_data.exists():
            raise RuntimeError("The rehearsal must start without an installed Director data directory")
        shutil.move(engine.parent, legacy_data)
        engine = legacy_engine(root)
    if direct:
        (root / "direct.only").touch()
        shutil.copyfile(driver.with_name("synthetic-endpoint.dll"),
                        engine / "_internal/native/windows_microphone.dll")
    driver_dir = root / "plugins/rehearsal-driver"
    (driver_dir / "data").mkdir(parents=True)
    shutil.copyfile(driver, driver_dir / "rehearsal-driver.dll")
    (root / "rehearsal.only").touch()
    if media:
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-sseof", "-3", "-i", str(media),
                        "-map", "0:v:0", "-map", "0:a?", "-af", "volume=0", "-t", "3", "-vf", "scale=640:-2", "-c:v", "libx264",
                        "-preset", "ultrafast", str(root / "last-seconds.mp4")], check=True)
    elif wav:
        with wave.open(str(wav), "rb") as f:
            assert (f.getframerate(), f.getnchannels(), f.getsampwidth()) == (16000, 1, 2)
            samples = array("h", f.readframes(f.getnframes()))
        pcm = array("f", (s / 32768.0 for s in samples)).tobytes()
        if workflow == "program-gates":
            # The media cut invalidates old PCM. Allow the 0.6 s re-arm quiet interval.
            pcm = bytes(16000 * 4) + pcm
        (root / "speech.f32").write_bytes(pcm)
    settings = root / "config/obs-studio"
    settings.mkdir(parents=True)
    for file in ("global.ini", "user.ini"):
        (settings / file).write_text("[General]\nFirstRun=true\nLastVersion=553648131\n"
                                     "EnableAutoUpdates=false\nConfirmOnExit=false\n", encoding="utf-8")
    if workflow:
        (root / f"{workflow}.only").touch()
    if workflow in ("program-gates", "voice-media-return"):
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=blue:s=320x180:r=30",
                        "-t", "0.4", "-an", "-c:v", "libx264", str(root / "short-clip.mp4")], check=True)
    for key in list(os.environ):
        if key.startswith(("OBS_", "PYTHON", "DIRECTOR_")):
            del os.environ[key]
    for key in ("LOCALAPPDATA", "APPDATA", "HF_HOME"):
        path = root / key
        path.mkdir()
        os.environ[key] = str(path)
    os.environ.update(DIRECTOR_REHEARSAL_ROOT=str(root), DIRECTOR_REHEARSAL_DOCK_SEED=secrets.token_hex(32),
                      HF_HUB_OFFLINE="1",
                      PATH=os.path.join(os.environ["SystemRoot"], "System32"))
    if not legacy_layout:
        os.environ["OBS_PLUGINS_PATH"] = str(root / "unpacked")


def exercise(root, proc, direct, workflow=None, *, legacy_layout=False):
    def until(probe, seconds, expectation):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if (root / "program-gates-setup-failed").exists():
                raise RuntimeError("Could not configure the synthetic clip or Studio Mode in private OBS")
            if (root / "rename-fixture-failed").exists():
                raise RuntimeError("Could not create an OBS decoy using the cue's original target name")
            try:
                if result := probe():
                    return result
            except TimeoutError:
                print("Waiting for local dock response", flush=True)
            if proc.wait(proc.proc.process, 0) == 0:
                raise RuntimeError("Portable OBS exited while waiting for " + expectation)
            time.sleep(0.25)
        raise RuntimeError("Timed out waiting for " + expectation)

    def session_from_log():
        for f in (root / "config/obs-studio/logs").glob("*.txt"):
            sessions = re.findall(r"Local dock connected on 127\.0\.0\.1:(\d+)\. Worker PID (\d+)\.",
                                  f.read_text("utf-8-sig", errors="replace"))
            if sessions:
                return sessions[-1]

    session = until(session_from_log, 75, "the native dock and browser")
    seed = bytes.fromhex(os.environ["DIRECTOR_REHEARSAL_DOCK_SEED"])
    http = build_opener(ProxyHandler({}))

    def call(route, data=None):
        port, pid = session
        digest = hmac.digest(seed, f"{pid}:{port}".encode("ascii"), "sha256")
        token = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
        origin = f"http://127.0.0.1:{port}"
        headers = {"Authorization": f"Bearer {token}"}
        body = None
        if data is not None:
            headers.update({"Content-Type": "application/json", "Origin": origin})
            body = json.dumps(data).encode()
        with http.open(Request(origin + f"/api/{route}", data=body, headers=headers), timeout=6) as response:
            return json.load(response)

    last = None
    def status():
        nonlocal last
        data = call("status")
        brief = tuple(data[k] for k in ("enabled", "scene", "model_status", "source_status", "last_event"))
        if brief != last:
            print(brief, flush=True)
            last = brief
        return data

    until(lambda: (s := status())["enabled"] and s["model_status"] == "Listening", 75,
          "the paused cue check in the embedded dock, followed by Enable and source PCM")
    print("The embedded dock found the saved cue target while paused and kept the Intro scene on Program.", flush=True)
    data = status()
    # Inspect the process doing recognition, including dynamically loaded DLLs.
    ps = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    command = (f"$p = Get-CimInstance Win32_Process -Filter \"ParentProcessId={proc.proc.pid} AND Name='director-engine.exe'\"; "
               "if(!$p){exit 1}; $m=(Get-Process -Id $p.ProcessId -ErrorAction Stop).Modules; "
               "ConvertTo-Json -Compress -InputObject @($m | ForEach-Object {$_.FileName})")
    loaded = [Path(path).resolve() for path in json.loads(subprocess.check_output(
        [str(ps), "-NoProfile", "-NonInteractive", "-Command", command], text=True, creationflags=subprocess.CREATE_NO_WINDOW))]
    engine = (legacy_engine(root) if legacy_layout else root / "unpacked/the-director/data/engine").resolve()
    obs_bin = (root / "bin/64bit").resolve()
    inventory = json.loads((engine.parent / "inventory.json").read_text(encoding="utf-8"))
    (python_runtime,) = (
        Path(name).name for name in inventory["native_files"]
        if Path(name).stem.removeprefix("python").isdigit()
        and Path(name).stem.startswith("python3") and Path(name).stem != "python3"
    )
    for name, folder in ((python_runtime, engine), ("ctranslate2.dll", engine), ("libiomp5md.dll", engine),
                         ("avutil-60.dll", obs_bin), ("avcodec-62.dll", obs_bin), ("swresample-6.dll", obs_bin)):
        assert any(p.name.lower() == name and p.is_relative_to(folder) for p in loaded), name
    assert any(p.is_relative_to(engine / "_internal/av") and p.suffix == ".pyd" for p in loaded)
    assert not any("site-packages" in p.parts or ".build-venv" in p.parts or ".venv" in p.parts for p in loaded)
    print("Verified live DLL origins for bundled Python, CTranslate2, OpenMP and PyAV, and OBS-supplied FFmpeg.", flush=True)
    assert data["connected"] and data["scene"] == "Rehearsal Intro" and "Rehearsal Guest" in data["scenes"]
    assert ("Direct device PCM" if direct else "OBS source PCM") in data["capture_detail"], data
    devices = call("devices")["devices"]
    if direct:
        assert devices == []
    else:
        assert len(devices) == 1 and devices[0]["name"] == "Synthetic rehearsal voice", devices
    hardware = call("microphones")
    assert "devices" in hardware and "error" not in hardware
    ids = [row["endpoint_id"] for row in hardware["devices"] if row["hostapi"] == "Windows WASAPI"]
    assert len(set(ids)) == len(ids) == len(hardware["devices"])
    print("Direct endpoint picker:", len(ids), "unique endpoint(s).", flush=True)
    if direct:
        # Change the label to reopen the same synthetic endpoint without hardware.
        cfg = call("config")
        cfg["require_wake_phrase"] = True
        updated = call("config", cfg)
        assert updated["enabled"] and not updated["resuming"]
        assert not call("voice-cue-check", {"phrase": "our guest tonight"})["scene"]
        assert call("voice-cue-check", {"phrase": "director our guest tonight"})["scene"] == "Rehearsal Guest"
        cfg["require_wake_phrase"] = False
        cfg["input_device"]["name"] = "Synthetic endpoint re-open"
        updated = call("config", cfg)
        assert updated["resuming"] and not updated["enabled"]
        until(lambda: (s := status())["enabled"] and s["source_status"] == "Ready", 7, "automatic input restart")
        print("Confirmed live wake change and re-opened the synthetic input without Enable.", flush=True)
    if (root / "program-gates.only").exists():
        exercise_program_gates(root, proc, call, status, until)
        return
    if (root / "voice-media-return.only").exists():
        logs = Path(call("diagnostics")["log_path"]).resolve()
        assert logs.is_relative_to(root)
        exercise_voice_media_return(root, proc, status, until, logs)
        return
    if workflow in VOICE_RENAME_WORKFLOWS:
        restart = workflow == "voice-rename-restart"
        (root / "rename-guest").touch()
        until(lambda: (root / "guest-renamed").is_file(), 15, "the native OBS rename and original-name decoy")
        if restart:
            def stopped():
                try:
                    call("status")
                except OSError:
                    return True
            until(stopped, 15, "Stop Director closing the original dock service")
            (root / "restart-voice").touch()

        def listening():
            nonlocal session
            if restart:
                session = session_from_log() or session
            try:
                s = status()
            except OSError:
                return False
            return (s["enabled"] and s["model_status"] == "Listening" and s["scene"] == "Rehearsal Intro"
                    and {"Rehearsal Guest", "Rehearsal Guest Renamed"} <= set(s["scenes"]))

        until(listening, 75, "voice listening with both the renamed scene and the original-name decoy")
        if restart:
            print("The restarted embedded dock found the renamed cue target while paused on Intro.", flush=True)
        result = call("voice-cue-check", {"phrase": "our guest tonight"})
        assert result == {"scene": "Rehearsal Guest Renamed", "available": True}, result
        time.sleep(2)
        (root / "speak").touch()
        until(lambda: (s := status())["scene"] == "Rehearsal Guest Renamed" and s["latency_ms"] is not None
              and (root / "confirmed").is_file(), 35, "the saved spoken cue taking the original OBS scene under its new name")
        print(f"Confirmed the cue took the renamed OBS scene with its original name reused ({workflow}).", flush=True)
        (root / "quit").touch()
        if proc.wait(proc.proc.process, 12000) != 0:
            raise RuntimeError("Portable OBS did not close after the voice rename rehearsal")
        return
    time.sleep(2)
    (root / "speak").touch()
    until(lambda: (s := status())["scene"] == "Rehearsal Guest" and s["latency_ms"] is not None
          and (root / "confirmed").exists(), 35, "real OBS program-scene confirmation")
    print("Confirmed in OBS:", status()["scene"], "| latency reported:", status()["latency_ms"], "ms", flush=True)
    # Verify the stage and Windows error reach the dock and the user's log after an unplug.
    cfg = call("config")
    cfg["input_device"] = {"mode": "device", "hostapi": "Windows WASAPI", "name": "Offline fixture",
                           "endpoint_id": "missing-fixture-" + uuid.uuid4().hex, "channel": 0}
    call("config", cfg)
    until(lambda: not (s := status())["enabled"] and "find selected endpoint (0x" in s["source_status"],
          15, "named WASAPI failure and paused switching")
    path = Path(call("diagnostics")["log_path"]).resolve()
    assert path.is_relative_to(root)
    until(lambda: path.is_file() and "find selected endpoint (0x" in path.read_text("utf-8"),
          8, "the same Windows error in the local diagnostic log")
    (root / "stop").touch()
    def stopped():
        try:
            call("status")
        except OSError:
            return True
    until(stopped, 10, "Take break to close the speech worker")
    until(lambda: (root / "break-confirmed").is_file(), 10,
          "the configured break and manual return with media and voice stopped")
    (root / "quit").touch()
    if proc.wait(proc.proc.process, 12000) != 0:
        raise RuntimeError("Portable OBS did not exit normally")
    code = w.DWORD()
    api(ct.windll.kernel32, "GetExitCodeProcess", w.BOOL, w.HANDLE, ct.POINTER(w.DWORD))(proc.proc.process, ct.byref(code))
    assert code.value == 0, hex(code.value)


def exercise_program_gates(root, proc, call, status, until):
    (root / "start-clip").touch()
    until(lambda: (root / "clip-ended-during-fade").is_file(), 12, "the short OBS clip ending during the incoming Fade")
    assert status()["scene"] == "Rehearsal Intro", "The unsettled clip was published as Program"
    until(lambda: (root / "clip-program-settled").is_file(), 12, "the clip scene actually reaching Program")
    camera = until(lambda: (s := status())["scene"] == "Rehearsal Camera" and (root / "media-cut-settled").is_file() and s,
                   12, "the deferred media cut reaching settled Program")
    assert camera["enabled"] and not camera["override_remaining"] and camera["last_event"] == "Media switched to Rehearsal Camera", camera
    print("Short clip ended mid-Fade. The settled media cut reached Camera without imposing manual override.", flush=True)
    (root / "speak").touch()
    until(lambda: (root / "voice-fade-active").is_file(), 35, "the voice cue starting a native OBS Fade")
    while_fading = status()
    assert not (root / "voice-cut-settled").exists() and while_fading["scene"] == "Rehearsal Camera", while_fading
    guest = until(lambda: (s := status())["scene"] == "Rehearsal Guest" and s["enabled"] and (s["latency_ms"] or 0) >= 5000 and
                  (root / "voice-cut-settled").is_file() and s, 35, "an immediate permitted voice cue reaching settled Program")
    print(f"The next spoken cue reached Guest with switching still enabled after {guest['latency_ms']} ms.", flush=True)

    (root / "start-emergency-fade").touch()
    until(lambda: (root / "emergency-fade-active").is_file(), 8, "a manual Fade in progress before emergency stop")
    stopped = call("stop", {})
    assert stopped["emergency_latched"] and not stopped["enabled"] and not stopped["emergency_confirmed"], stopped
    until(lambda: (root / "native-emergency-locked").is_file(), 4, "native media lockout during emergency stop")
    assert not status()["emergency_confirmed"] and not (root / "native-emergency-program-settled").exists()
    until(lambda: (s := status())["emergency_confirmed"] and (root / "native-emergency-program-settled").is_file(),
          12, "native emergency acknowledgement after a settled Fade")
    reset = call("rearm", {"emergency_id": stopped["emergency_id"]})
    assert not reset["enabled"] and not reset["emergency_latched"], reset
    until(lambda: not (s := status())["emergency_latched"] and not s["enabled"] and
          (root / "native-emergency-reset").is_file(), 8, "reset acknowledgement while both automation modes remain paused")
    print("Emergency stop locked media during the Fade and acknowledged only on settled Program. Reset left both modes paused.", flush=True)
    (root / "quit").touch()
    if proc.wait(proc.proc.process, 12000) != 0:
        raise RuntimeError("Portable OBS did not close after the Program gate rehearsal")


def exercise_voice_media_return(root, proc, status, until, log):
    time.sleep(2)
    (root / "speak").touch()
    until(lambda: (root / "clip-ended-during-fade").is_file(), 40,
          "the spoken cue starting a Fade and the short clip ending mid-Fade")
    assert status()["scene"] == "Rehearsal Intro"
    until(lambda: (root / "previous-program-return-active").is_file(), 12,
          "the short clip reaching Program and media starting the return Fade")
    until(lambda: log.is_file() and "Program scene confirmed: Rehearsal Short Clip" in log.read_text("utf-8"), 12,
          "speech worker confirming the clip Program take")
    returned = until(lambda: (s := status())["scene"] == "Rehearsal Intro" and
                     (root / "previous-program-return-settled").is_file() and
                     s["last_event"] == "Media switched to Rehearsal Intro" and s,
                     12, "media returning to the previous Program scene")
    assert returned["enabled"] and not returned["override_remaining"], returned
    print("The spoken cue took the short clip. Media returned to Intro after the Fade with voice still enabled.", flush=True)
    (root / "quit").touch()
    if proc.wait(proc.proc.process, 12000) != 0:
        raise RuntimeError("Portable OBS did not close after the voice and media return rehearsal")


def exercise_break_reload(root, exe, command):
    collections = (root / "config/obs-studio/basic/scenes").glob("*.json")
    [collection] = [doc for path in collections if (doc := json.loads(path.read_text("utf-8-sig")))
                    .get("modules", {}).get("the-director-break-scene")]
    [renamed_scene] = [source for source in collection["sources"] if source["name"] == "Break rehearsal renamed"]
    assert collection["modules"]["the-director-break-scene"] == renamed_scene["uuid"]
    (root / "break-restore.only").touch()
    proc = PrivateProcess(exe, command)
    try:
        if proc.wait(proc.proc.process, 20000) != 0 or not (root / "break-restore-confirmed").is_file():
            raise RuntimeError("OBS did not restore the renamed break scene or disable Take break after deletion")
    finally:
        proc.finish()
    print("Took the break, returned manually, and reloaded the renamed scene by UUID. Deletion disabled Take break.", flush=True)


def exercise_media(root, exe, command):
    marker = root / "media-confirmed"
    saved_notes_key = "the-director-show-rundown"
    for run in ("fresh scene rule", "saved scene rule", "0.2.0 source rule", "Studio Mode",
                "previous Program scene", "saved previous Program scene in Studio Mode", "deleted previous Program scene"):
        if run == "Studio Mode":
            (root / "studio.only").touch()
        if run == "previous Program scene":
            (root / "studio.only").unlink()
            (root / "return-previous.only").touch()
        if run == "saved previous Program scene in Studio Mode":
            (root / "return-from-camera.only").touch()
            (root / "studio.only").touch()
        if run == "deleted previous Program scene":
            (root / "return-from-camera.only").unlink()
            (root / "studio.only").unlink()
            (root / "remove-previous.only").touch()
        proc = PrivateProcess(exe, command)
        try:
            if proc.wait(proc.proc.process, 55000) != 0 or not marker.is_file():
                raise RuntimeError(f"Failed {run}; private OBS log is under {root}")
        finally:
            proc.finish()
        marker.unlink()
        collections = (root / "config/obs-studio/basic/scenes").glob("*.json")
        [(path, doc)] = [(p, doc) for p in collections if (doc := json.loads(p.read_text("utf-8-sig")))
                         .get("modules", {}).get("the-director-media-rules")]
        [rule] = doc["modules"]["the-director-media-rules"]
        ids = {s["name"]: s["uuid"] for s in doc["sources"]}
        assert rule["scene"] == ids["SETUP - Story 3"] and not rule["source"]
        if (root / "return-previous.only").exists():
            assert rule["returnToPrevious"] and not rule["target"]
        else:
            assert rule["target"] == ids["02 Camera"] and not rule.get("returnToPrevious")
        outcome = "Program held after playback" if run == "deleted previous Program scene" else "Program switched after playback"
        print(f"Confirmed {run}. {outcome}.", flush=True)
        (root / "restored.only").touch()
        if run == "fresh scene rule":
            saved_notes = [{"label": "Story introduction", "scene": ids["SETUP - Story 3"],
                            "notes": "Introduce the story by name."}]
            doc["modules"][saved_notes_key] = saved_notes
            path.write_text(json.dumps(doc), encoding="utf-8")
        else:
            assert doc["modules"].get(saved_notes_key) == saved_notes, run
        if run == "saved scene rule":
            # This disposable collection uses the exact rule shape written by 0.2.0.
            doc["modules"]["the-director-media-rules"] = [dict(source=ids["Rehearsal Segment.mp4"],
                sourceName="Rehearsal Segment.mp4", target=ids["02 Camera"], targetName="02 Camera")]
            path.write_text(json.dumps(doc), encoding="utf-8")
    logs = "\n".join(p.read_text("utf-8-sig", errors="replace") for p in (root / "config/obs-studio/logs").glob("*.txt"))
    assert "Replacement media ended in SETUP - Story 3 (playback state)" in logs
    assert "2 visible media clips" in logs and "OBS confirmed program scene 02 Camera" in logs
    assert "Preview held Program" in logs
    assert "The previous Program scene is unavailable." in logs
    print("Manual stop, nested playback outside the dedicated scene, ambiguous media, stale ends and state-only completion checked.")
    print("Saved show notes survived the media-rule relaunches.")


def run_rehearsal(project, obs, wav, media, direct, keep_copy, workflow=None, *, legacy_layout=False):
    mode = workflow or ("media rules" if media else "direct endpoint" if direct else "OBS source")
    root = Path(tempfile.mkdtemp(prefix="Director rehearsal "))
    print(f"Rehearsing {mode} in private portable OBS: {root}", flush=True)
    archive = project / "dist/The-Director-Plugin-OBS-33.0.3-Windows-x64.zip"
    driver = project / "build/33.0.3/rehearsal-driver.dll"
    original_environment = os.environ.copy()
    try:
        prepare(root, obs, archive, driver, wav, direct, media, workflow, legacy_layout=legacy_layout)
        exe = root / "bin/64bit/obs64.exe"
        command = subprocess.list2cmdline([str(exe), "--portable", "--multi", "--disable-updater", "--disable-missing-files-check"])
        if media:
            exercise_media(root, exe, command)
        else:
            proc = PrivateProcess(exe, command)
            try:
                exercise(root, proc, direct, workflow, legacy_layout=legacy_layout)
            finally:
                proc.finish()
            if not workflow:
                exercise_break_reload(root, exe, command)
    except Exception:
        print(f"{mode} rehearsal failed. Retained the private copy at {root}", flush=True)
        raise
    finally:
        os.environ.clear()
        os.environ.update(original_environment)

    print(f"Passed the packaged native-dock rehearsal for {mode}.", flush=True)
    if not keep_copy:
        for retry in range(5):
            try:
                shutil.rmtree(root)
                break
            except PermissionError:
                if retry == 4:
                    print("Windows is still releasing files. Retained the temporary copy at", root)
                else:
                    time.sleep(0.5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wav", type=Path, nargs="?", help="16 kHz mono PCM16 synthetic WAV containing 'our guest tonight'")
    parser.add_argument("--media", type=Path, help="Rehearse the last three seconds of a local video with the speech engine stopped")
    parser.add_argument("--workflow", choices=("program-gates", "voice-media-return", *VOICE_RENAME_WORKFLOWS),
                        help="Rehearse long Studio Mode transitions or OBS voice cue target renames")
    parser.add_argument("--all", action="store_true", help="Rehearse all operator workflows using the bundled fixtures")
    parser.add_argument("--obs", type=Path, default=Path(os.environ["ProgramFiles"]) / "obs-studio")
    parser.add_argument("--direct", action="store_true", help="Substitute a synthetic Windows endpoint in the test copy; use scenes with no mic")
    parser.add_argument("--keep-copy", action="store_true", help="Keep the temporary OBS copy after a successful test")
    parser.add_argument("--legacy-layout", action="store_true",
                        help="Exercise the MSI's OBS 33 legacy layout without using the override")
    args = parser.parse_args()
    if sum(bool(option) for option in (args.wav, args.media, args.workflow, args.all)) != 1 or (args.direct and not args.wav):
        parser.error("Supply a cue WAV (optionally with --direct), --media VIDEO, --workflow NAME, or --all.")
    project = Path(__file__).resolve().parents[1]
    fixtures = project / "tests/fixtures"
    def rehearse(wav, media, direct, workflow=None):
        run_rehearsal(project, args.obs, wav, media, direct, args.keep_copy, workflow,
                     legacy_layout=args.legacy_layout)

    if args.all:
        rehearse(fixtures / "cue.wav", None, False)
        rehearse(fixtures / "cue.wav", None, True)
        rehearse(None, fixtures / "media.mp4", False)
        rehearse(fixtures / "cue.wav", None, False, "program-gates")
        rehearse(fixtures / "cue.wav", None, False, "voice-media-return")
        for workflow in VOICE_RENAME_WORKFLOWS:
            rehearse(fixtures / "cue.wav", None, False, workflow)
    else:
        wav = fixtures / "cue.wav" if args.workflow else args.wav
        rehearse(wav, args.media, args.direct, args.workflow)
