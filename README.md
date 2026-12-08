# The Director for OBS Studio

**[Download the Windows x64 installer · 0.5.1](https://github.com/Dizzguise/The-Director-OBS/releases/download/v0.5.1/The-Director-0.5.1-OBS-Windows-x64.msi)** · [SHA-256](https://github.com/Dizzguise/The-Director-OBS/releases/download/v0.5.1/The-Director-0.5.1-OBS-Windows-x64.msi.sha256)

[Maintainer handoff for developers and AI assistants](HANDOFF.md)

A real-time voice-driven software control system, developed for live production environments. The Director explores how natural-language instructions can operate complex applications without interrupting the user’s primary activity. Implemented within OBS Studio, it demonstrates the practical integration of intelligent systems, application interfaces and real-time workflows.

| Platform | Availability |
| --- | --- |
| Windows x64 | Installer for OBS Studio 33.0.3 with its Browser component |
| macOS and Linux | In development and testing |

## How it works

| Component | Responsibility | Source |
| --- | --- | --- |
| C++ / Qt dock | Integrates with OBS scenes, hotkeys, Program transitions and media-ended events. Scene identity lets a saved cue follow a rename. | [Native dock](The%20Director%20Plugin/src/plugin.cpp) |
| Audio transport | Sends samples from the chosen OBS source to the speech worker. The direct microphone path supports cues while that source is off scene. | [OBS audio transport](The%20Director%20Plugin/src/source-transport.c) · [Windows microphone](native/windows_microphone.cpp) |
| Python worker | Runs faster-whisper locally with bundled English models, checks phrase and confidence rules, and requests a scene change. | [Speech worker](The%20Director%20Plugin/engine/worker.py) · [Cue matching](inline_cues.py) |
| Operator controls | Show the requested and confirmed scene. Media rules also work while the voice engine is stopped. | [Media rules](The%20Director%20Plugin/src/media-rules.hpp) · [Program transitions](The%20Director%20Plugin/src/program-output.hpp) |

The native code handles media returns against OBS events. A short clip that ends during a fade waits until its scene reaches Program before returning. The dock keeps the previous Program scene separately from Studio Mode Preview.

## Run a first cue

1. Install OBS Studio 33.0.3 in its standard Windows location and install the supported x64 Visual C++ v14 Redistributable. [OBS Studio 33.0.3](https://github.com/obsproject/obs-studio/releases/tag/33.0.3) · [Microsoft runtime](https://aka.ms/vc14/vc_redist.x64.exe)
2. Close OBS, run the MSI, then open **Docks → The Director**. The MSI is unsigned. The release includes a SHA-256 checksum and the source used to build it.
3. Choose **Start Director**. Select the microphone or named OBS audio source that carries the operator’s voice. Assign a phrase to an existing scene under **Voice triggers**.
4. Rehearse off air before enabling switching. In Studio Mode, the dock follows the transition to Program. Manual scene changes pause voice switching. **Take break** pauses automation and takes the operator’s chosen intermission scene.

The MSI upgrades earlier installed Director versions. If you previously copied a plugin from a ZIP, remove that manual plugin copy before installation so OBS loads the new dock. Cue settings live in the operator’s OBS configuration.

## Build and test

Use Windows x64, the Visual Studio x64 C++ build tools, Python 3.14.10 x64 and OBS Studio 33.0.3. Run these commands from the checkout root in PowerShell.

```powershell
py -3.14 -m venv .build-venv
.\.build-venv\Scripts\python.exe -m pip install -r requirements-build.txt
.\.build-venv\Scripts\python.exe -m unittest discover -s tests
& '.\The Director Plugin\build-windows.ps1'
```

The build verifies the SDK downloads and model weights, builds the speech engine against OBS’s media libraries, and produces an MSI and dependency inventory. The Windows integration harness exercises scene transitions with synthetic audio and media in an isolated OBS instance.

## License

The first-party source in this repository is licensed under GPL-2.0-or-later. Third-party libraries and models retain their upstream terms. The installer includes their notices. [License](LICENSE) · [Third-party notices](The%20Director%20Plugin/packaging/notices)
