# The Director maintainer handoff

This repository contains the source for the Windows x64 OBS plugin. The [v0.5.1 tag](https://github.com/Dizzguise/The-Director-OBS/tree/v0.5.1) corresponds to the published MSI. The [project README](README.md) has the download, checksum and build prerequisites. The supported host for this release is OBS Studio 33.0.3 with Browser and the separately installed Microsoft Visual C++ v14 x64 runtime. The MSI is unsigned. macOS and Linux are in development and testing.

## Trace a cue through the plugin

| When working on… | Start here |
| --- | --- |
| Taking a scene to Program | [Native OBS dock](The%20Director%20Plugin/src/plugin.cpp) and [Program transitions](The%20Director%20Plugin/src/program-output.hpp). The host sends scene state to the worker and checks a requested switch against OBS. |
| Voice cues or manual override | [Worker and inherited-pipe protocol](The%20Director%20Plugin/engine/worker.py), [controller](director.py) and [cue matching](inline_cues.py). Recheck the selected input and discard queued speech after manual intervention or a route change. |
| Changing audio capture | [OBS source transport](The%20Director%20Plugin/src/source-transport.c), [audio buffers](microphone_audio.py) and [direct Windows capture](native/windows_microphone.cpp). A direct microphone can remain active off scene. |
| Returning from a clip | [Media rules](The%20Director%20Plugin/src/media-rules.hpp). They run in native code with the voice worker stopped. Confirm the clip reached Program and preserve its previous Program scene across a Studio Mode transition. |
| Dock UI and diagnostics | [Browser UI](static/) and [voice diagnostics](voice_diagnostics.py). The worker serves the dock on loopback with a per-session token. Diagnostic logs can include recognized words and scene names. Use synthetic examples in bug reports. |

## Build and verify on Windows

Use Python 3.14.10 x64, the x64 Visual Studio C++ build tools and the supported OBS installation. From the repository root in PowerShell, install the pinned build dependencies and exercise the controller tests.

```powershell
py -3.14 -m venv .build-venv
.\.build-venv\Scripts\python.exe -m pip install -r requirements-build.txt
.\.build-venv\Scripts\python.exe -m pip check
.\.build-venv\Scripts\python.exe -m unittest discover -s tests
```

The [Windows build script](The%20Director%20Plugin/build-windows.ps1) verifies SDK and model downloads, packages the worker and writes the ZIP and MSI under `The Director Plugin/dist/`. Follow the [packaged rehearsal guide](The%20Director%20Plugin/README.md) to build the fixture driver, check the installer layout and run `--workflow voice-media-return`. That rehearsal uses synthetic speech to take a clip to Program and return to the previous shot in portable OBS. Use `--all` for broader coverage of audio routes, manual override and transitions.

For a voice-switch failure, distinguish recognition from the native host accepting the request. One 0.5.1 rehearsal recognized the cue but OBS declined the change. The next two runs passed. If it recurs, record the confirmed Program scene and transition state alongside the recognized cue.

Pushes to `main` run the unit suite. The manually dispatched [Windows installer check](.github/workflows/windows.yml) takes a release SHA-256, downloads that MSI, verifies installation and file permissions, and removes it. Its result applies to the named release artifact. For dependency changes, update the [redistribution inventory](The%20Director%20Plugin/REDISTRIBUTION.md) and [notice sources](The%20Director%20Plugin/packaging/notices/SOURCES.json). First-party code is [GPL-2.0-or-later](LICENSE).
