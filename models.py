from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
import re


WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


def sanitize_filename(name: str) -> str:
    """Sanitize a string for safe Windows folder and file names (including reserved device names)."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " - ", name or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .-_")
    if not cleaned:
        return "Untitled"
    base_part, sep, rest = cleaned.partition(".")
    if base_part.upper() in WINDOWS_RESERVED_NAMES:
        cleaned = f"{base_part}_{sep}{rest}" if sep else f"{base_part}_"
    return cleaned


def format_bytes(num_bytes: int) -> str:
    """Format byte count into human-readable MB / GB."""
    if num_bytes <= 0:
        return "0 B"
    gb = num_bytes / (1024 ** 3)
    if gb >= 1.0:
        return f"{gb:.2f} GB"
    mb = num_bytes / (1024 ** 2)
    if mb >= 1.0:
        return f"{mb:.1f} MB"
    kb = num_bytes / 1024.0
    return f"{kb:.0f} KB"


def format_duration(seconds: float) -> str:
    """Format duration in seconds into 'Xh Ym' or 'Ym Zs'."""
    if seconds <= 0:
        return "0m"
    total = int(round(seconds))
    hrs = total // 3600
    mins = (total % 3600) // 60
    secs = total % 60
    if hrs > 0:
        return f"{hrs}h {mins:02d}m"
    if mins > 0:
        return f"{mins}m {secs:02d}s"
    return f"{secs}s"


@dataclass
class ToolPaths:
    adb: str = ""
    ffmpeg: str = ""
    ffprobe: str = ""

    @property
    def is_valid(self) -> bool:
        return bool(self.adb and self.ffmpeg)


@dataclass
class DeviceInfo:
    serial: str
    model: str
    android_version: str
    sdk_int: int
    is_rooted: bool
    hitv_roots: List[str] = field(default_factory=list)
    state: str = "device"
    hitv_pkg: str = "com.hitv.savita"


@dataclass
class ChunkRef:
    cache_id: int
    byte_offset: int
    length: int
    rel_path: str  # Relative to <DownloadRoot>/downloads, e.g. '7/25.0.1793301782610.v3.exo'


@dataclass
class SubtitleTrack:
    lang_abbr: str       # e.g. 'ar', 'en'
    lang_name: str       # e.g. 'Arabic', 'English'
    remote_path: str     # Full path on Android device
    online_hint: str = ""


@dataclass
class EpisodeItem:
    episode_id: str
    movie_id: str
    index_in_group: int          # 0-based position in sorted group
    native_ep_num: Optional[int] # From DB seriesNo if known, else None
    raw_episode_name: str
    duration_sec: float
    size_bytes: int
    status: str                  # 'Ready', 'Fast', 'Partial', 'Protected', 'Ghost'
    total_segments: int
    matched_segments: int
    chunks: List[ChunkRef] = field(default_factory=list)
    subtitles: Dict[str, SubtitleTrack] = field(default_factory=dict)
    downloads_root: str = ""
    created_ts_ms: int = 0
    selected: bool = True
    # Stage-2 lazy probing & fast thumbnail support (Non-Root mode)
    needs_probe: bool = False
    is_ghost: bool = False
    m3u8_cid: Optional[int] = None
    extinfs: List[float] = field(default_factory=list)
    preview_chunk: Optional[ChunkRef] = None
    session_key: str = ""
    sub_mtime_sec: float = 0.0
    is_retry_sub: bool = False
    # External subtitle attachment, TVMaze/Jikan episode title, per-episode snippet & exported file path
    external_sub_path: str = ""
    official_title: str = ""
    opening_snippet: str = ""
    exported_path: str = ""

    def effective_ep_number(self, start_ep: int, use_start_override: bool) -> int:
        if not use_start_override and self.native_ep_num is not None and self.native_ep_num > 0:
            return self.native_ep_num
        return start_ep + self.index_in_group


@dataclass
class MediaGroup:
    movie_id: str
    title: str
    raw_title: str
    is_series: bool
    season_number: int = 1
    start_ep_num: int = 1
    use_start_ep_override: bool = False
    is_nonroot_heuristic: bool = False
    episodes: List[EpisodeItem] = field(default_factory=list)
    thumbnail_path: Optional[str] = None
    subtitle_hint: str = ""
    download_date: str = ""
    is_ghost: bool = False
    season_verified: bool = False
    session_context: Optional[Dict[str, Any]] = None
    session_contexts: List[Dict[str, Any]] = field(default_factory=list)
    character_signature: List[str] = field(default_factory=list)
    franchise_cluster_id: str = ""

    @property
    def total_size_bytes(self) -> int:
        return sum(ep.size_bytes for ep in self.episodes)

    @property
    def total_duration_sec(self) -> float:
        return sum(ep.duration_sec for ep in self.episodes)

    @property
    def needs_probe(self) -> bool:
        return any(ep.needs_probe and not ep.is_ghost and ep.status != "Protected" for ep in self.episodes)

    @property
    def available_langs(self) -> List[str]:
        langs = set()
        for ep in self.episodes:
            langs.update(ep.subtitles.keys())
        ordered = []
        for pref in ("ar", "en"):
            if pref in langs:
                ordered.append(pref.upper())
        for other in sorted(langs):
            if other not in ("ar", "en"):
                ordered.append(other.upper())
        return ordered

    @property
    def overall_status(self) -> str:
        if self.is_ghost:
            return "Ghost"
        statuses = {ep.status for ep in self.episodes}
        if not statuses:
            return "Ghost"
        if statuses == {"Ready"}:
            return "Ready"
        if statuses <= {"Ready", "Fast"}:
            return "Fast" if "Fast" in statuses else "Ready"
        if "Protected" in statuses and "Ready" not in statuses and "Fast" not in statuses:
            return "Protected"
        if statuses == {"Ghost"}:
            return "Ghost"
        return "Partial"

    def preview_chunk_target(self) -> Optional[tuple[str, ChunkRef]]:
        """Pick one representative ~1MB chunk for instant 16:9 thumbnail extraction."""
        for ep in self.episodes:
            if ep.status in ("Protected", "Ghost") or not ep.downloads_root:
                continue
            if ep.chunks:
                idx = min(len(ep.chunks) - 1, max(0, int(len(ep.chunks) * 0.18)))
                for offset in range(0, min(12, len(ep.chunks))):
                    for cand_idx in (idx + offset, idx - offset):
                        if 0 <= cand_idx < len(ep.chunks) and ep.chunks[cand_idx].length >= 200_000:
                            return ep.downloads_root, ep.chunks[cand_idx]
                return ep.downloads_root, ep.chunks[idx]
            if ep.preview_chunk is not None:
                return ep.downloads_root, ep.preview_chunk
        return None
