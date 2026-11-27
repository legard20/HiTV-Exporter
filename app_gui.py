from __future__ import annotations

from datetime import datetime
import os
import subprocess
import sys
import time
from typing import Dict, List, Optional, Tuple

from PySide6.QtCore import Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QFont,
    QIcon,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from adb_client import AdbClient
from auto_namer import AutoTitleWorker
from diagnostics import export_diagnostics_zip
from exporter import ExportWorker, is_ffsubsync_available, sync_exported_file_subtitles
from i18n import load_app_settings, save_app_settings, tr
from models import (
    DeviceInfo,
    EpisodeItem,
    MediaGroup,
    ToolPaths,
    format_bytes,
    format_duration,
)
from nonroot_scanner import (
    NonRootScanner,
    match_screen_titles_to_groups,
    parse_hitv_ui_xml,
)
from paths import default_export_dir, get_asset_path, is_frozen, resolve_runtime_data_dir
from probe_cache import ProbeCache
from root_scanner import RootScanner
from season_identifier import (
    identify_season_from_subtitles,
    read_series_subtitles_for_identification,
)
from thumbnailer import ThumbnailManager


def build_explorer_reveal_args(path: str) -> Tuple[str, List[str]]:
    """
    Normalize any path to strict OS backslashes (`os.path.normpath(os.path.abspath(...))`)
    and pass `"/select,"` and `norm_path` as separate arguments so Windows Explorer
    ALWAYS highlights the exact file instead of falling back to Documents.
    Returns (normalized_path, command_argv).
    """
    raw = (path or "").strip()
    if not raw:
        return "", []
    norm = os.path.normpath(os.path.abspath(raw))
    if sys.platform == "win32":
        norm = norm.replace("/", "\\")
        return norm, ["explorer.exe", "/select,", norm]
    return norm, []


def reveal_in_explorer(path: str) -> None:
    """Open Windows Explorer directly to the exported folder and highlight the exact file."""
    norm, argv = build_explorer_reveal_args(path)
    if not norm:
        return
    if sys.platform == "win32":
        if os.path.isfile(norm):
            try:
                subprocess.Popen(argv)
                return
            except Exception:
                parent_dir = os.path.dirname(norm)
                if parent_dir and os.path.isdir(parent_dir):
                    os.startfile(parent_dir)
                return
        if os.path.isdir(norm):
            os.startfile(norm)
            return
        parent_dir = os.path.dirname(norm)
        if parent_dir and os.path.isdir(parent_dir):
            os.startfile(parent_dir)
            return
        return
    folder = os.path.dirname(norm) if os.path.isfile(norm) else norm
    if folder and os.path.exists(folder):
        QDesktopServices.openUrl(QUrl.fromLocalFile(folder))


DARK_STYLESHEET = """
QMainWindow, QDialog {
    background-color: #0B1120;
    color: #F8FAFC;
    font-family: 'Segoe UI', sans-serif;
    font-size: 13px;
}
QWidget {
    color: #F8FAFC;
    font-family: 'Segoe UI', sans-serif;
}
QFrame#TopBar {
    background-color: #0F172A;
    border-bottom: 1px solid #1E293B;
}
QFrame#FilterBar {
    background-color: #0D1526;
    border-bottom: 1px solid #1E293B;
}
QFrame#BottomBar {
    background-color: #0F172A;
    border-top: 1px solid #1E293B;
}
QFrame#LogDrawer {
    background-color: #090E1A;
    border-top: 1px solid #1E293B;
}
QFrame#EmptyStateCard {
    background-color: #111A2E;
    border: 1px dashed #334155;
    border-radius: 16px;
}
QFrame#MediaCard {
    background-color: #151F32;
    border: 1px solid #26334D;
    border-radius: 12px;
}
QFrame#MediaCard[selected="true"] {
    background-color: #162238;
    border: 1px solid #3B82F6;
}
QFrame#EpisodeDrawer {
    background-color: #0D1526;
    border-top: 1px solid #1E293B;
    border-bottom-left-radius: 11px;
    border-bottom-right-radius: 11px;
}
QFrame#EpisodeRow {
    background-color: #111B2E;
    border: 1px solid #1E293B;
    border-radius: 8px;
}
QFrame#EpisodeRow:hover {
    border: 1px solid #334155;
    background-color: #152238;
}
QScrollArea {
    background-color: #0B1120;
    border: none;
}
QScrollArea > QWidget > QWidget {
    background-color: #0B1120;
}
QScrollBar:vertical {
    background: #0B1120;
    width: 10px;
    margin: 2px;
}
QScrollBar::handle:vertical {
    background: #334155;
    min-height: 28px;
    border-radius: 4px;
}
QScrollBar::handle:vertical:hover {
    background: #475569;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
}
QLineEdit {
    background-color: #0B1120;
    border: 1px solid #334155;
    border-radius: 7px;
    padding: 6px 10px;
    color: #F8FAFC;
    selection-background-color: #3B82F6;
}
QLineEdit:focus {
    border: 1px solid #3B82F6;
}
QLineEdit#CardTitleEdit {
    background-color: transparent;
    border: 1px solid transparent;
    border-radius: 6px;
    padding: 3px 6px;
    font-size: 15px;
    font-weight: 600;
    color: #F8FAFC;
}
QLineEdit#CardTitleEdit:hover {
    background-color: #0F172A;
    border: 1px solid #334155;
}
QLineEdit#CardTitleEdit:focus {
    background-color: #0B1120;
    border: 1px solid #3B82F6;
}
QLineEdit#CardTitleEdit[nonroot="true"] {
    background-color: #0F172A;
    border: 1px dashed #3B82F6;
}
QPushButton {
    background-color: #1E293B;
    border: 1px solid #334155;
    border-radius: 7px;
    padding: 6px 13px;
    color: #E2E8F0;
    font-weight: 600;
}
QPushButton:hover {
    background-color: #283548;
    border-color: #475569;
}
QPushButton:pressed {
    background-color: #0F172A;
}
QPushButton:disabled {
    background-color: #141C2B;
    border-color: #1E293B;
    color: #475569;
}
QPushButton#PrimaryScanBtn {
    background-color: #2563EB;
    border: 1px solid #3B82F6;
    color: #FFFFFF;
    padding: 7px 16px;
}
QPushButton#PrimaryScanBtn:hover {
    background-color: #1D4ED8;
}
QPushButton#PrimaryScanBtn:disabled {
    background-color: #1E3A8A;
    color: #93C5FD;
}
QPushButton#ExportBtn {
    background-color: #059669;
    border: 1px solid #10B981;
    color: #FFFFFF;
    padding: 9px 22px;
    font-size: 13px;
    font-weight: 700;
    border-radius: 8px;
}
QPushButton#ExportBtn:hover {
    background-color: #047857;
}
QPushButton#ExportBtn:disabled {
    background-color: #064E3B;
    border-color: #065F46;
    color: #6EE7B7;
}
QPushButton#CancelBtn {
    background-color: #DC2626;
    border: 1px solid #EF4444;
    color: #FFFFFF;
    padding: 9px 20px;
    font-size: 13px;
    font-weight: 700;
    border-radius: 8px;
}
QPushButton#CancelBtn:hover {
    background-color: #B91C1C;
}
QPushButton#SegLeft {
    border-top-right-radius: 0px;
    border-bottom-right-radius: 0px;
    padding: 5px 9px;
    font-size: 12px;
}
QPushButton#SegRight {
    border-top-left-radius: 0px;
    border-bottom-left-radius: 0px;
    border-left: none;
    padding: 5px 9px;
    font-size: 12px;
}
QPushButton#TopCompactBtn {
    padding: 5px 10px;
    font-size: 12px;
}
QPushButton#ToggleChip {
    padding: 5px 11px;
    font-size: 12px;
    background-color: #1E293B;
    border: 1px solid #334155;
    color: #CBD5E1;
}
QPushButton#ToggleChip:checked {
    background-color: #0F766E;
    border-color: #14B8A6;
    color: #FFFFFF;
}
QPushButton#OpenExportedBtn {
    background-color: #065F46;
    border: 1px solid #10B981;
    color: #ECFDF5;
    padding: 6px 12px;
    font-size: 12px;
    font-weight: 700;
}
QPushButton#OpenExportedBtn:hover {
    background-color: #047857;
}
QPushButton#SubAttachedBtn {
    background-color: #1E3A8A;
    border: 1px solid #3B82F6;
    color: #DBEAFE;
    padding: 3px 9px;
    font-size: 11px;
}
QPushButton#CompactCardBtn {
    padding: 3px 9px;
    font-size: 11px;
}
QPushButton#SegLeft:checked, QPushButton#SegRight:checked {
    background-color: #2563EB;
    border-color: #3B82F6;
    color: #FFFFFF;
}
QPushButton#IconBtn {
    padding: 4px 0px;
    font-size: 15px;
}
QPushButton#SmallLogBtn {
    padding: 2px 10px;
    font-size: 11px;
}
QComboBox {
    background-color: #151F32;
    border: 1px solid #334155;
    border-radius: 7px;
    padding: 4px 10px;
    color: #F8FAFC;
    font-weight: 600;
}
QComboBox:hover {
    border-color: #3B82F6;
}
QComboBox::drop-down {
    border: none;
    width: 22px;
}
QComboBox QAbstractItemView {
    background-color: #0F172A;
    border: 1px solid #334155;
    color: #F8FAFC;
    selection-background-color: #2563EB;
}
QCheckBox {
    spacing: 8px;
}
QCheckBox::indicator {
    width: 18px;
    height: 18px;
    border-radius: 5px;
    border: 1.5px solid #475569;
    background-color: #0F172A;
}
QCheckBox::indicator:hover {
    border-color: #3B82F6;
}
QCheckBox::indicator:checked {
    background-color: #2563EB;
    border-color: #3B82F6;
}
QCheckBox::indicator:indeterminate {
    background-color: #1D4ED8;
    border-color: #60A5FA;
}
QProgressBar {
    background-color: #1E293B;
    border: 1px solid #334155;
    border-radius: 6px;
    height: 12px;
    text-align: center;
    font-size: 10px;
    color: #F8FAFC;
}
QProgressBar::chunk {
    background-color: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #2563EB, stop:1 #10B981);
    border-radius: 5px;
}
QPlainTextEdit {
    background-color: #070B14;
    border: 1px solid #1E293B;
    border-radius: 8px;
    color: #CBD5E1;
    font-family: 'Consolas', 'Cascadia Mono', monospace;
    font-size: 12px;
    padding: 8px;
}
"""


def make_app_icon() -> QIcon:
    pix = QPixmap(64, 64)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing)
    grad = QLinearGradient(0, 0, 64, 64)
    grad.setColorAt(0.0, QColor("#2563EB"))
    grad.setColorAt(1.0, QColor("#10B981"))
    path = QPainterPath()
    path.addRoundedRect(4, 4, 56, 56, 14, 14)
    p.fillPath(path, grad)

    p.setPen(Qt.NoPen)
    p.setBrush(QColor("#FFFFFF"))
    tri = QPainterPath()
    tri.moveTo(25, 20)
    tri.lineTo(25, 44)
    tri.lineTo(45, 32)
    tri.closeSubpath()
    p.fillPath(tri, QColor("#FFFFFF"))
    p.end()
    return QIcon(pix)


