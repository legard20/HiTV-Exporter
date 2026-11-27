from __future__ import annotations

import base64
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from typing import Callable, Dict, List, Optional, Set, Tuple

import numpy as np
import webrtcvad

from adb_client import AdbClient, CancelledError, WIN_NO_WINDOW
from models import ChunkRef, DeviceInfo, EpisodeItem, MediaGroup
from probe_cache import ProbeCache


_STT_STOPWORDS: Set[str] = {
    "the", "and", "you", "that", "this", "for", "are", "with", "have", "not", "what", "your",
    "from", "they", "will", "all", "can", "just", "her", "was", "one", "our", "out", "who",
    "get", "has", "him", "his", "how", "man", "new", "now", "old", "see", "two", "way", "boy",
    "did", "its", "let", "put", "say", "she", "too", "use", "here", "there", "where", "when",
    "know", "like", "time", "well", "were", "been", "good", "news", "everyone",
}


def extract_stt_tfidf_features(text: str) -> Counter:
    """
    Extract word (`w:<word>`, weight 1.5) and character 5-gram (`c:<5gram>`, weight 0.4)
    features so exact dialogue words AND phonetic near-homophones both contribute cleanly.
    """
    clean = re.sub(r"[^a-z0-9\s]", " ", (text or "").lower())
    words = [w for w in clean.split() if len(w) >= 3 and w not in _STT_STOPWORDS]
    feats: Counter = Counter()
    for w in words:
        feats[f"w:{w}"] += 1.5
    joined = " ".join(words)
    for i in range(max(0, len(joined) - 4)):
        feats[f"c:{joined[i : i + 5]}"] += 0.4
    return feats


