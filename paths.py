from __future__ import annotations

import os
import shutil
import sys
import tempfile
from typing import List, Optional

from models import ToolPaths

APP_VERSION = "1.1.0"



def is_frozen() -> bool:
    """Return True when running inside a PyInstaller frozen executable."""
    return bool(getattr(sys, "frozen", False))


def get_bundle_dir() -> str:
    """
    Return the read-only bundle directory:
      - Frozen `.exe`: `sys._MEIPASS` (where PyInstaller unpacks bundled binaries & assets)
      - Source `.py`:  directory containing `paths.py`
    """
    if is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass and os.path.isdir(meipass):
            return os.path.abspath(meipass)
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def get_app_base_dir() -> str:
    """
    Return the outer application folder:
      - Frozen `.exe`: folder containing `HiTV_Exporter.exe`
      - Source `.py`:  project directory
    """
    if is_frozen():
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def default_export_dir(drive_exists_fn=os.path.isdir, home_dir: Optional[str] = None) -> str:
    """
    Return a safe, portable default output folder for any Windows PC:
      - `D:\\HiTV_Exports` if drive `D:\\` exists
      - `<UserHome>\\Downloads\\HiTV_Exports` otherwise
    """
    if drive_exists_fn("D:\\"):
        return r"D:\HiTV_Exports"
    base_home = home_dir if home_dir is not None else os.path.expanduser("~")
    return os.path.join(base_home, "Downloads", "HiTV_Exports")


def resolve_runtime_data_dir(
    frozen: Optional[bool] = None,
    exe_path: Optional[str] = None,
    ensure_exists: bool = True,
) -> str:
    """
    Return the writable runtime data directory:
      - Frozen `.exe`: `<exe_dir>/data/` (portable self-contained cache, settings, logs, thumbs)
      - Source `.py`:  `%LOCALAPPDATA%/HiTV_Exporter/` (keeps source repository clean)
    """
    use_frozen = is_frozen() if frozen is None else bool(frozen)
    if use_frozen:
        base_exe = exe_path or sys.executable
        data_dir = os.path.join(os.path.dirname(os.path.abspath(base_exe)), "data")
    else:
        local_app = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
        data_dir = os.path.join(local_app, "HiTV_Exporter")

    if ensure_exists:
        os.makedirs(data_dir, exist_ok=True)
    return data_dir


def get_asset_path(rel_path: str) -> str:
    """Resolve a bundled read-only asset (e.g. `assets/hitv_exporter.ico`) safely in both modes."""
    cand_bundle = os.path.join(get_bundle_dir(), rel_path)
    if os.path.exists(cand_bundle):
        return cand_bundle
    return os.path.join(get_app_base_dir(), rel_path)


def _find_first_existing(candidates: List[str]) -> str:
    for path in candidates:
        if path and os.path.isfile(path):
            return os.path.abspath(path)
    return ""


def resolve_tool_paths(
    app_dir: Optional[str] = None,
    frozen: Optional[bool] = None,
    meipass_dir: Optional[str] = None,
    exe_path: Optional[str] = None,
) -> ToolPaths:
    """
    Resolve portable/bundled `adb.exe`, `ffmpeg.exe`, and `ffprobe.exe` paths.
    When frozen, prioritizes bundled binaries inside `sys._MEIPASS` (and `<exe_dir>/tools`)
    before falling back to system PATH.
    """
    use_frozen = is_frozen() if frozen is None else bool(frozen)
    bundle_root = meipass_dir or (get_bundle_dir() if use_frozen else (app_dir or get_app_base_dir()))
    outer_root = (
        os.path.dirname(os.path.abspath(exe_path or sys.executable))
        if use_frozen
        else (app_dir or get_app_base_dir())
    )

    adb_candidates = [
        os.path.join(bundle_root, "tools", "adb.exe"),
        os.path.join(bundle_root, "adb.exe"),
        os.path.join(outer_root, "tools", "adb.exe"),
        os.path.join(outer_root, "adb.exe"),
        shutil.which("adb") or "",
        os.path.expandvars(r"%LOCALAPPDATA%\Android\Sdk\platform-tools\adb.exe"),
        r"C:\platform-tools\adb.exe",
    ]
    adb_path = _find_first_existing(adb_candidates)

    ffmpeg_candidates = [
        os.path.join(bundle_root, "tools", "ffmpeg.exe"),
        os.path.join(bundle_root, "ffmpeg.exe"),
        os.path.join(outer_root, "tools", "ffmpeg.exe"),
        os.path.join(outer_root, "ffmpeg.exe"),
        shutil.which("ffmpeg") or "",
        r"C:\ffmpeg\bin\ffmpeg.exe",
    ]
    ffmpeg_path = _find_first_existing(ffmpeg_candidates)

    ffprobe_candidates = [
        os.path.join(bundle_root, "tools", "ffprobe.exe"),
        os.path.join(bundle_root, "ffprobe.exe"),
        os.path.join(os.path.dirname(ffmpeg_path), "ffprobe.exe") if ffmpeg_path else "",
        os.path.join(outer_root, "tools", "ffprobe.exe"),
        shutil.which("ffprobe") or "",
        r"C:\ffmpeg\bin\ffprobe.exe",
    ]
    ffprobe_path = _find_first_existing(ffprobe_candidates)

    return ToolPaths(adb=adb_path, ffmpeg=ffmpeg_path, ffprobe=ffprobe_path)
