from __future__ import annotations

import gc
import html
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Callable, Dict, List, Optional, Set, Tuple

from PySide6.QtCore import QThread, Signal

from adb_client import AdbClient, CancelledError, WIN_NO_WINDOW
from auto_namer import guard_output_path_length
from models import DeviceInfo, EpisodeItem, MediaGroup, sanitize_filename
from nonroot_scanner import NonRootScanner


_CUE_TS_RE = re.compile(
    r"(?:(\d{1,2}):)?(\d{2}):(\d{2})[.,](\d{3})\s*-->\s*(?:(\d{1,2}):)?(\d{2}):(\d{2})[.,](\d{3})"
)
_BIDI_CTRL_RE = re.compile(r"[\ufeff\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_TAG_RE = re.compile(r"<[^>]+>|\{\\?[^}]*\}")
_ARABIC_CHAR_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF]")


def _to_ms(hh: Optional[str], mm: str, ss: str, ms: str) -> int:
    return (int(hh or 0) * 3600 + int(mm) * 60 + int(ss)) * 1000 + int(ms)


def _fmt_srt_ms(total_ms: int) -> str:
    total_ms = max(0, int(total_ms))
    ms = total_ms % 1000
    s_tot = total_ms // 1000
    ss = s_tot % 60
    m_tot = s_tot // 60
    mm = m_tot % 60
    hh = m_tot // 60
    return f"{hh:02d}:{mm:02d}:{ss:02d},{ms:03d}"


def normalize_srt_bytes(raw_bytes: bytes, lang: str = "") -> str:
    """
    Clean & normalize subtitle files (SRT/WebVTT) before muxing:
      - Strips UTF-8 BOM (EF BB BF), WebVTT headers/cue settings, HTML/ASS formatting tags.
      - Fixes overlapping or inverted cue timestamps so subtitles never flicker/collide.
      - Prepends Unicode Right-to-Left Embedding (U+202B) on Arabic lines (lang == 'ar') so
        punctuation and mixed Arabic/English text render cleanly in VLC and all media players.
    """
    text = raw_bytes.decode("utf-8-sig", errors="replace")
    text = text.replace("\r\n", "\n").replace("\r", "\n")

    lines_raw = text.splitlines()
    if lines_raw and lines_raw[0].strip().upper().startswith("WEBVTT"):
        idx = 1
        while idx < len(lines_raw) and lines_raw[idx].strip():
            idx += 1
        lines_raw = lines_raw[idx:]

    cues: List[List[object]] = []  # [start_ms, end_ms, List[str]]
    curr_st: Optional[int] = None
    curr_en: Optional[int] = None
    curr_txt: List[str] = []
    in_note = False

    def _flush() -> None:
        nonlocal curr_st, curr_en, curr_txt
        if curr_st is not None and curr_en is not None and curr_txt:
            en_safe = curr_en if curr_en > curr_st else (curr_st + 1000)
            cues.append([curr_st, en_safe, list(curr_txt)])
        curr_st = None
        curr_en = None
        curr_txt = []

    is_ar = lang.strip().lower().startswith("ar")

    for raw_ln in lines_raw:
        ln = raw_ln.strip()
        if not ln:
            in_note = False
            _flush()
            continue
        if ln.upper().startswith("NOTE") and curr_st is None:
            in_note = True
            continue
        if in_note:
            continue

        m = _CUE_TS_RE.search(ln)
        if m:
            _flush()
            curr_st = _to_ms(m.group(1), m.group(2), m.group(3), m.group(4))
            curr_en = _to_ms(m.group(5), m.group(6), m.group(7), m.group(8))
            continue

        if curr_st is None:
            continue
        if ln.isdigit() and not curr_txt:
            continue

        cleaned = html.unescape(ln)
        cleaned = _TAG_RE.sub("", cleaned)
        cleaned = _BIDI_CTRL_RE.sub("", cleaned)
        cleaned = re.sub(r"[ \t]+", " ", cleaned).strip()
        if cleaned:
            if is_ar and _ARABIC_CHAR_RE.search(cleaned):
                cleaned = f"\u202B{cleaned}\u202C"
            elif is_ar:
                cleaned = f"\u202B{cleaned}\u202C"
            curr_txt.append(cleaned)

    _flush()

    if not cues:
        fallback = _BIDI_CTRL_RE.sub("", _TAG_RE.sub("", html.unescape(text))).strip()
        return (fallback + "\n") if fallback else ""

    cues.sort(key=lambda c: (int(c[0]), int(c[1])))
    for i in range(len(cues) - 1):
        st_i, en_i = int(cues[i][0]), int(cues[i][1])
        st_next = int(cues[i + 1][0])
        if en_i > st_next:
            if st_next > st_i + 150:
                cues[i][1] = max(st_i + 150, st_next - 10)
            else:
                cues[i][1] = max(st_i + 150, en_i)

    out_blocks: List[str] = []
    for idx_n, (st_ms, en_ms, t_lines) in enumerate(cues, 1):
        body = "\n".join(t_lines)  # type: ignore[arg-type]
        out_blocks.append(f"{idx_n}\n{_fmt_srt_ms(int(st_ms))} --> {_fmt_srt_ms(int(en_ms))}\n{body}")

    return "\n\n".join(out_blocks) + "\n"


def is_ffsubsync_available() -> bool:
    """Return True if the `ffsubsync` Python package is importable in this runtime."""
    try:
        import importlib.util
        return importlib.util.find_spec("ffsubsync") is not None
    except Exception:
        return False


def build_ffsubsync_args(
    video_path: str,
    sub_in_path: str,
    sub_out_path: str,
    ffmpeg_path: str = "",
) -> List[str]:
    """Build argument vector for `ffsubsync.ffsubsync.make_parser()`."""
    args: List[str] = [video_path, "-i", sub_in_path, "-o", sub_out_path]
    if ffmpeg_path and os.path.isfile(ffmpeg_path):
        args.extend(["--ffmpeg-path", os.path.dirname(os.path.abspath(ffmpeg_path))])
    return args


