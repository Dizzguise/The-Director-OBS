"""Build an x64 Windows Installer package from the same tested folder as the ZIP."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import uuid
import xml.etree.ElementTree as ET

FAMILY = uuid.UUID("379f6809-8fdb-46b5-b8be-f122ddadcb23")
SERVICING_REVISION = "secure-windows-install-1"
SCHEMA = "http://schemas.microsoft.com/wix/2006/wi"


def key(prefix, path):
    return prefix + hashlib.sha256(path.as_posix().casefold().encode()).hexdigest()[:32]


def add_directory(parent, ident, name=None):
    return ET.SubElement(parent, "Directory", Id=ident, **({"Name": name} if name else {}))


def build(stage, work, wix, vc_minimum):
    manifest = json.loads((stage / "data/manifest.json").read_text("utf-8"))
    version = manifest["version"]
    work.mkdir(exist_ok=True)
    root = ET.Element("Wix", xmlns=SCHEMA)
    product = ET.SubElement(root, "Product", Id=str(uuid.uuid5(FAMILY, f"{version}/{SERVICING_REVISION}")), Name="The Director for OBS Studio", Language="1033",
                            Version=version, Manufacturer="Dizzguise", UpgradeCode=str(FAMILY))
    ET.SubElement(product, "Package", InstallerVersion="500", Compressed="yes", InstallScope="perMachine", Platform="x64")
    ET.SubElement(product, "MajorUpgrade", Schedule="afterInstallInitialize", AllowSameVersionUpgrades="yes",
                  DowngradeErrorMessage="A newer version of The Director is already installed.")
    ET.SubElement(product, "MediaTemplate", EmbedCab="yes", CompressionLevel="mszip")
    ET.SubElement(product, "Property", Id="MSIRESTARTMANAGERCONTROL", Value="Disable")
    installed = ET.SubElement(product, "Property", Id="VC14_X64_INSTALLED")
    ET.SubElement(installed, "RegistrySearch", Id="Vc14X64Registered", Root="HKLM",
                  Key=r"SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\x64",
                  Name="Installed", Type="raw", Win64="yes")
    version_search = ET.SubElement(product, "Property", Id="VC14_X64_RUNTIME")
    system64 = ET.SubElement(version_search, "DirectorySearch", Id="Vc14System64", Path="[System64Folder]", Depth="0")
    ET.SubElement(system64, "FileSearch", Id="Vc14X64Library", Name="vcruntime140.dll", MinVersion=vc_minimum)
    ET.SubElement(
        product, "Condition",
        Message=f"Install the Microsoft Visual C++ v14 x64 Redistributable ({vc_minimum} or later) before installing The Director.",
    ).text = 'Installed OR (VC14_X64_INSTALLED = "#1" AND VC14_X64_RUNTIME)'
    feature = ET.SubElement(product, "Feature", Id="Plugin", Title="The Director", Level="1")
    directory = add_directory(product, "TARGETDIR", "SourceDir")
    program_files = add_directory(directory, "ProgramFiles64Folder")
    obs_root = add_directory(program_files, "OBSRoot", "obs-studio")
    plugin_bin = add_directory(add_directory(obs_root, "OBSBinaryPlugins", "obs-plugins"), "OBSBinaryPluginsX64", "64bit")
    plugin_data = add_directory(
        add_directory(add_directory(obs_root, "OBSData", "data"), "OBSDataPlugins", "obs-plugins"),
        "OBSDirectorData", "the-director",
    )
    dirs = {Path("."): plugin_bin, Path("data"): plugin_data}
    for path in sorted(stage.rglob("*")):
        rel = path.relative_to(stage)
        if rel == Path("data"):
            continue
        if rel != Path("the-director.dll") and rel.parts[0] != "data":
            raise ValueError(f"Unexpected file outside the Director data tree: {rel}")
        parent = dirs[rel.parent]
        if path.is_dir():
            dirs[rel] = ET.SubElement(parent, "Directory", Id=key("D", rel), Name=path.name)
        else:
            ident = key("C", rel)
            component_guid = uuid.uuid5(FAMILY, "program-files/" + rel.as_posix().casefold())
            component = ET.SubElement(parent, "Component", Id=ident, Guid=str(component_guid), Win64="yes")
            ET.SubElement(component, "File", Id=key("F", rel), KeyPath="yes", Source=str(path), Name=path.name)
            ET.SubElement(feature, "ComponentRef", Id=ident)
    src, obj = work / "director.wxs", work / "director.wixobj"
    ET.ElementTree(root).write(src, encoding="utf-8", xml_declaration=True)
    out = stage.parent / f"The-Director-{version}-OBS-Windows-x64.msi"
    subprocess.run([wix / "candle.exe", "-nologo", "-arch", "x64", "-out", obj, src], check=True)
    subprocess.run([wix / "light.exe", "-nologo", "-spdb", "-out", work / out.name, obj], check=True)
    (work / out.name).replace(out)
    print(out)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    for arg in ("stage", "work", "wix"):
        p.add_argument(arg, type=Path)
    p.add_argument("vc_minimum")
    a = p.parse_args()
    build(a.stage.resolve(), a.work.resolve(), a.wix.resolve(), a.vc_minimum)
