# The Director for OBS Studio

**[Download the Windows x64 installer · 0.5.2](https://github.com/Dizzguise/The-Director-OBS/releases/download/v0.5.2/The-Director-0.5.2-OBS-Windows-x64.msi)** · [SHA-256](https://github.com/Dizzguise/The-Director-OBS/releases/download/v0.5.2/The-Director-0.5.2-OBS-Windows-x64.msi.sha256)

[Maintainer handoff for developers and AI assistants](HANDOFF.md)

> “Jamie, pull that up.”

Think of the Joe Rogan meme, except you’re streaming solo. You’re halfway through a story, both hands on a guitar, and you want viewers to see a close-up. Say “Director, close up” and keep playing.

The Director is a hands-free plugin for OBS Studio. You choose which spoken cues switch to which scenes. You can also have OBS return to your camera when a clip ends. Speech recognition runs on your computer.

**Program** is what viewers see on stream or in a recording. In Studio Mode, **Preview** is the shot you’re preparing. The Director switches Program.

| Platform | Availability |
| --- | --- |
| Windows x64 | Installer for OBS Studio 33.0.3 with its Browser component |
| macOS and Linux | In development and testing |

## Install on Windows

1. Install OBS Studio 33.0.3 in its standard Windows location and install the supported x64 Visual C++ v14 Redistributable. [OBS Studio 33.0.3](https://github.com/obsproject/obs-studio/releases/tag/33.0.3) · [Microsoft runtime](https://aka.ms/vc14/vc_redist.x64.exe)
2. Close OBS, run the MSI, then open **Docks → The Director**. The MSI is unsigned. The release includes a SHA-256 checksum and the source used to build it.
## Make your first voice switch off air

1. With streaming and recording stopped, use two OBS scenes. Put one on Program and choose the other as your test destination.
2. In **Docks > The Director**, click **Start Director**. In **Settings > Listening**, choose **Direct microphone**, select your microphone and the **Input channel** carrying your voice, and leave **Require wake phrase** enabled. Direct capture works even when a scene has no microphone source. To listen through an existing OBS microphone source and follow its mute state, choose **OBS source audio** and select that source.
3. Under **Voice triggers**, click **+ Add**, select **guest** or enter a custom trigger, select your test destination, then click **Save settings**. With the default wake phrase, save `guest` and say “Director, guest.”
4. Open **Check a voice cue**, type “Director, guest” and click **Check phrase** to verify the saved match. For the microphone test, wait for **Audio source** to show **Ready**, click **Enable**, allow a moment of quiet, then say the cue aloud and pause.
5. Watch OBS Program change to your test destination. In **Voice diagnostics**, look for **Program scene confirmed**. Click **Disable** when the rehearsal is over.

Single-word triggers work best with **Require wake phrase** enabled. For a cue within ordinary speech, turn it off and choose a distinctive phrase of two or more words, preferably three or more, such as “our guest tonight.” Save it and test it in the full line you plan to say, along with similar lines that should leave Program where it is.

Once The Director has seen a saved cue’s target in OBS, the cue follows that scene if you rename it. Deleting the scene leaves the cue unavailable until you choose a replacement, even if another scene takes its old name.

### What happens when you save

A new plugin setup starts with no microphone or cues selected. Existing plugin settings stay in place. The plugin no longer imports settings from the standalone launcher.

Changes to cues, timing and confidence take effect on save. Allow a brief pause before speaking again. If you change the microphone or channel while enabled, switching pauses and resumes when the new input delivers clean audio within five seconds. Click **Disable** to cancel the restart. If the input fails, check **Audio source** and click **Enable** once it’s ready. Saving while paused leaves switching paused.

### If a cue leaves Program on the same scene

**Last heard** shows the most recent transcription. **Check a voice cue** checks saved text and mappings. An actual switch is visible in OBS Program and is confirmed in **Voice diagnostics**.

- If **Last heard** stays blank or shows different words, check the selected microphone, input channel and microphone permission. For **OBS source audio**, check the selected source is active and unmuted. Speak clearly, then pause when using a wake phrase.
- If the words look right, open **Voice diagnostics** for the decision. Check that the trigger was saved, the required wake phrase was spoken, and the destination exists in the current collection. Start on a different Program scene, wait out **Manual override** or the trigger cooldown, and try again. Changing scene collections pauses voice switching until you enable it again.
- If a request was sent, watch Program. In Studio Mode the native dock waits for the Program transition to finish. If confirmation times out and switching pauses, check the destination and OBS, then click **Enable** before retrying off air.

## Switch when media ends

Open **Media rules**, select the dedicated **Media scene**, choose **Switch program to**, then **Save and enable**. For a scene with one visible clip, leave **Follow the scene's only visible clip** selected. For several clips, choose the one that should trigger the switch. Put the media scene on Program and let that clip finish. Media rules work with the voice engine stopped. If a short clip ends during the fade into its scene, the rule waits for that scene to reach Program before taking the return shot. After an automatic return, the next voice cue is available without a manual-override delay.

Choose **Return to previous Program scene** to resume the scene that was on Program before the media scene. In Studio Mode, Preview changes do not change the return destination. If no previous Program scene is available in the current collection, Program stays on the media scene.

The native dock shows the remaining time for a single watched clip playing on Program when OBS supplies a duration. Use it to time your first line back on camera.

To roll a clip by voice and return automatically, map “roll the clip” to its media scene and set that scene’s media rule to **Return to previous Program scene**. Enable both rules while off air and say “Director, roll the clip.” Watch OBS take the clip to Program and return to your previous shot when it ends.

## Take a break and return

Choose an existing BRB or intermission scene in **Choose break scene**. The selection belongs to the current OBS scene collection. Check what viewers will see and hear on that scene, including any global microphones in the OBS mixer.

For a keyboard or controller shortcut, bind **The Director: Take break** in **Settings > Hotkeys**. The binding starts empty. During the show, use the shortcut or click **Take break** to stop the voice engine, pause media rules and take the selected scene to Program. To return, choose the next shot in OBS yourself. Restart Director and enable the voice or media cues you want for the next segment. To halt automatic cuts while keeping the current shot, use the voice dock’s **Emergency stop** when the engine is running, or click **Disable media** for a media-only show.

The MSI upgrades earlier installed Director versions. If you previously copied a plugin from a ZIP, remove that manual plugin copy before installation so OBS loads the new dock. Cue settings live in the operator’s OBS configuration.

## How it works

| Component | Responsibility | Source |
| --- | --- | --- |
| C++ / Qt dock | Integrates with OBS scenes, hotkeys, Program transitions and media-ended events. Scene identity lets a saved cue follow a rename. | [Native dock](The%20Director%20Plugin/src/plugin.cpp) |
| Audio transport | Sends samples from the chosen OBS source to the speech worker. The direct microphone path supports cues while that source is off scene. | [OBS audio transport](The%20Director%20Plugin/src/source-transport.c) · [Windows microphone](native/windows_microphone.cpp) |
| Python worker | Runs faster-whisper locally with bundled English models, checks phrase and confidence rules, and requests a scene change. | [Speech worker](The%20Director%20Plugin/engine/worker.py) · [Cue matching](inline_cues.py) |
| Operator controls | Show the requested and confirmed scene. Media rules also work while the voice engine is stopped. | [Media rules](The%20Director%20Plugin/src/media-rules.hpp) · [Program transitions](The%20Director%20Plugin/src/program-output.hpp) |

The native code handles media returns against OBS events. A short clip that ends during a fade waits until its scene reaches Program before returning. The dock keeps the previous Program scene separately from Studio Mode Preview.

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