def render_thumbnail_pixmap(
    source_jpg: Optional[str],
    badge_text: str,
    width: int = 176,
    height: int = 99,
) -> QPixmap:
    """Render a rounded 16:9 thumbnail card with fallback dark artwork and duration/count overlay badge."""
    out = QPixmap(width, height)
    out.fill(Qt.transparent)

    p = QPainter(out)
    p.setRenderHint(QPainter.Antialiasing)
    p.setRenderHint(QPainter.SmoothPixmapTransform)

    clip = QPainterPath()
    clip.addRoundedRect(0, 0, width, height, 8, 8)
    p.setClipPath(clip)

    loaded = False
    if source_jpg and os.path.isfile(source_jpg):
        src = QPixmap(source_jpg)
        if not src.isNull():
            scaled = src.scaled(width, height, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
            sx = max(0, (scaled.width() - width) // 2)
            sy = max(0, (scaled.height() - height) // 2)
            p.drawPixmap(0, 0, scaled, sx, sy, width, height)
            loaded = True

    if not loaded:
        grad = QLinearGradient(0, 0, width, height)
        grad.setColorAt(0.0, QColor("#0F172A"))
        grad.setColorAt(0.5, QColor("#1E293B"))
        grad.setColorAt(1.0, QColor("#0F2942"))
        p.fillRect(0, 0, width, height, grad)

        # Subtle center play circle
        cx, cy = width // 2, height // 2
        p.setPen(QPen(QColor("#334155"), 1.5))
        p.setBrush(QColor(15, 23, 42, 190))
        p.drawEllipse(cx - 18, cy - 18, 36, 36)

        tri = QPainterPath()
        tri.moveTo(cx - 5, cy - 8)
        tri.lineTo(cx - 5, cy + 8)
        tri.lineTo(cx + 9, cy)
        tri.closeSubpath()
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#60A5FA"))
        p.drawPath(tri)

    # Border stroke
    p.setClipping(False)
    p.setPen(QPen(QColor("#334155"), 1.0))
    p.setBrush(Qt.NoBrush)
    p.drawRoundedRect(0, 0, width - 1, height - 1, 8, 8)

    # Bottom-right pill badge
    if badge_text:
        font = QFont("Segoe UI", 8, QFont.Bold)
        p.setFont(font)
        fm = p.fontMetrics()
        tw = fm.horizontalAdvance(badge_text) + 12
        th = 18
        bx = width - tw - 6
        by = height - th - 6
        bpath = QPainterPath()
        bpath.addRoundedRect(bx, by, tw, th, 4, 4)
        p.fillPath(bpath, QColor(9, 14, 26, 215))
        p.setPen(QColor("#E2E8F0"))
        p.drawText(bx, by, tw, th, Qt.AlignCenter, badge_text)

    p.end()
    return out


def make_pill(text: str, fg: str, bg: str, border: str) -> QLabel:
    lbl = QLabel(text)
    lbl.setStyleSheet(
        f"background-color: {bg}; color: {fg}; border: 1px solid {border}; "
        f"border-radius: 5px; padding: 2px 8px; font-size: 11px; font-weight: 600;"
    )
    return lbl


class ScanWorker(QThread):
    """Background QThread running device detection and either RootScanner or NonRootScanner."""

    status_changed = Signal(str)
    scan_completed = Signal(object, object)  # (DeviceInfo, List[MediaGroup])
    scan_failed = Signal(str)

    def __init__(self, adb: AdbClient, serial: Optional[str] = None, parent=None):
        super().__init__(parent)
        self.adb = adb
        self.serial = serial
        self._cancelled = False

    def request_cancel(self) -> None:
        self._cancelled = True

    def run(self) -> None:
        try:
            self.status_changed.emit("Detecting Android device & checking root access...")
            dev = self.adb.inspect_device(self.serial)
            if not dev.hitv_roots:
                self.scan_completed.emit(dev, [])
                return

            if dev.is_rooted:
                self.status_changed.emit(f"Root granted on {dev.model}. Running exact SQLite DB scan...")
                scanner = RootScanner(self.adb)
            else:
                self.status_changed.emit(f"Non-root mode on {dev.model}. Running fast 2-stage scan...")
                scanner = NonRootScanner(self.adb)

            groups = scanner.scan(
                dev,
                progress_cb=self.status_changed.emit,
                cancel_check=lambda: self._cancelled,
            )
            self.scan_completed.emit(dev, groups)
        except Exception as exc:
            self.scan_failed.emit(str(exc))


class DeviceMonitorWorker(QThread):
    """
    Lightweight background ADB device poller (`adb devices -l`).
    Inspects newly selected online devices off the main thread so the UI never freezes.
    """

    poll_finished = Signal(object, object)  # (List[(serial, state, model_hint)], Optional[DeviceInfo])

    def __init__(
        self,
        adb: AdbClient,
        preferred_serial: Optional[str] = None,
        known_device: Optional[DeviceInfo] = None,
        skip_deep_inspect: bool = False,
        parent=None,
    ):
        super().__init__(parent)
        self.adb = adb
        self.preferred_serial = preferred_serial
        self.known_device = known_device
        self.skip_deep_inspect = skip_deep_inspect

    def run(self) -> None:
        try:
            devs = self.adb.list_devices()
        except Exception:
            self.poll_finished.emit([], None)
            return

        online = [d for d in devs if d[1] == "device"]
        if not online:
            self.poll_finished.emit(devs, None)
            return

        target_serial = self.preferred_serial
        if not target_serial or all(d[0] != target_serial for d in online):
            target_serial = online[0][0]

        if self.known_device and self.known_device.serial == target_serial:
            self.poll_finished.emit(devs, self.known_device)
            return

        if self.skip_deep_inspect:
            self.poll_finished.emit(devs, None)
            return

        try:
            info = self.adb.inspect_device(target_serial)
            self.poll_finished.emit(devs, info)
        except Exception:
            self.poll_finished.emit(devs, None)


class DiagnosticsWorker(QThread):
    """Background QThread generating a sanitized diagnostics .zip bundle."""

    diagnostics_ready = Signal(str)
    diagnostics_failed = Signal(str)

    def __init__(
        self,
        zip_path: str,
        app_logs: str,
        adb: Optional[AdbClient],
        device: Optional[DeviceInfo],
        parent=None,
    ):
        super().__init__(parent)
        self.zip_path = zip_path
        self.app_logs = app_logs
        self.adb = adb
        self.device = device

    def run(self) -> None:
        try:
            out = export_diagnostics_zip(
                zip_path=self.zip_path,
                app_logs=self.app_logs,
                adb=self.adb,
                device=self.device,
            )
            self.diagnostics_ready.emit(out)
        except Exception as exc:
            self.diagnostics_failed.emit(str(exc))


class FetchTitlesConsentDialog(QDialog):
    """Explicit opt-in consent dialog before reading visible text on HiTV's Downloads screen."""

    def __init__(self, lang: str = "en", parent=None):
        super().__init__(parent)
        self.choice: Optional[str] = None
        self.setLayoutDirection(Qt.RightToLeft if lang == "ar" else Qt.LeftToRight)
        self.setWindowTitle(tr("fetch_dlg_title", lang))
        self.setFixedWidth(560)
        self.setStyleSheet(DARK_STYLESHEET)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(12)

        hdr = QLabel(tr("fetch_dlg_hdr", lang))
        hdr.setStyleSheet("font-size: 15px; font-weight: 700; color: #F8FAFC;")
        lay.addWidget(hdr)

        desc = QLabel(tr("fetch_dlg_desc", lang))
        desc.setWordWrap(True)
        desc.setStyleSheet("color: #CBD5E1; font-size: 12.5px; line-height: 1.45;")
        lay.addWidget(desc)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)

        btn_open = QPushButton(tr("fetch_btn_open_read", lang))
        btn_open.setObjectName("PrimaryScanBtn")
        btn_open.clicked.connect(lambda: self._pick("open_and_read"))
        btn_row.addWidget(btn_open)

        btn_now = QPushButton(tr("fetch_btn_read_now", lang))
        btn_now.clicked.connect(lambda: self._pick("read_now"))
        btn_row.addWidget(btn_now)

        btn_cancel = QPushButton(tr("btn_cancel", lang))
        btn_cancel.clicked.connect(self.reject)
        btn_row.addWidget(btn_cancel)

        lay.addLayout(btn_row)

    def _pick(self, mode: str) -> None:
        self.choice = mode
        self.accept()


class FetchTitlesWorker(QThread):
    """Background worker reading visible HiTV UI XML on explicit user request and persisting titles."""

    titles_fetched = Signal(object, int)  # (Dict[movie_id, real_title], total_visible_items)
    fetch_failed = Signal(str)

    def __init__(
        self,
        adb: AdbClient,
        device: DeviceInfo,
        groups: List[MediaGroup],
        open_first: bool = False,
        parent=None,
    ):
        super().__init__(parent)
        self.adb = adb
        self.device = device
        self.groups = groups
        self.open_first = open_first

    def run(self) -> None:
        try:
            if self.open_first:
                self.adb.open_hitv_app(self.device.serial, pkg=self.device.hitv_pkg)
                time.sleep(2.4)
            xml_text = self.adb.dump_ui_hierarchy_xml(self.device.serial, as_root=self.device.is_rooted)
            screen_items = parse_hitv_ui_xml(xml_text)
            matched = match_screen_titles_to_groups(screen_items, self.groups)
            if matched:
                ProbeCache().save_titles(self.device.serial, matched)
            self.titles_fetched.emit(matched, len(screen_items))
        except Exception as exc:
            self.fetch_failed.emit(str(exc))


class IdentifySeasonWorker(QThread):
    """Background worker pulling series subtitles (read-only) and matching Season/Episodes via Jikan + TVMaze."""

    season_identified = Signal(str, object)  # (movie_id, result_dict)
    identify_failed = Signal(str)

    def __init__(
        self,
        adb: AdbClient,
        device: DeviceInfo,
        group: MediaGroup,
        show_query: str,
        parent=None,
    ):
        super().__init__(parent)
        self.adb = adb
        self.device = device
        self.group = group
        self.show_query = show_query

    def run(self) -> None:
        try:
            ep_sub_data = read_series_subtitles_for_identification(self.adb, self.device, self.group)
            result = identify_season_from_subtitles(self.show_query, ep_sub_data)
            if result.get("show_name"):
                s_num = int(result.get("season_number") or 0)
                ProbeCache().save_titles(
                    self.device.serial,
                    {self.group.movie_id: result["show_name"]},
                    seasons=({self.group.movie_id: s_num} if s_num > 0 else None),
                )
            self.season_identified.emit(self.group.movie_id, result)
        except Exception as exc:
            self.identify_failed.emit(str(exc))


class SyncSubsWorker(QThread):
    """Background QThread running isolated on-disk ffsubsync + lossless remux on exported .mkv/.mp4 files."""

    progress_updated = Signal(int, str)  # (pct, label)
    log_message = Signal(str)
    file_synced = Signal(str, bool, str)  # (path, ok, message)
    sync_finished = Signal(int, int)      # (ok_count, total_count)

    def __init__(
        self,
        ffmpeg_path: str,
        ffprobe_path: str,
        file_paths: List[str],
        lang: str = "en",
        parent=None,
    ):
        super().__init__(parent)
        self.ffmpeg_path = ffmpeg_path
        self.ffprobe_path = ffprobe_path
        self.file_paths = [os.path.normpath(p) for p in file_paths if p and os.path.isfile(p)]
        self.lang = lang
        self._cancelled = False

    def request_cancel(self) -> None:
        self._cancelled = True

    def run(self) -> None:
        total = len(self.file_paths)
        if total == 0:
            self.sync_finished.emit(0, 0)
            return
        ok_cnt = 0
        for idx, path in enumerate(self.file_paths, 1):
            if self._cancelled:
                break
            bname = os.path.basename(path)
            pct = int(round(((idx - 1) / total) * 100))
            self.progress_updated.emit(pct, tr("sync_subs_running", self.lang, i=idx, n=total, name=bname))
            self.log_message.emit(f"[Sync {idx}/{total}] {bname}...")
            try:
                _cnt, msg = sync_exported_file_subtitles(
                    ffmpeg_path=self.ffmpeg_path,
                    ffprobe_path=self.ffprobe_path,
                    media_path=path,
                    on_log=self.log_message.emit,
                )
                ok_cnt += 1
                self.log_message.emit(f"[Sync {idx}/{total}] {bname} -> OK ({msg})")
                self.file_synced.emit(path, True, msg)
            except Exception as exc:
                self.log_message.emit(f"[Sync {idx}/{total}] {bname} -> FAILED: {exc}")
                self.file_synced.emit(path, False, str(exc))
            self.progress_updated.emit(int(round((idx / total) * 100)), tr("sync_subs_running", self.lang, i=idx, n=total, name=bname))
        self.sync_finished.emit(ok_cnt, total)


class SettingsDialog(QDialog):
    """Unified Settings dialog housing Language, Format, Audio Mode, Auto-Sync, Auto-Namer, Tool Paths & Diagnostics."""

    def __init__(
        self,
        lang: str,
        container_ext: str,
        audio_mode: str,
        auto_sync_subs: bool,
        ffsubsync_ok: bool,
        tools: ToolPaths,
        diagnostics_cb,
        auto_identify_titles: bool = True,
        sync_local_files_cb=None,
        parent=None,
    ):
        super().__init__(parent)
        self.setLayoutDirection(Qt.RightToLeft if lang == "ar" else Qt.LeftToRight)
        self.setWindowTitle(tr("settings_title", lang))
        self.resize(660, 540)
        self.setStyleSheet(DARK_STYLESHEET)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(14)

        # 1. Language & Export Preferences
        grp_gen = QGroupBox(tr("settings_grp_general", lang))
        grp_gen.setStyleSheet(
            "QGroupBox { border: 1px solid #26334D; border-radius: 10px; margin-top: 10px; "
            "padding: 14px 14px 10px 14px; font-weight: 700; color: #93C5FD; } "
            "QGroupBox::title { subcontrol-origin: margin; padding: 0 6px; }"
        )
        form = QFormLayout(grp_gen)
        form.setSpacing(10)

        self.cmb_lang = QComboBox()
        self.cmb_lang.addItem("English (LTR)", "en")
        self.cmb_lang.addItem("العربية (RTL)", "ar")
        self.cmb_lang.setCurrentIndex(1 if lang == "ar" else 0)
        form.addRow(tr("settings_lbl_lang", lang), self.cmb_lang)

        self.cmb_format = QComboBox()
        self.cmb_format.addItem(".MKV (Matroska)", "mkv")
        self.cmb_format.addItem(".MP4 (Universal)", "mp4")
        self.cmb_format.setCurrentIndex(1 if container_ext == "mp4" else 0)
        form.addRow(tr("settings_lbl_format", lang), self.cmb_format)

        self.cmb_audio = QComboBox()
        self.cmb_audio.addItem(tr("btn_audio_copy", lang), "copy")
        self.cmb_audio.addItem(tr("btn_audio_enhanced", lang), "enhanced")
        self.cmb_audio.setCurrentIndex(1 if audio_mode == "enhanced" else 0)
        self.cmb_audio.setToolTip(
            f"{tr('tip_audio_copy', lang)}\n{tr('tip_audio_enhanced', lang)}"
        )
        form.addRow(tr("settings_lbl_audio", lang), self.cmb_audio)

        self.chk_auto_sync = QCheckBox(tr("btn_auto_sync", lang))
        self.chk_auto_sync.setChecked(bool(auto_sync_subs and ffsubsync_ok))
        self.chk_auto_sync.setEnabled(ffsubsync_ok)
        self.chk_auto_sync.setToolTip(
            tr("tip_auto_sync" if ffsubsync_ok else "tip_auto_sync_missing", lang)
        )
        form.addRow(tr("settings_lbl_subs", lang), self.chk_auto_sync)

        self.chk_auto_identify = QCheckBox(tr("chk_auto_identify_titles", lang))
        self.chk_auto_identify.setChecked(bool(auto_identify_titles))
        self.chk_auto_identify.setToolTip(tr("tip_auto_identify_titles", lang))
        form.addRow("", self.chk_auto_identify)

        self.lbl_auto_identify_desc = QLabel(tr("desc_auto_identify_titles", lang))
        self.lbl_auto_identify_desc.setWordWrap(True)
        self.lbl_auto_identify_desc.setStyleSheet("color: #94A3B8; font-size: 11px; padding-left: 22px;")
        form.addRow("", self.lbl_auto_identify_desc)
        lay.addWidget(grp_gen)

        # 2. Tool Paths (ADB & FFmpeg)
        grp_tools = QGroupBox(tr("settings_grp_tools", lang))
        grp_tools.setStyleSheet(grp_gen.styleSheet())
        t_lay = QVBoxLayout(grp_tools)
        t_lay.setSpacing(8)

        adb_row = QHBoxLayout()
        adb_row.addWidget(QLabel("adb.exe:"))
        self.ed_adb = QLineEdit(tools.adb)
        self.ed_adb.setLayoutDirection(Qt.LeftToRight)
        b_adb = QPushButton(tr("btn_browse", lang))
        b_adb.clicked.connect(
            lambda: self.ed_adb.setText(
                os.path.normpath(
                    QFileDialog.getOpenFileName(self, "Locate adb.exe", self.ed_adb.text(), "Executable (*.exe)")[0]
                )
                if QFileDialog else self.ed_adb.text()
            )
            if False else self._browse_exe(self.ed_adb, "adb.exe")
        )
        adb_row.addWidget(self.ed_adb, 1)
        adb_row.addWidget(b_adb)
        t_lay.addLayout(adb_row)

        ff_row = QHBoxLayout()
        ff_row.addWidget(QLabel("ffmpeg.exe:"))
        self.ed_ff = QLineEdit(tools.ffmpeg)
        self.ed_ff.setLayoutDirection(Qt.LeftToRight)
        b_ff = QPushButton(tr("btn_browse", lang))
        b_ff.clicked.connect(lambda: self._browse_exe(self.ed_ff, "ffmpeg.exe"))
        ff_row.addWidget(self.ed_ff, 1)
        ff_row.addWidget(b_ff)
        t_lay.addLayout(ff_row)
        lay.addWidget(grp_tools)

        # 3. Diagnostics & Offline Subtitle Sync
        grp_diag = QGroupBox(tr("settings_grp_diag", lang))
        grp_diag.setStyleSheet(grp_gen.styleSheet())
        d_lay = QHBoxLayout(grp_diag)
        btn_diag = QPushButton(tr("btn_diagnostics", lang))
        btn_diag.setToolTip(tr("tip_diagnostics", lang))
        btn_diag.clicked.connect(diagnostics_cb)
        d_lay.addWidget(btn_diag)
        if sync_local_files_cb is not None:
            btn_sync_local = QPushButton(tr("btn_sync_local_file", lang))
            btn_sync_local.setToolTip(tr("tip_sync_local_file", lang))
            btn_sync_local.setEnabled(ffsubsync_ok)
            btn_sync_local.clicked.connect(lambda: (self.accept(), sync_local_files_cb()))
            d_lay.addWidget(btn_sync_local)
        d_lay.addStretch(1)
        lay.addWidget(grp_diag)

        lay.addStretch(1)
        btns = QHBoxLayout()
        btns.addStretch(1)
        btn_cancel = QPushButton(tr("btn_cancel", lang))
        btn_cancel.clicked.connect(self.reject)
        btn_save = QPushButton(tr("btn_save", lang))
        btn_save.setObjectName("PrimaryScanBtn")
        btn_save.clicked.connect(self.accept)
        btns.addWidget(btn_cancel)
        btns.addWidget(btn_save)
        lay.addLayout(btns)

    def _browse_exe(self, line_edit: QLineEdit, exe_name: str) -> None:
        chosen, _ = QFileDialog.getOpenFileName(
            self, f"Locate {exe_name}", line_edit.text(), "Executable (*.exe)"
        )
        if chosen:
            line_edit.setText(os.path.normpath(chosen))

    def values(self) -> Dict[str, object]:
        return {
            "ui_language": str(self.cmb_lang.currentData() or "en"),
            "container_ext": str(self.cmb_format.currentData() or "mkv"),
            "audio_mode": str(self.cmb_audio.currentData() or "copy"),
            "auto_sync_subs": bool(self.chk_auto_sync.isChecked()),
            "auto_identify_titles": bool(self.chk_auto_identify.isChecked()),
            "adb_path": self.ed_adb.text().strip(),
            "ffmpeg_path": self.ed_ff.text().strip(),
        }


class SubPreviewWorker(QThread):
    """Background worker fetching first N lines of Arabic and English subtitles over ADB."""

    preview_ready = Signal(str, str, str)  # (title, ar_text, en_text)
    preview_failed = Signal(str)

    def __init__(self, adb: AdbClient, device: DeviceInfo, group: MediaGroup, parent=None):
        super().__init__(parent)
        self.adb = adb
        self.device = device
        self.group = group

    def run(self) -> None:
        try:
            ep: Optional[EpisodeItem] = None
            for cand in self.group.episodes:
                if cand.subtitles:
                    ep = cand
                    break
            if ep is None:
                self.preview_ready.emit(self.group.title, "(No Arabic subtitle file found)", "(No English subtitle file found)")
                return

            snippets: Dict[str, str] = {"ar": "(No Arabic subtitle track)", "en": "(No English subtitle track)"}
            for lg in ("ar", "en"):
                tr = ep.subtitles.get(lg)
                if not tr:
                    continue
                raw = self.adb.exec_out_bytes(
                    self.device.serial,
                    f"head -c 2400 '{tr.remote_path}'",
                    as_root=self.device.is_rooted,
                    timeout=12,
                )
                txt = raw.decode("utf-8-sig", errors="replace").replace("\r\n", "\n").strip()
                lines = [ln for ln in txt.splitlines() if ln.strip()][:18]
                snippets[lg] = "\n".join(lines) if lines else "(Empty subtitle file)"

            self.preview_ready.emit(self.group.title, snippets["ar"], snippets["en"])
        except Exception as exc:
            self.preview_failed.emit(str(exc))


class SubtitlePreviewDialog(QDialog):
    """Side-by-side Arabic (RTL) & English (LTR) subtitle preview modal for quick show identification."""

    def __init__(self, title: str, ar_text: str, en_text: str, lang: str = "en", parent=None):
        super().__init__(parent)
        self.setLayoutDirection(Qt.RightToLeft if lang == "ar" else Qt.LeftToRight)
        self.setWindowTitle(tr("sub_prev_title", lang, title=title))
        self.resize(780, 420)
        self.setStyleSheet(DARK_STYLESHEET)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)

        hdr = QLabel(tr("sub_prev_title", lang, title=title))
        hdr.setStyleSheet("font-size: 16px; font-weight: 700; color: #F8FAFC;")
        layout.addWidget(hdr)

        sub_hdr = QLabel(tr("sub_prev_desc", lang))
        sub_hdr.setStyleSheet("color: #94A3B8; font-size: 12px;")
        layout.addWidget(sub_hdr)

        splitter = QSplitter(Qt.Horizontal)

        # Arabic pane (RTL aligned)
        ar_box = QWidget()
        ar_lay = QVBoxLayout(ar_box)
        ar_lay.setContentsMargins(0, 0, 6, 0)
        ar_lbl = make_pill(tr("sub_prev_ar", lang), "#34D399", "#064E3B", "#059669")
        ar_edit = QPlainTextEdit()
        ar_edit.setReadOnly(True)
        doc_opt = ar_edit.document().defaultTextOption()
        doc_opt.setAlignment(Qt.AlignRight)
        doc_opt.setTextDirection(Qt.RightToLeft)
        ar_edit.document().setDefaultTextOption(doc_opt)
        ar_edit.setPlainText(ar_text)
        ar_lay.addWidget(ar_lbl)
        ar_lay.addWidget(ar_edit, 1)

        # English pane (LTR aligned)
        en_box = QWidget()
        en_lay = QVBoxLayout(en_box)
        en_lay.setContentsMargins(6, 0, 0, 0)
        en_lbl = make_pill(tr("sub_prev_en", lang), "#38BDF8", "#0C4A6E", "#0284C7")
        en_edit = QPlainTextEdit()
        en_edit.setReadOnly(True)
        en_edit.setPlainText(en_text)
        en_lay.addWidget(en_lbl)
        en_lay.addWidget(en_edit, 1)

        splitter.addWidget(ar_box)
        splitter.addWidget(en_box)
        splitter.setSizes([390, 390])
        layout.addWidget(splitter, 1)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        close_btn = QPushButton(tr("btn_close", lang))
        close_btn.clicked.connect(self.accept)
        btn_row.addWidget(close_btn)
        layout.addLayout(btn_row)


class MediaCardWidget(QFrame):
    """Sleek expandable card representing a single Movie or multi-episode TV Series."""

    selection_changed = Signal()
    preview_subs_requested = Signal(object)     # MediaGroup
    identify_season_requested = Signal(object)  # MediaGroup
    open_file_requested = Signal(str)           # exported_file_path
    sync_subs_requested = Signal(object)        # List[str] exported file paths

    def __init__(self, group: MediaGroup, lang: str = "en", parent=None):
        super().__init__(parent)
        self.group = group
        self.lang = lang
        self.setObjectName("MediaCard")
        self._expanded = False
        self._updating_checks = False
        # Tuple: (row_frame, chk, code_lbl, name_lbl, sz_lbl, st_b, btn_sub, btn_open, btn_sync, ep)
        self._ep_rows: List[Tuple[QFrame, QCheckBox, QLabel, QLabel, QLabel, QLabel, QPushButton, QPushButton, QPushButton, EpisodeItem]] = []
        self.hint_lbl: Optional[QLabel] = None
        self.pill_season: Optional[QLabel] = None
        self.btn_identify: Optional[QPushButton] = None
        self.btn_expand: Optional[QPushButton] = None
        self.btn_series_sync: Optional[QPushButton] = None
        self.btn_movie_sub: Optional[QPushButton] = None
        self.btn_movie_open: Optional[QPushButton] = None
        self.btn_movie_sync: Optional[QPushButton] = None

        self._build_ui()
        self._sync_parent_check_from_episodes()
        self.apply_language(lang)

    def _badge_overlay_text(self) -> str:
        if self.group.is_series:
            return f"{len(self.group.episodes)} EPS"
        return format_duration(self.group.total_duration_sec)

    @staticmethod
    def _apply_status_pill_style(
        lbl: QLabel,
        st: str,
        matched: int = 0,
        total: int = 0,
        lang: str = "en",
    ) -> None:
        if st == "Ready":
            lbl.setText(tr("status_ready", lang))
            fg, bg, bd = "#34D399", "#064E3B", "#059669"
        elif st == "Fast":
            lbl.setText(tr("status_fast", lang))
            fg, bg, bd = "#2DD4BF", "#134E4A", "#0D9488"
        elif st == "Protected":
            lbl.setText(tr("status_protected", lang))
            fg, bg, bd = "#F87171", "#450A0A", "#DC2626"
        elif st == "Ghost":
            lbl.setText(tr("status_queued", lang))
            fg, bg, bd = "#94A3B8", "#1E293B", "#334155"
        else:
            lbl.setText(
                tr("status_downloading", lang, m=matched, t=total)
                if total > 0
                else tr("status_downloading_plain", lang)
            )
            fg, bg, bd = "#FBBF24", "#451A03", "#D97706"
        lbl.setStyleSheet(
            f"background-color: {bg}; color: {fg}; border: 1px solid {bd}; "
            f"border-radius: 5px; padding: 2px 8px; font-size: 11px; font-weight: 600;"
        )

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        top_widget = QWidget()
        top_lay = QHBoxLayout(top_widget)
        top_lay.setContentsMargins(16, 14, 16, 14)
        top_lay.setSpacing(16)

        self.chk_group = QCheckBox()
        self.chk_group.setTristate(self.group.is_series)
        if self.group.overall_status in ("Protected", "Ghost"):
            self.chk_group.setEnabled(False)
        self.chk_group.clicked.connect(self._on_group_checkbox_clicked)
        top_lay.addWidget(self.chk_group, 0, Qt.AlignVCenter)

        self.thumb_lbl = QLabel()
        self.thumb_lbl.setFixedSize(176, 99)
        self.thumb_lbl.setPixmap(render_thumbnail_pixmap(self.group.thumbnail_path, self._badge_overlay_text()))
        top_lay.addWidget(self.thumb_lbl, 0, Qt.AlignVCenter)

        info_col = QVBoxLayout()
        info_col.setContentsMargins(0, 1, 0, 1)
        info_col.setSpacing(6)

        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        self.title_edit = QLineEdit(self.group.title)
        self.title_edit.setObjectName("CardTitleEdit")
        self.title_edit.setProperty("nonroot", "true" if self.group.is_nonroot_heuristic else "false")
        self.title_edit.textChanged.connect(self._on_title_edited)
        title_row.addWidget(self.title_edit, 1)

        if self.group.raw_title and self.group.raw_title != self.group.title and not self.group.is_nonroot_heuristic:
            orig_lbl = QLabel(f"({self.group.raw_title})")
            orig_lbl.setStyleSheet("color: #64748B; font-size: 12px;")
            title_row.addWidget(orig_lbl, 0)

        info_col.addLayout(title_row)

        pills_row = QHBoxLayout()
        pills_row.setSpacing(7)

        if self.group.is_series:
            self.pill_kind = make_pill(
                tr("series_pill", self.lang, n=len(self.group.episodes)),
                "#C084FC", "#2E1065", "#6B21A8",
            )
            pills_row.addWidget(self.pill_kind)

            # Prominent Season X / الموسم X badge (shown when identified or known from DB)
            self.pill_season = make_pill(
                tr("season_badge", self.lang, n=self.group.season_number),
                "#FDE68A", "#451A03", "#D97706",
            )
            show_season_b = bool(self.group.season_verified or (not self.group.is_nonroot_heuristic and self.group.season_number > 0))
            self.pill_season.setVisible(show_season_b)
            pills_row.addWidget(self.pill_season)
        else:
            self.pill_kind = make_pill(tr("movie_pill", self.lang), "#818CF8", "#1E1B4B", "#3730A3")
            pills_row.addWidget(self.pill_kind)

        self.pill_size = make_pill(format_bytes(self.group.total_size_bytes), "#E2E8F0", "#1E293B", "#334155")
        pills_row.addWidget(self.pill_size)

        pills_row.addWidget(
            make_pill(format_duration(self.group.total_duration_sec), "#94A3B8", "#0F172A", "#1E293B")
        )

        if self.group.download_date:
            pills_row.addWidget(
                make_pill(self.group.download_date, "#94A3B8", "#0F172A", "#1E293B")
            )

        langs = self.group.available_langs
        subs_txt = f"SUBS: {' · '.join(langs)}" if langs else "NO SUBS"
        pills_row.addWidget(
            make_pill(subs_txt, "#38BDF8" if langs else "#64748B", "#082F49" if langs else "#0F172A", "#0369A1" if langs else "#1E293B")
        )

        self.pill_status = QLabel()
        self._apply_status_pill_style(self.pill_status, self.group.overall_status, lang=self.lang)
        pills_row.addWidget(self.pill_status)

        pills_row.addStretch(1)
        info_col.addLayout(pills_row)

        if self.group.subtitle_hint:
            self.hint_lbl = QLabel()
            self.hint_lbl.setStyleSheet("color: #93C5FD; font-size: 12px; padding-left: 2px;")
            self.hint_lbl.setWordWrap(True)
            self.hint_lbl.setToolTip(self.group.subtitle_hint)
            info_col.addWidget(self.hint_lbl)

        # Card action row: Preview Subs, (+ Sub & 📂 Open for Movies), (Identify Season & Episodes (N) for Series)
        ctrl_row = QHBoxLayout()
        ctrl_row.setSpacing(8)

        self.btn_preview = QPushButton()
        self.btn_preview.setFixedHeight(28)
        self.btn_preview.setEnabled(bool(self.group.available_langs))
        self.btn_preview.clicked.connect(lambda: self.preview_subs_requested.emit(self.group))
        ctrl_row.addWidget(self.btn_preview)

        if self.group.is_series:
            self.btn_identify = QPushButton()
            self.btn_identify.setFixedHeight(28)
            self.btn_identify.clicked.connect(lambda: self.identify_season_requested.emit(self.group))
            ctrl_row.addWidget(self.btn_identify)

            self.btn_expand = QPushButton()
            self.btn_expand.setFixedHeight(28)
            self.btn_expand.clicked.connect(self.toggle_expanded)
            ctrl_row.addWidget(self.btn_expand)

            self.btn_series_sync = QPushButton()
            self.btn_series_sync.setFixedHeight(28)
            self.btn_series_sync.setVisible(any(bool(e.exported_path and os.path.isfile(e.exported_path)) for e in self.group.episodes))
            self.btn_series_sync.clicked.connect(
                lambda: self.sync_subs_requested.emit(
                    [e.exported_path for e in self.group.episodes if e.exported_path and os.path.isfile(e.exported_path)]
                )
            )
            ctrl_row.addWidget(self.btn_series_sync)
        elif self.group.episodes:
            mv_ep = self.group.episodes[0]
            self.btn_movie_sub = QPushButton()
            self.btn_movie_sub.setFixedHeight(28)
            self.btn_movie_sub.clicked.connect(lambda _c=False, ep=mv_ep: self._attach_external_sub(ep, self.btn_movie_sub))
            ctrl_row.addWidget(self.btn_movie_sub)
            self._update_ext_sub_button(self.btn_movie_sub, mv_ep)

            self.btn_movie_open = QPushButton()
            self.btn_movie_open.setObjectName("OpenExportedBtn")
            self.btn_movie_open.setFixedHeight(28)
            has_mv = bool(mv_ep.exported_path and os.path.isfile(mv_ep.exported_path))
            self.btn_movie_open.setVisible(has_mv)
            self.btn_movie_open.clicked.connect(lambda _c=False, ep=mv_ep: self.open_file_requested.emit(ep.exported_path))
            ctrl_row.addWidget(self.btn_movie_open)

            self.btn_movie_sync = QPushButton()
            self.btn_movie_sync.setObjectName("CompactCardBtn")
            self.btn_movie_sync.setFixedHeight(28)
            self.btn_movie_sync.setVisible(has_mv)
            self.btn_movie_sync.clicked.connect(lambda _c=False, ep=mv_ep: self.sync_subs_requested.emit([ep.exported_path]))
            ctrl_row.addWidget(self.btn_movie_sync)

        ctrl_row.addStretch(1)
        info_col.addLayout(ctrl_row)

        top_lay.addLayout(info_col, 1)
        outer.addWidget(top_widget)

        # Expandable Episode Drawer for Series
        if self.group.is_series:
            self.drawer = QFrame()
            self.drawer.setObjectName("EpisodeDrawer")
            self.drawer.setVisible(False)
            d_lay = QVBoxLayout(self.drawer)
            d_lay.setContentsMargins(20, 12, 20, 14)
            d_lay.setSpacing(6)

            for ep in self.group.episodes:
                row_f = QFrame()
                row_f.setObjectName("EpisodeRow")
                rlay = QHBoxLayout(row_f)
                rlay.setContentsMargins(12, 7, 12, 7)
                rlay.setSpacing(10)

                echk = QCheckBox()
                playable = ep.status not in ("Protected", "Ghost")
                echk.setChecked(ep.selected and playable)
                echk.setEnabled(playable)
                echk.toggled.connect(lambda checked, item=ep: self._on_episode_toggled(item, checked))
                rlay.addWidget(echk)

                code_lbl = QLabel()
                code_lbl.setStyleSheet(
                    "font-family: 'Consolas', monospace; font-weight: 700; color: #60A5FA; min-width: 62px;"
                )
                rlay.addWidget(code_lbl)

                name_lbl = QLabel(self._format_episode_label(ep))
                name_lbl.setStyleSheet("color: #E2E8F0;")
                if ep.opening_snippet:
                    name_lbl.setToolTip(ep.opening_snippet)
                rlay.addWidget(name_lbl, 1)

                dur_lbl = QLabel(format_duration(ep.duration_sec))
                dur_lbl.setStyleSheet("color: #94A3B8; font-family: 'Consolas', monospace;")
                rlay.addWidget(dur_lbl)

                sz_lbl = QLabel(format_bytes(ep.size_bytes))
                sz_lbl.setStyleSheet("color: #CBD5E1; font-family: 'Consolas', monospace; min-width: 70px; qproperty-alignment: 'AlignRight | AlignVCenter';")
                rlay.addWidget(sz_lbl)

                ep_langs = "/".join(k.upper() for k in ("ar", "en") if k in ep.subtitles) or "—"
                sub_b = make_pill(ep_langs, "#38BDF8", "#082F49", "#0369A1")
                rlay.addWidget(sub_b)

                btn_sub = QPushButton()
                btn_sub.setObjectName("CompactCardBtn")
                btn_sub.setFixedHeight(24)
                btn_sub.clicked.connect(lambda _c=False, item=ep, b=btn_sub: self._attach_external_sub(item, b))
                self._update_ext_sub_button(btn_sub, ep)
                rlay.addWidget(btn_sub)

                btn_open = QPushButton()
                btn_open.setObjectName("OpenExportedBtn")
                btn_open.setFixedHeight(24)
                has_exp = bool(ep.exported_path and os.path.isfile(ep.exported_path))
                btn_open.setVisible(has_exp)
                btn_open.clicked.connect(lambda _c=False, item=ep: self.open_file_requested.emit(item.exported_path))
                rlay.addWidget(btn_open)

                btn_sync = QPushButton()
                btn_sync.setObjectName("CompactCardBtn")
                btn_sync.setFixedHeight(24)
                btn_sync.setVisible(has_exp)
                btn_sync.clicked.connect(lambda _c=False, item=ep: self.sync_subs_requested.emit([item.exported_path]))
                rlay.addWidget(btn_sync)

                st_b = QLabel()
                self._apply_status_pill_style(st_b, ep.status, ep.matched_segments, ep.total_segments, lang=self.lang)
                rlay.addWidget(st_b)

                d_lay.addWidget(row_f)
                self._ep_rows.append((row_f, echk, code_lbl, name_lbl, sz_lbl, st_b, btn_sub, btn_open, btn_sync, ep))

            outer.addWidget(self.drawer)
            self._refresh_episode_codes()

    @staticmethod
    def _format_episode_label(ep: EpisodeItem) -> str:
        """Format episode row label with official title and/or first non-OP dialogue snippet."""
        base = ep.official_title.strip() if ep.official_title else ""
        snip = ep.opening_snippet.strip() if ep.opening_snippet else ""
        if base and snip:
            return f"{base}  •  “{snip}”"
        if base:
            return base
        if snip:
            return f"“{snip}”"
        return ep.raw_episode_name

    def apply_incomplete_visibility(self, show_incomplete: bool) -> None:
        """Hide Queued (0 B) / Downloading (Partial) episode rows unless toggle is checked."""
        for row_f, _chk, _code, _name, _sz, _st, _bsub, _bopen, _bsync, ep in self._ep_rows:
            is_inc = ep.status in ("Ghost", "Partial") or ep.is_ghost
            row_f.setVisible(show_incomplete or not is_inc)

    def _update_ext_sub_button(self, btn: Optional[QPushButton], ep: EpisodeItem) -> None:
        if btn is None:
            return
        if ep.external_sub_path and os.path.isfile(ep.external_sub_path):
            bname = os.path.basename(ep.external_sub_path)
            short_n = bname if len(bname) <= 16 else (bname[:14] + "…")
            btn.setText(f"✓ {short_n}")
            btn.setObjectName("SubAttachedBtn")
            btn.setToolTip(f"{ep.external_sub_path}\n({tr('tip_add_sub', self.lang)})")
        else:
            btn.setText(tr("btn_add_sub", self.lang))
            btn.setObjectName("CompactCardBtn" if self.group.is_series else "")
            btn.setToolTip(tr("tip_add_sub", self.lang))
        btn.style().unpolish(btn)
        btn.style().polish(btn)

    def _attach_external_sub(self, ep: EpisodeItem, btn: Optional[QPushButton]) -> None:
        start_dir = os.path.dirname(ep.external_sub_path) if ep.external_sub_path else ""
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            tr("btn_add_sub", self.lang),
            start_dir,
            "Subtitles (*.srt *.ass)",
        )
        if chosen:
            ep.external_sub_path = os.path.normpath(chosen)
            self._update_ext_sub_button(btn, ep)

    def apply_language(self, lang: str) -> None:
        self.lang = lang
        self.setLayoutDirection(Qt.RightToLeft if lang == "ar" else Qt.LeftToRight)
        self.title_edit.setPlaceholderText(tr("card_title_placeholder", lang))
        self.btn_preview.setText(tr("btn_preview_subs", lang))
        self._apply_status_pill_style(self.pill_status, self.group.overall_status, lang=lang)
        if self.group.is_series:
            self.pill_kind.setText(tr("series_pill", lang, n=len(self.group.episodes)))
            if self.pill_season is not None:
                self.pill_season.setText(tr("season_badge", lang, n=self.group.season_number))
        else:
            self.pill_kind.setText(tr("movie_pill", lang))
        if self.hint_lbl is not None and self.group.subtitle_hint:
            pref = tr("ep1_opening_prefix", lang) if self.group.is_series else tr("movie_opening_prefix", lang)
            self.hint_lbl.setText(f"{pref}“{self.group.subtitle_hint}”")
        if self.btn_identify is not None:
            self.btn_identify.setText(tr("btn_identify_season", lang))
            self.btn_identify.setToolTip(tr("tip_identify_season", lang))
        if self.btn_expand is not None:
            arrow = "▴" if self._expanded else "▾"
            self.btn_expand.setText(tr("btn_episodes", lang, n=len(self.group.episodes), arrow=arrow))
        if self.btn_series_sync is not None:
            self.btn_series_sync.setText(tr("btn_sync_subs", lang))
            self.btn_series_sync.setToolTip(tr("tip_sync_subs", lang))
        if self.btn_movie_sub is not None and self.group.episodes:
            self._update_ext_sub_button(self.btn_movie_sub, self.group.episodes[0])
        if self.btn_movie_open is not None:
            self.btn_movie_open.setText(tr("btn_open_file_compact", lang))
            self.btn_movie_open.setToolTip(tr("tip_open_exported", lang))
        if self.btn_movie_sync is not None:
            self.btn_movie_sync.setText(tr("btn_sync_subs", lang))
            self.btn_movie_sync.setToolTip(tr("tip_sync_subs", lang))
        for _row, _chk, _code, _name, _sz, st_b, btn_sub, btn_open, btn_sync, ep in self._ep_rows:
            self._apply_status_pill_style(st_b, ep.status, ep.matched_segments, ep.total_segments, lang=lang)
            self._update_ext_sub_button(btn_sub, ep)
            btn_open.setText(tr("btn_open_file_compact", lang))
            btn_open.setToolTip(tr("tip_open_exported", lang))
            btn_sync.setText(tr("btn_sync_subs", lang))
            btn_sync.setToolTip(tr("tip_sync_subs", lang))

    def mark_episode_exported(self, episode_id: str, file_path: str) -> None:
        """Immediately reveal compact `📂 Open` and `🔄 Sync Subs` buttons on the exported Movie card or Episode row."""
        if not self.group.is_series and self.group.episodes:
            if self.group.episodes[0].episode_id == episode_id:
                self.group.episodes[0].exported_path = file_path
                if self.btn_movie_open is not None:
                    self.btn_movie_open.setVisible(bool(file_path))
                if self.btn_movie_sync is not None:
                    self.btn_movie_sync.setVisible(bool(file_path))
            return
        for _row, _chk, _code, _name, _sz, _st, _bsub, bopen, bsync, ep in self._ep_rows:
            if ep.episode_id == episode_id:
                ep.exported_path = file_path
                bopen.setVisible(bool(file_path))
                bsync.setVisible(bool(file_path))
                break
        if self.btn_series_sync is not None:
            self.btn_series_sync.setVisible(
                any(bool(e.exported_path and os.path.isfile(e.exported_path)) for e in self.group.episodes)
            )

    def mark_episode_job_status(self, episode_id: str, label_text: str, is_warning: bool = False) -> None:
        """Update an episode row or movie card status pill to reflect Cancelled / Failed / Warning job states."""
        style = (
            "background: #422006; color: #FBBF24; border: 1px solid #B45309; "
            "border-radius: 9px; padding: 2px 8px; font-size: 11px; font-weight: 700;"
            if is_warning
            else "background: #1E293B; color: #94A3B8; border: 1px solid #475569; "
            "border-radius: 9px; padding: 2px 8px; font-size: 11px; font-weight: 700;"
        )
        if not self.group.is_series and self.group.episodes:
            if self.group.episodes[0].episode_id == episode_id:
                self.pill_status.setText(label_text)
                self.pill_status.setStyleSheet(style)
            return
        for _row, _chk, _code, _name, _sz, st_b, _bsub, _bopen, _bsync, ep in self._ep_rows:
            if ep.episode_id == episode_id:
                st_b.setText(label_text)
                st_b.setStyleSheet(style)
                break

    def apply_season_identification(self, result: dict) -> None:
        """Apply detected season number, prominent Season badge, show name & official episode titles."""
        show_name = str(result.get("show_name") or "").strip()
        s_num = int(result.get("season_number") or 1)
        ep_map: Dict[str, dict] = result.get("episodes") or {}

        if show_name:
            self.set_title(show_name)
        self.group.season_number = s_num
        self.group.season_verified = True
        self.group.use_start_ep_override = False
        if self.pill_season is not None:
            self.pill_season.setText(tr("season_badge", self.lang, n=s_num))
            self.pill_season.setVisible(True)

        for ep in self.group.episodes:
            info = ep_map.get(ep.episode_id)
            if info:
                ep.native_ep_num = int(info.get("number") or 0) or None
                ep.official_title = str(info.get("title") or "").strip()

        self._refresh_episode_codes()
        for _row, _chk, _code, name_lbl, _sz, _st, _bsub, _bopen, _bsync, ep in self._ep_rows:
            name_lbl.setText(self._format_episode_label(ep))

    def refresh_from_group(self) -> None:
        """Refresh sizes, status pills, and episode rows in-place after Stage-2 lazy probing."""
        self.pill_size.setText(format_bytes(self.group.total_size_bytes))
        self._apply_status_pill_style(self.pill_status, self.group.overall_status, lang=self.lang)
        self.chk_group.setEnabled(self.group.overall_status not in ("Protected", "Ghost"))

        self._updating_checks = True
        try:
            for _row, echk, _code_lbl, _name_lbl, sz_lbl, st_b, _bsub, _bopen, _bsync, ep in self._ep_rows:
                playable = ep.status not in ("Protected", "Ghost")
                echk.setEnabled(playable)
                echk.setChecked(ep.selected and playable)
                sz_lbl.setText(format_bytes(ep.size_bytes))
                self._apply_status_pill_style(st_b, ep.status, ep.matched_segments, ep.total_segments, lang=self.lang)
        finally:
            self._updating_checks = False
        self._sync_parent_check_from_episodes()

    def set_thumbnail(self, jpg_path: str) -> None:
        self.group.thumbnail_path = jpg_path
        self.thumb_lbl.setPixmap(render_thumbnail_pixmap(jpg_path, self._badge_overlay_text()))

    def toggle_expanded(self) -> None:
        if not self.group.is_series:
            return
        self._expanded = not self._expanded
        self.drawer.setVisible(self._expanded)
        if self.btn_expand is not None:
            arrow = "▴" if self._expanded else "▾"
            self.btn_expand.setText(tr("btn_episodes", self.lang, n=len(self.group.episodes), arrow=arrow))

    def _on_title_edited(self, text: str) -> None:
        self.group.title = text.strip() or self.group.raw_title

    def set_title(self, new_title: str) -> None:
        clean = (new_title or "").strip()
        if not clean:
            return
        self.group.title = clean
        self.title_edit.blockSignals(True)
        self.title_edit.setText(clean)
        self.title_edit.blockSignals(False)

    def _refresh_episode_codes(self) -> None:
        for _row, _chk, code_lbl, _name, _sz, _st, _bsub, _bopen, _bsync, ep in self._ep_rows:
            ep_n = ep.effective_ep_number(self.group.start_ep_num, self.group.use_start_ep_override)
            code_lbl.setText(f"S{self.group.season_number:02d}E{ep_n:02d}")

    def _on_group_checkbox_clicked(self) -> None:
        if self._updating_checks:
            return
        if self.chk_group.checkState() == Qt.PartiallyChecked:
            self.chk_group.setCheckState(Qt.Checked)
        target = self.chk_group.checkState() == Qt.Checked
        self.set_all_episodes_selected(target)

    def _on_episode_toggled(self, ep: EpisodeItem, checked: bool) -> None:
        if self._updating_checks:
            return
        ep.selected = checked
        self._sync_parent_check_from_episodes()
        self.selection_changed.emit()

    def set_all_episodes_selected(self, selected: bool, ready_only: bool = False) -> None:
        self._updating_checks = True
        try:
            for ep in self.group.episodes:
                if ep.status in ("Protected", "Ghost"):
                    ep.selected = False
                elif ready_only and ep.status not in ("Ready", "Fast"):
                    ep.selected = False
                else:
                    ep.selected = selected
            for _row, chk, _code, _name, _sz, _st, _bsub, _bopen, _bsync, ep in self._ep_rows:
                chk.setChecked(ep.selected)
            self._sync_parent_check_from_episodes()
        finally:
            self._updating_checks = False
        self.selection_changed.emit()

    def _sync_parent_check_from_episodes(self) -> None:
        self._updating_checks = True
        try:
            playable = [e for e in self.group.episodes if e.status not in ("Protected", "Ghost")]
            sel_cnt = sum(1 for e in playable if e.selected)
            if not playable or sel_cnt == 0:
                self.chk_group.setCheckState(Qt.Unchecked)
                is_sel = False
            elif sel_cnt == len(playable):
                self.chk_group.setCheckState(Qt.Checked)
                is_sel = True
            else:
                self.chk_group.setCheckState(Qt.PartiallyChecked)
                is_sel = True
            self.setProperty("selected", "true" if is_sel else "false")
            self.style().unpolish(self)
            self.style().polish(self)
        finally:
            self._updating_checks = False