def build_ffsubsync_cmd(
    video_path: str,
    sub_in_path: str,
    sub_out_path: str,
    ffmpeg_path: str = "",
    ffsubsync_bin: Optional[str] = None,
) -> List[str]:
    """
    Build ffsubsync CLI/parser argument list (never uses `sys.executable -m ffsubsync` so
    frozen PyInstaller `.exe` builds never re-spawn the GUI executable).
    """
    prefix = [ffsubsync_bin] if ffsubsync_bin else ["ffsubsync"]
    return prefix + build_ffsubsync_args(video_path, sub_in_path, sub_out_path, ffmpeg_path=ffmpeg_path)


def run_ffsubsync(
    video_path: str,
    sub_in_path: str,
    sub_out_path: str,
    ffmpeg_path: str = "",
    timeout: int = 180,
) -> Tuple[bool, str]:
    """
    Execute `ffsubsync` directly in-process via its Python API inside a worker thread
    (safe inside PyInstaller frozen `.exe`; never spawns `sys.executable`).
    Builds a fresh ArgumentParser and resets `ffsubsync` / root logger handlers on every
    call so sequential batch runs across 12+ episodes never leak state or file handles.
    """
    _ = timeout
    if not is_ffsubsync_available():
        return False, "ffsubsync not installed"

    ffs_logger = logging.getLogger("ffsubsync")
    root_logger = logging.getLogger()
    saved_ffs_handlers = list(ffs_logger.handlers)
    saved_ffs_level = ffs_logger.level
    saved_root_handlers = list(root_logger.handlers)
    saved_root_level = root_logger.level

    try:
        from ffsubsync.ffsubsync import make_parser, run as ffs_run

        old_path = os.environ.get("PATH", "")
        if ffmpeg_path and os.path.isfile(ffmpeg_path):
            ff_dir = os.path.dirname(os.path.abspath(ffmpeg_path))
            if ff_dir not in old_path.split(os.pathsep):
                os.environ["PATH"] = ff_dir + os.pathsep + old_path

        parser = make_parser()
        parsed_args = parser.parse_args(
            build_ffsubsync_args(video_path, sub_in_path, sub_out_path, ffmpeg_path=ffmpeg_path)
        )
        res = ffs_run(parsed_args)
        retval = int((res or {}).get("retval", 0)) if isinstance(res, dict) else 0
        if retval == 0 and os.path.isfile(sub_out_path) and os.path.getsize(sub_out_path) > 10:
            return True, "synced"
        return False, f"ffsubsync retval={retval}"
    except BaseException as exc:
        return False, str(exc)
    finally:
        # Close and remove any transient handlers added during this ffsubsync run
        for h in list(ffs_logger.handlers):
            if h not in saved_ffs_handlers:
                try:
                    h.close()
                except Exception:
                    pass
                ffs_logger.removeHandler(h)
        ffs_logger.setLevel(saved_ffs_level)
        for h in list(root_logger.handlers):
            if h not in saved_root_handlers:
                try:
                    h.close()
                except Exception:
                    pass
                root_logger.removeHandler(h)
        root_logger.setLevel(saved_root_level)
        gc.collect()


def _terminate_process_tree(proc: Optional[subprocess.Popen]) -> None:
    """Immediately terminate an active subprocess and its full process tree on Windows."""
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
    except Exception:
        return
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=5,
                creationflags=WIN_NO_WINDOW,
            )
        except Exception:
            pass
    try:
        proc.kill()
    except Exception:
        pass
    try:
        proc.wait(timeout=3)
    except Exception:
        pass
    for pipe in (proc.stdout, proc.stderr):
        if pipe is not None:
            try:
                pipe.close()
            except Exception:
                pass


def resolve_unique_output_path(
    target_path: str,
    on_log: Optional[Callable[[str], None]] = None,
) -> Tuple[str, bool]:
    """
    Ensure `target_path` never silently overwrites an existing file on disk.
    If `target_path` already exists, appends `_dup1`, `_dup2`, ... before the extension
    and logs a clear warning. Returns `(resolved_path, was_collision)`.
    """
    if not os.path.exists(target_path):
        return target_path, False

    stem, ext = os.path.splitext(target_path)
    idx = 1
    while True:
        cand = f"{stem}_dup{idx}{ext}"
        if not os.path.exists(cand):
            if on_log:
                on_log(
                    f"WARNING: Target file '{os.path.basename(target_path)}' already exists — "
                    f"saving as '{os.path.basename(cand)}' to prevent overwrite."
                )
            return cand, True
        idx += 1


def build_output_path(output_root: str, group: MediaGroup, episode: EpisodeItem, container_ext: str) -> Tuple[str, str]:
    """Return (full_output_path, metadata_title) for a Movie or Series episode, guarded for Windows safety & <240 chars."""
    ext = container_ext.lower().lstrip(".")
    clean_show = sanitize_filename(group.title)

    if group.is_series:
        ep_num = episode.effective_ep_number(group.start_ep_num, group.use_start_ep_override)
        ep_code = f"S{group.season_number:02d}E{ep_num:02d}"
        folder_name = f"{clean_show} - Season {group.season_number:02d}"
        if episode.official_title and episode.official_title.strip():
            clean_ep_t = sanitize_filename(episode.official_title)
            meta_title = f"{clean_show} - {ep_code} - {clean_ep_t}"
        else:
            meta_title = f"{clean_show} - {ep_code}"
    else:
        folder_name = clean_show
        meta_title = clean_show

    out_file, _safe_stem = guard_output_path_length(output_root, folder_name, meta_title, ext)
    return out_file, meta_title


