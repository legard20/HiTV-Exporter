from __future__ import annotations

import os
import subprocess
import sys

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from app_gui import MainWindow
from i18n import load_app_settings, save_app_settings
from models import ToolPaths
from paths import APP_VERSION, default_export_dir, get_app_base_dir, is_frozen, resolve_runtime_data_dir, resolve_tool_paths
from probe_cache import ProbeCache


def _install_win32_no_window_guard() -> None:
    """
    In a frozen `--windowed` Windows `.exe`, ensure third-party Python libraries (such as
    `ffsubsync` / `auditok`) never flash a black console window when spawning `ffmpeg`.
    """
    if sys.platform != "win32":
        return
    orig_popen = subprocess.Popen

    class _QuietPopen(orig_popen):  # type: ignore[misc, valid-type]
        def __init__(self, *args, **kwargs):
            if "creationflags" not in kwargs or kwargs["creationflags"] == 0:
                kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
            super().__init__(*args, **kwargs)

    subprocess.Popen = _QuietPopen  # type: ignore[assignment]


def main() -> int:
    # In PyInstaller `--windowed` GUI executables, `sys.stdout` / `sys.stderr` are None;
    # redirect them to devnull so `ffsubsync` (`rich` / `tqdm` logging) never raises AttributeError.
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8", errors="replace")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8", errors="replace")

    if is_frozen():
        _install_win32_no_window_guard()
        # Ensure `<exe_dir>/data/` and its portable SQLite cache & settings exist immediately on startup
        resolve_runtime_data_dir(ensure_exists=True)
        ProbeCache()
        prefs = load_app_settings()
        save_app_settings(
            ui_language=str(prefs["ui_language"]),
            container_ext=str(prefs["container_ext"]),
            audio_mode=str(prefs["audio_mode"]),
            auto_sync_subs=bool(prefs["auto_sync_subs"]),
            auto_identify_titles=bool(prefs["auto_identify_titles"]),
        )

    app_dir = get_app_base_dir()
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication(sys.argv)
    app.setApplicationName("HiTV Exporter")
    app.setApplicationVersion(APP_VERSION)
    app.setOrganizationName("HiTVExporter")

    tools: ToolPaths = resolve_tool_paths(app_dir)
    default_out = default_export_dir()

    # Optional `--self-test` flag for automated headless `.exe` verification
    if "--self-test" in sys.argv:
        from exporter import is_ffsubsync_available
        import audio_matcher  # noqa: F401
        import auto_namer  # noqa: F401
        import numpy.fft  # noqa: F401
        import webrtcvad  # noqa: F401
        import auditok  # noqa: F401
        import pysubs2  # noqa: F401

        win = MainWindow(tools=tools, default_output_dir=default_out, enable_device_monitor=False)
        win.move(-3000, -3000)
        win.show()
        app.processEvents()
        win.apply_language("ar", persist=False)
        app.processEvents()
        win.apply_language("en", persist=False)
        app.processEvents()
        ok_tools = all(os.path.isfile(p) for p in (tools.adb, tools.ffmpeg, tools.ffprobe) if p) and bool(
            tools.adb and tools.ffmpeg and tools.ffprobe
        )
        ok_ffs = is_ffsubsync_available()
        win._log(f"Self-test result -> tools_ok={ok_tools}, ffsubsync_ok={ok_ffs}")
        win.close()
        return 0 if (ok_tools and ok_ffs) else 2

    win = MainWindow(tools=tools, default_output_dir=default_out)
    win.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
