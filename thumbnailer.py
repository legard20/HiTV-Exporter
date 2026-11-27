from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import tempfile
from typing import List, Optional

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal, Slot

from adb_client import AdbClient, WIN_NO_WINDOW
from models import DeviceInfo, MediaGroup
from paths import resolve_runtime_data_dir


def extract_thumbnail_from_ts(ffmpeg_path: str, ts_path: str, out_jpg: str) -> bool:
    """Extract a crisp 320x180 (16:9) JPEG frame from a single MPEG-TS segment."""
    os.makedirs(os.path.dirname(os.path.abspath(out_jpg)), exist_ok=True)
    vf = "scale=320:180:force_original_aspect_ratio=increase,crop=320:180"
    for seek_s in ("0.8", "0.0"):
        cmd = [
            ffmpeg_path,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            seek_s,
            "-i",
            ts_path,
            "-frames:v",
            "1",
            "-vf",
            vf,
            "-q:v",
            "3",
            out_jpg,
        ]
        res = subprocess.run(cmd, capture_output=True, timeout=20, creationflags=WIN_NO_WINDOW)
        if res.returncode == 0 and os.path.isfile(out_jpg) and os.path.getsize(out_jpg) > 500:
            return True
    return False


class ThumbnailSignals(QObject):
    thumbnail_ready = Signal(str, str)  # (movie_id, local_jpg_path)


class _ThumbJob(QRunnable):
    def __init__(
        self,
        adb: AdbClient,
        ffmpeg_path: str,
        device: DeviceInfo,
        group: MediaGroup,
        cache_dir: str,
        signals: ThumbnailSignals,
        cancel_flag: List[bool],
    ):
        super().__init__()
        self.adb = adb
        self.ffmpeg_path = ffmpeg_path
        self.device = device
        self.group = group
        self.cache_dir = cache_dir
        self.signals = signals
        self.cancel_flag = cancel_flag

    @Slot()
    def run(self) -> None:
        if self.cancel_flag[0]:
            return
        target = self.group.preview_chunk_target()
        if not target or not self.ffmpeg_path or not os.path.isfile(self.ffmpeg_path):
            return

        downloads_root, chunk = target
        digest = hashlib.sha1(f"{self.device.serial}|{downloads_root}|{chunk.rel_path}".encode("utf-8")).hexdigest()[:16]
        out_jpg = os.path.join(self.cache_dir, f"thumb_{self.group.movie_id}_{digest}.jpg")

        if os.path.isfile(out_jpg) and os.path.getsize(out_jpg) > 500:
            self.signals.thumbnail_ready.emit(self.group.movie_id, out_jpg)
            return

        tmp_ts = os.path.join(self.cache_dir, f".tmp_{digest}.ts")
        try:
            data = self.adb.exec_out_bytes(
                self.device.serial,
                f"cat '{downloads_root}/{chunk.rel_path}'",
                as_root=self.device.is_rooted,
                timeout=25,
            )
            if self.cancel_flag[0] or len(data) < 188:
                return
            with open(tmp_ts, "wb") as f:
                f.write(data)
            if extract_thumbnail_from_ts(self.ffmpeg_path, tmp_ts, out_jpg):
                self.signals.thumbnail_ready.emit(self.group.movie_id, out_jpg)
        except Exception:
            pass
        finally:
            if os.path.exists(tmp_ts):
                try:
                    os.remove(tmp_ts)
                except OSError:
                    pass


class ThumbnailManager(QObject):
    """Manages asynchronous 16:9 video frame extraction for MediaGroup cards."""

    thumbnail_ready = Signal(str, str)

    def __init__(self, parent: Optional[QObject] = None):
        super().__init__(parent)
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(2)
        self._signals = ThumbnailSignals()
        self._signals.thumbnail_ready.connect(self.thumbnail_ready)
        self._cancel_flag: List[bool] = [False]
        self.cache_dir = os.path.join(resolve_runtime_data_dir(ensure_exists=True), "thumbs")
        os.makedirs(self.cache_dir, exist_ok=True)

    def cancel_pending(self) -> None:
        self._cancel_flag[0] = True
        self.pool.clear()

    def queue_groups(self, adb: AdbClient, ffmpeg_path: str, device: DeviceInfo, groups: List[MediaGroup]) -> None:
        self.cancel_pending()
        self._cancel_flag = [False]
        for grp in groups:
            job = _ThumbJob(
                adb=adb,
                ffmpeg_path=ffmpeg_path,
                device=device,
                group=grp,
                cache_dir=self.cache_dir,
                signals=self._signals,
                cancel_flag=self._cancel_flag,
            )
            self.pool.start(job)
