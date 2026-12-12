"""Check the actual install tree and create local release inventory and matching project source."""
import email
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
from zipfile import ZipFile, ZIP_DEFLATED

import pefile
from system_vc_imports import use_system_vc_imports

plugin = Path(__file__).resolve().parents[1]
project = plugin.parent
stage = (plugin / "dist/the-director").resolve()
data = stage / "data"
runtime = data / "engine/_internal"
obs_bin = Path(sys.argv[1])
vc_minimum = sys.argv[2]


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def require(ok, explanation):
    if not ok:
        raise SystemExit(explanation)


def check_settings(path):
    name = path.name.lower()
    model_configs = {runtime / "models" / model / "config.json" for model in ("small.en", "tiny.en")}
    require(not name.startswith("voice-debug.log") and name != "config.tmp"
            and (name != "config.json" or path in model_configs),
            f"Unexpected local settings or log in package: {path}")


def contains_build_path(path, labels):
    overlap = max(map(len, labels)) - 1
    tail = b""
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            block = tail + chunk.lower()
            if any(label in block for label in labels):
                return True
            tail = block[-overlap:]
    return False


notices = plugin / "packaging/notices"
for name, ref in json.loads((notices / "SOURCES.json").read_text()).items():
    require(digest(notices / name) == ref["sha256"], f"Notice changed: {name}")
require(digest(runtime / "ctranslate2/libiomp5md.dll") ==
        "982233366b0afcda1e0f55a0b134097e35b779613f54ddb69e685e6cd06b755f", "Review updated Intel runtime terms")
shutil.copytree(notices, data / "notices", dirs_exist_ok=True)
shutil.copyfile(plugin / "REDISTRIBUTION.md", data / "REDISTRIBUTION.md")
shutil.copyfile(project / "README.md", data / "README.md")
shutil.copyfile(project / "LICENSE", data / "LICENSE")
vc_fixes = use_system_vc_imports(runtime, Path(os.environ["SystemRoot"]) / "System32")
if vc_fixes:
    (data / "notices/Windows-VC-runtime-linkage.json").write_text(
        json.dumps(vc_fixes, indent=2) + "\n", encoding="utf-8",
    )
paths = [f for f in stage.rglob("*") if f.is_file()]
native = [f for f in paths if f.suffix.lower() in {".pyd", ".dll", ".exe"}]
build_roots = {str(project), str(Path.cwd()), str(Path.home()), sys.prefix}
if os.environ.get("TEMP"):
    build_roots.add(os.environ["TEMP"])
private_labels = {
    label.encode(encoding).lower()
    for root in build_roots
    for label in (root, root.replace("\\", "/"))
    if len(label) > 8
    for encoding in ("utf-8", "utf-16-le")
}
for f in paths:
    check_settings(f)
    name = f.name.lower()
    require("__pycache__" not in f.parts and f.suffix.lower() not in {".pyc", ".pyo"},
            f"Unexpected loose bytecode: {f.relative_to(stage)}")
    require(not re.match(r"(avcodec-|avfilter-|avformat-|avutil-|avdevice-|swresample-|swscale-|libx26[45]|cudnn|wintrust\.dll|qt6.*\.dll|obs\.dll)", name)
            and "av.libs" not in f.parts, f"Unexpected host, codec or GPU runtime: {name}")
    require(not re.fullmatch(r"(?:msvcp|msvcr|vcruntime|concrt|vccorlib|vcomp)\d.*\.dll", name)
            and name != "ucrtbase.dll" and not name.startswith("api-ms-win-crt-"),
            f"Unexpected Microsoft runtime: {name}")
    require(name != "sqlite3.dll" and not name.startswith(("_sqlite3.", "pyexpat.", "_elementtree.", "_zstd.", "_lzma.")),
            f"Unexpected unused database, XML or compression runtime: {name}")
    require(f.suffix.lower() not in {".wav", ".mp4"}
            and name not in {"rehearsal-driver.dll", "synthetic-endpoint.dll", "director-pcm-test.dll", "empty-core.dll"},
            f"Test file: {name}")
    if f.suffix.lower() != ".bin":
        require(not contains_build_path(f, private_labels),
                f"Unexpected build-machine path: {f.relative_to(stage)}")