class MainWindow(QMainWindow):
    """Main HiTV Exporter Desktop Studio Window."""

    def __init__(
        self,
        tools: ToolPaths,
        default_output_dir: Optional[str] = None,
        enable_device_monitor: bool = True,
        initial_lang: Optional[str] = None,
    ):
        super().__init__()
        if not default_output_dir:
            default_output_dir = default_export_dir()
        self.tools = tools
        self.adb = AdbClient(self.tools.adb)
        prefs = load_app_settings()
        self.lang: str = (initial_lang if initial_lang in ("en", "ar") else str(prefs["ui_language"]))
        self.container_ext: str = str(prefs["container_ext"])
        self.audio_mode: str = str(prefs["audio_mode"])
        self._ffsubsync_ok: bool = is_ffsubsync_available()
        self.auto_sync_subs: bool = bool(prefs["auto_sync_subs"]) and self._ffsubsync_ok
        self.auto_identify_titles: bool = bool(prefs.get("auto_identify_titles", True))

        self.device: Optional[DeviceInfo] = None
        self.groups: List[MediaGroup] = []
        self.cards: Dict[str, MediaCardWidget] = {}
        self._attached_devices: List[Tuple[str, str, str]] = []
        self._updating_device_combo = False
        self._last_exported_path: str = ""
        self.thumb_mgr = ThumbnailManager(self)
        self.thumb_mgr.thumbnail_ready.connect(self._on_thumbnail_ready)

        self.scan_worker: Optional[ScanWorker] = None
        self.export_worker: Optional[ExportWorker] = None
        self.preview_worker: Optional[SubPreviewWorker] = None
        self.monitor_worker: Optional[DeviceMonitorWorker] = None
        self.diag_worker: Optional[DiagnosticsWorker] = None
        self.fetch_titles_worker: Optional[FetchTitlesWorker] = None
        self.season_worker: Optional[IdentifySeasonWorker] = None
        self.auto_title_worker: Optional[AutoTitleWorker] = None
        self.sync_subs_worker: Optional[SyncSubsWorker] = None

        ico_file = get_asset_path("assets/hitv_exporter.ico")
        self.setWindowIcon(QIcon(ico_file) if os.path.isfile(ico_file) else make_app_icon())
        self.resize(1240, 800)
        self.setMinimumSize(980, 620)
        self.setStyleSheet(DARK_STYLESHEET)

        self._build_ui(default_output_dir)
        self.set_disconnected_state(clear_library=False)
        self.apply_language(self.lang, persist=False)
        self._log("HiTV Exporter ready. 100% read-only device protection active.")
        self._log(
            f"Tools resolved -> ADB: {self.tools.adb or 'NOT FOUND'} | "
            f"FFmpeg: {self.tools.ffmpeg or 'NOT FOUND'} | "
            f"ffsubsync: {'READY' if self._ffsubsync_ok else 'NOT INSTALLED'}"
        )

        # Live background USB/ADB connection monitor (2.5s interval, never blocks UI)
        self.device_timer = QTimer(self)
        self.device_timer.setInterval(2500)
        self.device_timer.timeout.connect(self._poll_connected_devices)
        if enable_device_monitor:
            self.device_timer.start()
            QTimer.singleShot(350, self._poll_connected_devices)

    def _build_ui(self, default_output_dir: str) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root_lay = QVBoxLayout(central)
        root_lay.setContentsMargins(0, 0, 0, 0)
        root_lay.setSpacing(0)

        # 1. Clean Minimal Top Bar (Device Status, Scan, Output + Browse, Settings)
        top_bar = QFrame()
        top_bar.setObjectName("TopBar")
        tb_lay = QHBoxLayout(top_bar)
        tb_lay.setContentsMargins(18, 12, 18, 12)
        tb_lay.setSpacing(10)

        brand_col = QVBoxLayout()
        brand_col.setSpacing(1)
        self.lbl_brand_title = QLabel()
        self.lbl_brand_title.setStyleSheet("font-size: 16px; font-weight: 800; color: #F8FAFC; letter-spacing: 0.2px;")
        self.lbl_brand_sub = QLabel()
        self.lbl_brand_sub.setStyleSheet("font-size: 11px; color: #64748B;")
        brand_col.addWidget(self.lbl_brand_title)
        brand_col.addWidget(self.lbl_brand_sub)
        tb_lay.addLayout(brand_col)

        tb_lay.addSpacing(4)

        self.cmb_devices = QComboBox()
        self.cmb_devices.setMinimumWidth(160)
        self.cmb_devices.setMaximumWidth(210)
        self.cmb_devices.setVisible(False)
        self.cmb_devices.currentIndexChanged.connect(self._on_device_combo_changed)
        tb_lay.addWidget(self.cmb_devices)

        self.lbl_device = QLabel()
        self.lbl_device.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        tb_lay.addWidget(self.lbl_device)

        self.lbl_mode_badge = make_pill("DISCONNECTED", "#FCA5A5", "#450A0A", "#DC2626")
        self.lbl_mode_badge.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        tb_lay.addWidget(self.lbl_mode_badge)

        self.btn_scan = QPushButton()
        self.btn_scan.setObjectName("PrimaryScanBtn")
        self.btn_scan.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.btn_scan.clicked.connect(self.start_device_scan)
        tb_lay.addWidget(self.btn_scan)

        tb_lay.addStretch(1)

        self.edit_output = QLineEdit(os.path.normpath(default_output_dir))
        self.edit_output.setLayoutDirection(Qt.LeftToRight)
        self.edit_output.setMinimumWidth(180)
        self.edit_output.setMaximumWidth(270)
        tb_lay.addWidget(self.edit_output)

        self.btn_browse = QPushButton()
        self.btn_browse.setObjectName("TopCompactBtn")
        self.btn_browse.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.btn_browse.clicked.connect(self._browse_output_folder)
        tb_lay.addWidget(self.btn_browse)

        self.btn_settings = QPushButton()
        self.btn_settings.setObjectName("TopCompactBtn")
        self.btn_settings.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.btn_settings.clicked.connect(self._open_settings_dialog)
        tb_lay.addWidget(self.btn_settings)

        root_lay.addWidget(top_bar)

        # 2. Filter / Bulk Actions Bar
        filter_bar = QFrame()
        filter_bar.setObjectName("FilterBar")
        fb_lay = QHBoxLayout(filter_bar)
        fb_lay.setContentsMargins(16, 9, 16, 9)
        fb_lay.setSpacing(10)

        self.edit_search = QLineEdit()
        self.edit_search.setFixedWidth(280)
        self.edit_search.textChanged.connect(self._apply_search_filter)
        fb_lay.addWidget(self.edit_search)

        self.lbl_library_stats = QLabel()
        self.lbl_library_stats.setStyleSheet("color: #94A3B8; font-size: 12px;")
        fb_lay.addWidget(self.lbl_library_stats)

        fb_lay.addStretch(1)

        self.btn_fetch_titles = QPushButton()
        self.btn_fetch_titles.setVisible(False)
        self.btn_fetch_titles.clicked.connect(self._request_fetch_real_titles)
        fb_lay.addWidget(self.btn_fetch_titles)

        self.chk_show_incomplete = QCheckBox()
        self.chk_show_incomplete.setChecked(False)
        self.chk_show_incomplete.setStyleSheet("color: #94A3B8; font-size: 12px;")
        self.chk_show_incomplete.toggled.connect(lambda _c: self._apply_search_filter(self.edit_search.text()))
        fb_lay.addWidget(self.chk_show_incomplete)

        self.btn_sel_ready = QPushButton()
        self.btn_sel_ready.clicked.connect(lambda: self._bulk_select(True, ready_only=True))
        fb_lay.addWidget(self.btn_sel_ready)

        self.btn_desel = QPushButton()
        self.btn_desel.clicked.connect(lambda: self._bulk_select(False, ready_only=False))
        fb_lay.addWidget(self.btn_desel)

        root_lay.addWidget(filter_bar)

        # 3. Center Stacked View (Page 0 = Empty/Welcome State, Page 1 = Scrollable Media Cards)
        self.stack = QStackedWidget()

        empty_page = QWidget()
        ep_lay = QVBoxLayout(empty_page)
        ep_lay.setContentsMargins(60, 40, 60, 40)
        ep_lay.addStretch(1)

        empty_card = QFrame()
        empty_card.setObjectName("EmptyStateCard")
        empty_card.setMaximumWidth(680)
        ec_lay = QVBoxLayout(empty_card)
        ec_lay.setContentsMargins(38, 34, 38, 34)
        ec_lay.setSpacing(12)

        self.lbl_empty_title = QLabel()
        self.lbl_empty_title.setAlignment(Qt.AlignCenter)
        self.lbl_empty_title.setStyleSheet("font-size: 18px; font-weight: 700; color: #F8FAFC;")
        ec_lay.addWidget(self.lbl_empty_title)

        self.lbl_empty_desc = QLabel()
        self.lbl_empty_desc.setWordWrap(True)
        self.lbl_empty_desc.setAlignment(Qt.AlignCenter)
        self.lbl_empty_desc.setStyleSheet("color: #94A3B8; font-size: 13px; line-height: 1.55;")
        ec_lay.addWidget(self.lbl_empty_desc)

        ec_btn_row = QHBoxLayout()
        ec_btn_row.addStretch(1)
        self.ec_scan_btn = QPushButton()
        self.ec_scan_btn.setObjectName("PrimaryScanBtn")
        self.ec_scan_btn.clicked.connect(self.start_device_scan)
        ec_btn_row.addWidget(self.ec_scan_btn)
        ec_btn_row.addStretch(1)
        ec_lay.addLayout(ec_btn_row)

        center_h = QHBoxLayout()
        center_h.addStretch(1)
        center_h.addWidget(empty_card)
        center_h.addStretch(1)
        ep_lay.addLayout(center_h)
        ep_lay.addStretch(1)
        self.stack.addWidget(empty_page)

        # Page 1: Scrollable Media Cards List
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.cards_container = QWidget()
        self.cards_lay = QVBoxLayout(self.cards_container)
        self.cards_lay.setContentsMargins(20, 16, 20, 20)
        self.cards_lay.setSpacing(12)
        self.cards_lay.addStretch(1)
        self.scroll.setWidget(self.cards_container)
        self.stack.addWidget(self.scroll)

        root_lay.addWidget(self.stack, 1)

        # 4. Collapsible Live Log Drawer
        self.log_drawer = QFrame()
        self.log_drawer.setObjectName("LogDrawer")
        self.log_drawer.setVisible(False)
        self.log_drawer.setFixedHeight(175)
        ld_lay = QVBoxLayout(self.log_drawer)
        ld_lay.setContentsMargins(20, 8, 20, 10)
        ld_lay.setSpacing(6)

        ld_hdr = QHBoxLayout()
        self.lbl_log_title = QLabel()
        self.lbl_log_title.setStyleSheet("font-size: 12px; font-weight: 700; color: #94A3B8;")
        ld_hdr.addWidget(self.lbl_log_title)
        ld_hdr.addStretch(1)
        self.btn_copy_log = QPushButton()
        self.btn_copy_log.setObjectName("SmallLogBtn")
        self.btn_copy_log.setFixedHeight(26)
        self.btn_copy_log.clicked.connect(lambda: QApplication.clipboard().setText(self.txt_log.toPlainText()))
        self.btn_clear_log = QPushButton()
        self.btn_clear_log.setObjectName("SmallLogBtn")
        self.btn_clear_log.setFixedHeight(26)
        self.btn_clear_log.clicked.connect(lambda: self.txt_log.clear())
        ld_hdr.addWidget(self.btn_copy_log)
        ld_hdr.addWidget(self.btn_clear_log)
        ld_lay.addLayout(ld_hdr)

        self.txt_log = QPlainTextEdit()
        self.txt_log.setReadOnly(True)
        ld_lay.addWidget(self.txt_log, 1)
        root_lay.addWidget(self.log_drawer)

        # 5. Bottom Action Bar
        bottom_bar = QFrame()
        bottom_bar.setObjectName("BottomBar")
        bb_lay = QHBoxLayout(bottom_bar)
        bb_lay.setContentsMargins(16, 12, 16, 12)
        bb_lay.setSpacing(12)

        self.btn_toggle_logs = QPushButton()
        self.btn_toggle_logs.clicked.connect(self._toggle_log_drawer)
        bb_lay.addWidget(self.btn_toggle_logs)

        self.lbl_selection_summary = QLabel()
        self.lbl_selection_summary.setStyleSheet("font-weight: 700; color: #E2E8F0; min-width: 185px;")
        bb_lay.addWidget(self.lbl_selection_summary)

        prog_col = QVBoxLayout()
        prog_col.setSpacing(4)
        self.lbl_progress_status = QLabel()
        self.lbl_progress_status.setStyleSheet("color: #94A3B8; font-size: 12px;")
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        prog_col.addWidget(self.lbl_progress_status)
        prog_col.addWidget(self.progress_bar)
        bb_lay.addLayout(prog_col, 1)

        self.btn_open_exported = QPushButton()
        self.btn_open_exported.setObjectName("OpenExportedBtn")
        self.btn_open_exported.setVisible(False)
        self.btn_open_exported.clicked.connect(self._open_last_exported_location)
        bb_lay.addWidget(self.btn_open_exported)

        self.btn_cancel = QPushButton()
        self.btn_cancel.setObjectName("CancelBtn")
        self.btn_cancel.setVisible(False)
        self.btn_cancel.clicked.connect(self._cancel_active_export)
        bb_lay.addWidget(self.btn_cancel)

        self.btn_export = QPushButton()
        self.btn_export.setObjectName("ExportBtn")
        self.btn_export.setEnabled(False)
        self.btn_export.clicked.connect(self.start_export)
        bb_lay.addWidget(self.btn_export)

        root_lay.addWidget(bottom_bar)

    def apply_language(self, lang: str, persist: bool = True) -> None:
        """Dynamically switch the entire UI between Arabic (RTL) and English (LTR) with tooltips."""
        self.lang = "ar" if (lang or "").lower().startswith("ar") else "en"
        if persist:
            save_app_settings(
                ui_language=self.lang,
                container_ext=self.container_ext,
                audio_mode=self.audio_mode,
                auto_sync_subs=self.auto_sync_subs,
                auto_identify_titles=self.auto_identify_titles,
            )

        self.setLayoutDirection(Qt.RightToLeft if self.lang == "ar" else Qt.LeftToRight)
        self.setWindowTitle(tr("window_title", self.lang))
        self.lbl_brand_title.setText(tr("brand_title", self.lang))
        self.lbl_brand_sub.setText(tr("brand_sub", self.lang))

        scanning = bool(self.scan_worker and self.scan_worker.isRunning())
        self.btn_scan.setText(tr("btn_scanning" if scanning else "btn_scan", self.lang))
        self.btn_scan.setToolTip(tr("tip_scan", self.lang))

        self.edit_output.setPlaceholderText(tr("output_placeholder", self.lang))
        self.edit_output.setToolTip(tr("tip_output", self.lang))
        self.btn_browse.setText(tr("btn_browse", self.lang))
        self.btn_browse.setToolTip(tr("tip_browse", self.lang))
        self.btn_settings.setText(tr("btn_settings", self.lang))
        self.btn_settings.setToolTip(tr("tip_settings", self.lang))

        self.edit_search.setPlaceholderText(tr("search_placeholder", self.lang))
        self.btn_fetch_titles.setText(tr("btn_fetch_titles", self.lang))
        self.btn_fetch_titles.setToolTip(tr("tip_fetch_titles", self.lang))
        self.chk_show_incomplete.setToolTip(tr("tip_show_incomplete", self.lang))
        self.btn_sel_ready.setText(tr("btn_select_all", self.lang))
        self.btn_sel_ready.setToolTip(tr("tip_select_all", self.lang))
        self.btn_desel.setText(tr("btn_deselect_all", self.lang))

        self.ec_scan_btn.setText(tr("btn_scan_connected", self.lang))
        self.lbl_log_title.setText(tr("log_header", self.lang))
        self.btn_copy_log.setText(tr("btn_copy_logs", self.lang))
        self.btn_clear_log.setText(tr("btn_clear", self.lang))
        self.btn_toggle_logs.setText(
            tr("btn_logs_hide" if self.log_drawer.isVisible() else "btn_logs_show", self.lang)
        )
        self.btn_open_exported.setText(tr("btn_open_exported_folder", self.lang))
        self.btn_open_exported.setToolTip(tr("tip_open_exported", self.lang))
        self.btn_cancel.setText(tr("btn_cancel", self.lang))
        self.btn_export.setText(tr("btn_export", self.lang))

        if self.device is None:
            self.lbl_device.setText(tr("disconnected_badge", self.lang))
            self._set_mode_badge(tr("mode_disconnected", self.lang), "#FCA5A5", "#450A0A", "#DC2626")
            self.lbl_library_stats.setText(tr("stats_connect_prompt", self.lang))
            self.lbl_empty_title.setText(tr("empty_title_ready", self.lang))
            self.lbl_empty_desc.setText(tr("empty_desc_guide", self.lang))
            self.chk_show_incomplete.setText(tr("chk_show_incomplete", self.lang, n=0))
            self.lbl_progress_status.setText(tr("stats_disconnected", self.lang))
        else:
            self._set_device_pill_connected(self.device)
            if self.groups:
                self._update_library_stats_banner()
            else:
                mode_str = tr("mode_root" if self.device.is_rooted else "mode_nonroot", self.lang)
                self.lbl_library_stats.setText(
                    tr("stats_connected_ready", self.lang, model=self.device.model, ver=self.device.android_version, mode=mode_str)
                )
                self.lbl_empty_title.setText(tr("empty_title_connected", self.lang, model=self.device.model))
                self.lbl_empty_desc.setText(
                    tr("empty_desc_connected", self.lang, ver=self.device.android_version, mode=mode_str)
                )

        for card in self.cards.values():
            card.apply_language(self.lang)
        self._update_selection_summary()

    def _open_last_exported_location(self) -> None:
        target = self._last_exported_path or self.edit_output.text().strip()
        reveal_in_explorer(target)

    def _log(self, msg: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        line = f"[{stamp}] {msg}"
        self.txt_log.appendPlainText(line)
        if is_frozen():
            try:
                log_file = os.path.join(resolve_runtime_data_dir(ensure_exists=True), "hitv_exporter.log")
                with open(log_file, "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            except Exception:
                pass

    def _toggle_log_drawer(self) -> None:
        vis = not self.log_drawer.isVisible()
        self.log_drawer.setVisible(vis)
        self.btn_toggle_logs.setText(tr("btn_logs_hide" if vis else "btn_logs_show", self.lang))

    def _browse_output_folder(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "Select Export Destination Folder", self.edit_output.text())
        if chosen:
            self.edit_output.setText(os.path.normpath(chosen))

    def _open_settings_dialog(self) -> None:
        dlg = SettingsDialog(
            lang=self.lang,
            container_ext=self.container_ext,
            audio_mode=self.audio_mode,
            auto_sync_subs=self.auto_sync_subs,
            ffsubsync_ok=self._ffsubsync_ok,
            tools=self.tools,
            diagnostics_cb=self._export_diagnostics_bundle,
            auto_identify_titles=self.auto_identify_titles,
            sync_local_files_cb=self._sync_local_video_files,
            parent=self,
        )
        if dlg.exec() == QDialog.Accepted:
            vals = dlg.values()
            self.apply_settings_dict(vals, persist=True)

    def apply_settings_dict(self, vals: Dict[str, object], persist: bool = True) -> None:
        """Apply SettingsDialog values to MainWindow and persist into QSettings."""
        was_auto_id = self.auto_identify_titles
        self.container_ext = "mp4" if str(vals.get("container_ext", "mkv")).lower() == "mp4" else "mkv"
        self.audio_mode = "enhanced" if str(vals.get("audio_mode", "copy")).lower() == "enhanced" else "copy"
        self.auto_sync_subs = bool(vals.get("auto_sync_subs", False)) and self._ffsubsync_ok
        self.auto_identify_titles = bool(vals.get("auto_identify_titles", self.auto_identify_titles))
        new_lang = "ar" if str(vals.get("ui_language", self.lang)).lower().startswith("ar") else "en"

        if "adb_path" in vals:
            self.tools.adb = str(vals["adb_path"]).strip()
            self.adb = AdbClient(self.tools.adb)
        if "ffmpeg_path" in vals:
            self.tools.ffmpeg = str(vals["ffmpeg_path"]).strip()
            ff_dir = os.path.dirname(self.tools.ffmpeg)
            cand_probe = os.path.join(ff_dir, "ffprobe.exe")
            if os.path.isfile(cand_probe):
                self.tools.ffprobe = cand_probe

        self.apply_language(new_lang, persist=persist)
        self._log(
            f"Settings updated -> Lang: {self.lang.upper()} | Format: .{self.container_ext.upper()} | "
            f"Audio: {self.audio_mode} | Auto-Sync: {'ON' if self.auto_sync_subs else 'OFF'} | "
            f"Auto-Identify: {'ON' if self.auto_identify_titles else 'OFF'}"
        )
        if not was_auto_id and self.auto_identify_titles and self.device and not self.device.is_rooted and self.groups:
            self._maybe_start_auto_title_worker()

    def _set_mode_badge(self, text: str, fg: str, bg: str, border: str) -> None:
        self.lbl_mode_badge.setText(text)
        self.lbl_mode_badge.setStyleSheet(
            f"background-color: {bg}; color: {fg}; border: 1px solid {border}; "
            f"border-radius: 5px; padding: 4px 10px; font-size: 11px; font-weight: 700;"
        )

    def _set_device_pill_connected(self, dev: DeviceInfo) -> None:
        self.lbl_device.setText(f"📱 {dev.model} · Android {dev.android_version}")
        self.lbl_device.setStyleSheet(
            "background-color: #151F32; border: 1px solid #26334D; border-radius: 6px; "
            "padding: 5px 12px; color: #E2E8F0; font-weight: 600;"
        )
        if dev.is_rooted:
            self._set_mode_badge(tr("mode_root", self.lang), "#34D399", "#064E3B", "#059669")
        else:
            self._set_mode_badge(tr("mode_nonroot", self.lang), "#38BDF8", "#0C4A6E", "#0284C7")

    def set_disconnected_state(self, clear_library: bool = True, reason: str = "") -> None:
        """Immediately turn top device status badge RED and clear stale library/device state."""
        had_device = self.device is not None or bool(self.groups)
        self.device = None
        self.lbl_device.setText(tr("disconnected_badge", self.lang))
        self.lbl_device.setStyleSheet(
            "background-color: #450A0A; border: 1px solid #DC2626; border-radius: 6px; "
            "padding: 5px 12px; color: #FCA5A5; font-weight: 700;"
        )
        self._set_mode_badge(tr("mode_disconnected", self.lang), "#FCA5A5", "#450A0A", "#DC2626")
        self.cmb_devices.setVisible(False)
        self.btn_fetch_titles.setVisible(False)

        if clear_library:
            if self.auto_title_worker and self.auto_title_worker.isRunning():
                self.auto_title_worker.request_cancel()
            self.thumb_mgr.cancel_pending()
            self.groups = []
            self.cards.clear()
            while self.cards_lay.count() > 1:
                item = self.cards_lay.takeAt(0)
                if item.widget():
                    item.widget().deleteLater()
            self.chk_show_incomplete.setText(tr("chk_show_incomplete", self.lang, n=0))
            self.lbl_library_stats.setText(tr("stats_disconnected", self.lang))
            self.lbl_empty_title.setText(tr("empty_title_disconnected", self.lang))
            self.lbl_empty_desc.setText(reason or tr("empty_desc_disconnected", self.lang))
            self.stack.setCurrentIndex(0)
            self._update_selection_summary()
            self.lbl_progress_status.setText(tr("stats_disconnected", self.lang))
            if had_device:
                self._log("Device disconnected — cleared stale library state.")

    def _selected_serial(self) -> Optional[str]:
        if self.cmb_devices.isVisible() and self.cmb_devices.count() > 0:
            data = self.cmb_devices.currentData()
            if isinstance(data, str) and data:
                return data
        if self.device and self.device.serial:
            return self.device.serial
        online = [d[0] for d in self._attached_devices if d[1] == "device"]
        return online[0] if online else None

    def _poll_connected_devices(self) -> None:
        if not self.tools.adb or not os.path.isfile(self.tools.adb):
            return
        if self.monitor_worker and self.monitor_worker.isRunning():
            return
        busy = bool(
            (self.scan_worker and self.scan_worker.isRunning())
            or (self.export_worker and self.export_worker.isRunning())
        )
        self.monitor_worker = DeviceMonitorWorker(
            adb=self.adb,
            preferred_serial=self._selected_serial(),
            known_device=self.device,
            skip_deep_inspect=busy,
            parent=self,
        )
        self.monitor_worker.poll_finished.connect(self._on_device_poll_finished)
        self.monitor_worker.start()

    def _on_device_poll_finished(
        self,
        devs: List[Tuple[str, str, str]],
        inspected: Optional[DeviceInfo],
    ) -> None:
        self._attached_devices = list(devs or [])
        online = [d for d in self._attached_devices if d[1] == "device"]

        # Update multi-device selector cleanly without triggering spurious signals
        self._updating_device_combo = True
        try:
            prev_serial = self._selected_serial()
            self.cmb_devices.clear()
            for ser, _st, mod in online:
                self.cmb_devices.addItem(f"{mod} ({ser[:8]})", ser)
            if len(online) >= 2:
                idx = self.cmb_devices.findData(prev_serial)
                self.cmb_devices.setCurrentIndex(idx if idx >= 0 else 0)
                self.cmb_devices.setVisible(True)
            else:
                self.cmb_devices.setVisible(False)
        finally:
            self._updating_device_combo = False

        if not self._attached_devices:
            if self.device is not None or self.groups or self.lbl_mode_badge.text() != tr("mode_disconnected", self.lang):
                self.set_disconnected_state(clear_library=True)
            return

        if not online:
            ser, st, _mod = self._attached_devices[0]
            if st == "unauthorized":
                self.set_disconnected_state(
                    clear_library=bool(self.groups),
                    reason=f"Device {ser} is unauthorized. Unlock screen and tap 'Allow USB debugging'.",
                )
                self.lbl_device.setText(tr("unauthorized_badge", self.lang))
                self._set_mode_badge(tr("mode_unauthorized", self.lang), "#FBBF24", "#451A03", "#D97706")
            else:
                self.set_disconnected_state(clear_library=True, reason=f"Device {ser} is {st}.")
            return

        active_serials = {d[0] for d in online}
        if self.device is not None and self.device.serial not in active_serials:
            self.set_disconnected_state(clear_library=True)

        if inspected is not None:
            switched = (self.device is None) or (self.device.serial != inspected.serial)
            if self.device is not None and self.device.serial != inspected.serial and self.groups:
                # Switched to a different phone: clear previous phone's library & workers immediately
                if self.auto_title_worker and self.auto_title_worker.isRunning():
                    self.auto_title_worker.request_cancel()
                self.thumb_mgr.cancel_pending()
                self.groups = []
                self.cards.clear()
                while self.cards_lay.count() > 1:
                    item = self.cards_lay.takeAt(0)
                    if item.widget():
                        item.widget().deleteLater()
                self.stack.setCurrentIndex(0)
                self._update_selection_summary()
            self.device = inspected
            self._set_device_pill_connected(inspected)
            if switched and not self.groups:
                mode_str = tr("mode_root" if inspected.is_rooted else "mode_nonroot", self.lang)
                self.lbl_library_stats.setText(
                    tr("stats_connected_ready", self.lang, model=inspected.model, ver=inspected.android_version, mode=mode_str)
                )
                self.lbl_empty_title.setText(tr("empty_title_connected", self.lang, model=inspected.model))
                self.lbl_empty_desc.setText(
                    tr("empty_desc_connected", self.lang, ver=inspected.android_version, mode=mode_str)
                )
                self.lbl_progress_status.setText(tr("idle", self.lang))

    def _on_device_combo_changed(self, _index: int) -> None:
        if self._updating_device_combo:
            return
        ser = self.cmb_devices.currentData()
        if isinstance(ser, str) and ser and (self.device is None or self.device.serial != ser):
            # Clear stale cards from previous device and trigger immediate inspect
            self.device = None
            self.groups = []
            self.cards.clear()
            while self.cards_lay.count() > 1:
                item = self.cards_lay.takeAt(0)
                if item.widget():
                    item.widget().deleteLater()
            self.stack.setCurrentIndex(0)
            self._update_selection_summary()
            self._poll_connected_devices()

    def _export_diagnostics_bundle(self) -> None:
        if self.diag_worker and self.diag_worker.isRunning():
            return
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        default_dir = (
            resolve_runtime_data_dir(ensure_exists=True)
            if is_frozen()
            else (self.edit_output.text().strip() or os.path.expanduser("~"))
        )
        default_name = os.path.join(
            default_dir,
            f"HiTV_Exporter_Diagnostics_{ts}.zip",
        )
        save_path, _ = QFileDialog.getSaveFileName(
            self,
            "Save Sanitized Diagnostics Bundle",
            default_name,
            "ZIP Archive (*.zip)",
        )
        if not save_path:
            return
        self._log("Building sanitized diagnostics bundle (zero PII / tokens / row data)...")
        self.diag_worker = DiagnosticsWorker(
            zip_path=save_path,
            app_logs=self.txt_log.toPlainText(),
            adb=self.adb if self.tools.adb and os.path.isfile(self.tools.adb) else None,
            device=self.device,
            parent=self,
        )
        self.diag_worker.diagnostics_ready.connect(self._on_diagnostics_ready)
        self.diag_worker.diagnostics_failed.connect(self._on_diagnostics_failed)
        self.diag_worker.start()

    def _on_diagnostics_ready(self, zip_path: str) -> None:
        self.lbl_progress_status.setText(f"Diagnostics exported: {os.path.basename(zip_path)}")
        self._log(f"Sanitized diagnostics saved -> {zip_path}")
        QMessageBox.information(
            self,
            "Diagnostics Exported",
            f"Sanitized diagnostics bundle saved cleanly:\n{zip_path}\n\n"
            "Includes sanitized logs, Android version/mode, anonymized structure sample, "
            "and (if rooted) SQLite table/column schemas only — no serials, tokens, or personal data.",
        )

    def _on_diagnostics_failed(self, err: str) -> None:
        self.lbl_progress_status.setText(f"Diagnostics export failed: {err}")
        self._log(f"Diagnostics ERROR: {err}")
        QMessageBox.warning(self, "Diagnostics Failed", err)

    def _request_fetch_real_titles(self) -> None:
        if not self.device or not self.groups:
            return
        if self.fetch_titles_worker and self.fetch_titles_worker.isRunning():
            return
        dlg = FetchTitlesConsentDialog(lang=self.lang, parent=self)
        if dlg.exec() != QDialog.Accepted or not dlg.choice:
            return

        open_first = (dlg.choice == "open_and_read")
        self.btn_fetch_titles.setEnabled(False)
        self.lbl_progress_status.setText(
            "Opening HiTV & reading visible titles..." if open_first else "Reading visible titles from current HiTV screen..."
        )
        self._log(
            "User-approved Fetch Real Titles started "
            f"({'Open HiTV & Read' if open_first else 'Read Current Screen Now'})..."
        )
        self.fetch_titles_worker = FetchTitlesWorker(
            adb=self.adb,
            device=self.device,
            groups=self.groups,
            open_first=open_first,
            parent=self,
        )
        self.fetch_titles_worker.titles_fetched.connect(self._on_titles_fetched)
        self.fetch_titles_worker.fetch_failed.connect(self._on_titles_fetch_failed)
        self.fetch_titles_worker.start()

    def _identify_season_for_group(self, group: MediaGroup) -> None:
        if not self.device:
            return
        if self.season_worker and self.season_worker.isRunning():
            return
        default_q = "" if group.title.startswith(("Series #", "Movie #", "Unpaired #")) else group.title
        query, ok = QInputDialog.getText(
            self,
            tr("id_season_prompt_title", self.lang),
            tr("id_season_prompt_label", self.lang),
            text=default_q,
        )
        if not ok or not query.strip():
            return

        self.lbl_progress_status.setText(tr("progress_identifying_season", self.lang, q=query.strip()))
        self._log(f"Bilingual Jikan + TVMaze 3-zone season identification started for '{query.strip()}' ({len(group.episodes)} eps)...")
        self.season_worker = IdentifySeasonWorker(
            adb=self.adb,
            device=self.device,
            group=group,
            show_query=query.strip(),
            parent=self,
        )
        self.season_worker.season_identified.connect(self._on_season_identified)
        self.season_worker.identify_failed.connect(self._on_season_identify_failed)
        self.season_worker.start()

    def _propagate_cluster_title(self, source_movie_id: str, show_name: str) -> None:
        clean_name = (show_name or "").strip()
        src_card = self.cards.get(source_movie_id)
        if not clean_name or not src_card or not src_card.group.franchise_cluster_id:
            return
        cluster_id = src_card.group.franchise_cluster_id
        to_cache: Dict[str, str] = {}
        to_seasons: Dict[str, int] = {}
        for mv_id, sib_card in self.cards.items():
            if mv_id == source_movie_id or sib_card.group.franchise_cluster_id != cluster_id:
                continue
            if sib_card.group.title.startswith("Series #"):
                sib_card.set_title(clean_name)
                to_cache[mv_id] = clean_name
                if sib_card.group.season_number > 0:
                    to_seasons[mv_id] = sib_card.group.season_number
        if to_cache and self.device:
            ProbeCache().save_titles(self.device.serial, to_cache, seasons=to_seasons or None)

    def _on_season_identified(self, movie_id: str, result: dict) -> None:
        card = self.cards.get(movie_id)
        if card:
            card.apply_season_identification(result)
        s_num = result.get("season_number", 1)
        show_name = result.get("show_name", "")
        if show_name:
            self._propagate_cluster_title(movie_id, show_name)
        op_skip = result.get("op_lines_skipped", 0)
        ed_skip = result.get("ed_lines_skipped", 0)
        msg = (
            f"Identified: {show_name} — Season {s_num:02d} "
            f"(OP lines skipped: {op_skip}, ED lines skipped: {ed_skip})"
        )
        self._log(msg)
        self.lbl_progress_status.setText(msg)
        QMessageBox.information(self, tr("id_season_prompt_title", self.lang), msg)

    def _on_season_identify_failed(self, err: str) -> None:
        self._log(f"Identify Season ERROR: {err}")
        self.lbl_progress_status.setText(f"Identify Season failed: {err}")
        QMessageBox.warning(self, tr("id_season_prompt_title", self.lang), err)

    def _on_titles_fetched(self, matched: Dict[str, str], visible_count: int) -> None:
        self.btn_fetch_titles.setEnabled(True)
        if not matched:
            msg = (
                f"Read {visible_count} visible item(s) from screen, but none matched your downloaded groups. "
                "Make sure HiTV's Downloads list is open and visible on screen, then try again."
            )
            self.lbl_progress_status.setText("No matching titles found on current screen.")
            self._log(msg)
            QMessageBox.information(self, "Fetch Real Titles", msg)
            return

        updated = 0
        for mv_id, real_title in matched.items():
            card = self.cards.get(mv_id)
            if card:
                card.set_title(real_title)
                self._propagate_cluster_title(mv_id, real_title)
                updated += 1
        self._log(f"Matched & cached {updated} real title(s) from HiTV screen ({visible_count} visible item(s)).")
        self.lbl_progress_status.setText(f"Applied {updated} real title(s) and saved to local cache.")
        QMessageBox.information(
            self,
            "Real Titles Updated",
            f"Matched and applied {updated} real title(s) from HiTV's screen.\n"
            "Titles have been saved to the local cache for future scans.",
        )

    def _on_titles_fetch_failed(self, err: str) -> None:
        self.btn_fetch_titles.setEnabled(True)
        self.lbl_progress_status.setText(f"Fetch Real Titles failed: {err}")
        self._log(f"Fetch Real Titles ERROR: {err}")
        QMessageBox.warning(self, "Fetch Real Titles Failed", err)

    def start_device_scan(self) -> None:
        if not self.tools.adb or not os.path.isfile(self.tools.adb):
            QMessageBox.warning(self, "ADB Not Found", "Please locate adb.exe using the ⚙ button in the top bar.")
            return
        if self.scan_worker and self.scan_worker.isRunning():
            return

        self.thumb_mgr.cancel_pending()
        self.btn_scan.setEnabled(False)
        self.btn_scan.setText(tr("btn_scanning", self.lang))
        self.progress_bar.setRange(0, 0)
        self.lbl_progress_status.setText(tr("progress_scanning_adb", self.lang))
        self._log("Starting read-only device scan...")

        self.scan_worker = ScanWorker(self.adb, serial=self._selected_serial(), parent=self)
        self.scan_worker.status_changed.connect(self._on_scan_status)
        self.scan_worker.scan_completed.connect(self._on_scan_completed)
        self.scan_worker.scan_failed.connect(self._on_scan_failed)
        self.scan_worker.start()

    def _on_scan_status(self, status_msg: str) -> None:
        self.lbl_progress_status.setText(status_msg)
        self._log(status_msg)

    def _on_scan_failed(self, err_msg: str) -> None:
        self.btn_scan.setEnabled(True)
        self.btn_scan.setText(tr("btn_scan", self.lang))
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.lbl_progress_status.setText(f"Scan error: {err_msg}")
        self._log(f"ERROR: {err_msg}")
        if "storage or database structure" in (err_msg or "").lower():
            self.lbl_library_stats.setText(tr("schema_mismatch_title", self.lang))
            self.lbl_empty_title.setText(tr("schema_mismatch_title", self.lang))
            self.lbl_empty_desc.setText(err_msg)
            self.stack.setCurrentIndex(0)
            if not self.log_drawer.isVisible():
                self._toggle_log_drawer()
            if os.environ.get("QT_QPA_PLATFORM") != "offscreen":
                QMessageBox.warning(self, tr("schema_mismatch_title", self.lang), err_msg)
            return
        self.set_disconnected_state(clear_library=True, reason=err_msg)

    def _on_scan_completed(self, dev: DeviceInfo, groups: List[MediaGroup]) -> None:
        self.btn_scan.setEnabled(True)
        self.btn_scan.setText(tr("btn_scan", self.lang))
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100 if groups else 0)

        self.populate_library(dev, groups)
        if groups and self.tools.ffmpeg and os.path.isfile(self.tools.ffmpeg):
            self.thumb_mgr.queue_groups(self.adb, self.tools.ffmpeg, dev, groups)
        self._maybe_start_auto_title_worker()

    def _maybe_start_auto_title_worker(self) -> None:
        if not self.device or self.device.is_rooted or not self.auto_identify_titles or not self.groups:
            return
        if self.auto_title_worker and self.auto_title_worker.isRunning():
            self.auto_title_worker.request_cancel()
            self.auto_title_worker.wait(1000)
        self.auto_title_worker = AutoTitleWorker(
            adb=self.adb,
            device=self.device,
            groups=self.groups,
            parent=self,
        )
        self.auto_title_worker.group_auto_identified.connect(self._on_group_auto_identified)
        self.auto_title_worker.status_message.connect(self._log)
        self.auto_title_worker.start()

    def _on_group_auto_identified(self, movie_id: str, result: dict) -> None:
        if (
            self.auto_title_worker
            and self.device
            and self.auto_title_worker.device.serial != self.device.serial
        ):
            return
        card = self.cards.get(movie_id)
        if not card:
            return
        show_name = str(result.get("show_name") or "").strip()
        s_num = int(result.get("season_number") or 0)
        if card.group.is_series and s_num > 0:
            card.apply_season_identification(result)
        elif show_name:
            card.set_title(show_name)
        if show_name:
            self._propagate_cluster_title(movie_id, show_name)

    def populate_library(self, dev: DeviceInfo, groups: List[MediaGroup]) -> None:
        """Populate the UI with discovered DeviceInfo and MediaGroups (callable directly in UI tests)."""
        self.device = dev
        self.groups = groups
        # Ensure nothing is auto-selected by default on scan finish (Selected: 0)
        for grp in self.groups:
            for ep in grp.episodes:
                ep.selected = False
        self._set_device_pill_connected(dev)

        self.cards.clear()
        while self.cards_lay.count() > 1:
            item = self.cards_lay.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        if not groups:
            self.btn_fetch_titles.setVisible(False)
            self.lbl_library_stats.setText(tr("stats_zero_downloads", self.lang))
            self.lbl_progress_status.setText(tr("stats_zero_downloads", self.lang))
            self.lbl_empty_title.setText(tr("empty_title_connected", self.lang, model=dev.model))
            self.lbl_empty_desc.setText(tr("stats_zero_downloads", self.lang))
            self.stack.setCurrentIndex(0)
            self._update_selection_summary()
            return

        self.btn_fetch_titles.setVisible(not dev.is_rooted)

        for grp in groups:
            card = MediaCardWidget(grp, lang=self.lang, parent=self.cards_container)
            card.selection_changed.connect(self._update_selection_summary)
            card.preview_subs_requested.connect(self._open_sub_preview)
            card.identify_season_requested.connect(self._identify_season_for_group)
            card.open_file_requested.connect(reveal_in_explorer)
            card.sync_subs_requested.connect(self._start_post_export_sync)
            self.cards_lay.insertWidget(self.cards_lay.count() - 1, card)
            self.cards[grp.movie_id] = card

        self._update_library_stats_banner()
        self._apply_search_filter(self.edit_search.text())
        self.stack.setCurrentIndex(1)
        self._update_selection_summary()

    def _update_library_stats_banner(self) -> None:
        show_inc = self.chk_show_incomplete.isChecked()
        active_grps = [
            g for g in self.groups
            if (not g.is_ghost and any(e.status in ("Ready", "Fast") for e in g.episodes))
            or (show_inc and not g.is_ghost)
        ]
        incomplete_ep_cnt = sum(
            1 for g in self.groups for e in g.episodes if e.is_ghost or e.status in ("Ghost", "Partial")
        )
        n_movies = sum(1 for g in active_grps if not g.is_series)
        n_series = sum(1 for g in active_grps if g.is_series)
        n_eps = sum(
            sum(1 for e in g.episodes if show_inc or (not e.is_ghost and e.status not in ("Ghost", "Partial")))
            for g in active_grps
        )
        tot_b = sum(
            sum(e.size_bytes for e in g.episodes if show_inc or (not e.is_ghost and e.status not in ("Ghost", "Partial")))
            for g in active_grps
        )

        self.chk_show_incomplete.setText(tr("chk_show_incomplete", self.lang, n=incomplete_ep_cnt))
        hidden_note = (
            tr("stats_hidden_incomplete", self.lang, n=incomplete_ep_cnt)
            if (incomplete_ep_cnt > 0 and not show_inc)
            else ""
        )
        self.lbl_library_stats.setText(
            tr(
                "stats_found",
                self.lang,
                series=n_series,
                movies=n_movies,
                items=n_eps,
                size=format_bytes(tot_b),
                hidden=hidden_note,
            )
        )
        if self.device:
            self.lbl_progress_status.setText(
                tr("progress_ready_titles", self.lang, n=len(active_grps), model=self.device.model)
            )

    def _on_thumbnail_ready(self, movie_id: str, jpg_path: str) -> None:
        card = self.cards.get(movie_id)
        if card:
            card.set_thumbnail(jpg_path)

    def _apply_search_filter(self, query: str) -> None:
        q = query.strip().lower()
        show_inc = self.chk_show_incomplete.isChecked()
        for mv_id, card in self.cards.items():
            card.apply_incomplete_visibility(show_inc)
            all_incomplete = card.group.is_ghost or all(
                e.is_ghost or e.status in ("Ghost", "Partial") for e in card.group.episodes
            )
            if all_incomplete and not show_inc:
                card.setVisible(False)
                continue
            haystack = f"{card.group.title} {card.group.raw_title} {card.group.subtitle_hint} {mv_id}".lower()
            card.setVisible(not q or q in haystack)
        if self.groups:
            self._update_library_stats_banner()

    def _bulk_select(self, select: bool, ready_only: bool = False) -> None:
        for card in self.cards.values():
            if card.isVisible() and not card.group.is_ghost:
                card.set_all_episodes_selected(select, ready_only=ready_only)
        self._update_selection_summary()

    def _selected_jobs(self) -> List[Tuple[MediaGroup, EpisodeItem]]:
        jobs: List[Tuple[MediaGroup, EpisodeItem]] = []
        for grp in self.groups:
            if grp.is_ghost:
                continue
            for ep in grp.episodes:
                if ep.selected and ep.status not in ("Protected", "Ghost"):
                    jobs.append((grp, ep))
        return jobs

    def _refresh_all_cards(self) -> None:
        for card in self.cards.values():
            card.refresh_from_group()
        self._update_library_stats_banner()
        self._apply_search_filter(self.edit_search.text())
        self._update_selection_summary()

    def _update_selection_summary(self) -> None:
        jobs = self._selected_jobs()
        tot_bytes = sum(ep.size_bytes for _g, ep in jobs)
        self.lbl_selection_summary.setText(
            tr("selected_summary", self.lang, n=len(jobs), size=format_bytes(tot_bytes))
        )
        is_exporting = bool(self.export_worker and self.export_worker.isRunning())
        self.btn_export.setEnabled(len(jobs) > 0 and not is_exporting)

    def _open_sub_preview(self, group: MediaGroup) -> None:
        if not self.device:
            return
        if self.preview_worker and self.preview_worker.isRunning():
            return
        self.lbl_progress_status.setText(tr("progress_preview_loading", self.lang, title=group.title))
        self.preview_worker = SubPreviewWorker(self.adb, self.device, group, self)
        self.preview_worker.preview_ready.connect(self._show_sub_preview_dialog)
        self.preview_worker.preview_failed.connect(
            lambda err: QMessageBox.warning(self, "Subtitle Preview Failed", err)
        )
        self.preview_worker.start()

    def _show_sub_preview_dialog(self, title: str, ar_txt: str, en_txt: str) -> None:
        self.lbl_progress_status.setText(tr("progress_preview_loaded", self.lang))
        dlg = SubtitlePreviewDialog(title, ar_txt, en_txt, lang=self.lang, parent=self)
        dlg.exec()

    def start_export(self) -> None:
        if not self.device:
            return
        if not self.tools.ffmpeg or not os.path.isfile(self.tools.ffmpeg):
            QMessageBox.warning(self, "FFmpeg Not Found", "Please locate ffmpeg.exe in Settings (⚙).")
            return

        jobs = self._selected_jobs()
        if not jobs:
            return

        partials = [ep for _g, ep in jobs if ep.status == "Partial"]
        if partials:
            ans = QMessageBox.question(
                self,
                "In-Progress Downloads Selected",
                f"{len(partials)} selected item(s) are still downloading on the device.\n"
                f"Do you still want to export them alongside Ready items?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if ans != QMessageBox.Yes:
                return

        out_root = os.path.normpath(self.edit_output.text().strip() or default_export_dir())
        ext = self.container_ext
        audio_mode = self.audio_mode
        auto_sync = bool(self.auto_sync_subs and self._ffsubsync_ok)
        audio_label = "Enhanced Audio" if audio_mode == "enhanced" else "Original Copy"

        self._last_exported_path = ""
        self.btn_open_exported.setVisible(False)
        self.btn_scan.setEnabled(False)
        self.btn_export.setVisible(False)
        self.btn_cancel.setVisible(True)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        if not self.log_drawer.isVisible():
            self._toggle_log_drawer()

        sync_note = " + Auto-Sync Subs" if auto_sync else ""
        self._log(f"Starting .{ext.upper()} export ({audio_label}{sync_note}) of {len(jobs)} item(s) -> {out_root}")
        self.export_worker = ExportWorker(
            adb=self.adb,
            ffmpeg_path=self.tools.ffmpeg,
            ffprobe_path=self.tools.ffprobe,
            device=self.device,
            jobs=jobs,
            output_root=out_root,
            container_ext=ext,
            audio_mode=audio_mode,
            auto_sync_subs=auto_sync,
            all_groups=self.groups,
            parent=self,
        )
        self.export_worker.log_message.connect(self._log)
        self.export_worker.progress_updated.connect(self._on_export_progress)
        self.export_worker.episode_done.connect(self._on_episode_exported)
        self.export_worker.session_probed.connect(self._refresh_all_cards)
        self.export_worker.export_finished.connect(self._on_export_finished)
        self.export_worker.start()

    def _on_episode_exported(self, episode_id: str, success: bool, path_or_err: str) -> None:
        if not success:
            err_low = (path_or_err or "").strip().lower()
            if err_low == "cancelled":
                lbl = tr("status_cancelled", self.lang)
                for card in self.cards.values():
                    card.mark_episode_job_status(episode_id, lbl, is_warning=False)
            elif "missing audio" in err_low:
                lbl = tr("status_missing_audio", self.lang)
                for card in self.cards.values():
                    card.mark_episode_job_status(episode_id, lbl, is_warning=True)
            return
        if not path_or_err:
            return
        self._last_exported_path = path_or_err
        for card in self.cards.values():
            card.mark_episode_exported(episode_id, path_or_err)

    def _cancel_active_export(self) -> None:
        if self.export_worker and self.export_worker.isRunning():
            self._log("Cancellation requested — terminating active FFmpeg process & cleaning partial output...")
            self.lbl_progress_status.setText(tr("progress_cancelling", self.lang))
            self.export_worker.request_cancel()

    def _on_export_progress(self, overall_pct: int, _ep_pct: int, label: str) -> None:
        self.progress_bar.setValue(overall_pct)
        self.lbl_progress_status.setText(label)

    def _on_export_finished(self, ok_count: int, total_count: int, cancelled: bool) -> None:
        self.btn_cancel.setVisible(False)
        self.btn_export.setVisible(True)
        self.btn_scan.setEnabled(True)
        self._update_selection_summary()

        if ok_count > 0:
            self.btn_open_exported.setVisible(True)

        if cancelled:
            self.lbl_progress_status.setText(tr("export_cancelled_banner", self.lang, ok=ok_count, total=total_count))
            self._log(f"Export cancelled. Completed {ok_count}/{total_count} item(s).")
        else:
            self.progress_bar.setValue(100)
            self.lbl_progress_status.setText(tr("export_done_banner", self.lang, ok=ok_count, total=total_count))
            self._log(f"=== EXPORT COMPLETE: {ok_count}/{total_count} succeeded ===")

    def _sync_local_video_files(self) -> None:
        if not self.tools.ffmpeg or not os.path.isfile(self.tools.ffmpeg):
            QMessageBox.warning(self, "FFmpeg Not Found", "Please locate ffmpeg.exe in Settings (⚙).")
            return
        start_dir = self.edit_output.text().strip() or os.path.expanduser("~")
        chosen, _ = QFileDialog.getOpenFileNames(
            self,
            tr("btn_sync_local_file", self.lang),
            start_dir,
            "Exported Video Files (*.mkv *.mp4)",
        )
        if chosen:
            self._start_post_export_sync(chosen)

    def _start_post_export_sync(self, file_paths: List[str]) -> None:
        valid = [os.path.normpath(p) for p in (file_paths or []) if p and os.path.isfile(p)]
        if not valid:
            return
        if self.sync_subs_worker and self.sync_subs_worker.isRunning():
            return
        if not self.tools.ffmpeg or not os.path.isfile(self.tools.ffmpeg):
            QMessageBox.warning(self, "FFmpeg Not Found", "Please locate ffmpeg.exe in Settings (⚙).")
            return
        if not self._ffsubsync_ok:
            QMessageBox.warning(self, "ffsubsync Unavailable", tr("tip_auto_sync_missing", self.lang))
            return

        if not self.log_drawer.isVisible():
            self._toggle_log_drawer()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.sync_subs_worker = SyncSubsWorker(
            ffmpeg_path=self.tools.ffmpeg,
            ffprobe_path=self.tools.ffprobe,
            file_paths=valid,
            lang=self.lang,
            parent=self,
        )
        self.sync_subs_worker.progress_updated.connect(lambda pct, lbl: (self.progress_bar.setValue(pct), self.lbl_progress_status.setText(lbl)))
        self.sync_subs_worker.log_message.connect(self._log)
        self.sync_subs_worker.file_synced.connect(self._on_single_file_synced)
        self.sync_subs_worker.sync_finished.connect(self._on_post_sync_finished)
        self.sync_subs_worker.start()

    def _on_single_file_synced(self, path: str, ok: bool, _msg: str) -> None:
        if ok:
            self._last_exported_path = path

    def _on_post_sync_finished(self, ok_count: int, total_count: int) -> None:
        self.progress_bar.setValue(100)
        banner = tr("sync_subs_done", self.lang, ok=ok_count, total=total_count)
        self.lbl_progress_status.setText(banner)
        self._log(banner)
        if ok_count > 0:
            self.btn_open_exported.setVisible(True)

    def closeEvent(self, event) -> None:
        self.device_timer.stop()
        self.thumb_mgr.cancel_pending()
        if self.auto_title_worker and self.auto_title_worker.isRunning():
            self.auto_title_worker.request_cancel()
            self.auto_title_worker.wait(1500)
        if self.sync_subs_worker and self.sync_subs_worker.isRunning():
            self.sync_subs_worker.request_cancel()
            self.sync_subs_worker.wait(2500)
        if self.monitor_worker and self.monitor_worker.isRunning():
            self.monitor_worker.wait(1500)
        if self.export_worker and self.export_worker.isRunning():
            self.export_worker.request_cancel()
            self.export_worker.wait(3000)
        super().closeEvent(event)