def build_sidecar_sub_path(out_media_path: str, lang_key: str, sub_ext: str = ".srt") -> str:
    """
    Build the external sidecar subtitle path alongside `out_media_path`:
      e.g. `Show - S01E01.mkv` -> `Show - S01E01.ar.srt`, `Show - S01E01.en.srt`.
    Media players (VLC, MPV, MPC-HC, PotPlayer) auto-discover matching `<stem>.<lang>.srt` files.
    """
    stem = os.path.splitext(out_media_path)[0]
    ext_clean = sub_ext if sub_ext.startswith(".") else f".{sub_ext}"
    return f"{stem}.{lang_key}{ext_clean}"


def remux_media_lossless(
    ffmpeg_path: str,
    ts_path: str,
    sub_paths: Dict[str, str],  # {'ar': path, 'en': path, 'ext': path}
    out_path: str,
    meta_title: str,
    container_ext: str = "mkv",
    audio_mode: str = "copy",  # 'copy' (default, zero delay) or 'enhanced'
    temp_dir: Optional[str] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    on_process_start: Optional[Callable[[Optional[subprocess.Popen]], None]] = None,
) -> List[str]:
    """
    Remux concatenated MPEG-TS into a clean standalone `.mkv` or `.mp4` containing ONLY
    lossless video (`-c:v copy`) + audio (`-sn` — NO subtitle tracks muxed inside the video),
    with `-copyts -start_at_zero` so video and audio stay 100% locked frame-for-frame:
      - audio_mode='copy' (default): bit-exact audio stream copy (`-c:a copy -bsf:a aac_adtstoasc`).
      - audio_mode='enhanced': single-pass frame-aligned volume normalization
        (`-af "aresample=async=1,dynaudnorm=f=150:g=15"`, AAC 256k 48kHz).
    Saves any provided `sub_paths` externally right alongside `out_path` (`<stem>.ar.srt`,
    `<stem>.en.srt`, `<stem>.ext.srt`/`.ass`) and returns the list of written sidecar paths.
    """
    ext = container_ext.lower().lstrip(".")
    mode = (audio_mode or "copy").strip().lower()
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)

    owns_temp = temp_dir is None
    work_dir = temp_dir or tempfile.mkdtemp(prefix="hitv_remux_")
    staged_out = os.path.join(work_dir, f"remux_staged.{ext}")
    written_sidecars: List[str] = []
    moved_output = False

    try:
        if cancel_check and cancel_check():
            raise CancelledError("Export cancelled.")

        cmd: List[str] = [
            ffmpeg_path,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-copyts",
            "-start_at_zero",
            "-i",
            ts_path,
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-sn",
            "-c:v",
            "copy",
        ]

        if mode == "enhanced":
            cmd.extend([
                "-af", "aresample=async=1,dynaudnorm=f=150:g=15",
                "-c:a", "aac",
                "-b:a", "256k",
                "-ar", "48000",
            ])
        else:
            cmd.extend(["-c:a", "copy", "-bsf:a", "aac_adtstoasc"])

        cmd.extend(["-metadata", f"title={meta_title}", "-metadata:s:a:0", "language=eng"])
        if ext == "mp4":
            cmd.extend(["-movflags", "+faststart"])
        cmd.append(staged_out)

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            creationflags=WIN_NO_WINDOW,
        )
        if on_process_start:
            on_process_start(proc)

        stderr_txt = ""
        started_t = time.monotonic()
        try:
            while True:
                if cancel_check and cancel_check():
                    _terminate_process_tree(proc)
                    raise CancelledError("Export cancelled.")
                if (time.monotonic() - started_t) > 600:
                    _terminate_process_tree(proc)
                    raise RuntimeError("FFmpeg remux timed out after 600s.")
                try:
                    _out_s, err_s = proc.communicate(timeout=0.2)
                    stderr_txt = err_s or ""
                    break
                except subprocess.TimeoutExpired:
                    continue
        finally:
            if on_process_start:
                on_process_start(None)

        if cancel_check and cancel_check():
            raise CancelledError("Export cancelled.")
        if proc.returncode != 0:
            raise RuntimeError(stderr_txt.strip() or f"FFmpeg exited with code {proc.returncode}")

        shutil.move(staged_out, out_path)
        moved_output = True

        # Save subtitles externally as sidecar files right next to the video file (never muxed inside)
        ordered_langs = [lg for lg in ("ar", "en", "ext") if lg in sub_paths and os.path.isfile(sub_paths[lg])]
        for lg in ordered_langs:
            if cancel_check and cancel_check():
                raise CancelledError("Export cancelled.")
            sp = sub_paths[lg]
            sub_ext = ".ass" if sp.lower().endswith(".ass") else ".srt"
            dst_sidecar = build_sidecar_sub_path(out_path, lg, sub_ext)
            staged_sub = os.path.join(work_dir, f"sidecar_{lg}{sub_ext}")
            shutil.copy2(sp, staged_sub)
            shutil.move(staged_sub, dst_sidecar)
            written_sidecars.append(dst_sidecar)

        return written_sidecars
    except CancelledError:
        if moved_output and os.path.exists(out_path):
            try:
                os.remove(out_path)
            except OSError:
                pass
        for sc in written_sidecars:
            if os.path.exists(sc):
                try:
                    os.remove(sc)
                except OSError:
                    pass
        raise
    finally:
        if owns_temp:
            shutil.rmtree(work_dir, ignore_errors=True)
        elif os.path.exists(staged_out):
            try:
                os.remove(staged_out)
            except OSError:
                pass


def _parse_ffprobe_duration(stream: dict, fallback_fmt_dur: float) -> float:
    """Extract stream duration in seconds from stream.duration, Matroska tags.DURATION, or format.duration."""
    raw_dur = stream.get("duration")
    if raw_dur is not None and str(raw_dur).strip() not in ("", "N/A"):
        try:
            return float(raw_dur)
        except (TypeError, ValueError):
            pass
    tags = stream.get("tags") or {}
    for k, v in tags.items():
        if str(k).upper() == "DURATION" and isinstance(v, str):
            m = re.match(r"^\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)\s*$", v)
            if m:
                return int(m.group(1)) * 3600.0 + int(m.group(2)) * 60.0 + float(m.group(3))
    return fallback_fmt_dur


