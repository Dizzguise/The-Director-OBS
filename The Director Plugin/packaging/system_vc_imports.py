"""Use the installed VC runtime for wheels that rename bundled CRT imports."""

import argparse
import hashlib
import json
from pathlib import Path
import re

import pefile


VC_ALIAS = re.compile(
    rb"((?:msvcp|msvcr|vcruntime|concrt|vccorlib|vcomp)\d+(?:_[a-z0-9]+)*)-[0-9a-f]{32}\.dll",
    re.IGNORECASE,
)
IMPORT = pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_IMPORT"]
DELAY_IMPORT = pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_DELAY_IMPORT"]
SECURITY = pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_SECURITY"]
BOUND_IMPORT = pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_BOUND_IMPORT"]


def symbol_key(symbol):
    return symbol.name if symbol.name is not None else symbol.ordinal


def use_system_vc_imports(runtime, system_dir):
    """Return an audit record of runtime import names changed in collected unsigned PEs."""
    fixes = []
    exports = {}
    for path in sorted(runtime.rglob("*")):
        if path.suffix.lower() not in {".dll", ".pyd", ".exe"}:
            continue
        with pefile.PE(str(path), fast_load=True) as pe:
            pe.parse_data_directories(directories=[IMPORT, DELAY_IMPORT])
            if any(VC_ALIAS.fullmatch(row.dll) for row in getattr(pe, "DIRECTORY_ENTRY_DELAY_IMPORT", ())):
                raise ValueError(f"Unexpected delay-imported private VC runtime in {path.name}")
            aliases = [
                (entry, match[1].lower() + b".dll")
                for entry in getattr(pe, "DIRECTORY_ENTRY_IMPORT", ())
                if (match := VC_ALIAS.fullmatch(entry.dll))
            ]
            if not aliases:
                continue
            for directory in (SECURITY, BOUND_IMPORT):
                if pe.OPTIONAL_HEADER.DATA_DIRECTORY[directory].Size:
                    raise ValueError(f"Signed or bound-import PE cannot be changed: {path.name}")
            original = path.read_bytes()
            for entry, canonical in aliases:
                if canonical not in exports:
                    with pefile.PE(str(system_dir / canonical.decode("ascii")), fast_load=True) as library:
                        library.parse_data_directories(directories=[
                            pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_EXPORT"],
                        ])
                        exports[canonical] = {symbol_key(row) for row in library.DIRECTORY_ENTRY_EXPORT.symbols}
                if not {symbol_key(row) for row in entry.imports} <= exports[canonical]:
                    raise ValueError(f"Installed VC runtime cannot satisfy {path.name}")
                offset = pe.get_offset_from_rva(entry.struct.Name)
                size = len(entry.dll) + 1
                if original[offset:offset + size] != entry.dll + b"\0":
                    raise ValueError(f"Import name is outside its expected location in {path.name}")
                if not pe.set_bytes_at_offset(offset, canonical.ljust(size, b"\0")):
                    raise ValueError(f"Cannot update import name in {path.name}")
            if pe.OPTIONAL_HEADER.CheckSum:
                pe.OPTIONAL_HEADER.CheckSum = pe.generate_checksum()
            updated = pe.write()
            path.write_bytes(updated)
            fixes.append({
                "file": path.relative_to(runtime).as_posix(),
                "imports": {
                    entry.dll.decode("ascii"): canonical.decode("ascii")
                    for entry, canonical in aliases
                },
                "original_sha256": hashlib.sha256(original).hexdigest(),
                "installed_sha256": hashlib.sha256(updated).hexdigest(),
            })
    return fixes


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runtime", type=Path)
    parser.add_argument("system_dir", type=Path)
    args = parser.parse_args()
    print(json.dumps(use_system_vc_imports(args.runtime, args.system_dir), indent=2))
