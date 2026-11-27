# HiTV Exporter

A Windows desktop tool for exporting offline movies and TV series cached by the HiTV Android app (`com.hitv.savita`) to your PC over USB (`ADB`).

It operates strictly read-only on the phone (nothing on the device is modified or deleted) and remuxes cached HLS segments losslessly (`ffmpeg -c copy`) into standalone `.mkv` or `.mp4` files with external `.ar.srt` and `.en.srt` subtitle sidecars.

## Features

- Works on both non-rooted and rooted Android devices over USB Debugging.
- Automatically groups episodes by season, recovers retried subtitle/playlist downloads, and resolves interleaved MPEG-TS segment chains using Continuity Counters and PTS timestamps.
- Handles out-of-order concurrent downloads automatically (using Windows built-in speech recognition for English audio and VAD speech-envelope matching for other languages when needed).
- Detects movie/series titles and season numbers from subtitles (or directly from the phone screen), with manual editing supported.
- Exports lossless video/audio `.mkv` or `.mp4` files alongside UTF-8 `.ar.srt` and `.en.srt` files, with optional audio loudness normalization and subtitle synchronization (`ffsubsync`).
- English (LTR) and Arabic (RTL) interface.
- Default export folder is `D:\HiTV_Exports` if a `D:` drive exists, otherwise `Downloads\HiTV_Exports` in your user folder.

## Android USB Debugging Setup

1. On your phone, open **Settings > About phone > Software information** and tap **Build number** 7 times to enable Developer Options.
2. Go to **Settings > Developer options** and enable **USB debugging**.
3. Connect the phone to your PC with a USB data cable.
4. Unlock the phone and tap **Allow** on the USB debugging authorization prompt.

## Running the Portable Release

1. Download and extract `HiTV_Exporter_Portable.zip` to any folder.
2. Double-click `HiTV_Exporter.exe`. All required tools (`adb`, `ffmpeg`, `ffprobe`) are bundled inside the folder, so nothing else needs to be installed.
3. Click **Scan Device** once the phone is detected.
4. Select the movies, seasons, or episodes you want to export, choose your output folder, and click **Export Selected**.

## Running & Building from Source

Requires Windows 10/11 (64-bit) and Python 3.11+.

```powershell
pip install -r requirements.txt
python main.py
```

To run the unit tests:

```powershell
python -m unittest discover -s tests -v
```

To build a self-contained portable `.exe` with PyInstaller, place the following binaries in `tools/` first:

- `tools/adb.exe`, `tools/AdbWinApi.dll`, `tools/AdbWinUsbApi.dll` (Android SDK Platform-Tools)
- `tools/ffmpeg.exe`, `tools/ffprobe.exe` (FFmpeg Windows builds)

Then build and verify:

```powershell
python -m PyInstaller --noconfirm --clean HiTV_Exporter.spec
.\dist\HiTV_Exporter\HiTV_Exporter.exe --self-test
```

## License & Third-Party Tools

See [CREDITS.md](CREDITS.md) for third-party library and binary attributions.