def build_constrained_phrases(
    cues_list: List[List[Tuple[float, float, str]]],
    lo_sec: float,
    hi_sec: float,
    max_phrases: int = 320,
) -> List[str]:
    """
    Build clean 2-to-7-word English dialogue phrases from candidate episodes' subtitles
    in `[lo_sec, hi_sec]` for Windows SAPI `GrammarBuilder(Choices)`.
    """
    seen: Set[str] = set()
    phrases: List[str] = []
    per_ep_cap = max(12, max_phrases // max(1, len(cues_list)))
    for cues in cues_list:
        added_ep = 0
        for st, _en, txt in cues:
            if st < lo_sec or st > hi_sec:
                continue
            line = re.sub(r"[\(\[][^)\]]*[\)\]]", " ", txt or "")
            line = re.sub(r"[^A-Za-z0-9'\s]", " ", line)
            words = [w for w in line.split() if len(w) >= 2]
            if 2 <= len(words) <= 7:
                ph = " ".join(words).strip()
                low = ph.lower()
                if len(ph) >= 6 and low not in seen:
                    seen.add(low)
                    phrases.append(ph)
                    added_ep += 1
                    if added_ep >= per_ep_cap or len(phrases) >= max_phrases:
                        break
        if len(phrases) >= max_phrases:
            break
    return phrases


def compute_stt_tfidf_similarity(
    ep_snippets: List[str],
    pl_transcripts: List[str],
) -> List[List[float]]:
    """
    Compute `(n_episodes x n_playlists)` TF-IDF word + character-5gram cosine similarity matrix.
    """
    n_ep = len(ep_snippets)
    n_pl = len(pl_transcripts)
    if n_ep == 0 or n_pl == 0:
        return []

    ep_feats = [extract_stt_tfidf_features(s) for s in ep_snippets]
    pl_feats = [extract_stt_tfidf_features(t) for t in pl_transcripts]

    df: Counter = Counter()
    for fc in ep_feats:
        for k in fc:
            df[k] += 1
    total_docs = max(1, n_ep)

    def _to_vec(fc: Counter) -> Dict[str, float]:
        vec: Dict[str, float] = {}
        norm_sq = 0.0
        for k, cnt in fc.items():
            if cnt <= 0:
                continue
            idf = math.log((1.0 + total_docs) / (1.0 + df.get(k, 0))) + 1.0
            val = (1.0 + math.log(cnt)) * idf
            vec[k] = val
            norm_sq += val * val
        norm = math.sqrt(norm_sq) if norm_sq > 0.0 else 1.0
        return {k: v / norm for k, v in vec.items()}

    ep_vecs = [_to_vec(fc) for fc in ep_feats]
    pl_vecs = [_to_vec(fc) for fc in pl_feats]

    def _cosine(v1: Dict[str, float], v2: Dict[str, float]) -> float:
        if not v1 or not v2:
            return 0.0
        if len(v1) > len(v2):
            v1, v2 = v2, v1
        return sum(val * v2.get(k, 0.0) for k, val in v1.items())

    return [[_cosine(ep_vecs[i], pl_vecs[j]) for j in range(n_pl)] for i in range(n_ep)]


def transcribe_wavs_windows_sapi(
    wav_paths: Dict[int, str],  # {m3u8_cid: wav_path}
    phrases: Optional[List[str]] = None,
    timeout: int = 240,
) -> Dict[int, str]:
    """
    Zero-MB offline Windows `.NET System.Speech.Recognition.SpeechRecognitionEngine` runner.
    Loads BOTH a constrained `Grammar(GrammarBuilder(Choices))` (built from candidate episode
    subtitle lines) AND `DictationGrammar` in parallel (`MaxDegreeOfParallelism = 8`).
    Returns `{m3u8_cid: recognized_text}` (or `{}` on non-Windows / missing speech pack).
    """
    if sys.platform != "win32" or not wav_paths:
        return {}

    with tempfile.TemporaryDirectory(prefix="hitv_sapi_") as td:
        wav_json = os.path.join(td, "wavs.json")
        phr_json = os.path.join(td, "phrases.json")
        out_json = os.path.join(td, "stt_out.json")
        ps1_path = os.path.join(td, "run_sapi.ps1")

        wav_payload = {str(k): os.path.abspath(v) for k, v in wav_paths.items() if os.path.isfile(v)}
        if not wav_payload:
            return {}

        with open(wav_json, "w", encoding="utf-8") as f:
            json.dump(wav_payload, f)
        with open(phr_json, "w", encoding="utf-8") as f:
            json.dump(list(phrases or [])[:350], f)

        ps_script = r"""
param([string]$WavJson, [string]$PhrJson, [string]$OutJson)
$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Speech

$csCode = @"
using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Speech.Recognition;
using System.Text;
using System.Threading.Tasks;

public static class HiTVBatchSpeech {
    private static RecognizerInfo PickEnglishRecognizer() {
        var installed = SpeechRecognitionEngine.InstalledRecognizers();
        foreach (var ri in installed) {
            if (string.Equals(ri.Culture.Name, "en-US", StringComparison.OrdinalIgnoreCase)) return ri;
        }
        foreach (var ri in installed) {
            if (ri.Culture.TwoLetterISOLanguageName.Equals("en", StringComparison.OrdinalIgnoreCase)) return ri;
        }
        return null;
    }

    public static Dictionary<string, string> RunBatch(Dictionary<string, string> wavMap, string[] phrases) {
        var ri = PickEnglishRecognizer();
        if (ri == null) return new Dictionary<string, string>();
        var results = new ConcurrentDictionary<string, string>();
        Parallel.ForEach(wavMap, new ParallelOptions { MaxDegreeOfParallelism = 8 }, kv => {
            var sb = new StringBuilder();
            try {
                using (var rec = new SpeechRecognitionEngine(ri)) {
                    if (phrases != null && phrases.Length > 0) {
                        var ch = new Choices(phrases);
                        var gb = new GrammarBuilder(ch);
                        gb.Culture = ri.Culture;
                        var cg = new Grammar(gb);
                        cg.Weight = 1.0f;
                        rec.LoadGrammar(cg);
                    }
                    var dg = new DictationGrammar();
                    dg.Weight = 0.75f;
                    rec.LoadGrammar(dg);
                    rec.SetInputToWaveFile(kv.Value);
                    RecognitionResult r;
                    while ((r = rec.Recognize()) != null) {
                        if (r.Text != null) sb.Append(r.Text).Append(" ");
                    }
                }
            } catch (Exception) {}
            results[kv.Key] = sb.ToString().Trim();
        });
        return new Dictionary<string, string>(results);
    }
}
"@

Add-Type -TypeDefinition $csCode -ReferencedAssemblies "System.Speech"
$rawWavs = Get-Content -LiteralPath $WavJson -Raw -Encoding UTF8 | ConvertFrom-Json
$wavDict = New-Object 'System.Collections.Generic.Dictionary[string,string]'
foreach ($p in $rawWavs.PSObject.Properties) {
    $wavDict[$p.Name] = [string]$p.Value
}
$phrArr = @()
if (Test-Path -LiteralPath $PhrJson) {
    $parsedPhr = Get-Content -LiteralPath $PhrJson -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($parsedPhr) { $phrArr = [string[]]@($parsedPhr) }
}
$res = [HiTVBatchSpeech]::RunBatch($wavDict, $phrArr)
$res | ConvertTo-Json -Compress -Depth 3 | Set-Content -LiteralPath $OutJson -Encoding UTF8
"""
        with open(ps1_path, "w", encoding="utf-8") as f:
            f.write(ps_script)

        try:
            proc = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    ps1_path,
                    wav_json,
                    phr_json,
                    out_json,
                ],
                capture_output=True,
                text=True,
                timeout=timeout,
                creationflags=WIN_NO_WINDOW,
            )
            if proc.returncode != 0 or not os.path.isfile(out_json):
                return {}
            with open(out_json, "r", encoding="utf-8-sig") as f:
                parsed = json.load(f)
            if not isinstance(parsed, dict):
                return {}
            return {int(k): str(v or "") for k, v in parsed.items() if str(k).lstrip("-").isdigit()}
        except Exception:
            return {}