def inspect_media_streams(ffprobe_path: str, media_path: str) -> Dict[str, object]:
    """Inspect duration, format/stream start_times, and per-type stream counts via ffprobe."""
    empty = {
        "probed": False,
        "duration_sec": 0.0,
        "audio_duration_sec": 0.0,
        "start_time": 0.0,
        "video_start_time": 0.0,
        "audio_start_time": 0.0,
        "total_streams": 0,
        "video_streams": 0,
        "audio_streams": 0,
        "valid_audio_streams": 0,
        "subtitle_streams": 0,
        "subtitle_langs": [],
    }
    if not ffprobe_path or not os.path.isfile(ffprobe_path) or not os.path.isfile(media_path):
        return empty
    res = subprocess.run(
        [ffprobe_path, "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", media_path],
        capture_output=True,
        text=True,
        timeout=20,
        creationflags=WIN_NO_WINDOW,
    )
    if res.returncode != 0 or not res.stdout:
        return empty
    try:
        info = json.loads(res.stdout)
        fmt = info.get("format", {})
        streams = info.get("streams", [])
        dur = float(fmt.get("duration", 0.0) or 0.0)
        start_t = float(fmt.get("start_time", 0.0) or 0.0)
        v_streams = [s for s in streams if s.get("codec_type") == "video"]
        a_streams = [s for s in streams if s.get("codec_type") == "audio"]
        s_streams = [s for s in streams if s.get("codec_type") == "subtitle"]
        v_start = float(v_streams[0].get("start_time", start_t) or 0.0) if v_streams else 0.0
        a_start = float(a_streams[0].get("start_time", start_t) or 0.0) if a_streams else 0.0
        a_durs = [_parse_ffprobe_duration(s, dur) for s in a_streams]
        valid_a_durs = [d for d in a_durs if d > 0.0]
        audio_dur = max(valid_a_durs) if valid_a_durs else 0.0
        s_langs = [
            str((s.get("tags") or {}).get("language", "und"))
            for s in s_streams
        ]
        return {
            "probed": True,
            "duration_sec": dur,
            "audio_duration_sec": audio_dur,
            "start_time": start_t,
            "video_start_time": v_start,
            "audio_start_time": a_start,
            "total_streams": len(streams),
            "video_streams": len(v_streams),
            "audio_streams": len(a_streams),
            "valid_audio_streams": len(valid_a_durs),
            "subtitle_streams": len(s_streams),
            "subtitle_langs": s_langs,
        }
    except Exception:
        return empty


def verify_exported_media(
    ffprobe_path: str,
    media_path: str,
    expected_sub_count: int = 0,
    require_audio: bool = True,
) -> Dict[str, object]:
    """
    Post-export verification using ffprobe: guarantees a valid video stream, at least one
    valid audio stream (codec_type == 'audio', duration > 0), and every expected soft-embedded
    subtitle stream exist in the output file.
    """
    stats = inspect_media_streams(ffprobe_path, media_path)
    if not stats["probed"]:
        return stats
    if int(stats["video_streams"]) < 1:
        raise RuntimeError("Post-export ffprobe check failed: output contains 0 video streams.")
    if require_audio and (
        int(stats.get("valid_audio_streams", stats.get("audio_streams", 0))) < 1
        or float(stats.get("audio_duration_sec", 0.0)) <= 0.0
    ):
        raise RuntimeError(
            "Missing audio track: post-export ffprobe verification found no valid audio stream (duration > 0)."
        )
    if expected_sub_count > 0 and int(stats["subtitle_streams"]) < expected_sub_count:
        raise RuntimeError(
            f"Post-export ffprobe check failed: expected {expected_sub_count} embedded subtitle stream(s), "
            f"found {stats['subtitle_streams']}."
        )
    return stats


def probe_media_file(ffprobe_path: str, media_path: str) -> Tuple[float, int]:
    """Return (duration_sec, stream_count) using ffprobe if available."""
    stats = inspect_media_streams(ffprobe_path, media_path)
    return float(stats["duration_sec"]), int(stats["total_streams"])


def backup_subtitle_file(sub_path: str) -> Optional[str]:
    """
    Create a `.bak` backup copy alongside `sub_path` (e.g. `movie.ar.srt.bak`) before
    overwriting during subtitle sync/shift. Preserves an existing `.bak` untouched.
    """
    if not sub_path or not os.path.isfile(sub_path):
        return None
    bak_path = f"{sub_path}.bak"
    if not os.path.exists(bak_path):
        shutil.copy2(sub_path, bak_path)
    return bak_path


def _discover_sidecar_subtitles(media_path: str) -> List[str]:
    """Find external sidecar subtitle files (`<stem>.ar.srt`, `<stem>.en.srt`, `<stem>.srt`, etc.) next to `media_path`."""
    stem = os.path.splitext(os.path.abspath(media_path))[0]
    folder = os.path.dirname(stem)
    base_prefix = os.path.basename(stem)
    if not os.path.isdir(folder):
        return []
    found: List[str] = []
    for entry in sorted(os.listdir(folder)):
        low = entry.lower()
        if not (low.endswith(".srt") or low.endswith(".ass")):
            continue
        if entry == f"{base_prefix}.srt" or entry == f"{base_prefix}.ass" or entry.startswith(f"{base_prefix}."):
            full_p = os.path.join(folder, entry)
            if os.path.isfile(full_p) and os.path.getsize(full_p) > 10:
                found.append(full_p)
    return found


