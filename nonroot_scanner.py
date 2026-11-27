from __future__ import annotations

import base64
from collections import Counter
from datetime import datetime
import heapq
import os
import re
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
import urllib.parse
import xml.etree.ElementTree as ET

from adb_client import AdbClient, CancelledError
from audio_matcher import resolve_group_out_of_order_episodes
from models import ChunkRef, DeviceInfo, EpisodeItem, MediaGroup, SubtitleTrack
from paths import resolve_tool_paths
from probe_cache import ProbeCache
from root_scanner import LANG_NAMES, parse_m3u8_manifest


PROBE_BYTES = 48 * 188        # 9,024 bytes (48 MPEG-TS 188-byte packets head + tail)
DEEP_PROBE_BYTES = 300 * 188  # 56,400 bytes (300 MPEG-TS packets deep fallback for dense PES)


def url_to_basename(url_str: str) -> str:
    """Strip scheme, host, directory path, `?query` tokens, and `#fragment` -> pure basename."""
    clean = (url_str or "").strip()
    if not clean:
        return ""
    no_q = clean.split("?", 1)[0].split("#", 1)[0]
    parsed_path = urllib.parse.urlparse(no_q).path
    return os.path.basename(parsed_path.rstrip("/"))


def recover_and_group_subtitles(
    raw_sub_stats: List[Tuple[str, int, int]],  # [(basename, size_bytes, mtime_sec), ...]
    dl_root: str,
) -> Tuple[Dict[Tuple[str, str], Dict[str, Tuple[str, int, int]]], Set[Tuple[str, str]]]:
    """
    Group `<movieId>.<episodeId>.<lang>` subtitles and dynamically link `retry.<episodeId>.<lang>`
    files back to their owning `movieId` with zero hardcoding:
      - Tier 1: Exact `episodeId` match against any `<movieId>.<episodeId>.*` file (even <=15B stubs!).
      - Tier 2: Contiguous `episodeId` distance (`<= 15`) within `<= 86,400s` of group `mtime` window
                (swept both ascending & descending so chains anchor from either end).
      - Tier 3: Pure-orphan `retry.<episodeId>.*` cluster fallback (`epId` gap `<= 20`, `mtime` `<= 7200s`).
    Returns `(sub_entries, retry_recovered_keys)`.
    """
    clean_root = dl_root.rstrip("/")
    sub_entries: Dict[Tuple[str, str], Dict[str, Tuple[str, int, int]]] = {}
    retry_recovered: Set[Tuple[str, str]] = set()
    known_ep_to_mv: Dict[str, str] = {}
    mv_ep_ints: Dict[str, Set[int]] = {}
    mv_mtime_bounds: Dict[str, List[int]] = {}  # movieId -> [min_mt, max_mt]
    pending_retries: List[Tuple[int, str, str, int, int, str]] = []  # (eid_int, eid_str, lang, sz, mt, bname)

    for bname, s_sz, s_mt in raw_sub_stats:
        if not bname or bname == "downloads":
            continue
        dots = bname.split(".", 2)
        if len(dots) != 3:
            continue
        p0, p1, lg = dots[0], dots[1], dots[2]
        if p0.isdigit() and p1.isdigit():
            # Record even <=15B stubs as valid episodeId -> movieId anchors!
            known_ep_to_mv[p1] = p0
            mv_ep_ints.setdefault(p0, set()).add(int(p1))
            bnds = mv_mtime_bounds.get(p0)
            if bnds is None:
                mv_mtime_bounds[p0] = [s_mt, s_mt]
            else:
                bnds[0] = min(bnds[0], s_mt)
                bnds[1] = max(bnds[1], s_mt)
            if s_sz > 15:
                sub_entries.setdefault((p0, p1), {})[lg] = (f"{clean_root}/{bname}", s_sz, s_mt)
        elif p0 == "retry" and p1.isdigit() and s_sz > 15:
            pending_retries.append((int(p1), p1, lg, s_sz, s_mt, bname))

    if not pending_retries:
        return sub_entries, retry_recovered

    def _attach_retry(mv_id: str, eid_i: int, eid_s: str, lg: str, sz: int, mt: int, bname: str) -> None:
        lmap = sub_entries.setdefault((mv_id, eid_s), {})
        if lg not in lmap or lmap[lg][1] <= 15:
            lmap[lg] = (f"{clean_root}/{bname}", sz, mt)
            retry_recovered.add((mv_id, eid_s))
        known_ep_to_mv[eid_s] = mv_id
        mv_ep_ints.setdefault(mv_id, set()).add(eid_i)
        bnds = mv_mtime_bounds.get(mv_id)
        if bnds is None:
            mv_mtime_bounds[mv_id] = [mt, mt]
        else:
            bnds[0] = min(bnds[0], mt)
            bnds[1] = max(bnds[1], mt)

    # Tier 1: Exact episodeId anchor match
    unresolved: List[Tuple[int, str, str, int, int, str]] = []
    for item in pending_retries:
        eid_i, eid_s, lg, sz, mt, bname = item
        mv_exact = known_ep_to_mv.get(eid_s)
        if mv_exact:
            _attach_retry(mv_exact, eid_i, eid_s, lg, sz, mt, bname)
        else:
            unresolved.append(item)

    # Tier 2: Iterative contiguous episodeId distance (<= 15) within <= 86,400s mtime window
    if unresolved and mv_ep_ints:
        for reverse_dir in (False, True):
            unresolved.sort(key=lambda x: x[0], reverse=reverse_dir)
            changed = True
            while changed and unresolved:
                changed = False
                still_left: List[Tuple[int, str, str, int, int, str]] = []
                for item in unresolved:
                    eid_i, eid_s, lg, sz, mt, bname = item
                    mv_exact = known_ep_to_mv.get(eid_s)
                    if mv_exact:
                        _attach_retry(mv_exact, eid_i, eid_s, lg, sz, mt, bname)
                        changed = True
                        continue
                    best_d = 999_999
                    best_mv: Optional[str] = None
                    for cand_mv, ep_set in mv_ep_ints.items():
                        bnds = mv_mtime_bounds.get(cand_mv)
                        if bnds and (mt < bnds[0] - 86_400 or mt > bnds[1] + 86_400):
                            continue
                        d = min(abs(eid_i - x) for x in ep_set)
                        if d < best_d:
                            best_d = d
                            best_mv = cand_mv
                    if best_mv is not None and best_d <= 15:
                        _attach_retry(best_mv, eid_i, eid_s, lg, sz, mt, bname)
                        changed = True
                    else:
                        still_left.append(item)
                unresolved = still_left

    # Tier 3: Pure-orphan cluster fallback (contiguous int(epId) gap <= 20, mtime gap <= 7200s)
    if unresolved:
        unresolved.sort(key=lambda x: (x[0], x[4]))
        clusters: List[List[Tuple[int, str, str, int, int, str]]] = []
        for item in unresolved:
            eid_i, _es, _lg, _sz, mt, _bn = item
            if (
                not clusters
                or (eid_i - clusters[-1][-1][0]) > 20
                or abs(mt - clusters[-1][-1][4]) > 7200
            ):
                clusters.append([item])
            else:
                clusters[-1].append(item)
        for cl in clusters:
            synth_mv = f"retry_{cl[0][0]}"
            for eid_i, eid_s, lg, sz, mt, bname in cl:
                _attach_retry(synth_mv, eid_i, eid_s, lg, sz, mt, bname)

    return sub_entries, retry_recovered


_CREDIT_PATTERNS = re.compile(
    r"(ترجمة|ترجمه|تعديل|تزامن|مراجعة|subtitles?\s+by|synced\s+by|sync\s+by|encoded\s+by|"
    r"captioned\s+by|opensubtitles|subscene|addic7ed|www\.|http://|https://|\.com|\.org|\.net|"
    r"telegram|twitter|instagram|@|psdh|sdh|english\s*-\s*us|transcript|resync)",
    flags=re.IGNORECASE,
)

_SRT_TIME_RE = re.compile(
    r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{3})"
)


def _hms_to_sec(hh: str, mm: str, ss: str, ms: str) -> float:
    return int(hh) * 3600 + int(mm) * 60 + int(ss) + int(ms) / 1000.0