def pcm16k_to_vad_envelope(pcm_bytes: bytes, aggressiveness: int = 2, frame_ms: int = 20) -> np.ndarray:
    """
    Convert 16 kHz 16-bit mono PCM bytes into a local-mean-detrended speech activity envelope
    at `50 Hz` (`20 ms` frames) using `webrtcvad`, suppressing continuous background music beds.
    """
    bytes_per_frame = int(16000 * (frame_ms / 1000.0) * 2)  # 640 bytes for 20 ms
    n_frames = len(pcm_bytes) // bytes_per_frame
    if n_frames < 25:
        return np.zeros(0, dtype=np.float32)

    vad = webrtcvad.Vad(aggressiveness)
    raw = np.zeros(n_frames, dtype=np.float32)
    for i in range(n_frames):
        off = i * bytes_per_frame
        frame = pcm_bytes[off : off + bytes_per_frame]
        try:
            if vad.is_speech(frame, 16000):
                raw[i] = 1.0
        except Exception:
            pass

    # Subtract a 15-second (750-frame) local moving average so sustained music/SFX beds zero out
    win = min(n_frames, int(round(15.0 * (1000.0 / frame_ms))))
    if win >= 5:
        kernel = np.ones(win, dtype=np.float32) / float(win)
        baseline = np.convolve(raw, kernel, mode="same")
        detrended = raw - baseline
    else:
        detrended = raw - float(np.mean(raw))
    return detrended.astype(np.float32)


def cues_to_vad_envelope(
    cues: List[Tuple[float, float, str]],
    total_sec: float,
    scale: float = 1.0,
    fps_hz: float = 50.0,
) -> np.ndarray:
    """Rasterize OP/ED-stripped subtitle cue intervals onto a `50 Hz` zero-mean speech vector."""
    n_frames = max(50, int(math.ceil(total_sec * fps_hz)))
    arr = np.zeros(n_frames, dtype=np.float32)
    for st, en, _txt in cues:
        i0 = max(0, int(round(st * scale * fps_hz)))
        i1 = min(n_frames, int(round(en * scale * fps_hz)))
        if i1 > i0:
            arr[i0:i1] = 1.0
    if np.any(arr > 0):
        win = min(n_frames, int(round(15.0 * fps_hz)))
        if win >= 5:
            kernel = np.ones(win, dtype=np.float32) / float(win)
            arr = arr - np.convolve(arr, kernel, mode="same")
        else:
            arr = arr - float(np.mean(arr))
    return arr


def _fft_peak_normalized_xcorr(
    audio_env: np.ndarray,
    sub_env: np.ndarray,
    expected_offset_sec: float,
    max_lag_sec: float = 30.0,
    fps_hz: float = 50.0,
) -> float:
    """
    Compute peak normalized cross-correlation between `audio_env` (starting around
    `expected_offset_sec`) and `sub_env` within `+-max_lag_sec` via `numpy.fft.rfft`.
    """
    m = len(audio_env)
    if m < 25 or len(sub_env) < 25:
        return 0.0

    lo_sec = max(0.0, expected_offset_sec - max_lag_sec)
    hi_sec = expected_offset_sec + (m / fps_hz) + max_lag_sec
    i0 = max(0, int(round(lo_sec * fps_hz)))
    i1 = min(len(sub_env), int(math.ceil(hi_sec * fps_hz)))
    if i1 - i0 < 25:
        return 0.0

    sub_slice = sub_env[i0:i1]
    a_cent = audio_env - float(np.mean(audio_env))
    s_cent = sub_slice - float(np.mean(sub_slice))
    norm_a = float(np.linalg.norm(a_cent))
    norm_s = float(np.linalg.norm(s_cent))
    if norm_a < 1e-6 or norm_s < 1e-6:
        return 0.0

    # Cross-correlate `sub_slice` against `audio_env` across valid shifts within `+-max_lag_sec`
    n_fft = 1 << (len(sub_slice) + m - 1).bit_length()
    fa = np.fft.rfft(s_cent, n=n_fft)
    fb = np.fft.rfft(a_cent, n=n_fft)
    corr = np.fft.irfft(fa * np.conj(fb), n=n_fft)

    # Valid forward lags `k` where `audio_env` aligns at `sub_slice[k : k + m]`
    max_shift = max(1, len(sub_slice) - m + 1)
    max_allow = min(len(corr), max_shift + int(round(max_lag_sec * fps_hz)))
    valid_corr = corr[:max_allow]
    if len(valid_corr) == 0:
        return 0.0

    # Normalize against window energy of `m` samples
    sub_scale = math.sqrt(min(1.0, float(m) / float(max(1, len(sub_slice)))))
    denom = norm_a * (norm_s * sub_scale) + 1e-8
    return float(np.max(valid_corr) / denom)


