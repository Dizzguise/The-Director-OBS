"""Verify the Windows Installer package's layout and payload without registering a product."""
import argparse
import ctypes as ct
from ctypes import wintypes as w
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
from zipfile import ZipFile
import xml.etree.ElementTree as ET
from rehearse import PrivateProcess, api

plugin = Path(__file__).resolve().parents[1]
version = json.loads((plugin / "manifest.json").read_text())["version"]
msi = plugin / f"dist/The-Director-{version}-OBS-Windows-x64.msi"
archive = plugin / "dist/The-Director-Plugin-OBS-33.0.3-Windows-x64.zip"
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--administrative", action="store_true", help="Also exercise Windows Installer's administrative-image mode")
opts = parser.parse_args()
with tempfile.TemporaryDirectory(prefix="Director MSI image ") as tmp, ZipFile(archive) as package:
    root = Path(tmp)
    if opts.administrative:
        log = root / "extract.log"
        exe = Path(os.environ["SystemRoot"]) / "System32/msiexec.exe"
        # MSI's command line requires quoting the value after the equals sign.
        proc = PrivateProcess(exe, f'"{exe}" /a "{msi}" TARGETDIR="{root}" /qn /norestart /l*v "{log}"')
        try:
            if proc.wait(proc.proc.process, 120000) != 0:
                raise RuntimeError("Timed out extracting the MSI administrative image")
            code = w.DWORD()
            api(ct.windll.kernel32, "GetExitCodeProcess", w.BOOL, w.HANDLE, ct.POINTER(w.DWORD))(proc.proc.process, ct.byref(code))
            if code.value:
                raise RuntimeError(f"Windows Installer returned {code.value} for the administrative image")
        finally:
            proc.finish()
        (module,) = root.rglob("the-director.dll")
        assert module.parent.parts[-3:] == ("obs-studio", "obs-plugins", "64bit"), module
        data = module.parents[2] / "data/obs-plugins/the-director"
        actual = {"the-director.dll": module}
        actual.update({"data/" + p.relative_to(data).as_posix(): p for p in data.rglob("*") if p.is_file()})
    else:
        dark = plugin / "build/33.0.3/wix-tools/dark.exe"
        subprocess.run([dark, "-nologo", "-x", root, "-o", root / "product.wxs", msi], check=True)
        xml = ET.parse(root / "product.wxs")
        ns = "{http://schemas.microsoft.com/wix/2006/wi}"
        product = xml.find(ns + "Product")
        assert product.get("Version") == version
        upgrade = product.find(ns + "MajorUpgrade")
        assert upgrade is not None or product.find(ns + "Upgrade") is not None
        directory = product.find(f".//{ns}Directory[@Id='ProgramFiles64Folder']")
        assert directory is not None
        obs_root = directory.find(f"{ns}Directory[@Name='obs-studio']")
        assert obs_root is not None
        binary = obs_root.find(f"{ns}Directory[@Name='obs-plugins']/{ns}Directory[@Name='64bit']")
        data = obs_root.find(f"{ns}Directory[@Name='data']/{ns}Directory[@Name='obs-plugins']/{ns}Directory[@Name='the-director']")
        assert binary is not None and data is not None
        actual = {}
        def visit(node, prefix):
            for f in node.findall(f"{ns}Component/{ns}File"):
                actual[(prefix / f.get("Name")).as_posix()] = root / "File" / f.get("Id")
            for child in node.findall(ns + "Directory"):
                visit(child, prefix / child.get("Name"))
        visit(binary, Path())
        visit(data, Path("data"))
        assert len(actual) == len(product.findall(f".//{ns}File"))
    for member in package.infolist():
        if member.is_dir():
            continue
        relative = member.filename.replace("\\", "/").removeprefix("the-director/")
        path = actual.pop(relative)
        with package.open(member) as packed, path.open("rb") as extracted:
            assert hashlib.file_digest(packed, "sha256").digest() == hashlib.file_digest(extracted, "sha256").digest(), relative
    assert not actual, actual.keys()
print(f"MSI {version}: verified OBS directory layout and byte identity of the complete ZIP payload.")
