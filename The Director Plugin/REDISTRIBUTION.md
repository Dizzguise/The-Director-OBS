# Distribution and dependencies

This Windows edition targets OBS Studio 33.0.3 x64. The installer includes the native dock, its local Python speech worker, and two English speech models. OBS supplies Qt, OBS Browser, libobs and the FFmpeg libraries used by the PyAV bindings. The Microsoft Visual C++ v14 x64 Redistributable is installed separately. [Microsoft runtime](https://aka.ms/vc14/vc_redist.x64.exe)

The first-party source is available under GPL-2.0-or-later. The release tag provides the corresponding project source and build scripts. The license grant applies to the first-party code in this edition. [License](../LICENSE)

| Component | Packaging |
| --- | --- |
| Whisper small.en and tiny.en | The build fetches pinned CTranslate2 model revisions, verifies every model file by SHA-256, and includes OpenAI’s MIT license and both model cards. |
| Speech runtime | CPython, faster-whisper, CTranslate2, NumPy, ONNX Runtime and the PyAV bindings carry their upstream license notices. PyAV uses the installed OBS media libraries. |
| Native components | The package includes the Intel OpenMP runtime and its vendor notices. CUDA and cuDNN loader libraries are excluded from this CPU build. |
| Build tools | Visual Studio, WiX, the SDK archives and PyInstaller are build inputs. |

The installed `inventory.json` records packaged Python versions, required OBS media libraries and native file hashes. Third-party notices accompany the installed files and individual model revisions. [Notice sources](packaging/notices/SOURCES.json)