def compute_vad_envelope_similarity(
    pcm_by_pl: List[Tuple[bytes, float]],  # [(pcm_16k_bytes, audio_start_offset_sec), ...]
    story_cues_by_ep: List[Tuple[List[Tuple[float, float, str]], float]],  # [(story_cues, ep_dur_sec), ...]
) -> List[List[float]]:
    """
    Language-agnostic `(n_episodes x n_playlists)` speech-envelope similarity matrix for
    non-English shows (Anime, K-Drama, Turkish, Arabic) across `{1.0, 25/23.976, 23.976/25}`
    PAL/NTSC frame-rate stretch factors.
    """
    n_ep = len(story_cues_by_ep)
    n_pl = len(pcm_by_pl)
    if n_ep == 0 or n_pl == 0:
        return []

    audio_envs = [(pcm16k_to_vad_envelope(pcm), off_s) for pcm, off_s in pcm_by_pl]
    scales = (1.0, 25.0 / 23.976, 23.976 / 25.0)

    sim_mat = [[0.0 for _ in range(n_pl)] for _ in range(n_ep)]
    for e_i, (cues, dur_s) in enumerate(story_cues_by_ep):
        max_cue_end = max((en for _st, en, _t in cues), default=0.0)
        tot_s = max(dur_s, max_cue_end + 30.0, 300.0)
        sub_envs = [cues_to_vad_envelope(cues, tot_s, scale=sc) for sc in scales]
        for p_j, (a_env, off_s) in enumerate(audio_envs):
            if len(a_env) == 0:
                continue
            best = max(
                _fft_peak_normalized_xcorr(a_env, s_env, expected_offset_sec=off_s)
                for s_env in sub_envs
            )
            sim_mat[e_i][p_j] = max(0.0, best)
    return sim_mat


def detect_ambiguous_episode_subsets(episodes: List[EpisodeItem]) -> List[List[int]]:
    """
    Fast-Path Gate & Targeted Ambiguity Detector:
      - Returns `[]` (0s Fast Path) when episodes were downloaded sequentially in a single
        session without concurrent worker bursts (`<= 45s`), multi-day retries (`> 600s`),
        or `retry.<episodeId>` overwritten subtitle timestamps.
      - Otherwise returns minimal disjoint index subsets `[[i1, i2, ...], ...]` (`len >= 2`)
        requiring audio disambiguation.
    """
    ready_idx = [
        i for i, ep in enumerate(episodes)
        if ep.status == "Ready" and not ep.is_ghost and ep.chunks and ep.subtitles and ep.m3u8_cid is not None
    ]
    if len(ready_idx) < 2:
        return []

    parent = {i: i for i in ready_idx}

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[rb] = ra

    # 1. Pairwise Concurrent Worker Bursts (|ts_ms diff| <= 45s AND |sub_mtime diff| <= 15s)
    burst_members: Set[int] = set()
    for a_pos in range(len(ready_idx)):
        i = ready_idx[a_pos]
        ep_i = episodes[i]
        for b_pos in range(a_pos + 1, len(ready_idx)):
            j = ready_idx[b_pos]
            ep_j = episodes[j]
            if abs(ep_i.created_ts_ms - ep_j.created_ts_ms) <= 45_000:
                mt_i, mt_j = ep_i.sub_mtime_sec, ep_j.sub_mtime_sec
                if mt_i <= 0.0 or mt_j <= 0.0 or abs(mt_i - mt_j) <= 15.0:
                    _union(i, j)
                    burst_members.add(i)
                    burst_members.add(j)

    # 2. Multi-Day / Cross-Session Retries & `retry.<epId>` Subtitles
    earliest_sess_ts = min(episodes[i].created_ts_ms for i in ready_idx)
    earliest_sess_keys = {
        episodes[i].session_key
        for i in ready_idx
        if abs(episodes[i].created_ts_ms - earliest_sess_ts) <= 2 * 3600 * 1000
    }
    retry_pool: List[int] = []
    for i in ready_idx:
        ep = episodes[i]
        is_delayed = (
            ep.sub_mtime_sec > 0.0
            and abs((ep.created_ts_ms / 1000.0) - ep.sub_mtime_sec) > 600.0
        )
        is_cross_sess = bool(ep.session_key and earliest_sess_keys and ep.session_key not in earliest_sess_keys)
        if ep.is_retry_sub or is_delayed or is_cross_sess:
            retry_pool.append(i)

    # If ANY episode used `retry.<epId>` (like S04), subtitles lost original queue mtimes across that session
    if any(episodes[i].is_retry_sub for i in ready_idx):
        retry_sess_keys = {episodes[i].session_key for i in ready_idx if episodes[i].is_retry_sub}
        for i in ready_idx:
            if not retry_sess_keys or episodes[i].session_key in retry_sess_keys:
                if i not in retry_pool:
                    retry_pool.append(i)

    if len(retry_pool) >= 2:
        head = retry_pool[0]
        for idx_r in retry_pool[1:]:
            _union(head, idx_r)
    elif len(retry_pool) == 1:
        # Pair single delayed/retry item with same-session or adjacent neighbor so a 2-way swap is checked
        solo = retry_pool[0]
        pos = ready_idx.index(solo)
        neighbor = ready_idx[pos - 1] if pos > 0 else ready_idx[pos + 1]
        _union(solo, neighbor)

    comp_map: Dict[int, List[int]] = {}
    for i in ready_idx:
        if i in burst_members or i in retry_pool or _find(i) != i:
            comp_map.setdefault(_find(i), []).append(i)
    # Include roots that gained children
    root_counts = Counter(_find(i) for i in ready_idx)
    final_comps: Dict[int, List[int]] = {}
    for i in ready_idx:
        r = _find(i)
        if root_counts[r] >= 2:
            final_comps.setdefault(r, []).append(i)

    return [sorted(v) for v in sorted(final_comps.values(), key=lambda lst: lst[0])]


