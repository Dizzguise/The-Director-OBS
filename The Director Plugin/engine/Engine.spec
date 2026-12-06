import os
import re
import sys
from importlib.metadata import distributions, version
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, copy_metadata

plugin = Path(SPECPATH).resolve().parent
project = plugin.parent
sys.path.insert(0, str(project / "packaging"))
from model_assets import bundled_models

model_cache = Path(os.environ.get("DIRECTOR_MODEL_CACHE", project / ".models"))
assets = bundled_models(model_cache) + collect_data_files("faster_whisper", includes=["assets/*.onnx"])
assets += copy_metadata("faster-whisper", recursive=True)
assets += [(str(project / "packaging" / "Whisper-LICENSE.txt"), "licenses/Whisper"),
           (str(Path(sys.base_prefix) / "LICENSE.txt"), "licenses/Python")]
for dist in distributions():
    for file in dist.files or ():
        parts = [part.lower() for part in file.parts]
        # Keep nested paths. Several NumPy components each have their own LICENSE.txt.
        if "__pycache__" in parts or file.suffix.lower() in {".pyc", ".pyo"}:
            continue
        if any(part.endswith(".dist-info") for part in parts) and ("licenses" in parts or
                file.name.upper().startswith(("LICENSE", "LICENCE", "NOTICE", "COPYING"))) and file.locate().is_file():
            assets.append((str(file.locate()), str(Path("licenses") / dist.metadata["Name"] / Path(*file.parts[1:-1]))))
assets += collect_data_files("onnxruntime", includes=["LICENSE", "ThirdPartyNotices.txt"])
if version("av") != "18.1.1" or version("ctranslate2") != "4.9.1":
    raise SystemExit("Update OBS ABI and native runtime notices when changing these dependency versions.")

assets.extend((str(project / "static" / name), "static") for name in ("app.js", "index.html", "style.css"))

binaries = collect_dynamic_libs("ctranslate2")
binaries += [(os.environ["DIRECTOR_MIC_DLL"], "native")]
pyav = Path(os.environ["DIRECTOR_PYAV"])
a = Analysis([str(plugin / "engine" / "worker.py")], pathex=[str(pyav), str(project)], binaries=binaries, datas=assets,
             hiddenimports=["ctranslate2._ext", "tokenizers.tokenizers", "huggingface_hub._snapshot_download"],
             excludes=["tkinter", "sounddevice", "AVFoundation", "sqlite3", "_sqlite3",
                         "pyexpat", "_elementtree", "_zstd", "compression.zstd", "_lzma"],
             hookspath=[], runtime_hooks=[], noarchive=False)
# Keep the Python extensions built against OBS. Never ship the wheel's codec stack.
filtered = []
for dest, source, kind in a.binaries:
    parts = Path(dest).parts
    name = Path(dest).name.lower()
    if (parts[0].lower() == "av.libs" or name.startswith(("cudnn", "api-ms-win-"))
            or name in {"wintrust.dll", "ucrtbase.dll"}
            or re.fullmatch(r"(?:msvcp|msvcr|vcruntime|concrt|vccorlib|vcomp)\d.*\.dll", name)):
        continue
    if name.endswith(".dll") and Path(source).resolve().is_relative_to(Path(os.environ["DIRECTOR_OBS_BIN"]).resolve()):
        continue
    if parts[0] == "av" and name.endswith(".pyd"):
        source = str(pyav / dest)
        if not Path(source).is_file():
            raise RuntimeError(f"Missing OBS-linked PyAV extension: {dest}")
    filtered.append((dest, source, kind))
a.binaries = filtered
a.datas = [entry for entry in a.datas
           if Path(entry[0]).parts[0].lower() != "av.libs"
           and "__pycache__" not in Path(entry[0]).parts
           and Path(entry[0]).name != "DELVEWHEEL"
           and Path(entry[0]).suffix.lower() not in {".pyc", ".pyo"}]
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="director-engine", console=True, upx=False)
collection = COLLECT(exe, a.binaries, a.datas, name="engine", upx=False)
