# Fenn Audio Share

Share audio playing on a Windows PC with additional speakers or headphones. The Windows default playback device stays native and is excluded from the extra-output list to avoid doubling its sound.

## Requirements

- Fenn 0.6.2 or newer on Windows x64
- An internet connection the first time Fenn installs the Python dependencies listed in `plugin.toml`

The FlexAudio 0.8.2 Windows x64 runtime is included under `vendor/`. Fenn installs PyAudioWPatch and NumPy into the plugin's isolated dependency folder.

## Install on another computer

1. Install and open Fenn once.
2. Copy this plugin folder to `%APPDATA%\Fenn\plugins\audio-share`. Make sure `plugin.toml` is directly inside that folder.
3. Let Fenn load the plugin and install its declared dependencies.
4. Open Audio Share, select the additional playback devices, and enable **Share audio**.

## Use

- Audio Share captures system audio while excluding its own process, then sends it to each enabled output.
- The current Windows default output is omitted from the additional-device list. Other outputs remain selectable.
- Delay accepts 0–10,000 ms. Enter applies immediately; leaving the field idle applies the value after a short pause.
- **Sync** resets the delay of enabled outputs to 0 ms and restarts their streams without changing their switches.
- Device discovery checks for changes every 2 seconds. Streams are restarted only when the detected device list or Windows default changes.
- The taskbar popup scrolls when its contents exceed the available space.

The `vendor/flexaudio-0.8.2.dist-info/licenses/` directory contains FlexAudio's license and third-party notices for the bundled runtime.