def parse_srt_cues(srt_text: str) -> List[Tuple[float, float, str]]:
    """Parse SRT cue blocks into (start_sec, end_sec, cleaned_text) tuples."""
    cues: List[Tuple[float, float, str]] = []
    if not srt_text:
        return cues

    text = re.sub(r"[\ufeff\u200e\u200f\u202a-\u202e\u2066-\u2069]", "", srt_text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")

    curr_start: Optional[float] = None
    curr_end: Optional[float] = None
    curr_lines: List[str] = []

    def _flush() -> None:
        nonlocal curr_start, curr_end, curr_lines
        if curr_start is not None and curr_end is not None and curr_lines:
            joined = " ".join(curr_lines).strip()
            if joined:
                cues.append((curr_start, curr_end, joined))
        curr_start = None
        curr_end = None
        curr_lines = []

    for raw_ln in text.splitlines():
        ln = raw_ln.strip()
        if not ln:
            _flush()
            continue
        m = _SRT_TIME_RE.search(ln)
        if m:
            _flush()
            curr_start = _hms_to_sec(m.group(1), m.group(2), m.group(3), m.group(4))
            curr_end = _hms_to_sec(m.group(5), m.group(6), m.group(7), m.group(8))
            continue
        if curr_start is None:
            continue
        if ln.isdigit():
            continue
        cleaned = re.sub(r"<[^>]+>|\{[^}]+\}", "", ln).strip()
        if cleaned:
            curr_lines.append(cleaned)

    _flush()
    return cues


_MUSIC_CUE_RE = re.compile(
    r"([♪♫]|[\(\[]\s*(?:music|song|singing|theme|opening|ending|instrumental|intro|outro|melody|موسيقى|أغنية|شارة)[^)\]]*[\)\]])",
    flags=re.IGNORECASE,
)


def _normalize_lyric_line(text: str) -> str:
    """Normalize a subtitle cue line for cross-episode OP/ED recurrence detection."""
    s = re.sub(r"[\ufeff\u200e\u200f\u202a-\u202e\u2066-\u2069]", "", text or "")
    s = re.sub(r"<[^>]+>|\{[^}]+\}", "", s)
    s = re.sub(r"[♪♫\"'`.,!?;:()\[\]\-–—_]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip().lower()
    return s


def detect_op_ed_lines(
    episodes_cues: List[List[Tuple[float, float, str]]],
    episode_durations: Optional[List[float]] = None,
    op_window_sec: float = 270.0,   # First 04:30
    ed_window_sec: float = 180.0,   # Final 03:00
) -> Tuple[Set[str], Set[str]]:
    """
    Compare subtitle lines across episodes of the same <movieId> series to automatically detect:
      - Opening Theme (OP): recurring lyric/credit lines in the first 04:30 across >= 2 episodes.
      - Ending Theme (ED): recurring lyric/credit lines in the final 03:00 across >= 2 episodes.
    Returns (op_normalized_lines, ed_normalized_lines).
    """
    op_counts: Dict[str, int] = {}
    ed_counts: Dict[str, int] = {}
    n_eps = len(episodes_cues)
    if n_eps < 2:
        return set(), set()

    for idx, cues in enumerate(episodes_cues):
        if not cues:
            continue
        ep_dur = 0.0
        if episode_durations and idx < len(episode_durations) and episode_durations[idx] > 0:
            ep_dur = float(episode_durations[idx])
        else:
            ep_dur = max(en for _st, en, _txt in cues)

        ed_start = max(op_window_sec, ep_dur - ed_window_sec)
        seen_op: Set[str] = set()
        seen_ed: Set[str] = set()

        for st, _en, txt in cues:
            norm = _normalize_lyric_line(txt)
            if len(norm) < 4:
                continue
            if st <= op_window_sec:
                seen_op.add(norm)
            if st >= ed_start:
                seen_ed.add(norm)

        for k in seen_op:
            op_counts[k] = op_counts.get(k, 0) + 1
        for k in seen_ed:
            ed_counts[k] = ed_counts.get(k, 0) + 1

    min_recur = 2 if n_eps <= 4 else max(2, int(round(n_eps * 0.4)))
    op_lines = {k for k, cnt in op_counts.items() if cnt >= min_recur}
    ed_lines = {k for k, cnt in ed_counts.items() if cnt >= min_recur}
    return op_lines, ed_lines


def strip_op_ed_cues(
    cues: List[Tuple[float, float, str]],
    op_lines: Optional[Set[str]] = None,
    ed_lines: Optional[Set[str]] = None,
    duration_sec: float = 0.0,
    op_window_sec: float = 270.0,
    ed_window_sec: float = 180.0,
) -> List[Tuple[float, float, str]]:
    """Return story cues with OP/ED recurring lyrics, music cues, and translator credits removed."""
    if not cues:
        return []
    op_set = op_lines or set()
    ed_set = ed_lines or set()
    ep_dur = duration_sec if duration_sec > 0 else max(en for _st, en, _txt in cues)
    ed_start = max(op_window_sec, ep_dur - ed_window_sec)

    cleaned_cues: List[Tuple[float, float, str]] = []
    for st, en, txt in cues:
        if _CREDIT_PATTERNS.search(txt) or _MUSIC_CUE_RE.search(txt):
            continue
        norm = _normalize_lyric_line(txt)
        if not norm:
            continue
        if st <= op_window_sec and norm in op_set:
            continue
        if st >= ed_start and norm in ed_set:
            continue
        cleaned_cues.append((st, en, txt))
    return cleaned_cues


def extract_subtitle_hint(
    en_head_text: str,
    ar_head_text: str,
    max_len: int = 105,
    max_start_sec: float = 270.0,
    op_lines: Optional[Set[str]] = None,
) -> str:
    """
    Extract Episode 1's first real story dialogue / episode title card right AFTER any
    Opening Theme (OP) lyrics, music cues (♪/♫/[Music]), translator credits, and pure SFX.
    """
    op_set = op_lines or set()

    def _clean_opening_lines(raw_txt: str) -> List[str]:
        out: List[str] = []
        cues = parse_srt_cues(raw_txt)
        if cues:
            # Find timestamp of the last OP cue (if any) so we prefer story lines right after OP
            last_op_end = 0.0
            for st, en, txt in cues:
                if st <= max_start_sec and (_MUSIC_CUE_RE.search(txt) or _normalize_lyric_line(txt) in op_set):
                    if en > last_op_end:
                        last_op_end = en

            post_op_candidates: List[str] = []
            all_non_op_candidates: List[str] = []
            for st, _en, txt in cues:
                if st > max_start_sec:
                    continue
                if _MUSIC_CUE_RE.search(txt) or _normalize_lyric_line(txt) in op_set:
                    continue
                all_non_op_candidates.append(txt)
                if last_op_end > 0.0 and st >= max(0.0, last_op_end - 1.0):
                    post_op_candidates.append(txt)
            raw_candidates = post_op_candidates if post_op_candidates else all_non_op_candidates
        else:
            raw_candidates = (raw_txt or "").splitlines()

        for cand in raw_candidates:
            s = re.sub(r"[\ufeff\u200e\u200f\u202a-\u202e\u2066-\u2069]", "", cand)
            s = re.sub(r"<[^>]+>|\{[^}]+\}", "", s).strip()
            if not s or s.isdigit() or "-->" in s:
                continue
            if _CREDIT_PATTERNS.search(s) or _MUSIC_CUE_RE.search(s):
                continue
            if _normalize_lyric_line(s) in op_set:
                continue
            # Skip pure music/SFX lines like '(BOYS CHATTERING)' or '[ Groaning ]'
            if re.fullmatch(r"[\(\[\♪♫][^)\]\♪♫]{1,60}[\)\]\♪♫]", s):
                continue
            s = re.sub(r"^\s*[\(\[][^)\]]{1,40}[\)\]]\s*", "", s)
            s = re.sub(r"\s+", " ", s).strip(" -–—")
            if len(s) >= 3 and not _CREDIT_PATTERNS.search(s):
                out.append(s)
        return out

    en_lines = _clean_opening_lines(en_head_text)
    ar_lines = _clean_opening_lines(ar_head_text)

    chosen = en_lines if en_lines else ar_lines
    if not chosen:
        return ""

    ar_prefix = ""
    if ar_lines and en_lines:
        first_ar = ar_lines[0]
        if len(first_ar) <= 28 and ("(" in first_ar or '"' in first_ar):
            ar_prefix = first_ar.strip('" ') + " — "

    joined = ar_prefix + " · ".join(chosen[:2])
    if len(joined) > max_len:
        joined = joined[: max_len - 1].rstrip() + "…"
    return joined


_OFFLINE_HEADER_PATTERNS = [
    re.compile(
        r"(?:synced\s+for|subtitles?\s+for|resynced\s+for|transcript\s+for)\s+([A-Za-z0-9][A-Za-z0-9\s:'\-&!.]{2,45}?)(?:\s*[\-–—|]?\s*(?:[Ss](\d{1,2})[Ee]\d{1,3}|Season\s*(\d{1,2})))?(?:$|\s*[\(\[\-–—|])",
        flags=re.IGNORECASE,
    ),
    re.compile(
        r"^\s*([A-Za-z0-9][A-Za-z0-9\s:'\-&!]{1,42}?)\s*[\-–—:]+\s*[Ss](\d{1,2})[Ee]\d{1,3}\b",
    ),
    re.compile(
        r"^\s*([A-Za-z0-9][A-Za-z0-9\s:'\-&!]{1,42}?)\s+Season\s+(\d{1,2})\s+Episode\s+\d{1,3}\b",
        flags=re.IGNORECASE,
    ),
    re.compile(
        r"(?:مسلسل|أنمي|انمي)\s+([\u0600-\u06FFA-Za-z0-9\s]{2,38}?)\s+(?:الموسم|موسم)\s*(\d{1,2})\b",
    ),
    re.compile(
        r"^[\[\(♪♫\s]*(?:theme\s+from\s+|opening\s+theme:\s*)([A-Za-z0-9][A-Za-z0-9\s:'\-&!]{2,38}?)[\]\)♪♫\s]*$",
        flags=re.IGNORECASE,
    ),
]

_GENERIC_HEADER_REJECT = {
    "hi", "hitv", "opensubtitles", "subscene", "addic7ed", "netflix", "amazon", "hulu",
    "english", "arabic", "episode", "series", "season", "subtitles", "unknown",
}

_EN_PROPER_SKIP = {
    "The", "This", "That", "These", "Those", "There", "Their", "They", "Then", "Than",
    "What", "When", "Where", "Which", "While", "Who", "Whom", "Whose", "Why", "How",
    "Yes", "Yeah", "Yep", "Nope", "Nah", "Okay", "Well", "Hey", "Hello", "Hi", "Bye",
    "God", "Lord", "Jesus", "Christ", "Heaven", "Hell", "Damn", "Geez", "Gosh",
    "Mr", "Mrs", "Ms", "Miss", "Dr", "Prof", "Sir", "Madam", "Mom", "Dad",
    "Mother", "Father", "Brother", "Sister", "Uncle", "Aunt", "Captain", "General",
    "Doctor", "Officer", "Detective", "King", "Queen", "Prince", "Princess", "Master",
    "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday",
    "English", "Arabic", "Japanese", "Korean", "Chinese", "Earth", "World", "Wait",
    "Stop", "Look", "Listen", "Please", "Sorry", "Thank", "Thanks", "Sure",
}

_AR_STOPWORDS = {
    "هذا", "هذه", "ذلك", "تلك", "هؤلاء", "ماذا", "لماذا", "كيف", "متى", "أين", "اين", "منذ",
    "نعم", "أجل", "اجل", "كلا", "حسنا", "ربما", "الآن", "الان", "هنا", "هناك", "اليوم", "غدا",
    "أمس", "فقط", "أيضا", "ايضا", "شيء", "كل", "بعض", "غير", "فوق", "تحت", "أمام", "خلف",
    "بين", "عند", "حول", "دون", "بدون", "حتى", "إذا", "اذا", "لو", "كي", "لكي", "لأن", "لان",
    "لكن", "ولكن", "بل", "أو", "ام", "ثم", "لقد", "قد", "سوف", "كان", "كانت", "كانوا", "يكون",
    "تكون", "كنت", "كنتم", "ليس", "ليست", "لسنا", "على", "إلى", "الى", "عن", "مع", "في", "من",
    "هو", "هي", "هم", "هن", "أنت", "انت", "أنتم", "انتم", "أنا", "انا", "نحن", "إياك", "يا",
    "أيها", "ايها", "سيدي", "سيدتي", "أخي", "اخي", "أختي", "أبي", "أمي", "امي", "ابي", "حبيبي",
    "صديقي", "أهلا", "مرحبا", "شكرا", "عفوا", "آسف", "اسف", "انتظر", "توقف", "انظر", "اسمع",
    "تعال", "اذهب", "هيا", "حقا", "فعلا", "جدا", "كثيرا", "قليلا", "تريد", "أريد", "اريد",
    "يمكن", "يمككني", "يجب", "علينا", "عليك", "لدي", "لديك", "لدينا", "تعتقد", "أعتقد", "أعرف",
    "اعرف", "تعرف", "يبدو", "تبدو", "حدث", "يحدث", "تقول", "أقول", "يقول", "الناس", "العالم",
    "الحياة", "الوقت", "المكان", "البيت", "المنزل", "المدرسة", "العمل", "الأمر", "الامر",
}


def extract_offline_header_title_and_season(
    en_texts: List[str],
    ar_texts: List[str],
) -> Tuple[Optional[str], Optional[int]]:
    """
    Layer 2 Offline Header/Credit Regex:
    Inspect opening/closing subtitle cues across a `movieId` for explicit show title & season tags
    (e.g., `Synced for Futurama - S03E01`, `Attack on Titan Season 2 Episode 1`, `مسلسل ... الموسم 2`).
    """
    votes_title: Counter[str] = Counter()
    title_display: Dict[str, str] = {}
    votes_season: Counter[int] = Counter()

    for raw in list(en_texts or [])[:6] + list(ar_texts or [])[:6]:
        cues = parse_srt_cues(raw or "")
        sample_cues = cues[:6] + (cues[-4:] if len(cues) > 6 else [])
        for _st, _en, txt in sample_cues:
            clean_ln = re.sub(r"<[^>]+>|\{[^}]+\}", "", txt or "").strip()
            if not clean_ln or len(clean_ln) > 110:
                continue
            for pat in _OFFLINE_HEADER_PATTERNS:
                m = pat.search(clean_ln)
                if not m:
                    continue
                cand_t = re.sub(r"[._]+", " ", m.group(1)).strip(" -–—:|()[]\"'")
                cand_t = re.sub(r"\s+", " ", cand_t)
                low_t = cand_t.lower()
                if len(cand_t) < 2 or low_t in _GENERIC_HEADER_REJECT or "http" in low_t or "www." in low_t:
                    continue
                votes_title[low_t] += 1
                title_display.setdefault(low_t, cand_t)
                for g_idx in range(2, (m.lastindex or 1) + 1):
                    g_val = m.group(g_idx)
                    if g_val and g_val.isdigit():
                        s_i = int(g_val)
                        if 1 <= s_i <= 30:
                            votes_season[s_i] += 1

    if not votes_title:
        return None, None
    best_low, _cnt = votes_title.most_common(1)[0]
    best_s = votes_season.most_common(1)[0][0] if votes_season else None
    return title_display[best_low], best_s


def extract_arabic_character_tokens(
    ar_texts: List[str],
    episode_durations: Optional[List[float]] = None,
    top_k: int = 10,
) -> List[str]:
    """
    Extract recurring non-stopword Arabic character/entity tokens across episodes (skipping OP/ED),
    supporting Arabic-only (`.ar`) subtitle groups gracefully.
    """
    if not ar_texts:
        return []
    all_cues = [parse_srt_cues(t or "") for t in ar_texts if t]
    if not all_cues:
        return []
    op_lines, ed_lines = detect_op_ed_lines(all_cues, episode_durations)

    def _norm_ar_base(raw_tok: str) -> str:
        tok = re.sub(r"[أإآ]", "ا", raw_tok)
        if tok in _AR_STOPWORDS or raw_tok in _AR_STOPWORDS:
            return ""
        if tok.startswith("وال") and len(tok) >= 6:
            tok = tok[3:]
        elif tok.startswith(("بال", "كال", "لال")) and len(tok) >= 6:
            tok = tok[3:]
        elif tok.startswith("ال") and len(tok) >= 5:
            tok = tok[2:]
        if len(tok) < 3 or tok in _AR_STOPWORDS:
            return ""
        return tok

    # First pass: collect all base tokens across the group so proclitics (و/ف/ب/ل + Name, e.g. 'وبيندر' -> 'بيندر')
    # canonicalize cleanly whenever the bare stem also appears in the group!
    per_ep_raw: List[List[str]] = []
    known_stems: Set[str] = set()
    for idx, cues in enumerate(all_cues):
        dur = float(episode_durations[idx]) if (episode_durations and idx < len(episode_durations)) else 0.0
        clean_cues = strip_op_ed_cues(cues, op_lines=op_lines, ed_lines=ed_lines, duration_sec=dur)
        ep_toks: List[str] = []
        for _st, _en, txt in clean_cues:
            for raw_tok in re.findall(r"[\u0621-\u064A]{3,16}", txt or ""):
                base = _norm_ar_base(raw_tok)
                if base:
                    ep_toks.append(base)
                    known_stems.add(base)
        per_ep_raw.append(ep_toks)

    ep_freq: Counter[str] = Counter()
    tot_freq: Counter[str] = Counter()
    for ep_toks in per_ep_raw:
        seen_in_ep: Set[str] = set()
        for tok in ep_toks:
            if len(tok) >= 4 and tok[0] in ("و", "ف", "ب", "ل") and tok[1:] in known_stems:
                tok = tok[1:]
            if len(tok) < 3 or tok in _AR_STOPWORDS:
                continue
            tot_freq[tok] += 1
            seen_in_ep.add(tok)
        for t in seen_in_ep:
            ep_freq[t] += 1

    min_eps = 1 if len(all_cues) == 1 else max(2, int(round(len(all_cues) * 0.30)))
    candidates = [
        tok for tok, e_cnt in ep_freq.items()
        if e_cnt >= min_eps and tot_freq[tok] >= 2
    ]
    candidates.sort(key=lambda t: (ep_freq[t], tot_freq[t]), reverse=True)
    return candidates[:top_k]


def extract_bilingual_character_signature(
    en_texts: List[str],
    ar_texts: List[str],
    episode_durations: Optional[List[float]] = None,
    top_k: int = 18,
) -> List[str]:
    """
    Build a language-tagged recurring character/entity token signature (`en:<name>` and/or `ar:<tok>`)
    for offline cross-season Jaccard franchise clustering.
    """
    sig: List[str] = []
    if en_texts:
        en_cues_all = [parse_srt_cues(t or "") for t in en_texts if t]
        if en_cues_all:
            op_l, ed_l = detect_op_ed_lines(en_cues_all, episode_durations)
            ep_f: Counter[str] = Counter()
            tot_f: Counter[str] = Counter()
            for idx, cues in enumerate(en_cues_all):
                dur = float(episode_durations[idx]) if (episode_durations and idx < len(episode_durations)) else 0.0
                clean_c = strip_op_ed_cues(cues, op_lines=op_l, ed_lines=ed_l, duration_sec=dur)
                seen_ep: Set[str] = set()
                for _st, _en, txt in clean_c:
                    m_spk = re.match(r"^\s*([A-Z][A-Za-z]{2,15})\s*:", txt or "")
                    if m_spk:
                        nm = m_spk.group(1).capitalize()
                        if nm not in _EN_PROPER_SKIP:
                            tot_f[nm.lower()] += 1
                            seen_ep.add(nm.lower())
                    line = re.sub(r"[\(\[][^)\]]*[\)\]]", " ", txt or "")
                    for clause in re.split(r"[.!?…\n]+", line):
                        words = clause.strip(" \"'“”‘’—–-").split()
                        for w_raw in words[1:]:
                            m_cap = re.match(r"^([A-Z][a-z]{2,18})$", w_raw.strip(",;:!?'\"()[]"))
                            if m_cap and m_cap.group(1) not in _EN_PROPER_SKIP:
                                key = m_cap.group(1).lower()
                                tot_f[key] += 1
                                seen_ep.add(key)
                for k in seen_ep:
                    ep_f[k] += 1
            min_e = 1 if len(en_cues_all) <= 2 else max(2, int(round(len(en_cues_all) * 0.20)))
            en_ranked = sorted(
                (k for k, ec in ep_f.items() if ec >= min_e and tot_f[k] >= 2),
                key=lambda k: (ep_f[k], tot_f[k]),
                reverse=True,
            )
            sig.extend(f"en:{k}" for k in en_ranked[:top_k])

    if ar_texts:
        ar_toks = extract_arabic_character_tokens(ar_texts, episode_durations=episode_durations, top_k=top_k)
        sig.extend(f"ar:{t}" for t in ar_toks)

    return sig


FRANCHISE_JACCARD_THRESHOLD = 0.22


def cluster_franchise_seasons_offline(
    groups: List[MediaGroup],
    cached_meta: Optional[Dict[str, Dict[str, object]]] = None,
    min_jaccard: float = FRANCHISE_JACCARD_THRESHOLD,
) -> Tuple[Dict[str, str], Dict[str, int]]:
    """
    Layer 2 Offline Cross-Season Franchise Clustering (Transitive Single-Linkage):
      - Computes Jaccard similarity across `character_signature` sets (`en:` vs `en:`, `ar:` vs `ar:`).
      - Clusters Series `MediaGroup`s with Jaccard `>= 0.22` (`|intersection| >= 2`) via Union-Find
        transitive single-linkage so shorter/later seasons (e.g. S01 & S06) link cleanly into one franchise.
      - Orders seasons chronologically by `(min_episode_id_int, earliest_created_ts_ms)` -> `Season 1..K`.
      - Propagates any known/resolved show title across all seasons in the franchise cluster.
    Returns `(new_titles_to_cache, new_seasons_to_cache)`.
    """
    series_grps = [
        g for g in groups
        if g.is_series and not g.is_ghost and not g.movie_id.startswith("unpaired_") and g.character_signature
    ]
    if len(series_grps) < 2:
        return {}, {}

    n = len(series_grps)
    parent = list(range(n))

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _jaccard(s1: Set[str], s2: Set[str]) -> Tuple[float, int]:
        if not s1 or not s2:
            return 0.0, 0
        inter = len(s1 & s2)
        uni = len(s1 | s2)
        return (inter / float(uni) if uni > 0 else 0.0), inter

    en_sets = [{t for t in g.character_signature if t.startswith("en:")} for g in series_grps]
    ar_sets = [{t for t in g.character_signature if t.startswith("ar:")} for g in series_grps]

    for i in range(n):
        for j in range(i + 1, n):
            j_en, i_en = _jaccard(en_sets[i], en_sets[j])
            j_ar, i_ar = _jaccard(ar_sets[i], ar_sets[j])
            if (j_en >= min_jaccard and i_en >= 2) or (j_ar >= min_jaccard and i_ar >= 2):
                ri, rj = _find(i), _find(j)
                if ri != rj:
                    parent[rj] = ri

    clusters: Dict[int, List[MediaGroup]] = {}
    for idx, g in enumerate(series_grps):
        clusters.setdefault(_find(idx), []).append(g)

    meta = cached_meta or {}
    titles_out: Dict[str, str] = {}
    seasons_out: Dict[str, int] = {}

    def _grp_order_key(grp: MediaGroup) -> Tuple[int, int]:
        ep_ints = [int(e.episode_id) for e in grp.episodes if e.episode_id.isdigit()]
        min_eid = min(ep_ints) if ep_ints else 10**12
        min_ts = min((e.created_ts_ms for e in grp.episodes if e.created_ts_ms > 0), default=10**15)
        return min_eid, min_ts

    for comp in clusters.values():
        if len(comp) < 2:
            continue
        comp.sort(key=_grp_order_key)
        cluster_id = f"cluster_{comp[0].movie_id}"

        # Check if ANY season in this franchise already has a real human-readable title
        shared_title = ""
        for g in comp:
            if not g.title.startswith(("Series #", "Movie #", "Unpaired #")):
                shared_title = re.sub(r"\s*[\-–—:]?\s*(?:Season|موسم|الموسم)\s*\d{1,2}\s*$", "", g.title, flags=re.IGNORECASE).strip() or g.title
                break

        for idx_s, g in enumerate(comp, 1):
            g.franchise_cluster_id = cluster_id
            cached_s = int((meta.get(g.movie_id) or {}).get("season_number") or 0)
            if not g.season_verified and cached_s <= 0:
                g.season_number = idx_s
                g.season_verified = True
                seasons_out[g.movie_id] = idx_s
            if shared_title and g.title.startswith("Series #"):
                g.title = shared_title
                titles_out[g.movie_id] = shared_title

    return titles_out, seasons_out


def _linear_sum_assignment(cost_matrix: List[List[float]]) -> List[Tuple[int, int]]:
    """
    Pure-Python Hungarian algorithm (O(min(R,C)^2 * max(R,C))) solving exact minimum-weight
    bipartite matching for any rectangular matrix without external dependencies.
    """
    if not cost_matrix or not cost_matrix[0]:
        return []
    n_rows = len(cost_matrix)
    n_cols = len(cost_matrix[0])
    transposed = False
    if n_rows > n_cols:
        cost_matrix = [[cost_matrix[r][c] for r in range(n_rows)] for c in range(n_cols)]
        n_rows, n_cols = n_cols, n_rows
        transposed = True

    inf = float("inf")
    u = [0.0] * (n_rows + 1)
    v = [0.0] * (n_cols + 1)
    p = [0] * (n_cols + 1)
    way = [0] * (n_cols + 1)

    for i in range(1, n_rows + 1):
        p[0] = i
        j0 = 0
        minv = [inf] * (n_cols + 1)
        used = [False] * (n_cols + 1)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = inf
            j1 = 0
            row_i0 = cost_matrix[i0 - 1]
            for j in range(1, n_cols + 1):
                if not used[j]:
                    cur = row_i0[j - 1] - u[i0] - v[j]
                    if cur < minv[j]:
                        minv[j] = cur
                        way[j] = j0
                    if minv[j] < delta:
                        delta = minv[j]
                        j1 = j
            for j in range(n_cols + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break

    pairs: List[Tuple[int, int]] = []
    for j in range(1, n_cols + 1):
        if p[j] != 0:
            r, c = p[j] - 1, j - 1
            pairs.append((c, r) if transposed else (r, c))
    pairs.sort()
    return pairs


def pair_playlists_to_subtitles(
    playlists: List[dict],
    sub_episodes: List[dict],
) -> Dict[int, dict]:
    """
    Co-Creation Timestamp Pairing First, Batch Rank + Duration Validation Second:
      1. Primary cost minimizes `|playlist_mtime - subtitle_mtime|`.
      2. When multiple episodes are batch-queued together in HiTV (sharing nearly identical
         1-second-granularity download `mtime`s within a tight <=5s burst), uses monotonic
         queue rank (`ts_ms`, `m3u8_cid`) + ascending `episodeId` to break ties cleanly.
      3. Enforces duration validity constraint `last_sub_cue <= video_duration + 10s` (and
         assigns high cost >= 10,000 when `duration == 0` so zero-duration rows stay unpaired).
    Returns mapping `{m3u8_cid: matched_sub_episode_dict}`.
    """
    if not playlists or not sub_episodes:
        return {}

    def _pl_mtime(p: dict) -> float:
        return float(p["mtime_sec"]) if p.get("mtime_sec") is not None else (float(p.get("ts_ms", 0)) / 1000.0)

    # Sort playlists by millisecond creation timestamp (ts_ms) and m3u8_cid for true queue order
    pl_sorted_idx = sorted(
        range(len(playlists)),
        key=lambda i: (int(playlists[i].get("ts_ms", 0)), int(playlists[i]["m3u8_cid"])),
    )
    pl_batch_rank: Dict[int, int] = {}
    cur_rank = 0
    prev_t: Optional[float] = None
    for idx_p in pl_sorted_idx:
        t_val = _pl_mtime(playlists[idx_p])
        if prev_t is None or abs(t_val - prev_t) > 5.0:
            cur_rank = 0
        else:
            cur_rank += 1
        pl_batch_rank[idx_p] = cur_rank
        prev_t = t_val

    sub_by_time = sorted(
        range(len(sub_episodes)),
        key=lambda i: (float(sub_episodes[i].get("mtime_sec", 0.0)), int(sub_episodes[i].get("episode_num_int", 0))),
    )
    sub_clusters: List[List[int]] = []
    for idx_s in sub_by_time:
        st_val = float(sub_episodes[idx_s].get("mtime_sec", 0.0))
        if not sub_clusters or abs(st_val - float(sub_episodes[sub_clusters[-1][-1]].get("mtime_sec", 0.0))) > 5.0:
            sub_clusters.append([idx_s])
        else:
            sub_clusters[-1].append(idx_s)
    sub_batch_rank: Dict[int, int] = {}
    for cl in sub_clusters:
        cl_ep_sorted = sorted(cl, key=lambda i: int(sub_episodes[i].get("episode_num_int", 0)))
        for r_i, idx_s in enumerate(cl_ep_sorted):
            sub_batch_rank[idx_s] = r_i

    REJECT_COST = 1e9
    cost_matrix: List[List[float]] = []
    for p_i, pl in enumerate(playlists):
        dur_v = float(pl.get("duration_sec", 0.0))
        pl_mtime = _pl_mtime(pl)
        row: List[float] = []
        for s_i, se in enumerate(sub_episodes):
            last_c = float(se.get("last_cue_sec", 0.0))
            sub_mt = float(se.get("mtime_sec", 0.0))
            is_single_movie = bool(se.get("is_single_movie"))
            time_diff = abs(pl_mtime - sub_mt)

            # Standalone movie guard: never pair an orphaned single-movie subtitle with a stream
            # created outside its 30-minute download window or belonging to a different movieId!
            pl_mv_id = str(pl.get("known_movie_id") or "")
            se_mv_id = str(se.get("movie_id") or "")
            if is_single_movie:
                if time_diff > 1800.0:
                    row.append(REJECT_COST)
                    continue
                if pl_mv_id and se_mv_id and pl_mv_id != se_mv_id:
                    row.append(REJECT_COST)
                    continue

            if time_diff <= 5.0:
                rank_pen = abs(pl_batch_rank[p_i] - sub_batch_rank[s_i]) * 10.0
                time_cost = (time_diff * 0.25) + rank_pen
            else:
                time_cost = time_diff + (min(time_diff, 3600.0) ** 2) * 1e-4

            if last_c > 0.0 and dur_v > 0.0:
                delta = dur_v - last_c
                max_credits = max(420.0, dur_v * 0.38)
                max_hard = max(650.0, dur_v * 0.48)
                seg_cnt = int(pl.get("seg_count", len(pl.get("extinfs") or ())))
                if last_c <= dur_v + 10.0 and delta <= max_credits:
                    dur_tiebreak = max(0.0, delta) * 0.02
                    c = time_cost + dur_tiebreak
                elif last_c <= dur_v + 45.0 and abs(delta) <= max_hard:
                    c = 50_000.0 + time_cost + (abs(delta) * 5.0)
                elif (
                    not is_single_movie
                    and bool(pl.get("has_endlist"))
                    and seg_cnt >= 10
                    and dur_v >= 90.0
                    and last_c <= max(2100.0, dur_v * 2.5)
                ):
                    # Valid shorter TV/Anime CDN encode with explicit #EXT-X-ENDLIST (e.g., 10m33s stream vs 21m SRT):
                    # soft penalty (+2,500) so full-length episodes lock first while keeping 1-to-1 pairing intact!
                    c = 2_500.0 + time_cost + (abs(delta) * 0.5)
                else:
                    c = REJECT_COST
            else:
                c = 10_000.0 + time_cost
            row.append(c)
        cost_matrix.append(row)

    assignments = _linear_sum_assignment(cost_matrix)
    matched: Dict[int, dict] = {}
    for p_idx, s_idx in assignments:
        if cost_matrix[p_idx][s_idx] < REJECT_COST * 0.5:
            matched[playlists[p_idx]["m3u8_cid"]] = sub_episodes[s_idx]
    return matched


def is_valid_completed_endlist_episode(
    has_endlist: bool,
    total_segs: int,
    matched_segs: int,
    duration_sec: float,
) -> bool:
    """
    Return True if an `#EXT-X-ENDLIST` HLS episode stream is validly completed:
      - Exact segment match (`matched_segs == total_segs > 0`), OR
      - Valid completed shorter/standard `#EXT-X-ENDLIST` episode (`total_segs >= 10`, `duration_sec >= 90s`)
        with `matched_segs >= max(10, total_segs - 1, int(total_segs * 0.95))` (covers 0.1s padding tails).
    """
    if not has_endlist or total_segs <= 0:
        return False
    if matched_segs == total_segs:
        return True
    if total_segs >= 10 and duration_sec >= 90.0:
        min_ok = max(10, total_segs - 1, int(total_segs * 0.95))
        return matched_segs >= min_ok
    return False


def parse_srt_last_timestamp_sec(srt_tail_text: str) -> float:
    """Extract the highest end-timestamp (in seconds) found in an SRT tail snippet."""
    matches = re.findall(r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})", srt_tail_text or "")
    if not matches:
        return 0.0
    best = 0.0
    for hh, mm, ss, ms in matches:
        val = int(hh) * 3600 + int(mm) * 60 + int(ss) + int(ms) / 1000.0
        if val > best:
            best = val
    return best


def parse_pes_pts_dts(payload: bytes) -> Tuple[Optional[int], Optional[int]]:
    """Decode 33-bit 90kHz PTS and DTS from a PES header payload (starting right after 00 00 01 <sid>)."""
    if len(payload) < 9:
        return None, None
    pts_dts_flag = (payload[3] >> 6) & 0x03
    pts: Optional[int] = None
    dts: Optional[int] = None
    if pts_dts_flag >= 2 and len(payload) >= 10:
        b = payload[5:10]
        pts = (
            (((b[0] >> 1) & 0x07) << 30)
            | (b[1] << 22)
            | (((b[2] >> 1) & 0x7F) << 15)
            | (b[3] << 7)
            | ((b[4] >> 1) & 0x7F)
        )
        if pts_dts_flag == 3 and len(payload) >= 15:
            b2 = payload[10:15]
            dts = (
                (((b2[0] >> 1) & 0x07) << 30)
                | (b2[1] << 22)
                | (((b2[2] >> 1) & 0x7F) << 15)
                | (b2[3] << 7)
                | ((b2[4] >> 1) & 0x7F)
            )
        else:
            dts = pts
    return pts, dts


def inspect_mpegts_buffer(buf: bytes) -> dict:
    """
    Parse 188-byte MPEG-TS packets from a head or tail probe buffer.
    Extracts sync validity, H.264 SPS NAL hex, first/last 90kHz video PTS/DTS, and 4-bit PID Continuity Counters.
    """
    if len(buf) < 188:
        return {"is_mpegts": False}

    if buf[4:8] in (b"ftyp", b"styp"):
        return {"is_mpegts": False, "is_fmp4": True}

    sync_off = -1
    for s in range(min(188, len(buf))):
        if buf[s] == 0x47 and (s + 188 >= len(buf) or buf[s + 188] == 0x47):
            sync_off = s
            break
    if sync_off < 0:
        return {"is_mpegts": False}

    first_cc: Dict[int, int] = {}
    last_cc: Dict[int, int] = {}
    first_v_pts: Optional[int] = None
    first_v_dts: Optional[int] = None
    last_v_pts: Optional[int] = None
    last_v_dts: Optional[int] = None
    sps_hex: Optional[str] = None
    valid_pkts = 0

    for pos in range(sync_off, len(buf) - 187, 188):
        pkt = buf[pos : pos + 188]
        if pkt[0] != 0x47:
            continue
        valid_pkts += 1
        pusi = (pkt[1] >> 6) & 0x01
        pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
        afc = (pkt[3] >> 4) & 0x03
        cc = pkt[3] & 0x0F

        if afc & 0x01:
            if pid not in first_cc:
                first_cc[pid] = cc
            last_cc[pid] = cc

        pay_off = 4
        if afc & 0x02:
            pay_off += 1 + pkt[4]
        if pay_off >= 188 or not (afc & 0x01):
            continue

        payload = pkt[pay_off:]
        if pusi and len(payload) >= 9 and payload[0:3] == b"\x00\x00\x01":
            sid = payload[3]
            if 0xE0 <= sid <= 0xEF:
                pts, dts = parse_pes_pts_dts(payload[4:])
                if pts is not None:
                    if first_v_pts is None:
                        first_v_pts = pts
                        first_v_dts = dts
                    last_v_pts = pts
                    last_v_dts = dts
                if sps_hex is None:
                    idx67 = payload.find(b"\x00\x00\x01\x67")
                    if idx67 != -1:
                        end_nal = payload.find(b"\x00\x00\x01", idx67 + 4)
                        sps_bytes = payload[idx67 + 4 : (end_nal if end_nal != -1 else min(len(payload), idx67 + 36))]
                        sps_hex = sps_bytes.hex()

    return {
        "is_mpegts": valid_pkts > 0,
        "sps": sps_hex,
        "first_v_pts": first_v_pts,
        "first_v_dts": first_v_dts,
        "last_v_pts": last_v_pts,
        "last_v_dts": last_v_dts,
        "first_cc": first_cc,
        "last_cc": last_cc,
    }


def _get_cc(cc_map: Any, pid: int) -> Optional[int]:
    if not isinstance(cc_map, dict):
        return None
    v = cc_map.get(pid)
    if v is None:
        v = cc_map.get(str(pid))
    return int(v) if v is not None else None


def _seg_pts_duration(seg: dict) -> Optional[float]:
    st = seg.get("start_pts")
    en = seg.get("end_pts")
    if st is None or en is None or en < st:
        return None
    return (en - st) / 90000.0


def _compute_chain_seg_durs(chain: List[dict]) -> List[float]:
    durs: List[float] = []
    n = len(chain)
    for i in range(n):
        if i + 1 < n:
            d = (chain[i + 1]["start_pts"] - chain[i]["start_pts"]) / 90000.0
            durs.append(max(0.0, d))
        else:
            last_d = _seg_pts_duration(chain[i])
            durs.append(last_d if last_d is not None else 0.0)
    return durs


def _extinf_profile_error(chain_durs: List[float], pl_extinfs: List[float]) -> float:
    """
    Mean absolute per-segment duration error comparing observed MPEG-TS PTS segment durations
    against an #EXTM3U's #EXTINF sequence (with extra weight on the unique final segment).
    """
    m = min(len(chain_durs), len(pl_extinfs))
    if m == 0:
        return 0.0
    errs: List[float] = []
    for i in range(m):
        cd = chain_durs[i]
        pe = pl_extinfs[i]
        if i == len(chain_durs) - 1:
            if cd <= 0.0:
                continue
            # Tail PTS duration is ~1-2 frames shorter than exact #EXTINF
            errs.append(max(0.0, abs(cd - pe) - 0.15))
        else:
            errs.append(abs(cd - pe))
    if not errs:
        return 0.0
    mean_err = sum(errs) / len(errs)
    # Extra fingerprint weight on final segment when lengths match
    if len(chain_durs) == len(pl_extinfs) and chain_durs[-1] > 0.0:
        last_err = max(0.0, abs(chain_durs[-1] - pl_extinfs[-1]) - 0.18)
        mean_err += last_err * 0.5
    return mean_err


def solve_sparse_bipartite_max_match(
    n_left: int,
    n_right: int,
    adj: List[List[Tuple[float, int]]],
) -> Dict[int, int]:
    """
    Exact maximum-cardinality minimum-cost bipartite matching on a sparse segment DAG.
    Uses successive shortest augmenting paths with Johnson potentials + Dijkstra (`O(M log N)`),
    preventing greedy chain-stealing / cross-episode tail swaps across interleaved downloads.
    """
    if n_left <= 0 or n_right <= 0:
        return {}
    inf = 1e18
    src = n_left + n_right
    sink = src + 1
    n_tot = sink + 1
    graph: List[List[List[float]]] = [[] for _ in range(n_tot)]

    def _add_edge(fr: int, to: int, cap: int, cost: float) -> None:
        graph[fr].append([to, cap, cost, len(graph[to])])
        graph[to].append([fr, 0, -cost, len(graph[fr]) - 1])

    for u in range(n_left):
        if adj[u]:
            _add_edge(src, u, 1, 0.0)
            for cost, v in adj[u]:
                _add_edge(u, n_left + v, 1, float(cost))
    for v in range(n_right):
        _add_edge(n_left + v, sink, 1, 0.0)

    pot = [0.0] * n_tot
    while True:
        dist = [inf] * n_tot
        parent_v = [-1] * n_tot
        parent_e = [-1] * n_tot
        dist[src] = 0.0
        pq: List[Tuple[float, int]] = [(0.0, src)]
        while pq:
            d, u = heapq.heappop(pq)
            if d > dist[u] + 1e-9:
                continue
            for ei, edge in enumerate(graph[u]):
                to = int(edge[0])
                cap = int(edge[1])
                cost = float(edge[2])
                if cap > 0:
                    nd = d + cost + pot[u] - pot[to]
                    if nd < dist[to] - 1e-9:
                        dist[to] = nd
                        parent_v[to] = u
                        parent_e[to] = ei
                        heapq.heappush(pq, (nd, to))
        if dist[sink] >= inf * 0.5:
            break
        for i in range(n_tot):
            if dist[i] < inf * 0.5:
                pot[i] += dist[i]
        curr = sink
        while curr != src:
            pv = parent_v[curr]
            pe = parent_e[curr]
            rev = int(graph[pv][pe][3])
            graph[pv][pe][1] = int(graph[pv][pe][1]) - 1
            graph[curr][rev][1] = int(graph[curr][rev][1]) + 1
            curr = pv

    matched: Dict[int, int] = {}
    for u in range(n_left):
        for edge in graph[u]:
            to = int(edge[0])
            cap = int(edge[1])
            if n_left <= to < n_left + n_right and cap == 0:
                matched[u] = to - n_left
                break
    return matched


def separate_and_order_segments(
    playlists: List[dict],
    seg_probes: Dict[int, dict],
) -> Dict[int, List[int]]:
    """
    Zero-root stream separator & segment chain solver:
      - Interleaved movies/seasons with distinct H.264 SPS (exact O(N log N) partition)
      - Parallel same-SPS TV episodes with continuous 4-PID (`0/4096/256/257`) MPEG-TS CCs:
        solved globally via `solve_sparse_bipartite_max_match` (zero greedy tail-stealing!)
      - Same-SPS TV episodes whose CDN resets CC=0 per segment: `#EXTINF` profile + timestamp-bounded solver
    """
    result: Dict[int, List[int]] = {p["m3u8_cid"]: [] for p in playlists}
    active_playlists = [p for p in playlists if not p.get("is_encrypted") and p.get("extinfs")]
    if not active_playlists or not seg_probes:
        return result

    valid_segs = [
        m for m in seg_probes.values()
        if m.get("is_mpegts", True) and m.get("start_pts") is not None
    ]
    if not valid_segs:
        return result

    valid_segs.sort(key=lambda s: (s["start_pts"], s["ts_ms"], s["cid"]))

    known_sps = [s for s in valid_segs if s.get("sps")]
    sps_buckets: Dict[str, List[dict]] = {}
    for s in valid_segs:
        sps_key = s.get("sps")
        if not sps_key and known_sps:
            nearest = min(known_sps, key=lambda k: abs(k["ts_ms"] - s["ts_ms"]))
            sps_key = nearest["sps"]
        sps_buckets.setdefault(sps_key or "unknown", []).append(s)

    extracted_chains: List[dict] = []

    for _sps_key, bucket in sps_buckets.items():
        by_time = sorted(bucket, key=lambda s: s["ts_ms"])
        time_sessions: List[List[dict]] = []
        for seg in by_time:
            if not time_sessions or (seg["ts_ms"] - time_sessions[-1][-1]["ts_ms"]) > 45 * 60 * 1000:
                time_sessions.append([seg])
            else:
                time_sessions[-1].append(seg)

        for session_segs in time_sessions:
            t_min = session_segs[0]["ts_ms"] - 6 * 3600 * 1000
            t_max = session_segs[-1]["ts_ms"] + 6 * 3600 * 1000
            session_pls = [
                p for p in active_playlists
                if any(t_min <= t_val <= t_max for t_val in (p.get("all_ts_ms") or [p["ts_ms"]]))
            ] or active_playlists

            pts_sorted = sorted(session_segs, key=lambda s: s["start_pts"])
            has_duplicate_pts = any(
                abs(pts_sorted[i + 1]["start_pts"] - pts_sorted[i]["start_pts"]) < 45_000
                for i in range(len(pts_sorted) - 1)
            )
            if not has_duplicate_pts:
                ch_mtimes_single = [
                    float(s["mtime_sec"]) if s.get("mtime_sec") is not None else (s["ts_ms"] / 1000.0)
                    for s in pts_sorted
                ]
                extracted_chains.append({
                    "cids": [s["cid"] for s in pts_sorted],
                    "min_ts_ms": min(s["ts_ms"] for s in pts_sorted),
                    "min_mtime_sec": min(ch_mtimes_single),
                    "first_cid": pts_sorted[0]["cid"],
                    "seg_durs": _compute_chain_seg_durs(pts_sorted),
                    "duration_sec": (
                        ((pts_sorted[-1].get("end_pts") or pts_sorted[-1]["start_pts"]) - pts_sorted[0]["start_pts"])
                        / 90000.0
                    ),
                })
                continue

            cc0_count = sum(1 for s in session_segs if _get_cc(s.get("first_cc"), 256) == 0)
            cc_resets_per_seg = (cc0_count > len(session_segs) * 0.45)
            no_cc_present = all(not s.get("first_cc") for s in session_segs)

            # Mode A: Global Min-Cost Bipartite 4-PID (`0/4096/256/257`) DAG Solver
            if not cc_resets_per_seg and not no_cc_present:
                b_sorted = sorted(session_segs, key=lambda s: (s["start_pts"], s["ts_ms"], s["cid"]))
                n_b = len(b_sorted)
                pts_bins_dag: Dict[int, List[Tuple[int, dict]]] = {}
                for idx_s, s in enumerate(b_sorted):
                    pts_bins_dag.setdefault(int(s["start_pts"] // 90000), []).append((idx_s, s))

                adj: List[List[Tuple[float, int]]] = [[] for _ in range(n_b)]
                for u_idx, curr in enumerate(b_sorted):
                    has_end = curr.get("end_pts") is not None and curr["end_pts"] >= curr["start_pts"]
                    if has_end:
                        lo_s = int((curr["end_pts"] - 45_000) // 90000)
                        hi_s = int((curr["end_pts"] + 198_000) // 90000)
                    else:
                        lo_s = int((curr["start_pts"] + 720_000) // 90000)
                        hi_s = int((curr["start_pts"] + 1_800_000) // 90000)

                    for sec_k in range(lo_s, hi_s + 1):
                        for v_idx, cand in pts_bins_dag.get(sec_k, ()):
                            if v_idx <= u_idx:
                                continue
                            step_s = (cand["start_pts"] - curr["start_pts"]) / 90000.0
                            if step_s < 0.15 or step_s > 35.0:
                                continue
                            if has_end:
                                gap_s = (cand["start_pts"] - curr["end_pts"]) / 90000.0
                                if gap_s < -0.45 or gap_s > 2.2:
                                    continue
                                pts_err = abs(gap_s)
                            else:
                                pts_err = abs(step_s - 10.0)

                            av_ok, av_bad, psi_ok, psi_bad = 0, 0, 0, 0
                            for pid in (256, 257):
                                c1, c2 = _get_cc(curr.get("last_cc"), pid), _get_cc(cand.get("first_cc"), pid)
                                if c1 is not None and c2 is not None:
                                    if ((c1 + 1) & 0x0F) == c2:
                                        av_ok += 1
                                    else:
                                        av_bad += 1
                            for pid in (0, 4096):
                                c1, c2 = _get_cc(curr.get("last_cc"), pid), _get_cc(cand.get("first_cc"), pid)
                                if c1 is not None and c2 is not None:
                                    if ((c1 + 1) & 0x0F) == c2:
                                        psi_ok += 1
                                    else:
                                        psi_bad += 1
                            if av_bad > 0 or av_ok == 0 or psi_bad > 0:
                                continue

                            dt_s = (cand["ts_ms"] - curr["ts_ms"]) / 1000.0
                            back_pen = 5000.0 if dt_s < -15.0 else 0.0
                            time_cost = min(abs(dt_s), 3600.0) * 0.5 + (abs(dt_s) * 1e-4)
                            cid_cost = abs(cand["cid"] - curr["cid"]) * 0.01
                            cc_bonus = (4 - (av_ok + psi_ok)) * 5.0
                            edge_cost = back_pen + cc_bonus + (pts_err * 20.0) + time_cost + cid_cost
                            adj[u_idx].append((edge_cost, v_idx))

                nxt_map = solve_sparse_bipartite_max_match(n_b, n_b, adj)
                has_pred = set(nxt_map.values())
                dag_chains: List[dict] = []
                for start_i in range(n_b):
                    if start_i in has_pred:
                        continue
                    ch_indices = [start_i]
                    cur_i = start_i
                    while cur_i in nxt_map:
                        cur_i = nxt_map[cur_i]
                        ch_indices.append(cur_i)
                    ch = [b_sorted[i] for i in ch_indices]
                    ch_mtimes = [
                        float(s["mtime_sec"]) if s.get("mtime_sec") is not None else (s["ts_ms"] / 1000.0)
                        for s in ch
                    ]
                    dag_chains.append({
                        "cids": [s["cid"] for s in ch],
                        "min_ts_ms": min(s["ts_ms"] for s in ch),
                        "min_mtime_sec": min(ch_mtimes),
                        "first_cid": ch[0]["cid"],
                        "seg_durs": _compute_chain_seg_durs(ch),
                        "duration_sec": (
                            ((ch[-1].get("end_pts") or ch[-1]["start_pts"]) - ch[0]["start_pts"]) / 90000.0
                        ),
                    })
                # Filter orphan micro-fragments (<10 segs) only when full-length chains exist for the playlists
                min_pl_segs = min((len(p["extinfs"]) for p in session_pls), default=1)
                if min_pl_segs >= 10:
                    full_dag = [c for c in dag_chains if len(c["cids"]) >= 10]
                    extracted_chains.extend(full_dag if len(full_dag) >= len(session_pls) else dag_chains)
                else:
                    extracted_chains.extend(dag_chains)
                continue

            # Mode B: CDN resets CC=0 on every segment -> #EXTINF profile + timestamp-bounded solver
            min_sess_pts = min(s["start_pts"] for s in session_segs)
            remaining = sorted(session_segs, key=lambda s: (s["start_pts"], s["ts_ms"], s["cid"]))
            used_cids: Set[int] = set()

            pts_bins: Dict[int, List[dict]] = {}
            for s in remaining:
                pts_bins.setdefault(int(s["start_pts"] // 90000), []).append(s)

            for seed in remaining:
                if seed["cid"] in used_cids:
                    continue
                chain = [seed]
                used_cids.add(seed["cid"])
                curr = seed

                starts_at_zero = (seed["start_pts"] - min_sess_pts) <= 15 * 90000
                seed_dur = _seg_pts_duration(seed)
                pl_err: Dict[int, float] = {}
                if starts_at_zero:
                    for pi, pl in enumerate(session_pls):
                        if pl["extinfs"]:
                            init_e = (
                                max(0.0, abs(seed_dur - pl["extinfs"][0]) - 0.2)
                                if seed_dur is not None
                                else 0.0
                            )
                            pl_err[pi] = init_e

                while True:
                    pos = len(chain) - 1
                    has_end = bool(curr.get("end_pts") is not None and curr["end_pts"] >= curr["start_pts"])
                    if has_end:
                        lo_s = int((curr["end_pts"] - 36_000) // 90000)
                        hi_s = int((curr["end_pts"] + 162_000) // 90000)
                    else:
                        lo_s = int((curr["start_pts"] + 90_000) // 90000)
                        hi_s = int((curr["start_pts"] + 3_150_000) // 90000)

                    # Playlists still consistent with this chain up to `pos`
                    compat_pis: List[int] = []
                    ended_compat = False
                    if starts_at_zero and pl_err:
                        best_so_far = min(pl_err.values())
                        thresh = best_so_far + 1.8
                        for pi, e_val in pl_err.items():
                            if e_val <= thresh:
                                n_ext = len(session_pls[pi]["extinfs"])
                                if pos + 1 < n_ext:
                                    compat_pis.append(pi)
                                elif pos + 1 == n_ext:
                                    ended_compat = True

                    candidates: List[Tuple[float, float, Optional[float], dict]] = []
                    for sec_k in range(lo_s, hi_s + 1):
                        for cand in pts_bins.get(sec_k, ()):
                            if cand["cid"] in used_cids:
                                continue
                            step_sec = (cand["start_pts"] - curr["start_pts"]) / 90000.0
                            if step_sec < 0.5 or step_sec > 35.0:
                                continue

                            if has_end:
                                gap_sec = (cand["start_pts"] - curr["end_pts"]) / 90000.0
                                if gap_sec < -0.35 or gap_sec > 1.8:
                                    continue
                                pts_err = abs(gap_sec)
                            else:
                                pts_err = abs(step_sec - 10.0)
                                if pts_err > 4.0:
                                    continue

                            cc_bonus = 0.0
                            if not cc_resets_per_seg:
                                v_end = _get_cc(curr.get("last_cc"), 256)
                                v_st = _get_cc(cand.get("first_cc"), 256)
                                if v_end is not None and v_st is not None:
                                    if ((v_end + 1) & 0x0F) == v_st:
                                        cc_bonus -= 60.0
                                    else:
                                        cc_bonus += 95.0

                                a_end = _get_cc(curr.get("last_cc"), 257)
                                a_st = _get_cc(cand.get("first_cc"), 257)
                                if a_end is not None and a_st is not None:
                                    if ((a_end + 1) & 0x0F) == a_st:
                                        cc_bonus -= 30.0
                                    else:
                                        cc_bonus += 35.0

                            # #EXTINF duration sequence matching (prevents same-SPS chunk bleeding!)
                            cand_dur = _seg_pts_duration(cand)
                            extinf_pen = 0.0
                            if starts_at_zero and pl_err:
                                if compat_pis:
                                    best_step_e = float("inf")
                                    best_next_e = 0.0
                                    best_comb = float("inf")
                                    for pi in compat_pis:
                                        exts = session_pls[pi]["extinfs"]
                                        s_e = abs(step_sec - exts[pos])
                                        c_e = (
                                            max(0.0, abs(cand_dur - exts[pos + 1]) - 0.18)
                                            if (cand_dur is not None and pos + 1 < len(exts))
                                            else 0.0
                                        )
                                        comb = (s_e * 55.0) + (c_e * 45.0) + (pl_err[pi] * 12.0)
                                        if comb < best_comb:
                                            best_comb = comb
                                            best_step_e = s_e
                                            best_next_e = c_e
                                    extinf_pen = (best_step_e * 55.0) + (best_next_e * 45.0)
                                    if best_step_e > 1.25:
                                        extinf_pen += 90.0
                                elif ended_compat:
                                    # All matching playlists ended at this exact segment!
                                    extinf_pen = 140.0

                            curr_t = float(curr["mtime_sec"]) if curr.get("mtime_sec") is not None else (curr["ts_ms"] / 1000.0)
                            cand_t = float(cand["mtime_sec"]) if cand.get("mtime_sec") is not None else (cand["ts_ms"] / 1000.0)
                            time_diff_sec = abs(cand_t - curr_t)
                            cid_diff = abs(cand["cid"] - curr["cid"])
                            if time_diff_sec > 7200:
                                continue
                            # Timestamp-bounded isolation: strongly favor segments written in the same
                            # download window (especially when CDN resets CC=0 on identical-length episodes)
                            time_weight = 0.25 if cc_resets_per_seg else 0.12
                            window_jump_pen = 55.0 if (cc_resets_per_seg and time_diff_sec > 300.0) else 0.0
                            cost = (
                                cc_bonus
                                + (pts_err * 30.0)
                                + extinf_pen
                                + (min(time_diff_sec, 300.0) * time_weight)
                                + window_jump_pen
                                + (cid_diff * 0.02)
                            )
                            candidates.append((cost, step_sec, cand_dur, cand))

                    if not candidates:
                        break
                    candidates.sort(key=lambda x: x[0])
                    best_cost, best_step_sec, best_cand_dur, best_cand = candidates[0]
                    if best_cost > 120.0:
                        break

                    # Update cumulative #EXTINF profile error for each playlist
                    if starts_at_zero and pl_err:
                        for pi in list(pl_err.keys()):
                            exts = session_pls[pi]["extinfs"]
                            if pos + 1 < len(exts):
                                step_e = abs(best_step_sec - exts[pos])
                                next_e = (
                                    max(0.0, abs(best_cand_dur - exts[pos + 1]) - 0.2)
                                    if best_cand_dur is not None
                                    else 0.0
                                )
                                pl_err[pi] += step_e + (next_e * 0.6)
                            else:
                                pl_err[pi] += 50.0

                    chain.append(best_cand)
                    used_cids.add(best_cand["cid"])
                    curr = best_cand

                dur_chain = (
                    ((chain[-1].get("end_pts") or chain[-1]["start_pts"]) - chain[0]["start_pts"]) / 90000.0
                )
                ch_mtimes = [
                    float(s["mtime_sec"]) if s.get("mtime_sec") is not None else (s["ts_ms"] / 1000.0)
                    for s in chain
                ]
                extracted_chains.append({
                    "cids": [s["cid"] for s in chain],
                    "min_ts_ms": min(s["ts_ms"] for s in chain),
                    "min_mtime_sec": min(ch_mtimes),
                    "first_cid": chain[0]["cid"],
                    "seg_durs": _compute_chain_seg_durs(chain),
                    "duration_sec": dur_chain,
                })

    # Match extracted chains to active_playlists via exact Hungarian bipartite assignment
    if not extracted_chains:
        return result

    REJECT_COST = 1e9
    cost_matrix: List[List[float]] = []
    for pl in active_playlists:
        n_exp = len(pl["extinfs"])
        dur_exp = pl["duration_sec"]
        all_ts_s = [t_ms / 1000.0 for t_ms in (pl.get("all_ts_ms") or [pl["ts_ms"]])]
        if pl.get("mtime_sec") is not None:
            all_ts_s.append(float(pl["mtime_sec"]))
        all_mcids = pl.get("all_m3u8_cids") or [pl["m3u8_cid"]]
        row: List[float] = []
        for ch in extracted_chains:
            ch_mtime_s = float(ch.get("min_mtime_sec", ch["min_ts_ms"] / 1000.0))
            dt_sec = min((ch_mtime_s - ts_ref for ts_ref in all_ts_s), key=abs)
            if dt_sec < -6 * 3600 or dt_sec > 8 * 3600:
                row.append(REJECT_COST)
                continue
            n_got = len(ch["cids"])
            seg_diff = abs(n_got - n_exp)
            dur_diff = abs(ch["duration_sec"] - dur_exp)
            prof_err = _extinf_profile_error(ch.get("seg_durs", []), pl["extinfs"])
            cid_order_pen = 50.0 if all(ch["first_cid"] < mc - 50 for mc in all_mcids) else 0.0
            min_cid_dist = min(abs(ch["first_cid"] - mc) for mc in all_mcids) * 0.15
            pre_m3u8_pen = 120.0 if dt_sec < -30.0 else 0.0
            time_anchor_cost = (abs(dt_sec) * 0.45) + (min(abs(dt_sec), 3600.0) ** 2) * 1e-4
            cost = (
                (seg_diff * 2500.0)
                + (prof_err * 150.0)
                + (dur_diff * 15.0)
                + time_anchor_cost
                + pre_m3u8_pen
                + cid_order_pen
                + min_cid_dist
            )
            row.append(cost)
        cost_matrix.append(row)

    for p_idx, c_idx in _linear_sum_assignment(cost_matrix):
        if cost_matrix[p_idx][c_idx] < REJECT_COST * 0.5:
            pl_cid = active_playlists[p_idx]["m3u8_cid"]
            result[pl_cid] = extracted_chains[c_idx]["cids"]

    return result


_SIZE_STR_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(TB|GB|MB|KB|G|M|K)\b", flags=re.IGNORECASE)
_EP_COUNT_RE = re.compile(
    r"(?:(\d{1,4})\s*(?:episodes?|eps?\.?|حلقات|حلقة|集)|(?:episodes?|eps?\.?)\s*[:#]?\s*(\d{1,4})|(\d{1,3})\s*/\s*(\d{1,3}))",
    flags=re.IGNORECASE,
)
_EP_ROW_RE = re.compile(
    r"(?:(?:episode|ep\.?)\s*#?\s*(\d{1,4})|الحلقة\s*(?:رقم\s*)?(\d{1,4}))",
    flags=re.IGNORECASE,
)
_BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")
_UI_BOILERPLATE_RE = re.compile(
    r"^(downloads?|downloaded|downloading|paused?|completed?|edit|delete|select\s+all|cancel|ok|"
    r"all|storage|free|used|manage|clear|retry|resume|pause|back|search|sort|filter|settings?|"
    r"التنزيلات|التحميلات|تم التنزيل|تعديل|حذف|تحديد الكل|إلغاء|متوقف|مكتمل|الكل|التخزين|المساحة|"
    r"\d{1,2}:\d{2}|100%|\d+%|\d+\s*/\s*\d+)$",
    flags=re.IGNORECASE,
)


def _parse_human_size_bytes(text: str) -> int:
    m = _SIZE_STR_RE.search(text or "")
    if not m:
        return 0
    val = float(m.group(1))
    unit = m.group(2).upper()
    mult = {
        "K": 1024,
        "KB": 1024,
        "M": 1024 ** 2,
        "MB": 1024 ** 2,
        "G": 1024 ** 3,
        "GB": 1024 ** 3,
        "T": 1024 ** 4,
        "TB": 1024 ** 4,
    }.get(unit, 1)
    return int(round(val * mult))


def _parse_bounds(bounds_str: str) -> Optional[Tuple[int, int, int, int]]:
    m = _BOUNDS_RE.match(bounds_str or "")
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))


def parse_hitv_ui_xml(xml_text: str) -> List[dict]:
    """
    Bounding-box Android `uiautomator dump` XML parser for BOTH:
      1. Main HiTV Downloads list: groups vertically overlapping/adjacent TextViews
         (`|y_center_diff| < 140px`) into unified cards `{title, episode_count, size_bytes}`
         even when Series cards have separate sibling TextViews and NO episode-count badge!
      2. Open Series detail screen: detects visible episode rows (`الحلقة رقم 13`, `Episode 13`)
         and extracts the page header title + visible episode count & total size!
    """
    if not xml_text or not xml_text.strip():
        return []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []

    # Collect every visible text leaf with bounding box
    nodes: List[dict] = []
    max_y = 0
    for el in root.iter():
        txt = (el.attrib.get("text") or "").strip()
        desc = (el.attrib.get("content-desc") or "").strip()
        val = txt or desc
        b = _parse_bounds(el.attrib.get("bounds", ""))
        if b:
            max_y = max(max_y, b[3])
        if not val or not b:
            continue
        x1, y1, x2, y2 = b
        # Ignore zero-area invisible nodes
        if x2 <= x1 or y2 <= y1:
            continue
        nodes.append({
            "text": val,
            "x1": x1,
            "y1": y1,
            "x2": x2,
            "y2": y2,
            "yc": (y1 + y2) / 2.0,
        })

    if not nodes:
        return []

    # Filter out top system status bar (y2 < 85px on tall screens) and bottom storage bar
    filtered: List[dict] = []
    for n in nodes:
        if max_y > 1000 and n["y2"] < 85:
            continue
        if max_y > 1000 and n["y1"] > max_y - 95 and any(
            k in n["text"].lower() for k in ("available", "free", "used", "storage", "متاح", "التخزين", "مساحة")
        ):
            continue
        filtered.append(n)

    if not filtered:
        return []

    # Sort top-to-bottom, left-to-right, and cluster vertically proximate nodes (|y_center_diff| < 140px)
    filtered.sort(key=lambda n: (n["yc"], n["x1"]))
    bands: List[List[dict]] = []
    for n in filtered:
        if not bands:
            bands.append([n])
            continue
        prev_band = bands[-1]
        prev_yc = sum(x["yc"] for x in prev_band) / len(prev_band)
        # Keep separate rows distinct if both already hold a size indicator (prevents merging tight rows)
        prev_has_sz = any(_parse_human_size_bytes(x["text"]) > 0 for x in prev_band)
        curr_is_sz = _parse_human_size_bytes(n["text"]) > 0
        if abs(n["yc"] - prev_yc) < 140.0 and not (prev_has_sz and curr_is_sz):
            prev_band.append(n)
        else:
            bands.append([n])

    # Check if user is currently inside a Series Detail screen (2+ visible episode rows like 'الحلقة رقم 13' / 'Episode 13')
    ep_bands: List[Tuple[int, int, float]] = []  # (ep_num, size_bytes, min_y1)
    for b in bands:
        joined = " | ".join(x["text"] for x in b)
        m_row = _EP_ROW_RE.search(joined)
        if m_row:
            ep_n = int(m_row.group(1) or m_row.group(2) or 0)
            sz_b = _parse_human_size_bytes(joined)
            ep_bands.append((ep_n, sz_b, min(x["y1"] for x in b)))

    if len(ep_bands) >= 2:
        min_ep_y = min(e[2] for e in ep_bands)
        # Find the cleanest non-boilerplate header title above the episode list
        header_title = ""
        for n in filtered:
            if n["y2"] >= min_ep_y:
                continue
            t_str = n["text"]
            if _UI_BOILERPLATE_RE.match(t_str) or _SIZE_STR_RE.fullmatch(t_str) or _EP_ROW_RE.search(t_str):
                continue
            clean_t = _SIZE_STR_RE.sub("", t_str).strip(" ·|-–—")
            if len(clean_t) >= 2 and not clean_t.isdigit() and not _UI_BOILERPLATE_RE.match(clean_t):
                header_title = clean_t
                break
        if header_title:
            max_ep_num = max(e[0] for e in ep_bands)
            tot_sz = sum(e[1] for e in ep_bands)
            return [{
                "title": header_title,
                "episode_count": max(len(ep_bands), max_ep_num),
                "visible_episode_count": len(ep_bands),
                "size_bytes": tot_sz,
                "is_series_detail": True,
            }]

    # Main Downloads List mode: extract unified (title, episode_count, size_bytes) per vertical band
    candidates: List[dict] = []
    seen_titles: Set[str] = set()
    for b in bands:
        texts = [x["text"] for x in b]
        joined = " | ".join(texts)
        sz_b = _parse_human_size_bytes(joined)
        ep_cnt = 0
        for t_str in texts:
            m_ep = _EP_COUNT_RE.search(t_str)
            if m_ep:
                ep_cnt = int(m_ep.group(1) or m_ep.group(2) or m_ep.group(3) or 0)
                break

        if sz_b <= 0 and ep_cnt <= 0:
            continue

        title_cand = ""
        for t_str in texts:
            if _UI_BOILERPLATE_RE.match(t_str):
                continue
            if _SIZE_STR_RE.fullmatch(t_str) or _EP_COUNT_RE.fullmatch(t_str):
                continue
            clean_t = _SIZE_STR_RE.sub("", t_str)
            clean_t = _EP_COUNT_RE.sub("", clean_t).strip(" ·|-–—")
            if len(clean_t) >= 2 and not clean_t.isdigit() and not _UI_BOILERPLATE_RE.match(clean_t):
                title_cand = clean_t
                break

        if title_cand:
            norm_key = title_cand.lower()
            if norm_key not in seen_titles:
                seen_titles.add(norm_key)
                candidates.append({
                    "title": title_cand,
                    # 0 = unspecified on outer Downloads card (could be Series folder OR Movie by total size!)
                    "episode_count": ep_cnt,
                    "size_bytes": sz_b,
                    "is_series_detail": False,
                })

    return candidates


def match_screen_titles_to_groups(
    screen_items: List[dict],
    groups: List[MediaGroup],
) -> Dict[str, str]:
    """
    Match visible HiTV screen cards (Main Downloads list OR open Series detail page) to
    discovered Non-Root `MediaGroup`s:
      - Strict type guard whenever screen card explicitly specifies `episode_count > 1` or
        `is_series_detail=True` (Series ONLY; NEVER overwrites a Movie!) or explicit `episode_count == 1`
        (Movie ONLY; NEVER overwrites a Series!).
      - For outer Downloads list cards that display Title + Total Size with NO episode-count badge
        (`episode_count == 0`), matches single Movies closely first, and matches unmatched total sizes
        against Series groups within 15% (up to 25% fallback) tolerance.
    """
    active_groups = [g for g in groups if not g.is_ghost and not g.movie_id.startswith("unpaired_")]
    if not screen_items or not active_groups:
        return {}

    REJECT_COST = 1e9
    cost_matrix: List[List[float]] = []
    for item in screen_items:
        raw_ep_cnt = int(item.get("episode_count", 0))
        is_detail = bool(item.get("is_series_detail", False))
        it_sz = int(item.get("size_bytes", 0))
        row: List[float] = []

        for grp in active_groups:
            g_eps = max(1, len(grp.episodes))
            g_is_series = bool(grp.is_series or g_eps > 1)
            g_sz = max(0, int(grp.total_size_bytes))

            # Case 1: Series Detail Screen (explicitly a Series!)
            if is_detail:
                if not g_is_series:
                    row.append(REJECT_COST)
                    continue
                ep_diff = abs(raw_ep_cnt - g_eps)
                sz_pen = 0.0
                if it_sz > 0 and g_sz > 0:
                    # On a scrolled detail screen only a subset of episodes may be visible (it_sz <= g_sz)
                    if it_sz > g_sz * 1.35:
                        row.append(REJECT_COST)
                        continue
                    sz_pen = abs(g_sz - it_sz) / float(max(g_sz, 1)) * 20.0
                row.append((ep_diff * 15.0) + sz_pen)
                continue

            # Case 2: Explicit Series badge (`episode_count > 1`) -> Series ONLY!
            if raw_ep_cnt > 1:
                if not g_is_series:
                    row.append(REJECT_COST)
                    continue
                ep_diff = abs(raw_ep_cnt - g_eps)
                if ep_diff > max(2, int(round(max(raw_ep_cnt, g_eps) * 0.25))):
                    row.append(REJECT_COST)
                    continue
                if it_sz > 0 and g_sz > 0:
                    rel_sz_err = abs(it_sz - g_sz) / float(max(it_sz, g_sz))
                    if rel_sz_err > 0.35:
                        row.append(REJECT_COST)
                        continue
                    size_cost = rel_sz_err * 100.0
                else:
                    if ep_diff > 0:
                        row.append(REJECT_COST)
                        continue
                    size_cost = 15.0
                row.append((ep_diff * 40.0) + size_cost)
                continue

            # Case 3: Explicit single-item Movie badge (`episode_count == 1`) -> Movie ONLY!
            if raw_ep_cnt == 1:
                if g_is_series:
                    row.append(REJECT_COST)
                    continue
                if it_sz <= 0 or g_sz <= 0:
                    row.append(REJECT_COST)
                    continue
                rel_sz_err = abs(it_sz - g_sz) / float(max(it_sz, g_sz))
                if rel_sz_err > 0.30:
                    row.append(REJECT_COST)
                    continue
                row.append(rel_sz_err * 100.0)
                continue

            # Case 4: Unspecified outer Downloads list card (Title + Total Size only, no ep-count badge!)
            if it_sz <= 0 or g_sz <= 0:
                row.append(REJECT_COST)
                continue
            rel_sz_err = abs(it_sz - g_sz) / float(max(it_sz, g_sz))
            # Tight 15% primary tolerance for Series/Movie size matching (up to 25% fallback for Stage-1 estimates)
            if rel_sz_err <= 0.15:
                base_c = rel_sz_err * 100.0
            elif rel_sz_err <= 0.25:
                base_c = 25.0 + (rel_sz_err * 100.0)
            else:
                row.append(REJECT_COST)
                continue
            # Slight preference for single Movie on an exact tie when size matches a movie
            type_tie = 0.0 if not g_is_series else 2.5
            row.append(base_c + type_tie)

        cost_matrix.append(row)

    matched: Dict[str, str] = {}
    for i_idx, g_idx in _linear_sum_assignment(cost_matrix):
        if cost_matrix[i_idx][g_idx] < REJECT_COST * 0.5:
            matched[active_groups[g_idx].movie_id] = str(screen_items[i_idx]["title"]).strip()
    return matched


class SchemaMismatchError(RuntimeError):
    """
    Raised when HiTV's storage directory contains raw files or subdirectories
    but parsing yields 0 valid media items (indicating a possible HiTV app update
    changed the internal storage or database structure).
    """


class NonRootScanner:
    """
    2-Stage Zero-Root Scanner:
      - Stage 1 (Fast Scan, ~5-8s): Indexes all #EXTM3U playlists (deduped by sample_seg),
        subtitle groups, subtitle dialogue hints, download dates, and session byte estimates,
        filtering 0-byte ghost playlists automatically.
      - Stage 2 (On-Demand / Lazy Probe + SQLite ProbeCache): Runs 9 KB head/tail MPEG-TS
        SPS/PTS/CC probing ONLY for the specific download session requested by Export or Verify,
        persisting probed headers locally so repeat scans are instant.
    """

    def __init__(self, adb: AdbClient, probe_cache: Optional[ProbeCache] = None):
        self.adb = adb
        self.probe_cache = probe_cache or ProbeCache()
        self.last_scan_raw_entries_count: int = 0

    def _try_foreground_screen_titles(self, device: DeviceInfo, groups: List[MediaGroup]) -> Dict[str, str]:
        """
        Layer 1 Non-Intrusive Screen Match:
        If HiTV (`device.hitv_pkg`) is ALREADY open in the foreground on the phone, read the
        visible UI XML (`uiautomator dump /dev/tty`, read-only) and match titles automatically.
        """
        if self.adb is None or not groups:
            return {}
        pkg = (device.hitv_pkg or "com.hitv.savita").strip()
        try:
            focus_out = self.adb.shell_text(
                device.serial,
                "dumpsys window 2>/dev/null | grep -E 'mCurrentFocus|mFocusedApp'",
                as_root=False,
                timeout=3,
            )
            if pkg not in (focus_out or ""):
                return {}
            xml_out = self.adb.shell_text(
                device.serial,
                "uiautomator dump /dev/tty 2>/dev/null",
                as_root=False,
                timeout=6,
            )
            idx_xml = (xml_out or "").find("<?xml")
            if idx_xml < 0:
                return {}
            end_xml = xml_out.rfind("</hierarchy>")
            clean_xml = xml_out[idx_xml : (end_xml + len("</hierarchy>") if end_xml != -1 else len(xml_out))]
            items = parse_hitv_ui_xml(clean_xml)
            return match_screen_titles_to_groups(items, groups)
        except Exception:
            return {}

    def scan(
        self,
        device: DeviceInfo,
        progress_cb: Optional[Callable[[str], None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> List[MediaGroup]:
        """Stage 1 Fast Scan — typically completes in 5-10 seconds even with 15,000+ chunks."""
        all_groups: List[MediaGroup] = []
        self.last_scan_raw_entries_count = 0
        for dl_root in device.hitv_roots:
            if cancel_check and cancel_check():
                raise CancelledError("Scan cancelled.")
            groups = self._fast_scan_single_root(device.serial, dl_root, progress_cb, cancel_check)
            all_groups.extend(groups)

        if not all_groups and self.last_scan_raw_entries_count > 0:
            raise SchemaMismatchError(
                f"Found {self.last_scan_raw_entries_count} file(s)/folder(s) inside HiTV's Download directory, "
                "but 0 valid media items could be parsed. HiTV's internal storage or database structure may have "
                "changed after an app update. Please generate a Diagnostic Report (Settings -> Export Diagnostics)."
            )

        # Apply any locally cached real titles & identified season numbers
        cached_meta = self.probe_cache.load_title_metadata(device.serial)
        if cached_meta:
            for grp in all_groups:
                info = cached_meta.get(grp.movie_id)
                if info:
                    if info.get("title"):
                        grp.title = str(info["title"])
                    s_num = int(info.get("season_number") or 0)
                    if s_num > 0 and grp.is_series:
                        grp.season_number = s_num
                        grp.season_verified = True

        # Layer 1: Auto-match visible HiTV Downloads screen cards when HiTV is already open
        fg_matched = self._try_foreground_screen_titles(device, all_groups)
        if fg_matched:
            for grp in all_groups:
                if grp.movie_id in fg_matched and grp.title.startswith(("Series #", "Movie #")):
                    grp.title = fg_matched[grp.movie_id]
            self.probe_cache.save_titles(device.serial, fg_matched)
            cached_meta = self.probe_cache.load_title_metadata(device.serial)

        # Layer 2: Offline proper-noun/token Jaccard (`>= 0.35`) multi-season clustering & title propagation
        prop_titles, prop_seasons = cluster_franchise_seasons_offline(all_groups, cached_meta=cached_meta)
        if prop_titles or prop_seasons:
            to_save_t: Dict[str, str] = dict(prop_titles)
            for mid_s in prop_seasons:
                if mid_s not in to_save_t:
                    existing_t = str((cached_meta.get(mid_s) or {}).get("title") or "")
                    if existing_t:
                        to_save_t[mid_s] = existing_t
            if to_save_t:
                self.probe_cache.save_titles(device.serial, to_save_t, seasons=prop_seasons)

        # Sort cleanly: non-ghosts first -> Series (newest first) -> Movies (newest first) -> ghosts last
        all_groups.sort(
            key=lambda g: (
                g.is_ghost,
                not g.is_series,
                -(max((e.created_ts_ms for e in g.episodes), default=0)),
                g.title.lower(),
            )
        )
        return all_groups

    def _fast_scan_single_root(
        self,
        serial: str,
        dl_root: str,
        progress_cb: Optional[Callable[[str], None]],
        cancel_check: Optional[Callable[[], bool]],
    ) -> List[MediaGroup]:
        exo_root = f"{dl_root}/downloads"
        if progress_cb:
            progress_cb(f"Fast Scan (Stage 1): Indexing HiTV playlists & subtitles in {dl_root}...")

        fast_script = f"""
echo '===RAW_ENTRIES==='
find '{dl_root}' -mindepth 1 -maxdepth 3 \\( -type f -o \\( -type d ! -path '{exo_root}' \\) \\) 2>/dev/null | head -n 20
echo '===SUBS==='
cd '{dl_root}' && stat -c "%n\t%s\t%Y" * 2>/dev/null
echo '===EXO==='
if [ -d '{exo_root}' ]; then
  find '{exo_root}' -type f -name '*.v3.exo' -exec stat -c "%n\t%s\t%Y" {{}} + 2>/dev/null
  echo '===M3U8==='
  for m in $(find '{exo_root}' -type f -name '*.v3.exo' -size -250k -exec grep -l -m 1 '^#EXTM3U' {{}} + 2>/dev/null); do
    echo ">>>M3U8|$m"
    base64 -w 0 "$m" 2>/dev/null; echo ""
  done
fi
"""
        raw_out = self.adb.shell_stdin_bytes(serial, fast_script, as_root=False, timeout=60).decode("utf-8", errors="replace")
        if cancel_check and cancel_check():
            raise CancelledError("Scan cancelled.")

        raw_fs_entries: List[str] = []
        raw_sub_stats: List[Tuple[str, int, int]] = []
        by_cid: Dict[int, List[Tuple[int, int, int, str]]] = {}
        cid_mtime: Dict[int, float] = {}
        raw_playlists: List[dict] = []

        section = ""
        pending_m3u8: Optional[str] = None
        prefix_exo = exo_root.rstrip("/") + "/"

        for ln in raw_out.splitlines():
            ln = ln.strip()
            if not ln:
                continue
            if ln in ("===RAW_ENTRIES===", "===SUBS===", "===EXO===", "===M3U8==="):
                section = ln
                continue

            if section == "===RAW_ENTRIES===":
                if ln and ln != exo_root and ln != dl_root:
                    raw_fs_entries.append(ln)

            elif section == "===SUBS===" and "\t" in ln:
                parts = ln.split("\t")
                if len(parts) >= 3:
                    bname, s_sz, s_mtime = os.path.basename(parts[0]), int(parts[1]), int(parts[2])
                    if bname != "downloads":
                        raw_sub_stats.append((bname, s_sz, s_mtime))

            elif section == "===EXO===" and "\t" in ln:
                eparts = ln.split("\t")
                if len(eparts) >= 2:
                    epath, e_sz = eparts[0], eparts[1]
                    e_mtime = float(eparts[2]) if len(eparts) >= 3 and eparts[2].isdigit() else None
                    bname = os.path.basename(epath)
                    dots = bname.split(".")
                    if len(dots) >= 4 and dots[0].isdigit() and dots[1].isdigit() and dots[2].isdigit():
                        cid, boff, ts_ms = int(dots[0]), int(dots[1]), int(dots[2])
                        rel = epath[len(prefix_exo):] if epath.startswith(prefix_exo) else epath
                        by_cid.setdefault(cid, []).append((boff, ts_ms, int(e_sz), rel))
                        if e_mtime is not None:
                            prev_m = cid_mtime.get(cid)
                            cid_mtime[cid] = e_mtime if prev_m is None else min(prev_m, e_mtime)

            elif section == "===M3U8===":
                if ln.startswith(">>>M3U8|"):
                    pending_m3u8 = ln.split("|", 1)[1]
                elif pending_m3u8:
                    try:
                        m3u8_txt = base64.b64decode(ln).decode("utf-8", errors="replace")
                    except Exception:
                        m3u8_txt = ""
                    bname = os.path.basename(pending_m3u8)
                    dots = bname.split(".")
                    if len(dots) >= 4 and m3u8_txt:
                        mcid = int(dots[0])
                        mts = int(dots[2])
                        seg_urls, dur_sec, has_endlist, is_enc = parse_m3u8_manifest(m3u8_txt)
                        extinfs = [float(m.group(1)) for m in re.finditer(r"#EXTINF:([0-9.]+)", m3u8_txt)]
                        # Strictly exclude non-media / 0-segment / 0-duration playlists
                        if len(extinfs) > 0 and len(seg_urls) > 0 and dur_sec > 0.0:
                            first_base = url_to_basename(seg_urls[0]) or f"cid_{mcid}"
                            raw_playlists.append({
                                "m3u8_cid": mcid,
                                "ts_ms": mts,
                                "mtime_sec": cid_mtime.get(mcid, mts / 1000.0),
                                "extinfs": extinfs,
                                "extinf_count": len(extinfs),
                                "seg_count": len(seg_urls),
                                "duration_sec": dur_sec,
                                "has_endlist": has_endlist,
                                "is_encrypted": is_enc,
                                "first_seg_basename": first_base,
                                "sample_seg": first_base,
                            })
                    pending_m3u8 = None

        raw_count = max(len(raw_fs_entries), len(raw_sub_stats) + len(by_cid))
        self.last_scan_raw_entries_count += raw_count

        sub_entries, retry_recovered_keys = recover_and_group_subtitles(raw_sub_stats, dl_root)

        for cid in by_cid:
            by_cid[cid].sort(key=lambda x: x[0])

        if not raw_playlists:
            return []

        all_m3u8_cids = {p["m3u8_cid"] for p in raw_playlists}

        # Step 2: Deduplicate retry/resume .m3u8 playlists by normalized `first_seg_basename`, keeping earliest `ts_ms`!
        dedup_map: Dict[str, List[dict]] = {}
        for pl in raw_playlists:
            dedup_map.setdefault(pl["first_seg_basename"], []).append(pl)

        unique_playlists: List[dict] = []
        for _sig, copies in dedup_map.items():
            copies.sort(key=lambda x: (x["ts_ms"], x["m3u8_cid"]))
            best = dict(copies[0])
            best["all_m3u8_cids"] = [c["m3u8_cid"] for c in copies]
            best["all_ts_ms"] = [c["ts_ms"] for c in copies]
            best["last_ts_ms"] = max(c["ts_ms"] for c in copies)
            if any(c["has_endlist"] for c in copies):
                best["has_endlist"] = True
            unique_playlists.append(best)

        unique_playlists.sort(key=lambda p: (p["ts_ms"], p["m3u8_cid"]))

        # Step 3: Cluster unique playlists into download sessions by active completion window (`last_ts_ms`, gap > 2h)
        unique_by_active = sorted(unique_playlists, key=lambda p: (p["last_ts_ms"], p["ts_ms"], p["m3u8_cid"]))
        sessions: List[dict] = []
        for pl in unique_by_active:
            if not sessions or (pl["last_ts_ms"] - sessions[-1]["last_ts_ms"]) > 2 * 3600 * 1000:
                sessions.append({
                    "key": f"{serial}|{dl_root}|S{len(sessions) + 1}|{pl['m3u8_cid']}",
                    "device_serial": serial,
                    "first_ts_ms": pl["ts_ms"],
                    "active_first_ts_ms": pl["last_ts_ms"],
                    "last_ts_ms": pl["last_ts_ms"],
                    "playlists": [pl],
                })
            else:
                sessions[-1]["first_ts_ms"] = min(sessions[-1]["first_ts_ms"], pl["ts_ms"])
                sessions[-1]["active_first_ts_ms"] = min(sessions[-1]["active_first_ts_ms"], pl["last_ts_ms"])
                sessions[-1]["last_ts_ms"] = max(sessions[-1]["last_ts_ms"], pl["last_ts_ms"])
                sessions[-1]["playlists"].append(pl)

        # Assign non-m3u8 segment cids to each session based on active download window
        all_seg_cids = sorted(c for c in by_cid if c not in all_m3u8_cids)
        for s_idx, sess in enumerate(sessions):
            t_lo = min(sess["first_ts_ms"], sess["active_first_ts_ms"]) - 60_000
            if s_idx + 1 < len(sessions):
                next_anchor = sessions[s_idx + 1]["active_first_ts_ms"]
                t_hi = min(sess["last_ts_ms"] + 3_600_000, max(sess["last_ts_ms"] + 10_000, next_anchor - 10_000))
            else:
                t_hi = sess["last_ts_ms"] + 6 * 3_600_000
            s_cids = [c for c in all_seg_cids if t_lo <= by_cid[c][0][1] <= t_hi]
            sess["seg_cids"] = s_cids
            sess["total_bytes"] = sum(sum(ch[2] for ch in by_cid[c]) for c in s_cids)
            sess["downloads_root"] = exo_root
            sess["by_cid"] = {c: by_cid[c] for c in s_cids}
            sess["cid_mtime"] = {c: cid_mtime[c] for c in s_cids if c in cid_mtime}
            sess["is_ghost"] = (len(s_cids) == 0)

        # Step 4: Group subtitles by movieId (sorted strictly by ascending numeric episodeId)
        # Fetch Episode 1's opening ~3 KB (.en & .ar) for first-2-min title/dialogue cue,
        # AND fetch tail ~900 B for EVERY (movieId, episodeId) to enable exact Duration-First pairing!
        if progress_cb:
            progress_cb(f"Fast Scan (Stage 1): Reading subtitle durations & Ep 1 hints for {len(unique_playlists)} stream(s)...")

        sub_groups_raw: Dict[str, List[Tuple[int, str, int, Dict[str, Tuple[str, int, int]]]]] = {}
        for (mv_id, ep_id), lmap in sub_entries.items():
            mtime_min = min(v[2] for v in lmap.values())
            sub_groups_raw.setdefault(mv_id, []).append((int(ep_id), ep_id, mtime_min, lmap))

        for mv_id in sub_groups_raw:
            sub_groups_raw[mv_id].sort(key=lambda x: x[0])

        hint_script_lines: List[str] = []
        for mv_id, elist in sub_groups_raw.items():
            # Fetch first ~4.5 KB (covering 00:00-04:30) of EVERY episode in the series/movie
            # so recurring Opening Theme (OP) lyrics are skipped and EVERY episode row displays
            # its own first real non-OP Arabic/English dialogue snippet!
            for _ep_int, ep_id_s, _mt, lmap in elist:
                en_p = lmap["en"][0] if "en" in lmap else None
                ar_p = lmap["ar"][0] if "ar" in lmap else None
                if ar_p:
                    hint_script_lines.append(f"echo '>>>H|{mv_id}|{ep_id_s}|ar'")
                    hint_script_lines.append(f"head -c 4500 '{ar_p}' | base64 -w 0; echo ''")
                if en_p:
                    hint_script_lines.append(f"echo '>>>H|{mv_id}|{ep_id_s}|en'")
                    hint_script_lines.append(f"head -c 4500 '{en_p}' | base64 -w 0; echo ''")
                if not en_p and not ar_p:
                    any_path = next(iter(lmap.values()))[0]
                    hint_script_lines.append(f"echo '>>>H|{mv_id}|{ep_id_s}|en'")
                    hint_script_lines.append(f"head -c 4500 '{any_path}' | base64 -w 0; echo ''")

                tail_path = (
                    lmap["en"][0]
                    if "en" in lmap
                    else (lmap["ar"][0] if "ar" in lmap else next(iter(lmap.values()))[0])
                )
                hint_script_lines.append(f"echo '>>>T|{mv_id}|{ep_id_s}'")
                hint_script_lines.append(f"tail -c 900 '{tail_path}' | base64 -w 0; echo ''")

        ep_en_heads: Dict[Tuple[str, str], str] = {}
        ep_ar_heads: Dict[Tuple[str, str], str] = {}
        ep_tail_sec: Dict[Tuple[str, str], float] = {}
        if hint_script_lines:
            batch_lines = 260
            for i0 in range(0, len(hint_script_lines), batch_lines):
                if cancel_check and cancel_check():
                    raise CancelledError("Scan cancelled.")
                h_out = self.adb.shell_stdin_bytes(
                    serial, "\n".join(hint_script_lines[i0 : i0 + batch_lines]), as_root=False, timeout=35
                ).decode("ascii", errors="replace").splitlines()
                hi = 0
                while hi < len(h_out):
                    hln = h_out[hi].strip()
                    if hln.startswith(">>>H|") and hi + 1 < len(h_out):
                        parts_h = hln.split("|")
                        if len(parts_h) >= 4:
                            mv_id, ep_id_s, lg = parts_h[1], parts_h[2], parts_h[3]
                            try:
                                decoded = base64.b64decode(h_out[hi + 1].strip()).decode("utf-8-sig", errors="replace")
                                if lg == "en":
                                    ep_en_heads[(mv_id, ep_id_s)] = decoded
                                else:
                                    ep_ar_heads[(mv_id, ep_id_s)] = decoded
                            except Exception:
                                pass
                        hi += 2
                    elif hln.startswith(">>>T|") and hi + 1 < len(h_out):
                        parts_t = hln.split("|", 2)
                        if len(parts_t) == 3:
                            _, mv_id, ep_id_s = parts_t
                            try:
                                tdec = base64.b64decode(h_out[hi + 1].strip()).decode("utf-8-sig", errors="replace")
                                ep_tail_sec[(mv_id, ep_id_s)] = parse_srt_last_timestamp_sec(tdec)
                            except Exception:
                                pass
                        hi += 2
                    else:
                        hi += 1

        mv_hints: Dict[str, str] = {}
        mv_offline_titles: Dict[str, Tuple[Optional[str], Optional[int]]] = {}
        mv_char_sigs: Dict[str, List[str]] = {}
        ep_snippets: Dict[Tuple[str, str], str] = {}
        all_sub_ep_objs: List[dict] = []
        mv_sub_counts: Dict[str, int] = {}
        for mv_id, elist in sub_groups_raw.items():
            en_list = [ep_en_heads[(mv_id, e[1])] for e in elist if (mv_id, e[1]) in ep_en_heads]
            ar_list = [ep_ar_heads[(mv_id, e[1])] for e in elist if (mv_id, e[1]) in ep_ar_heads]
            mv_offline_titles[mv_id] = extract_offline_header_title_and_season(en_list, ar_list)
            mv_char_sigs[mv_id] = extract_bilingual_character_signature(en_list, ar_list)
            op_lines: Set[str] = set()
            if len(en_list) >= 2:
                op_en, _ = detect_op_ed_lines([parse_srt_cues(t) for t in en_list[:8]])
                op_lines |= op_en
            if len(ar_list) >= 2:
                op_ar, _ = detect_op_ed_lines([parse_srt_cues(t) for t in ar_list[:8]])
                op_lines |= op_ar

            for _ep_int, ep_id_s, _mt, _lmap in elist:
                ep_snippets[(mv_id, ep_id_s)] = extract_subtitle_hint(
                    ep_en_heads.get((mv_id, ep_id_s), ""),
                    ep_ar_heads.get((mv_id, ep_id_s), ""),
                    max_len=78,
                    max_start_sec=270.0,
                    op_lines=op_lines,
                )

            first_ep_id = elist[0][1]
            mv_hints[mv_id] = extract_subtitle_hint(
                ep_en_heads.get((mv_id, first_ep_id), ""),
                ep_ar_heads.get((mv_id, first_ep_id), ""),
                max_len=105,
                max_start_sec=270.0,
                op_lines=op_lines,
            )
            mv_sub_counts[mv_id] = len(elist)
            for ep_int, ep_id_s, mt_sec, lmap in elist:
                all_sub_ep_objs.append({
                    "movie_id": mv_id,
                    "episode_id": ep_id_s,
                    "episode_num_int": ep_int,
                    "mtime_sec": mt_sec,
                    "last_cue_sec": ep_tail_sec.get((mv_id, ep_id_s), 0.0),
                    "lmap": lmap,
                    "is_retry_sub": (mv_id, ep_id_s) in retry_recovered_keys,
                    "is_single_movie": (len(elist) == 1),
                })

        # Step 5: Session-level Subtitle Pairing + Cross-Session Resumed Download Recovery
        grouped_episodes: Dict[str, List[EpisodeItem]] = {}
        grouped_sessions: Dict[str, List[dict]] = {}
        media_groups: List[MediaGroup] = []
        used_sub_eps: Set[Tuple[str, str]] = set()
        unpaired_session_pls: List[Tuple[dict, dict, bool, Dict[int, List[int]]]] = []

        def _build_ep_item(
            sess: dict,
            session_fully_cached: bool,
            cached_chain_map: Dict[int, List[int]],
            pl: dict,
            mv_id: str,
            ep_id: str,
            idx_in_grp: int,
            lmap: Optional[Dict[str, Tuple[str, int, int]]],
            sub_mtime_s: float = 0.0,
            is_retry_s: bool = False,
        ) -> EpisodeItem:
            s_cids = sess["seg_cids"]
            sess_total_bytes = sess["total_bytes"]
            sess_exp_segs = max(1, sum(p["seg_count"] for p in sess["playlists"]))
            subs_dict: Dict[str, SubtitleTrack] = {}
            if lmap:
                for lang_abbr, (spath, _ssz, _smt) in lmap.items():
                    subs_dict[lang_abbr] = SubtitleTrack(
                        lang_abbr=lang_abbr,
                        lang_name=LANG_NAMES.get(lang_abbr, lang_abbr.upper()),
                        remote_path=spath,
                    )

            chunks_out: List[ChunkRef] = []
            got_segs = 0
            needs_probe = False
            is_ep_ghost = sess["is_ghost"]
            est_bytes = 0

            if pl["is_encrypted"]:
                status = "Protected"
            elif sess["is_ghost"]:
                status = "Ghost"
                est_bytes = 0
            elif session_fully_cached and cached_chain_map.get(pl["m3u8_cid"]):
                scids = cached_chain_map.get(pl["m3u8_cid"], [])
                got_segs = len(scids)
                for scid in scids:
                    for boff, _ts, flen, rel in by_cid.get(scid, []):
                        chunks_out.append(ChunkRef(cache_id=scid, byte_offset=boff, length=flen, rel_path=rel))
                est_bytes = sum(c.length for c in chunks_out)
                if est_bytes == 0:
                    status = "Ghost"
                    is_ep_ghost = True
                elif is_valid_completed_endlist_episode(
                    bool(pl["has_endlist"]), int(pl["seg_count"]), got_segs, float(pl["duration_sec"])
                ):
                    status = "Ready"
                else:
                    status = "Partial"
            else:
                needs_probe = True
                avg_b = sess_total_bytes / float(sess_exp_segs)
                est_bytes = int(round(avg_b * pl["seg_count"]))
                pl_all_ts = pl.get("all_ts_ms") or [pl["ts_ms"]]
                pl_t_lo = min(pl_all_ts) - 60_000
                pl_t_hi = max(pl_all_ts) + 3_600_000
                nearby_seg_cnt = sum(1 for c in s_cids if pl_t_lo <= by_cid[c][0][1] <= pl_t_hi)
                is_valid_shorter_endlist = (
                    bool(pl["has_endlist"])
                    and int(pl["seg_count"]) >= 10
                    and float(pl["duration_sec"]) >= 90.0
                    and nearby_seg_cnt >= int(pl["seg_count"])
                )
                if is_valid_shorter_endlist:
                    status = "Ready"
                elif len(s_cids) >= int(sess_exp_segs * 0.80) and pl["has_endlist"]:
                    status = "Fast"
                else:
                    status = "Partial"

            prev_chunk: Optional[ChunkRef] = None
            if not chunks_out and s_cids:
                after = [c for c in s_cids if c > pl["m3u8_cid"]]
                pick_pool = after[: max(20, min(len(after), pl["seg_count"]))] if after else s_cids
                target_i = min(len(pick_pool) - 1, max(0, int(len(pick_pool) * 0.15)))
                for delta in range(0, min(15, len(pick_pool))):
                    for ci in (target_i + delta, target_i - delta):
                        if 0 <= ci < len(pick_pool):
                            ch0 = by_cid[pick_pool[ci]][0]
                            if ch0[2] >= 220_000:
                                prev_chunk = ChunkRef(pick_pool[ci], ch0[0], ch0[2], ch0[3])
                                break
                    if prev_chunk:
                        break
                if not prev_chunk and pick_pool:
                    ch0 = by_cid[pick_pool[0]][0]
                    prev_chunk = ChunkRef(pick_pool[0], ch0[0], ch0[2], ch0[3])

            return EpisodeItem(
                episode_id=ep_id,
                movie_id=mv_id,
                index_in_group=idx_in_grp,
                native_ep_num=None,
                raw_episode_name=f"ID {ep_id}",
                duration_sec=pl["duration_sec"],
                size_bytes=est_bytes,
                status=status,
                total_segments=pl["seg_count"],
                matched_segments=got_segs if session_fully_cached else pl["seg_count"],
                chunks=chunks_out,
                subtitles=subs_dict,
                downloads_root=exo_root,
                created_ts_ms=pl["ts_ms"],
                selected=False,
                needs_probe=needs_probe,
                is_ghost=is_ep_ghost,
                m3u8_cid=pl["m3u8_cid"],
                extinfs=pl["extinfs"],
                preview_chunk=prev_chunk,
                session_key=sess["key"],
                sub_mtime_sec=sub_mtime_s,
                is_retry_sub=is_retry_s,
                opening_snippet=ep_snippets.get((mv_id, ep_id), ""),
            )

        for sess in sessions:
            sess_pls = sorted(sess["playlists"], key=lambda p: (p["ts_ms"], p["m3u8_cid"]))
            s_cids = sess["seg_cids"]
            cached_probes = self.probe_cache.load_many(
                serial,
                [(c, sum(ch[2] for ch in by_cid[c]), by_cid[c][0][1]) for c in s_cids],
                downloads_root=exo_root,
            ) if s_cids else {}
            for scid, p_obj in cached_probes.items():
                if scid in cid_mtime:
                    p_obj["mtime_sec"] = cid_mtime[scid]
            session_fully_cached = bool(s_cids) and (len(cached_probes) == len(s_cids))
            cached_chain_map: Dict[int, List[int]] = (
                separate_and_order_segments(sess_pls, cached_probes) if session_fully_cached else {}
            )

            t_start_s = sess["first_ts_ms"] / 1000.0 - 900.0
            t_end_s = sess["last_ts_ms"] / 1000.0 + 900.0
            active_mv_ids = {
                se["movie_id"]
                for se in all_sub_ep_objs
                if (se["movie_id"], se["episode_id"]) not in used_sub_eps
                and t_start_s <= se["mtime_sec"] <= t_end_s
            }
            sess_sub_eps = [
                se for se in all_sub_ep_objs
                if (se["movie_id"], se["episode_id"]) not in used_sub_eps
                and (
                    t_start_s <= se["mtime_sec"] <= t_end_s
                    or (se["movie_id"] in active_mv_ids and abs(se["mtime_sec"] - (sess["first_ts_ms"] / 1000.0)) <= 6 * 3600)
                )
            ]

            matched_map = pair_playlists_to_subtitles(sess_pls, sess_sub_eps)
            # Standalone movie isolation guard: if this session paired >=1 episode of a multi-episode series,
            # reject pairing a leftover stream in the same session with an orphaned standalone movie subtitle
            # unless co-created within 120s and duration-aligned!
            paired_series_mvs = {
                se_v["movie_id"]
                for se_v in matched_map.values()
                if mv_sub_counts.get(se_v["movie_id"], 0) >= 2
            }
            if paired_series_mvs:
                for mcid_k, se_v in list(matched_map.items()):
                    if se_v.get("is_single_movie") and se_v["movie_id"] not in paired_series_mvs:
                        pl_obj = next((p for p in sess_pls if p["m3u8_cid"] == mcid_k), None)
                        if pl_obj is not None:
                            dt_m = abs(float(pl_obj.get("mtime_sec", pl_obj["ts_ms"] / 1000.0)) - float(se_v["mtime_sec"]))
                            lc_m = float(se_v.get("last_cue_sec", 0.0))
                            dv_m = float(pl_obj.get("duration_sec", 0.0))
                            if dt_m > 120.0 or (lc_m > 0.0 and abs(dv_m - lc_m) > max(300.0, dv_m * 0.25)):
                                del matched_map[mcid_k]

            for pl in sess_pls:
                se = matched_map.get(pl["m3u8_cid"])
                if se is not None:
                    mv_id = se["movie_id"]
                    ep_id_s = se["episode_id"]
                    used_sub_eps.add((mv_id, ep_id_s))
                    ep_item = _build_ep_item(
                        sess, session_fully_cached, cached_chain_map, pl, mv_id, ep_id_s, 0, se["lmap"],
                        sub_mtime_s=float(se["mtime_sec"]), is_retry_s=bool(se.get("is_retry_sub")),
                    )
                    grouped_episodes.setdefault(mv_id, []).append(ep_item)
                    sess_list = grouped_sessions.setdefault(mv_id, [])
                    if all(s["key"] != sess["key"] for s in sess_list):
                        sess_list.append(sess)
                else:
                    unpaired_session_pls.append((pl, sess, session_fully_cached, cached_chain_map))

        # Second Pass: Cross-Session Multi-Day Resumed Download Recovery (multi-episode series ONLY;
        # standalone single-movie subtitles NEVER steal leftover streams across sessions!)
        unused_subs = [
            se for se in all_sub_ep_objs
            if (se["movie_id"], se["episode_id"]) not in used_sub_eps
            and not se.get("is_single_movie")
        ]
        if unpaired_session_pls and unused_subs:
            min_unused_mt = min(float(se["mtime_sec"]) for se in unused_subs) - 900.0
            eligible_unpaired = [
                tup for tup in unpaired_session_pls
                if (tup[0]["ts_ms"] / 1000.0) >= min_unused_mt
            ]
            if eligible_unpaired:
                resumed_matches = pair_playlists_to_subtitles([t[0] for t in eligible_unpaired], unused_subs)
            else:
                resumed_matches = {}
            still_unpaired: List[Tuple[dict, dict, bool, Dict[int, List[int]]]] = []
            for tup in unpaired_session_pls:
                pl, sess, is_fc, ch_m = tup
                se = resumed_matches.get(pl["m3u8_cid"])
                if se is not None and (pl["ts_ms"] / 1000.0) >= float(se["mtime_sec"]) - 900.0:
                    mv_id = se["movie_id"]
                    ep_id_s = se["episode_id"]
                    used_sub_eps.add((mv_id, ep_id_s))
                    ep_item = _build_ep_item(
                        sess, is_fc, ch_m, pl, mv_id, ep_id_s, 0, se["lmap"],
                        sub_mtime_s=float(se["mtime_sec"]), is_retry_s=bool(se.get("is_retry_sub")),
                    )
                    grouped_episodes.setdefault(mv_id, []).append(ep_item)
                    sess_list = grouped_sessions.setdefault(mv_id, [])
                    if all(s["key"] != sess["key"] for s in sess_list):
                        sess_list.append(sess)
                else:
                    still_unpaired.append(tup)
            unpaired_session_pls = still_unpaired

        for pl, sess, is_fc, ch_m in unpaired_session_pls:
            mv_id = f"unpaired_{pl['m3u8_cid']}"
            ep_item = _build_ep_item(sess, is_fc, ch_m, pl, mv_id, str(pl["m3u8_cid"]), 0, None)
            dl_date = datetime.fromtimestamp(pl["ts_ms"] / 1000.0).strftime("%Y-%m-%d · %H:%M")
            is_g = ep_item.is_ghost or ep_item.size_bytes == 0
            media_groups.append(
                MediaGroup(
                    movie_id=mv_id,
                    title=f"Unpaired #{pl['m3u8_cid']}",
                    raw_title=f"Unpaired #{pl['m3u8_cid']}",
                    is_series=False,
                    season_number=1,
                    start_ep_num=1,
                    use_start_ep_override=True,
                    is_nonroot_heuristic=True,
                    episodes=[ep_item],
                    subtitle_hint="No matching subtitle file on device",
                    download_date=dl_date,
                    is_ghost=is_g,
                    session_context=sess,
                    session_contexts=[sess],
                )
            )

        # Build MediaGroups for every paired <movieId>, strictly sorted by ascending numeric <episodeId>!
        for mv_id, ep_items in grouped_episodes.items():
            ep_items.sort(key=lambda e: (int(e.episode_id) if e.episode_id.isdigit() else 10**12, e.episode_id))
            for idx_i, ep in enumerate(ep_items):
                ep.index_in_group = idx_i

            is_series = (len(ep_items) >= 2) or (mv_sub_counts.get(mv_id, 0) >= 2)
            earliest_ts = min((e.created_ts_ms for e in ep_items), default=0)
            dl_date = datetime.fromtimestamp(earliest_ts / 1000.0).strftime("%Y-%m-%d · %H:%M") if earliest_ts > 0 else ""
            grp_is_ghost = all(e.is_ghost for e in ep_items)
            s_ctxs = grouped_sessions.get(mv_id, [])

            off_title, off_season = mv_offline_titles.get(mv_id, (None, None))
            default_title = f"Series #{mv_id}" if is_series else f"Movie #{mv_id}"
            grp_title = off_title if off_title else default_title
            grp_season = int(off_season) if (is_series and off_season and off_season > 0) else 1
            grp_s_ver = bool(is_series and off_season and off_season > 0)

            grp_obj = MediaGroup(
                movie_id=mv_id,
                title=grp_title,
                raw_title=default_title,
                is_series=is_series,
                season_number=grp_season,
                start_ep_num=1,
                use_start_ep_override=True,
                is_nonroot_heuristic=True,
                episodes=ep_items,
                subtitle_hint=mv_hints.get(mv_id, ""),
                download_date=dl_date,
                is_ghost=grp_is_ghost,
                season_verified=grp_s_ver,
                session_context=s_ctxs[0] if s_ctxs else None,
                session_contexts=s_ctxs,
                character_signature=mv_char_sigs.get(mv_id, []),
            )

            if is_series and not grp_obj.needs_probe:
                resolve_group_out_of_order_episodes(
                    adb=None,
                    ffmpeg_path="",
                    device=DeviceInfo(serial, "", "", 0, False, []),
                    group=grp_obj,
                    probe_cache=self.probe_cache,
                    parse_srt_cues_fn=parse_srt_cues,
                    detect_op_ed_fn=detect_op_ed_lines,
                    strip_op_ed_fn=strip_op_ed_cues,
                    linear_assign_fn=_linear_sum_assignment,
                )

            media_groups.append(grp_obj)

        return media_groups

    def probe_session_for_groups(
        self,
        device: DeviceInfo,
        target_groups: List[MediaGroup],
        all_groups: List[MediaGroup],
        progress_cb: Optional[Callable[[str], None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> None:
        """
        Stage 2 On-Demand / Lazy Probing + 2-Tier Adaptive Probing + Global Bipartite DAG Solver
        + Gated Out-of-Order Audio Verification (`Fast Path` + `Targeted Ambiguity Trigger`):
        Probes ONLY the download session(s) needed by `target_groups`, checking local `ProbeCache`
        first, running `56,400 B` deep fallback on dense PES headers, solving 4-PID CC chains, and
        automatically audio-verifying ambiguous worker bursts / multi-day retries.
        """
        sessions_by_key: Dict[str, dict] = {}
        for grp in target_groups:
            if not grp.needs_probe:
                continue
            ctxs = grp.session_contexts or ([grp.session_context] if grp.session_context else [])
            needed_keys = {ep.session_key for ep in grp.episodes if ep.needs_probe and ep.session_key}
            for sc in ctxs:
                if sc and (not needed_keys or sc["key"] in needed_keys):
                    sessions_by_key[sc["key"]] = sc

        if not sessions_by_key:
            return

        probed_by_sess_key: Dict[str, Dict[int, dict]] = {}
        touched_group_ids: Set[int] = set()

        for sess_key, sess in sessions_by_key.items():
            if cancel_check and cancel_check():
                raise CancelledError("Probing cancelled.")
            if sess.get("device_serial") and sess["device_serial"] != device.serial:
                continue

            exo_root = sess["downloads_root"]
            s_cids: List[int] = sess["seg_cids"]
            by_cid: Dict[int, List[Tuple[int, int, int, str]]] = sess["by_cid"]

            if not s_cids:
                continue

            # 1. Load cached probes from local SQLite ProbeCache (strictly scoped by device.serial + exo_root)
            cache_keys = [(c, sum(ch[2] for ch in by_cid[c]), by_cid[c][0][1]) for c in s_cids]
            seg_probes = self.probe_cache.load_many(device.serial, cache_keys, downloads_root=exo_root)
            uncached_cids = [c for c in s_cids if c not in seg_probes]

            if progress_cb and uncached_cids:
                progress_cb(
                    f"Lazy Probe: {len(seg_probes)}/{len(s_cids)} chunks cached locally, probing {len(uncached_cids)} via ADB..."
                )

            # 2A. Tier-1 Fast Pass (`9,024 B` head + tail) in batches of 240
            if uncached_cids and self.adb is not None:
                initial_cached = len(seg_probes)
                newly_probed: List[dict] = []
                batch_sz = 240
                for b_start in range(0, len(uncached_cids), batch_sz):
                    if cancel_check and cancel_check():
                        raise CancelledError("Probing cancelled.")
                    batch_cids = uncached_cids[b_start : b_start + batch_sz]
                    if progress_cb:
                        done_n = initial_cached + b_start + len(batch_cids)
                        progress_cb(f"Probing MPEG-TS headers ({min(len(s_cids), done_n)}/{len(s_cids)} segments)...")

                    p_lines = [f"cd '{exo_root}'"]
                    for cid in batch_cids:
                        chunks = by_cid[cid]
                        tot_sz = sum(ch[2] for ch in chunks)
                        ts0 = chunks[0][1]
                        p_lines.append(f"echo '===SEG|{cid}|{tot_sz}|{ts0}'")
                        p_lines.append(f"head -c {PROBE_BYTES} '{chunks[0][3]}' | base64 -w 0; echo ''")
                        p_lines.append(f"tail -c {PROBE_BYTES} '{chunks[-1][3]}' | base64 -w 0; echo ''")

                    p_out = self.adb.shell_stdin_bytes(
                        device.serial, "\n".join(p_lines), as_root=False, timeout=90
                    ).decode("ascii", errors="replace").splitlines()

                    k = 0
                    while k < len(p_out):
                        pln = p_out[k].strip()
                        if pln.startswith("===SEG|") and k + 2 < len(p_out):
                            _, cid_s, sz_s, ts_s = pln.split("|", 3)
                            cid_i = int(cid_s)
                            try:
                                hb = base64.b64decode(p_out[k + 1].strip())
                                tb = base64.b64decode(p_out[k + 2].strip())
                                hm = inspect_mpegts_buffer(hb)
                                tm = inspect_mpegts_buffer(tb)
                                probe_obj = {
                                    "cid": cid_i,
                                    "size": int(sz_s),
                                    "ts_ms": int(ts_s),
                                    "is_mpegts": hm.get("is_mpegts", False),
                                    "is_fmp4": hm.get("is_fmp4", False),
                                    "sps": hm.get("sps"),
                                    "start_pts": hm.get("first_v_pts"),
                                    "end_pts": tm.get("last_v_pts"),
                                    "first_cc": hm.get("first_cc", {}),
                                    "last_cc": tm.get("last_cc", {}),
                                }
                                seg_probes[cid_i] = probe_obj
                                newly_probed.append(probe_obj)
                            except Exception:
                                pass
                            k += 3
                        else:
                            k += 1

                if newly_probed:
                    self.probe_cache.save_many(device.serial, newly_probed, downloads_root=exo_root)

            # 2B. Tier-2 Deep Fallback (`56,400 B` head + tail) for dense segments missing PTS or video CC
            if self.adb is not None:
                need_deep = [
                    cid for cid, p in seg_probes.items()
                    if p.get("is_mpegts")
                    and (
                        p.get("start_pts") is None
                        or p.get("end_pts") is None
                        or (bool(p.get("first_cc")) and _get_cc(p.get("first_cc"), 256) is None)
                        or (bool(p.get("last_cc")) and _get_cc(p.get("last_cc"), 256) is None)
                    )
                ]
                if need_deep:
                    if progress_cb:
                        progress_cb(f"Running 56 KB deep PES probe on {len(need_deep)} high-density segment(s)...")
                    deep_updated: List[dict] = []
                    for d_start in range(0, len(need_deep), 45):
                        if cancel_check and cancel_check():
                            raise CancelledError("Probing cancelled.")
                        d_batch = need_deep[d_start : d_start + 45]
                        d_lines = [f"cd '{exo_root}'"]
                        for cid in d_batch:
                            chunks = by_cid[cid]
                            tot_sz = sum(ch[2] for ch in chunks)
                            ts0 = chunks[0][1]
                            d_lines.append(f"echo '===DSEG|{cid}|{tot_sz}|{ts0}'")
                            d_lines.append(f"head -c {DEEP_PROBE_BYTES} '{chunks[0][3]}' | base64 -w 0; echo ''")
                            d_lines.append(f"tail -c {DEEP_PROBE_BYTES} '{chunks[-1][3]}' | base64 -w 0; echo ''")
                        d_out = self.adb.shell_stdin_bytes(
                            device.serial, "\n".join(d_lines), as_root=False, timeout=90
                        ).decode("ascii", errors="replace").splitlines()
                        k = 0
                        while k < len(d_out):
                            dln = d_out[k].strip()
                            if dln.startswith("===DSEG|") and k + 2 < len(d_out):
                                _, cid_s, sz_s, ts_s = dln.split("|", 3)
                                cid_i = int(cid_s)
                                try:
                                    hb = base64.b64decode(d_out[k + 1].strip())
                                    tb = base64.b64decode(d_out[k + 2].strip())
                                    hm = inspect_mpegts_buffer(hb)
                                    tm = inspect_mpegts_buffer(tb)
                                    prev_p = seg_probes.get(cid_i, {})
                                    p_obj = {
                                        "cid": cid_i,
                                        "size": int(sz_s),
                                        "ts_ms": int(ts_s),
                                        "is_mpegts": hm.get("is_mpegts", prev_p.get("is_mpegts", False)),
                                        "is_fmp4": hm.get("is_fmp4", prev_p.get("is_fmp4", False)),
                                        "sps": hm.get("sps") or prev_p.get("sps"),
                                        "start_pts": hm.get("first_v_pts") if hm.get("first_v_pts") is not None else prev_p.get("start_pts"),
                                        "end_pts": tm.get("last_v_pts") if tm.get("last_v_pts") is not None else prev_p.get("end_pts"),
                                        "first_cc": hm.get("first_cc") or prev_p.get("first_cc", {}),
                                        "last_cc": tm.get("last_cc") or prev_p.get("last_cc", {}),
                                    }
                                    seg_probes[cid_i] = p_obj
                                    deep_updated.append(p_obj)
                                except Exception:
                                    pass
                                k += 3
                            else:
                                k += 1
                    if deep_updated:
                        self.probe_cache.save_many(device.serial, deep_updated, downloads_root=exo_root)

            sess_cid_mtime = sess.get("cid_mtime") or {}
            for scid, p_obj in seg_probes.items():
                if scid in sess_cid_mtime:
                    p_obj["mtime_sec"] = sess_cid_mtime[scid]
            probed_by_sess_key[sess_key] = seg_probes

        # 3. Solve 4-PID CC DAG chains (pooled across probed sessions per device+root so cross-session retries resolve 100%)
        if progress_cb:
            progress_cb("Solving MPEG-TS SPS + PTS + 4-PID Continuity Counter DAG chains...")

        solved_sessions: Dict[str, Tuple[Dict[int, List[int]], Dict[int, dict], Dict[int, List[Tuple[int, int, int, str]]]]] = {}
        by_root_pool: Dict[Tuple[str, str], List[str]] = {}
        for sess_key in probed_by_sess_key:
            sess = sessions_by_key[sess_key]
            rkey = (str(sess.get("device_serial") or device.serial), str(sess["downloads_root"]))
            by_root_pool.setdefault(rkey, []).append(sess_key)

        for _rkey, skeys in by_root_pool.items():
            pooled_pls_map: Dict[int, dict] = {}
            pooled_probes: Dict[int, dict] = {}
            pooled_by_cid: Dict[int, List[Tuple[int, int, int, str]]] = {}
            for sk in skeys:
                sess = sessions_by_key[sk]
                for p in sess["playlists"]:
                    pooled_pls_map[p["m3u8_cid"]] = p
                pooled_probes.update(probed_by_sess_key[sk])
                pooled_by_cid.update(sess["by_cid"])
            pooled_pls = sorted(pooled_pls_map.values(), key=lambda p: (p["ts_ms"], p["m3u8_cid"]))
            chain_map = separate_and_order_segments(pooled_pls, pooled_probes)
            for sk in skeys:
                solved_sessions[sk] = (chain_map, pooled_pls_map, pooled_by_cid)

        for grp in all_groups:
            touched = False
            for ep in grp.episodes:
                if ep.session_key not in solved_sessions or ep.status == "Protected" or ep.m3u8_cid is None:
                    continue
                touched = True
                chain_map, pl_lookup, by_cid_s = solved_sessions[ep.session_key]
                ordered_scids = chain_map.get(ep.m3u8_cid, [])
                chunks_out: List[ChunkRef] = []
                for scid in ordered_scids:
                    for boff, _ts, flen, rel in by_cid_s.get(scid, []):
                        chunks_out.append(ChunkRef(cache_id=scid, byte_offset=boff, length=flen, rel_path=rel))

                ep.chunks = chunks_out
                ep.matched_segments = len(ordered_scids)
                ep.size_bytes = sum(c.length for c in chunks_out)
                ep.needs_probe = False
                pl_ref = pl_lookup.get(ep.m3u8_cid, {})
                if ep.size_bytes == 0:
                    ep.status = "Ghost"
                    ep.is_ghost = True
                    ep.selected = False
                elif is_valid_completed_endlist_episode(
                    bool(pl_ref.get("has_endlist", True)),
                    int(ep.total_segments),
                    int(ep.matched_segments),
                    float(ep.duration_sec),
                ):
                    ep.status = "Ready"
                    ep.is_ghost = False
                else:
                    ep.status = "Partial"
                    ep.is_ghost = False
            if touched:
                grp.is_ghost = all(e.is_ghost for e in grp.episodes)
                touched_group_ids.add(id(grp))

        # 4. Gated Out-of-Order Audio Matcher (`0s` Fast Path on sequential seasons; targeted STT/VAD on bursts/retries)
        ffmpeg_bin = resolve_tool_paths().ffmpeg if self.adb is not None else ""
        for grp in target_groups:
            if id(grp) in touched_group_ids and grp.is_series and not grp.is_ghost:
                resolve_group_out_of_order_episodes(
                    adb=self.adb,
                    ffmpeg_path=ffmpeg_bin,
                    device=device,
                    group=grp,
                    probe_cache=self.probe_cache,
                    parse_srt_cues_fn=parse_srt_cues,
                    detect_op_ed_fn=detect_op_ed_lines,
                    strip_op_ed_fn=strip_op_ed_cues,
                    linear_assign_fn=_linear_sum_assignment,
                    progress_cb=progress_cb,
                    cancel_check=cancel_check,
                )