def _slice_episode_segment_rels(ep: EpisodeItem, seg_start: int, seg_end: int) -> Tuple[List[str], float]:
    """
    Return `(rel_paths_for_segments_[seg_start:seg_end], approximate_start_offset_sec)`
    grouping multi-offset chunks by `cache_id` so segment indices align 1-to-1 with `#EXTINF`s.
    """
    grouped_rels: List[List[str]] = []
    last_cid: Optional[int] = None
    for ch in ep.chunks:
        if ch.cache_id != last_cid:
            grouped_rels.append([ch.rel_path])
            last_cid = ch.cache_id
        else:
            grouped_rels[-1].append(ch.rel_path)

    n_segs = len(grouped_rels)
    if n_segs == 0:
        return [], 0.0
    s0 = min(max(0, seg_start), max(0, n_segs - 1))
    s1 = min(n_segs, max(s0 + 1, seg_end))
    flat_rels = [r for seg_r in grouped_rels[s0:s1] for r in seg_r]
    if ep.extinfs and len(ep.extinfs) >= s0:
        off_sec = float(sum(ep.extinfs[:s0]))
    else:
        off_sec = s0 * 10.0
    return flat_rels, off_sec


def _swap_episode_media_streams(
    episodes: List[EpisodeItem],
    subset_indices: List[int],
    assignment: List[Tuple[int, int]],  # [(local_ep_row, local_pl_col), ...]
) -> None:
    """
    Reassign video/playlist fields from `subset_indices[pl_col]` onto `subset_indices[ep_row]`
    in-place while keeping `episode_id`, `subtitles`, and `opening_snippet` strictly anchored!
    """
    snapshots = []
    for idx in subset_indices:
        ep = episodes[idx]
        snapshots.append({
            "duration_sec": ep.duration_sec,
            "size_bytes": ep.size_bytes,
            "status": ep.status,
            "total_segments": ep.total_segments,
            "matched_segments": ep.matched_segments,
            "chunks": list(ep.chunks),
            "downloads_root": ep.downloads_root,
            "created_ts_ms": ep.created_ts_ms,
            "needs_probe": ep.needs_probe,
            "is_ghost": ep.is_ghost,
            "m3u8_cid": ep.m3u8_cid,
            "extinfs": list(ep.extinfs),
            "preview_chunk": ep.preview_chunk,
            "session_key": ep.session_key,
        })

    for ep_r, pl_c in assignment:
        dst_ep = episodes[subset_indices[ep_r]]
        snap = snapshots[pl_c]
        dst_ep.duration_sec = snap["duration_sec"]
        dst_ep.size_bytes = snap["size_bytes"]
        dst_ep.status = snap["status"]
        dst_ep.total_segments = snap["total_segments"]
        dst_ep.matched_segments = snap["matched_segments"]
        dst_ep.chunks = snap["chunks"]
        dst_ep.downloads_root = snap["downloads_root"]
        dst_ep.created_ts_ms = snap["created_ts_ms"]
        dst_ep.needs_probe = snap["needs_probe"]
        dst_ep.is_ghost = snap["is_ghost"]
        dst_ep.m3u8_cid = snap["m3u8_cid"]
        dst_ep.extinfs = snap["extinfs"]
        dst_ep.preview_chunk = snap["preview_chunk"]
        dst_ep.session_key = snap["session_key"]