def sync_exported_file_subtitles(
    ffmpeg_path: str,
    ffprobe_path: str,
    media_path: str,
    on_log: Optional[Callable[[str], None]] = None,
) -> Tuple[int, str]:
    """
    One-click post-export subtitle sync on an exported `.mkv` or `.mp4` file on disk:
      - Prefers external sidecar subtitle files (`<stem>.ar.srt`, `<stem>.en.srt`, etc.) next
        to `media_path` and updates them atomically in-place without touching the video container.
      - Falls back to syncing embedded subtitle streams if syncing a legacy muxed file.
    Returns `(synced_track_count, status_message)`.
    """
    if not ffmpeg_path or not os.path.isfile(ffmpeg_path):
        raise RuntimeError("FFmpeg executable not found.")
    if not os.path.isfile(media_path):
        raise RuntimeError(f"File not found: {media_path}")
    if not is_ffsubsync_available():
        raise RuntimeError("ffsubsync is not available in this runtime.")

    ext = os.path.splitext(media_path)[1].lower().lstrip(".") or "mkv"
    if ext not in ("mkv", "mp4"):
        raise RuntimeError(f"Unsupported container format '.{ext}' (expected .mkv or .mp4).")

    probe_res = subprocess.run(
        [ffprobe_path, "-v", "quiet", "-print_format", "json", "-show_streams", media_path],
        capture_output=True,
        text=True,
        timeout=20,
        creationflags=WIN_NO_WINDOW,
    )
    if probe_res.returncode != 0 or not probe_res.stdout:
        raise RuntimeError("ffprobe failed to inspect media streams.")
    streams = json.loads(probe_res.stdout).get("streams", [])
    sub_streams = [s for s in streams if s.get("codec_type") == "subtitle"]
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    if not audio_streams:
        raise RuntimeError("No audio stream found to align subtitles against.")

    sidecars = _discover_sidecar_subtitles(media_path)
    if not sidecars and not sub_streams:
        raise RuntimeError("No external sidecar (.srt/.ass) or embedded subtitle tracks found for this file.")

    temp_dir = tempfile.mkdtemp(prefix="hitv_subsync_")
    try:
        ref_audio = os.path.join(temp_dir, "ref_audio.mkv")
        a_cmd = [
            ffmpeg_path, "-y", "-hide_banner", "-loglevel", "error",
            "-i", media_path, "-vn", "-sn", "-dn", "-map", "0:a:0", "-c:a", "copy", ref_audio,
        ]
        a_res = subprocess.run(a_cmd, capture_output=True, text=True, timeout=120, creationflags=WIN_NO_WINDOW)
        if a_res.returncode != 0 or not os.path.isfile(ref_audio):
            raise RuntimeError(a_res.stderr.strip() or "Failed to extract audio reference.")

        # Mode A: Sync external sidecar subtitle files in-place (clean standalone MKV untouched!)
        if sidecars:
            synced_ok = 0
            for idx_s, sc_path in enumerate(sidecars):
                sub_ext = os.path.splitext(sc_path)[1] or ".srt"
                staged_sync = os.path.join(temp_dir, f"sidecar_{idx_s}.synced{sub_ext}")
                ok_sync, msg_sync = run_ffsubsync(
                    video_path=ref_audio,
                    sub_in_path=sc_path,
                    sub_out_path=staged_sync,
                    ffmpeg_path=ffmpeg_path,
                )
                bname = os.path.basename(sc_path)
                if ok_sync:
                    backup_subtitle_file(sc_path)
                    shutil.move(staged_sync, sc_path)
                    synced_ok += 1
                if on_log:
                    on_log(f"  {bname}: {'Synced' if ok_sync else f'Fallback ({msg_sync})'}")
            return synced_ok, f"Synced {synced_ok}/{len(sidecars)} external subtitle file(s)"

        synced_files: List[Tuple[str, str, str, bool, str]] = []  # (path, iso3, title, is_default, codec)
        synced_ok = 0
        for s_idx, s_info in enumerate(sub_streams):
            tags = s_info.get("tags") or {}
            disp = s_info.get("disposition") or {}
            iso3 = str(tags.get("language") or "und")
            title = str(tags.get("title") or ("Arabic" if iso3 == "ara" else ("English" if iso3 == "eng" else f"Track {s_idx + 1}")))
            is_def = bool(disp.get("default", 0))
            orig_codec = str(s_info.get("codec_name") or "srt").lower()
            is_ass = orig_codec in ("ass", "ssa")
            sub_ext = "ass" if is_ass else "srt"

            raw_sub = os.path.join(temp_dir, f"track_{s_idx}.{sub_ext}")
            out_sub = os.path.join(temp_dir, f"track_{s_idx}.synced.{sub_ext}")
            ex_res = subprocess.run(
                [ffmpeg_path, "-y", "-hide_banner", "-loglevel", "error", "-i", media_path, "-map", f"0:s:{s_idx}", raw_sub],
                capture_output=True,
                text=True,
                timeout=60,
                creationflags=WIN_NO_WINDOW,
            )
            if ex_res.returncode != 0 or not os.path.isfile(raw_sub):
                raise RuntimeError(ex_res.stderr.strip() or f"Failed to extract subtitle track {s_idx}.")

            ok_sync, msg_sync = run_ffsubsync(
                video_path=ref_audio,
                sub_in_path=raw_sub,
                sub_out_path=out_sub,
                ffmpeg_path=ffmpeg_path,
            )
            chosen_sub = out_sub if ok_sync else raw_sub
            if ok_sync:
                synced_ok += 1
            if on_log:
                on_log(f"  Track {s_idx + 1} ({iso3}): {'Synced' if ok_sync else f'Fallback ({msg_sync})'}")
            synced_files.append((chosen_sub, iso3, title, is_def, ("mov_text" if ext == "mp4" else ("ass" if is_ass else "srt"))))

        staged_out = os.path.join(temp_dir, f"resynced.{ext}")
        mux_cmd: List[str] = [
            ffmpeg_path, "-y", "-hide_banner", "-loglevel", "error",
            "-i", media_path,
        ]
        for sp, _iso, _ttl, _def, _cdc in synced_files:
            if not sp.lower().endswith(".ass"):
                mux_cmd.extend(["-sub_charenc", "UTF-8"])
            mux_cmd.extend(["-i", sp])

        mux_cmd.extend(["-map", "0:v:0", "-map", "0:a:0?"])
        for s_idx in range(len(synced_files)):
            mux_cmd.extend(["-map", f"{s_idx + 1}:0"])

        mux_cmd.extend(["-c:v", "copy", "-c:a", "copy"])
        for s_idx, (_sp, iso3, title, is_def, codec_name) in enumerate(synced_files):
            mux_cmd.extend([
                f"-c:s:{s_idx}", codec_name,
                f"-metadata:s:s:{s_idx}", f"language={iso3}",
                f"-metadata:s:s:{s_idx}", f"title={title}",
                f"-disposition:s:{s_idx}", ("default" if is_def else "0"),
            ])
        if ext == "mp4":
            mux_cmd.extend(["-movflags", "+faststart"])
        mux_cmd.append(staged_out)

        m_res = subprocess.run(mux_cmd, capture_output=True, text=True, timeout=300, creationflags=WIN_NO_WINDOW)
        if m_res.returncode != 0 or not os.path.isfile(staged_out):
            raise RuntimeError(m_res.stderr.strip() or "FFmpeg remux failed after subtitle sync.")

        verify_exported_media(ffprobe_path, staged_out, expected_sub_count=len(synced_files))
        shutil.move(staged_out, media_path)
        return synced_ok, f"Synced {synced_ok}/{len(synced_files)} track(s)"
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def export_episode(
    adb: AdbClient,
    ffmpeg_path: str,
    ffprobe_path: str,
    device: DeviceInfo,
    group: MediaGroup,
    episode: EpisodeItem,
    output_root: str,
    container_ext: str = "mkv",
    audio_mode: str = "copy",
    auto_sync_subs: bool = False,
    label_prefix: str = "",
    on_chunk_progress: Optional[Callable[[int, int], None]] = None,
    on_stage: Optional[Callable[[int, str], None]] = None,
    on_log: Optional[Callable[[str], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    on_process_start: Optional[Callable[[Optional[subprocess.Popen]], None]] = None,
) -> Tuple[str, Dict[str, object], List[str], str]:
    """
    Export a single `EpisodeItem` inside its own dedicated isolated temporary workspace
    (`tempfile.mkdtemp(prefix=f"hitv_ep_{episode.episode_id}_")`), guaranteeing zero
    temp-file or subtitle collisions across multi-episode batch exports and cleaning up
    `temp_dir` unconditionally in a `finally:` block.
    Returns `(out_file, verified_stats, embedded_sub_keys, temp_dir_used)`.
    """
    ext = container_ext.lower().lstrip(".")
    mode = (audio_mode or "copy").strip().lower()
    raw_out_file, meta_title = build_output_path(output_root, group, episode, ext)
    out_file, _was_dup = resolve_unique_output_path(raw_out_file, on_log=on_log)
    prefix = label_prefix or f"{meta_title}.{ext}"

    if not episode.chunks:
        raise RuntimeError("No playable video chunks resolved.")

    safe_ep_tag = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(episode.episode_id or "ep"))
    temp_dir = tempfile.mkdtemp(prefix=f"hitv_ep_{safe_ep_tag}_")

    try:
        tmp_ts = os.path.join(temp_dir, f"ep_{safe_ep_tag}.ts")
        local_subs: Dict[str, str] = {}

        if on_log:
            on_log(
                f"{prefix} -> Streaming {len(episode.chunks)} chunks ({episode.size_bytes / 1024 / 1024:.1f} MiB)..."
            )

        actual_b = adb.stream_chunks_to_file(
            serial=device.serial,
            downloads_root=episode.downloads_root,
            chunks=episode.chunks,
            dst_file=tmp_ts,
            as_root=device.is_rooted,
            batch_size=180,
            progress_cb=on_chunk_progress,
            cancel_check=cancel_check,
        )

        expected_b = sum(c.length for c in episode.chunks)
        if episode.status == "Ready" and actual_b != expected_b:
            raise RuntimeError(f"Byte count mismatch ({actual_b:,} != {expected_b:,} bytes)")

        # Pull Arabic & English subtitles (read-only) into this episode's isolated temp_dir
        for lg in ("ar", "en"):
            if cancel_check and cancel_check():
                raise CancelledError("Export cancelled.")
            sub_tr = episode.subtitles.get(lg)
            if not sub_tr:
                continue
            raw_sub = adb.exec_out_bytes(
                device.serial,
                f"cat '{sub_tr.remote_path}'",
                as_root=device.is_rooted,
                timeout=20,
            )
            clean_srt = normalize_srt_bytes(raw_sub, lang=lg)
            if len(clean_srt) > 10:
                srt_file = os.path.join(temp_dir, f"ep_{safe_ep_tag}.{lg}.srt")
                with open(srt_file, "w", encoding="utf-8", newline="\n") as sf:
                    sf.write(clean_srt)
                local_subs[lg] = srt_file

        # Attach user-selected external local .srt / .ass subtitle into isolated temp_dir
        if episode.external_sub_path and os.path.isfile(episode.external_sub_path):
            ext_lower = os.path.splitext(episode.external_sub_path)[1].lower()
            if ext_lower == ".ass":
                ext_copy = os.path.join(temp_dir, f"ep_{safe_ep_tag}.ext.ass")
                shutil.copy2(episode.external_sub_path, ext_copy)
                local_subs["ext"] = ext_copy
            else:
                with open(episode.external_sub_path, "rb") as ef:
                    raw_ext = ef.read()
                is_ar_ext = bool(_ARABIC_CHAR_RE.search(raw_ext.decode("utf-8-sig", errors="replace")))
                clean_ext = normalize_srt_bytes(raw_ext, lang=("ar" if is_ar_ext else "en"))
                if len(clean_ext) > 10:
                    ext_srt = os.path.join(temp_dir, f"ep_{safe_ep_tag}.ext.srt")
                    with open(ext_srt, "w", encoding="utf-8", newline="\n") as sf:
                        sf.write(clean_ext)
                    local_subs["ext"] = ext_srt

        # Optional opt-in waveform Auto-Sync via ffsubsync (strictly inside episode temp_dir)
        if auto_sync_subs and local_subs:
            if is_ffsubsync_available():
                if on_stage:
                    on_stage(93, f"{prefix} — Auto-syncing subtitles via ffsubsync...")
                for lg_key, sp_in in list(local_subs.items()):
                    if cancel_check and cancel_check():
                        raise CancelledError("Export cancelled.")
                    ext_s = os.path.splitext(sp_in)[1] or ".srt"
                    sp_synced = os.path.join(temp_dir, f"ep_{safe_ep_tag}.{lg_key}.synced{ext_s}")
                    ok_sync, msg_sync = run_ffsubsync(
                        video_path=tmp_ts,
                        sub_in_path=sp_in,
                        sub_out_path=sp_synced,
                        ffmpeg_path=ffmpeg_path,
                    )
                    if ok_sync:
                        local_subs[lg_key] = sp_synced
                        if on_log:
                            on_log(f"{prefix} -> Auto-Sync ({lg_key.upper()}): OK")
                    else:
                        if on_log:
                            on_log(f"{prefix} -> Auto-Sync ({lg_key.upper()}) fallback ({msg_sync})")
            else:
                if on_log:
                    on_log(f"{prefix} -> Auto-Sync skipped (ffsubsync unavailable — using original timing)")

        mode_lbl = "Enhanced Audio" if mode == "enhanced" else "Original Copy"
        if on_stage:
            on_stage(96, f"{prefix} — FFmpeg remux ({ext.upper()} · {mode_lbl})...")

        written_sidecars = remux_media_lossless(
            ffmpeg_path=ffmpeg_path,
            ts_path=tmp_ts,
            sub_paths=local_subs,
            out_path=out_file,
            meta_title=meta_title,
            container_ext=ext,
            audio_mode=mode,
            temp_dir=temp_dir,
            cancel_check=cancel_check,
            on_process_start=on_process_start,
        )

        stats = verify_exported_media(
            ffprobe_path,
            out_file,
            expected_sub_count=0,
            require_audio=True,
        )
        if len(written_sidecars) != len(local_subs):
            raise RuntimeError(
                f"Sidecar subtitle write mismatch: expected {len(local_subs)}, wrote {len(written_sidecars)}."
            )
        episode.exported_path = out_file
        return out_file, stats, list(local_subs.keys()), temp_dir
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


class ExportWorker(QThread):
    """Background QThread executing on-demand lazy probing (if needed), read-only ADB streaming, and lossless remuxing."""

    log_message = Signal(str)
    progress_updated = Signal(int, int, str)  # (overall_pct 0..100, ep_pct 0..100, status_label)
    episode_done = Signal(str, bool, str)     # (episode_id, success, message)
    session_probed = Signal()                 # Notifies GUI to refresh probed card sizes/statuses
    export_finished = Signal(int, int, bool)  # (succeeded_count, total_count, was_cancelled)

    def __init__(
        self,
        adb: AdbClient,
        ffmpeg_path: str,
        ffprobe_path: str,
        device: DeviceInfo,
        jobs: List[Tuple[MediaGroup, EpisodeItem]],
        output_root: str,
        container_ext: str = "mkv",
        audio_mode: str = "copy",
        auto_sync_subs: bool = False,
        all_groups: Optional[List[MediaGroup]] = None,
        parent=None,
    ):
        super().__init__(parent)
        self.adb = adb
        self.ffmpeg_path = ffmpeg_path
        self.ffprobe_path = ffprobe_path
        self.device = device
        self.jobs = jobs
        self.output_root = output_root
        self.container_ext = container_ext.lower().lstrip(".")
        self.audio_mode = (audio_mode or "copy").strip().lower()
        self.auto_sync_subs = bool(auto_sync_subs)
        self.all_groups = all_groups if all_groups is not None else list({id(g): g for g, _e in jobs}.values())
        self._cancelled = False
        self._proc_lock = threading.Lock()
        self._active_proc: Optional[subprocess.Popen] = None

    def _set_active_proc(self, proc: Optional[subprocess.Popen]) -> None:
        with self._proc_lock:
            self._active_proc = proc
            should_kill = self._cancelled and proc is not None
        if should_kill:
            _terminate_process_tree(proc)

    def request_cancel(self) -> None:
        self._cancelled = True
        with self._proc_lock:
            proc = self._active_proc
        if proc is not None:
            _terminate_process_tree(proc)

    def is_cancelled(self) -> bool:
        return self._cancelled

    def run(self) -> None:
        total_jobs = len(self.jobs)
        if total_jobs == 0:
            self.export_finished.emit(0, 0, False)
            return

        unprobed_groups = list({id(g): g for g, ep in self.jobs if ep.needs_probe}.values())
        if unprobed_groups and not self.device.is_rooted:
            try:
                self.log_message.emit(
                    f"Stage 2 Lazy Probe: Resolving exact MPEG-TS chunks for {len(unprobed_groups)} selected title(s)..."
                )
                scanner = NonRootScanner(self.adb)

                def _on_probe_msg(msg: str) -> None:
                    self.progress_updated.emit(2, 0, msg)
                    self.log_message.emit(msg)

                scanner.probe_session_for_groups(
                    device=self.device,
                    target_groups=unprobed_groups,
                    all_groups=self.all_groups,
                    progress_cb=_on_probe_msg,
                    cancel_check=self.is_cancelled,
                )
                self.session_probed.emit()
            except CancelledError:
                self.log_message.emit("Export cancelled during Stage 2 probing.")
                self.export_finished.emit(0, total_jobs, True)
                return
            except Exception as exc:
                self.log_message.emit(f"Stage 2 probing error: {exc}")
                self.export_finished.emit(0, total_jobs, False)
                return

        os.makedirs(self.output_root, exist_ok=True)
        succeeded = 0
        seen_batch_targets: Set[str] = set()

        try:
            for idx, (grp, ep) in enumerate(self.jobs, 1):
                if self._cancelled:
                    break

                out_file, meta_title = build_output_path(self.output_root, grp, ep, self.container_ext)
                norm_target = os.path.normcase(os.path.abspath(out_file))
                is_batch_dup = norm_target in seen_batch_targets
                if is_batch_dup:
                    self.log_message.emit(
                        f"WARNING: Multiple items resolved to '{os.path.basename(out_file)}' — "
                        "applying automatic _dup suffix to prevent overwrite."
                    )
                else:
                    seen_batch_targets.add(norm_target)

                label_prefix = f"[{idx}/{total_jobs}] {meta_title}.{self.container_ext}"

                # Skip if already exported cleanly with matching duration and external sidecar subtitles
                if (
                    not is_batch_dup
                    and os.path.isfile(out_file)
                    and os.path.getsize(out_file) > 5_000_000
                    and not ep.external_sub_path
                    and not self.auto_sync_subs
                ):
                    stats = inspect_media_streams(self.ffprobe_path, out_file)
                    dur = float(stats["duration_sec"])
                    subs_ok = all(
                        os.path.isfile(build_sidecar_sub_path(out_file, lg, ".srt"))
                        for lg in ("ar", "en")
                        if lg in ep.subtitles
                    )
                    vid_ok = (not stats["probed"]) or int(stats["video_streams"]) >= 1
                    if vid_ok and subs_ok and dur > 0 and (ep.duration_sec <= 0 or abs(dur - ep.duration_sec) < 15.0):
                        ep.exported_path = out_file
                        sz_mib = os.path.getsize(out_file) / (1024 * 1024)
                        sc_cnt = len(_discover_sidecar_subtitles(out_file))
                        msg = (
                            f"Skipped (already exported: {sz_mib:.1f} MiB, {dur/60:.1f} min, "
                            f"V:{stats['video_streams']} A:{stats['audio_streams']} | Sidecar Subs:{sc_cnt})"
                        )
                        self.log_message.emit(f"{label_prefix} -> {msg}")
                        overall_pct = int(round((idx / total_jobs) * 100))
                        self.progress_updated.emit(overall_pct, 100, f"{label_prefix} (Already exists)")
                        self.episode_done.emit(ep.episode_id, True, out_file)
                        succeeded += 1
                        continue

                if not ep.chunks:
                    self.log_message.emit(f"{label_prefix} -> ERROR: No playable video chunks resolved.")
                    self.episode_done.emit(ep.episode_id, False, "No chunks")
                    continue

                def on_chunk_prog(done_b: int, tot_b: int, job_i: int = idx - 1, pfx: str = label_prefix) -> None:
                    ep_p = int(min(92, round((done_b / max(1, tot_b)) * 92)))
                    ov_p = int(round(((job_i + (ep_p / 100.0)) / total_jobs) * 100))
                    self.progress_updated.emit(
                        ov_p,
                        ep_p,
                        f"{pfx} — Pulling {done_b / 1024 / 1024:.1f} / {tot_b / 1024 / 1024:.1f} MiB",
                    )

                def on_stage_prog(ep_pct: int, text: str, job_i: int = idx - 1) -> None:
                    ov_p = int(round(((job_i + (ep_pct / 100.0)) / total_jobs) * 100))
                    self.progress_updated.emit(ov_p, ep_pct, text)

                try:
                    exported_path, stats, sub_keys, _tdir = export_episode(
                        adb=self.adb,
                        ffmpeg_path=self.ffmpeg_path,
                        ffprobe_path=self.ffprobe_path,
                        device=self.device,
                        group=grp,
                        episode=ep,
                        output_root=self.output_root,
                        container_ext=self.container_ext,
                        audio_mode=self.audio_mode,
                        auto_sync_subs=self.auto_sync_subs,
                        label_prefix=label_prefix,
                        on_chunk_progress=on_chunk_prog,
                        on_stage=on_stage_prog,
                        on_log=self.log_message.emit,
                        cancel_check=self.is_cancelled,
                        on_process_start=self._set_active_proc,
                    )
                    dur = float(stats["duration_sec"])
                    out_mib = os.path.getsize(exported_path) / (1024 * 1024)
                    subs_tag = ("+".join(k.upper() for k in sub_keys) + " external") if sub_keys else "NONE"
                    if stats["probed"]:
                        verify_str = (
                            f"V:{stats['video_streams']} A:{stats['audio_streams']} "
                            f"S:{stats['subtitle_streams']} | Start:{float(stats['start_time']):.2f}s"
                        )
                    else:
                        verify_str = "ffprobe unavailable"
                    self.log_message.emit(
                        f"{label_prefix} -> OK ({out_mib:.1f} MiB | {dur/60:.1f} min | Subs: {subs_tag} | {verify_str})"
                    )
                    self.progress_updated.emit(int(round((idx / total_jobs) * 100)), 100, f"{label_prefix} — Complete")
                    self.episode_done.emit(ep.episode_id, True, exported_path)
                    succeeded += 1

                except CancelledError:
                    self.log_message.emit(f"{label_prefix} -> Cancelled by user.")
                    self.episode_done.emit(ep.episode_id, False, "Cancelled")
                    break
                except Exception as exc:
                    self.log_message.emit(f"{label_prefix} -> FAILED: {exc}")
                    self.episode_done.emit(ep.episode_id, False, str(exc))
        finally:
            self.export_finished.emit(succeeded, total_jobs, self._cancelled)
