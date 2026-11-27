# Third-Party Credits & Licenses

- **PySide6 (Qt for Python)** — Licensed under LGPLv3 (`https://pypi.org/project/PySide6/`). Used for the bilingual RTL/LTR desktop GUI and worker threading.
- **Android Debug Bridge (`adb`)** — Apache License 2.0 (Google Android SDK Platform-Tools). Bundled and invoked in 100% read-only mode.
- **FFmpeg / FFprobe** — LGPLv2.1+ / GPLv2+ (`https://ffmpeg.org/`). Bundled and invoked for 16:9 thumbnail extraction and lossless (`-c copy`) container remuxing.
- **ffsubsync / webrtcvad / auditok / numpy / pysubs2** — MIT / BSD Licenses. Used for optional subtitle synchronization and offline VAD speech-envelope verification.
- **Windows `.NET System.Speech`** — Built into Windows; used with zero model downloads for offline speech-to-subtitle verification on out-of-order concurrent downloads.