def resolve_group_out_of_order_episodes(
    adb: Optional[AdbClient],
    ffmpeg_path: str,
    device: DeviceInfo,
    group: MediaGroup,
    probe_cache: Optional[ProbeCache],
    parse_srt_cues_fn: Callable[[str], List[Tuple[float, float, str]]],
    detect_op_ed_fn: Callable,
    strip_op_ed_fn: Callable,
    linear_assign_fn: Callable[[List[List[float]]], List[Tuple[int, int]]],
    progress_cb: Optional[Callable[[str], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> bool:
    """
    Gated Out-of-Order Audio Matcher:
      1. Applies any previously cached `(m3u8_cid -> episode_id)` verified pairs from `ProbeCache`.
      2. Runs `detect_ambiguous_episode_subsets(group.episodes)`: returns immediately (`0s` Fast Path)
         if all downloads are sequential and unambiguous.
      3. For each ambiguous subset:
         - Tries 0 MB Windows `.NET System.Speech` (`GrammarBuilder(Choices)` + `DictationGrammar`,
           plus mid-episode `segments 35..48` fallback on musical openings) when `.en` subs exist.
         - Automatically falls back to language-agnostic `webrtcvad` + `numpy.fft` speech-envelope
           cross-correlation whenever English STT confidence is low (`< 0.03`) or only `.ar`/non-EN
           subtitles exist.
      4. Persists verified `(m3u8_cid -> episode_id)` pairs into `ProbeCache`.
    Returns True if any episode subset was evaluated/updated.
    """
    if not group.is_series or len(group.episodes) < 2:
        return False

    # 1. Check cached audio-verified pairings first
    cached_pairs = probe_cache.load_audio_pairs(device.serial, group.movie_id) if probe_cache else {}
    if cached_pairs:
        ep_idx_by_id = {ep.episode_id: i for i, ep in enumerate(group.episodes)}
        pl_idx_by_mcid = {ep.m3u8_cid: i for i, ep in enumerate(group.episodes) if ep.m3u8_cid is not None}
        if all(mcid in pl_idx_by_mcid and eid in ep_idx_by_id for mcid, eid in cached_pairs.items()):
            # Apply cached swaps for any subset covered by cached_pairs
            covered_mcids = [mcid for mcid in cached_pairs if mcid in pl_idx_by_mcid]
            if len(covered_mcids) >= 2:
                pl_indices = sorted(pl_idx_by_mcid[m] for m in covered_mcids)
                ep_indices = sorted(ep_idx_by_id[cached_pairs[m]] for m in covered_mcids)
                if pl_indices == ep_indices:
                    local_pos = {idx: pos for pos, idx in enumerate(ep_indices)}
                    assign_cached = []
                    for mcid in covered_mcids:
                        ep_r = local_pos[ep_idx_by_id[cached_pairs[mcid]]]
                        pl_c = local_pos[pl_idx_by_mcid[mcid]]
                        assign_cached.append((ep_r, pl_c))
                    _swap_episode_media_streams(group.episodes, ep_indices, assign_cached)
                    if len(covered_mcids) == sum(1 for e in group.episodes if e.status == "Ready"):
                        return True

    subsets = detect_ambiguous_episode_subsets(group.episodes)
    # Filter out subsets already 100% covered in `cached_pairs`
    pending_subsets = [
        sub for sub in subsets
        if not all(group.episodes[i].m3u8_cid in cached_pairs for i in sub)
    ]
    if not pending_subsets:
        return False

    if adb is None or not ffmpeg_path or not os.path.isfile(ffmpeg_path):
        return False

    changed_any = False
    new_verified_pairs: Dict[int, str] = {}

    for sub_indices in pending_subsets:
        if cancel_check and cancel_check():
            raise CancelledError("Audio verification cancelled.")

        sub_eps = [group.episodes[i] for i in sub_indices]
        n_sub = len(sub_eps)
        if progress_cb:
            progress_cb(
                f"Audio-verifying {n_sub} concurrent/retried episode(s) in {group.title}..."
            )

        # Pull full `.en` (or `.ar` fallback) subtitle text for these `n_sub` episodes in one batch
        has_all_en = all("en" in ep.subtitles for ep in sub_eps)
        sub_lines_cmd: List[str] = []
        for ep in sub_eps:
            tr = ep.subtitles.get("en") if has_all_en else (ep.subtitles.get("en") or ep.subtitles.get("ar") or next(iter(ep.subtitles.values())))
            if tr:
                sub_lines_cmd.append(f"echo '>>>AVSUB|{ep.episode_id}'")
                sub_lines_cmd.append(f"base64 -w 0 '{tr.remote_path}' 2>/dev/null; echo ''")

        raw_sub_out = adb.shell_stdin_bytes(
            device.serial, "\n".join(sub_lines_cmd), as_root=device.is_rooted, timeout=45
        ).decode("ascii", errors="replace").splitlines()
        srt_by_eid: Dict[str, str] = {}
        k = 0
        while k < len(raw_sub_out):
            ln = raw_sub_out[k].strip()
            if ln.startswith(">>>AVSUB|") and k + 1 < len(raw_sub_out):
                eid = ln.split("|", 1)[1]
                try:
                    srt_by_eid[eid] = base64.b64decode(raw_sub_out[k + 1].strip()).decode("utf-8-sig", errors="replace")
                except Exception:
                    srt_by_eid[eid] = ""
                k += 2
            else:
                k += 1

        all_cues = [parse_srt_cues_fn(srt_by_eid.get(ep.episode_id, "")) for ep in sub_eps]
        all_durs = [ep.duration_sec for ep in sub_eps]
        op_lines, ed_lines = detect_op_ed_fn(all_cues, all_durs)
        story_cues_list = [
            strip_op_ed_fn(cues, op_lines=op_lines, ed_lines=ed_lines, duration_sec=all_durs[idx])
            for idx, cues in enumerate(all_cues)
        ]

        sim_mat: Optional[List[List[float]]] = None
        used_vad_fallback = False

        with tempfile.TemporaryDirectory(prefix="hitv_audmatch_") as td:
            # Mode 1: English STT (`System.Speech` constrained `Choices` + `DictationGrammar`)
            if has_all_en and sys.platform == "win32":
                wav_paths: Dict[int, str] = {}

                def _pull_wav(ep_obj: EpisodeItem, seg_lo: int, seg_hi: int, tag: str) -> Tuple[int, str]:
                    mcid = int(ep_obj.m3u8_cid or 0)
                    rels, _off = _slice_episode_segment_rels(ep_obj, seg_lo, seg_hi)
                    if not rels:
                        return mcid, ""
                    wav_out = os.path.join(td, f"{tag}_{mcid}.wav")
                    ts_bytes = adb.exec_out_bytes(
                        device.serial,
                        f"cd '{ep_obj.downloads_root}' && cat " + " ".join(f"'{r}'" for r in rels),
                        as_root=device.is_rooted,
                        timeout=60,
                    )
                    subprocess.run(
                        [ffmpeg_path, "-y", "-hide_banner", "-loglevel", "error", "-i", "pipe:0", "-vn", "-ac", "1", "-ar", "16000", wav_out],
                        input=ts_bytes,
                        check=False,
                        creationflags=WIN_NO_WINDOW,
                    )
                    return mcid, (wav_out if os.path.isfile(wav_out) and os.path.getsize(wav_out) > 4000 else "")

                with ThreadPoolExecutor(max_workers=2) as pool:
                    futs = [
                        pool.submit(_pull_wav, ep, (3 if ep.total_segments > 18 else 0), (18 if ep.total_segments > 18 else ep.total_segments), "p1")
                        for ep in sub_eps
                    ]
                    for fut in as_completed(futs):
                        mcid, wp = fut.result()
                        if wp:
                            wav_paths[mcid] = wp

                phrases_p1 = build_constrained_phrases(story_cues_list, 0.0, 225.0)
                stt_p1 = transcribe_wavs_windows_sapi(wav_paths, phrases=phrases_p1)
                ep_snips_p1 = [
                    " ".join(txt for st, _en, txt in sc if st <= 225.0)
                    for sc in story_cues_list
                ]
                pl_txts_p1 = [stt_p1.get(int(ep.m3u8_cid or 0), "") for ep in sub_eps]
                cand_sim = compute_stt_tfidf_similarity(ep_snips_p1, pl_txts_p1)

                if cand_sim:
                    col_bests = [max(cand_sim[r][c] for r in range(n_sub)) for c in range(n_sub)]
                    mean_best = sum(col_bests) / float(n_sub)
                    if mean_best >= 0.03:
                        # Check if any individual playlist had a musical/noisy cold open needing mid-episode fallback (`segments 35..48`)
                        low_cols: List[int] = []
                        for c_idx in range(n_sub):
                            col_vals = sorted((cand_sim[r][c_idx] for r in range(n_sub)), reverse=True)
                            best_v = col_vals[0]
                            sec_v = col_vals[1] if len(col_vals) > 1 else 0.0
                            if (best_v < 0.05 or (best_v - sec_v) < 0.025) and sub_eps[c_idx].total_segments > 42:
                                low_cols.append(c_idx)

                        if low_cols:
                            mid_wavs: Dict[int, str] = {}
                            with ThreadPoolExecutor(max_workers=2) as pool:
                                mfuts = [pool.submit(_pull_wav, sub_eps[c_i], 35, 48, "mid") for c_i in low_cols]
                                for fut in as_completed(mfuts):
                                    mcid, wp = fut.result()
                                    if wp:
                                        mid_wavs[mcid] = wp
                            if mid_wavs:
                                phrases_mid = build_constrained_phrases(story_cues_list, 310.0, 520.0)
                                stt_mid = transcribe_wavs_windows_sapi(mid_wavs, phrases=phrases_mid)
                                ep_snips_mid = [
                                    " ".join(txt for st, _en, txt in sc if 310.0 <= st <= 520.0)
                                    for sc in story_cues_list
                                ]
                                pl_txts_mid = [stt_mid.get(int(sub_eps[c_i].m3u8_cid or 0), "") for c_i in low_cols]
                                mid_sim = compute_stt_tfidf_similarity(ep_snips_mid, pl_txts_mid)
                                for loc_k, c_i in enumerate(low_cols):
                                    for r_i in range(n_sub):
                                        cand_sim[r_i][c_i] = (0.5 * cand_sim[r_i][c_i]) + (0.85 * mid_sim[r_i][loc_k])

                        sim_mat = cand_sim
                    else:
                        used_vad_fallback = True
                else:
                    used_vad_fallback = True
            else:
                used_vad_fallback = True

            # Mode 2: Language-Agnostic `webrtcvad` + `numpy.fft` Speech-Envelope Fallback (Anime / K-Drama / Turkish / Arabic)
            if used_vad_fallback or sim_mat is None:
                if progress_cb:
                    progress_cb(
                        f"Running language-agnostic VAD speech-envelope matcher for {n_sub} episode(s) in {group.title}..."
                    )

                def _pull_pcm(ep_obj: EpisodeItem) -> Tuple[int, bytes, float]:
                    mcid = int(ep_obj.m3u8_cid or 0)
                    s_lo = 12 if ep_obj.total_segments > 30 else 0
                    s_hi = min(ep_obj.total_segments, s_lo + 28)
                    rels, off_s = _slice_episode_segment_rels(ep_obj, s_lo, s_hi)
                    if not rels:
                        return mcid, b"", 0.0
                    ts_bytes = adb.exec_out_bytes(
                        device.serial,
                        f"cd '{ep_obj.downloads_root}' && cat " + " ".join(f"'{r}'" for r in rels),
                        as_root=device.is_rooted,
                        timeout=60,
                    )
                    res_p = subprocess.run(
                        [
                            ffmpeg_path, "-y", "-hide_banner", "-loglevel", "error",
                            "-i", "pipe:0", "-vn",
                            "-af", "highpass=f=250,lowpass=f=3400",
                            "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1",
                        ],
                        input=ts_bytes,
                        capture_output=True,
                        creationflags=WIN_NO_WINDOW,
                    )
                    return mcid, (res_p.stdout if res_p.returncode == 0 else b""), off_s

                pcm_map: Dict[int, Tuple[bytes, float]] = {}
                with ThreadPoolExecutor(max_workers=2) as pool:
                    pfuts = [pool.submit(_pull_pcm, ep) for ep in sub_eps]
                    for fut in as_completed(pfuts):
                        mcid, pcm_b, off_s = fut.result()
                        pcm_map[mcid] = (pcm_b, off_s)

                pcm_by_pl = [pcm_map.get(int(ep.m3u8_cid or 0), (b"", 0.0)) for ep in sub_eps]
                cues_and_durs = [(story_cues_list[i], sub_eps[i].duration_sec) for i in range(n_sub)]
                sim_mat = compute_vad_envelope_similarity(pcm_by_pl, cues_and_durs)

        if not sim_mat:
            continue

        # Solve 1-to-1 bipartite assignment maximizing similarity + tiny queue-rank tiebreaker
        cost_mat = [
            [-sim_mat[r][c] + abs(r - c) * 0.002 for c in range(n_sub)]
            for r in range(n_sub)
        ]
        assign = linear_assign_fn(cost_mat)
        if len(assign) == n_sub:
            _swap_episode_media_streams(group.episodes, sub_indices, assign)
            for ep_r, _pl_c in assign:
                matched_ep = group.episodes[sub_indices[ep_r]]
                if matched_ep.m3u8_cid is not None:
                    new_verified_pairs[int(matched_ep.m3u8_cid)] = matched_ep.episode_id
            changed_any = True

    if new_verified_pairs and probe_cache is not None:
        merged = dict(cached_pairs)
        merged.update(new_verified_pairs)
        probe_cache.save_audio_pairs(device.serial, group.movie_id, merged)

    return changed_any