expected = {"avcodec-62.dll", "avdevice-62.dll", "avformat-62.dll", "avfilter-11.dll",
            "avutil-60.dll", "swresample-6.dll", "swscale-9.dll"}
exports, referenced = {}, set()
for dll in expected:
    with pefile.PE(str(obs_bin / dll), fast_load=True) as pe:
        pe.parse_data_directories(directories=[0])
        exports[dll] = {e.name or e.ordinal for e in pe.DIRECTORY_ENTRY_EXPORT.symbols}
for f in (runtime / "av").rglob("*.pyd"):
    with pefile.PE(str(f), fast_load=True) as pe:
        pe.parse_data_directories(directories=[1])
        for imp in pe.DIRECTORY_ENTRY_IMPORT:
            dep = imp.dll.decode("ascii").lower()
            if dep in exports:
                referenced.add(dep)
                require(all((s.name or s.ordinal) in exports[dep] for s in imp.imports), f"{dep} ABI mismatch in {f.name}")
require(referenced == expected, "The PyAV extensions do not match the installed OBS ABI")
packages = []
for path in sorted(runtime.glob("*.dist-info/METADATA")):
    meta = email.message_from_bytes(path.read_bytes())
    packages.append({"name": meta["Name"], "version": meta["Version"]})
inventory = {"obs": "33.0.3 x64", "windows_vc_runtime_minimum": vc_minimum,
             "host_media_libraries": sorted(referenced), "python_metadata": packages,
             "native_files": {f.relative_to(stage).as_posix(): digest(f) for f in sorted(native)}}
(data / "inventory.json").write_text(json.dumps(inventory, indent=2) + "\n", encoding="utf-8")
version = json.loads((data / "manifest.json").read_text())["version"]
source = stage.parent / f"The-Director-{version}-project-source.zip"
relative = [
    ".gitattributes", ".gitignore", "LICENSE", "README.md", "director.py", "inline_cues.py",
    "microphone_access.py", "microphone_audio.py", "obs_inputs.py", "voice_diagnostics.py",
    "windows_microphone.py", "native/windows_microphone.cpp", "static/app.js",
    "static/index.html", "static/style.css", "packaging/Whisper-LICENSE.txt",
    "packaging/model_assets.py", "requirements.txt", "requirements-build.txt",
]
plugin_sources = [
    "manifest.json", "build-windows.ps1", "README.md", "REDISTRIBUTION.md", "Try with OBS.cmd",
    "src/media-rules.hpp", "src/plugin.cpp", "src/program-output.hpp", "src/source-transport.c",
    "engine/Engine.spec", "engine/worker.py", "packaging/audit-bundle.py", "packaging/make-msi.py",
    "packaging/stage-openssl.ps1", "packaging/system_vc_imports.py",
    "tests/build-driver.ps1", "tests/empty-core.c", "tests/fixtures/cue.wav", "tests/fixtures/media.mp4",
    "tests/installer.py", "tests/media-rehearsal.hpp", "tests/rehearsal.cpp", "tests/rehearse.py",
    "tests/synthetic-endpoint.cpp",
]
with ZipFile(source.with_suffix(".tmp"), "w", ZIP_DEFLATED) as z:
    for name in relative:
        z.write(project / name, name)
    for name in plugin_sources:
        z.write(plugin / name, (plugin / name).relative_to(project))
    for name in ["SOURCES.json", *json.loads((notices / "SOURCES.json").read_text())]:
        z.write(notices / name, (notices / name).relative_to(project))
    for path in sorted((project / "tests").glob("test_*.py")):
        z.write(path, path.relative_to(project))
    for path in sorted((project / "docs").glob("*.md")):
        z.write(path, path.relative_to(project))
source.with_suffix(".tmp").replace(source)
print(f"Verified {len(native)} native files and the OBS FFmpeg ABI. Wrote inventory and {source.name}.")
