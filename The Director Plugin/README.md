# Windows build and verification

From the checkout root, follow the build commands in the [project README](../README.md). The build checks the version of the installed OBS executable, verifies downloaded SDK archives, compiles the native dock and audio adapter, and packages the speech worker and models. Release files are written under `The Director Plugin/dist`.

The MSI targets the standard Windows x64 installation of OBS Studio 33.0.3. It uses the application’s plugin and data directories under Program Files. The operator’s cue mappings and diagnostics are kept separately in their OBS profile.

## Exercise the operator workflow

Build the Windows fixture driver after building the package. These commands run from the checkout root.

```powershell
& '.\The Director Plugin\tests\build-driver.ps1'
.\.build-venv\Scripts\python.exe '.\The Director Plugin\tests\installer.py'
.\.build-venv\Scripts\python.exe '.\The Director Plugin\tests\rehearse.py' --workflow voice-media-return
```

The workflow uses a temporary portable OBS copy, synthetic speech and a short video. It checks that a spoken cue takes a clip to Program and that the clip returns to the previous shot. The `--all` option also exercises manual override, direct microphone input, source audio, Studio Mode transitions and renamed scenes.
