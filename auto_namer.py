from __future__ import annotations

import base64
from collections import Counter
import html
import json
import os
import re
from typing import Callable, Dict, List, Optional, Set, Tuple
import urllib.parse
import urllib.request

from PySide6.QtCore import QThread, Signal

from adb_client import AdbClient
from models import DeviceInfo, MediaGroup, WINDOWS_RESERVED_NAMES, sanitize_filename
from paths import APP_VERSION
from nonroot_scanner import (
    FRANCHISE_JACCARD_THRESHOLD,
    cluster_franchise_seasons_offline,
    detect_op_ed_lines,
    extract_arabic_character_tokens,
    extract_offline_header_title_and_season,
    parse_srt_cues,
    strip_op_ed_cues,
)
from probe_cache import ProbeCache
from season_identifier import (
    TVMAZE_SEARCH_URL,
    fetch_jikan_anime_seasons,
    fetch_tvmaze_show_and_episodes,
    identify_season_from_subtitles,
    resolve_bilingual_queries,
)


ONLINE_LOOKUP_TIMEOUT = 2.5
HITV_DETAIL_WEB_URL = "https://www.hitv.vip/detail/{movie_id}"
WIKIPEDIA_SEARCH_URL = "https://en.wikipedia.org/w/api.php"
JIKAN_CHAR_SEARCH_URL = "https://api.jikan.moe/v4/characters"
JIKAN_CHAR_ANIME_URL = "https://api.jikan.moe/v4/characters/{char_id}/anime"
_USER_AGENT = f"HiTV-Exporter/{APP_VERSION} (Offline Media Studio)"
MAX_SAFE_PATH_LEN = 240


def sanitize_windows_filename(name: str, max_length: int = 120) -> str:
    """
    Sanitize a filename or base stem for Windows:
      - Removes illegal characters (`<>:"/\\|?*` and control chars).
      - Guards against Windows reserved device names (`CON`, `PRN`, `AUX`, `NUL`,
        `COM1`–`COM9`, `LPT1`–`LPT9`, case-insensitive, before extension) by appending `_`.
      - Truncates overly long segments cleanly to `max_length`.
    """
    cleaned = sanitize_filename(name)
    if max_length > 0 and len(cleaned) > max_length:
        base_part, sep, ext_part = cleaned.rpartition(".")
        if sep and ext_part and len(ext_part) <= 8 and base_part:
            keep = max(1, max_length - len(ext_part) - 1)
            trunc_base = base_part[:keep].rstrip(" .-_") or "Untitled"
            cleaned = f"{trunc_base}.{ext_part}"
        else:
            cleaned = cleaned[:max_length].rstrip(" .-_") or "Untitled"
        # Re-check reserved name in case truncation produced one (e.g. 'CON...')
        head, dot, tail = cleaned.partition(".")
        if head.upper() in WINDOWS_RESERVED_NAMES:
            cleaned = f"{head}_{dot}{tail}" if dot else f"{head}_"
    return cleaned


def guard_output_path_length(
    output_root: str,
    folder_name: str,
    file_stem: str,
    ext: str,
    max_path_len: int = MAX_SAFE_PATH_LEN,
) -> Tuple[str, str]:
    """
    Build `(full_output_path, safe_file_stem)` guaranteed to avoid Windows reserved
    device names and stay strictly under `max_path_len` (default 240) characters.
    """
    ext_clean = (ext or "mkv").lower().lstrip(".")
    safe_folder = sanitize_windows_filename(folder_name, max_length=120)
    safe_stem = sanitize_windows_filename(file_stem, max_length=160)

    def _join(fld: str, stm: str) -> str:
        return os.path.join(output_root, fld, f"{stm}.{ext_clean}")

    full_path = _join(safe_folder, safe_stem)
    if len(full_path) >= max_path_len:
        # First trim file_stem while keeping a readable minimum (>= 16 chars if possible)
        excess = len(full_path) - (max_path_len - 1)
        target_stem_len = max(12, len(safe_stem) - excess)
        safe_stem = sanitize_windows_filename(safe_stem, max_length=target_stem_len)
        full_path = _join(safe_folder, safe_stem)

    if len(full_path) >= max_path_len:
        # Next trim folder_name if output_root + folder_name is still too long
        excess = len(full_path) - (max_path_len - 1)
        target_folder_len = max(8, len(safe_folder) - excess)
        safe_folder = sanitize_windows_filename(safe_folder, max_length=target_folder_len)
        full_path = _join(safe_folder, safe_stem)

    if len(full_path) >= max_path_len:
        # Final fallback: trim file_stem to whatever exact budget remains
        overhead = len(os.path.join(output_root, safe_folder, f".{ext_clean}"))
        budget = max(4, (max_path_len - 1) - overhead)
        safe_stem = sanitize_windows_filename(safe_stem, max_length=budget)
        full_path = _join(safe_folder, safe_stem)

    return full_path, safe_stem

# Common capitalized English words that appear mid-sentence (pronouns, honorifics, calendar, exclamations)
_NON_NAME_CAPITALIZED = {
    "The", "This", "That", "These", "Those", "There", "Their", "They", "Then", "Than",
    "What", "When", "Where", "Which", "While", "Who", "Whom", "Whose", "Why", "How",
    "Yes", "Yeah", "Yep", "Nope", "Nah", "Okay", "Well", "Hey", "Hello", "Hi", "Bye",
    "God", "Lord", "Jesus", "Christ", "Heaven", "Hell", "Damn", "Geez", "Gosh",
    "Mr", "Mrs", "Ms", "Miss", "Dr", "Prof", "Sir", "Madam", "Ma", "Pa", "Mom", "Dad",
    "Mother", "Father", "Brother", "Sister", "Uncle", "Aunt", "Grandma", "Grandpa",
    "Captain", "General", "Colonel", "Major", "Doctor", "Officer", "Detective", "Agent",
    "King", "Queen", "Prince", "Princess", "Master", "Boss", "Coach", "Sensei", "Senpai",
    "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday",
    "January", "February", "March", "April", "May", "June", "July", "August",
    "September", "October", "November", "December", "Christmas", "Halloween",
    "English", "Arabic", "Japanese", "Korean", "Chinese", "French", "Spanish", "American",
    "America", "Japan", "Tokyo", "London", "Paris", "Earth", "World", "School", "High",
    "Wait", "Stop", "Look", "Listen", "Please", "Sorry", "Thank", "Thanks", "Sure",
}

_SENTENCE_SPLIT_RE = re.compile(r"[.!?…\n]+")
_CAP_TOKEN_RE = re.compile(r"\b([A-Z][a-z]{2,18})\b")
_PAREN_SUFFIX_RE = re.compile(
    r"\s*\((?:\d{4}\s+)?(?:film|movie|tv\s+series|television\s+series|anime|miniseries|series|franchise|season\s*\d+|american\s+.*|japanese\s+.*)\)\s*$",
    flags=re.IGNORECASE,
)


def _http_get_json(url: str, timeout: float = ONLINE_LOOKUP_TIMEOUT) -> Optional[object]:
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return None


def _http_get_text(url: str, timeout: float = ONLINE_LOOKUP_TIMEOUT, max_bytes: int = 96_000) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT, "Accept-Language": "en-US,en;q=0.9"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read(max_bytes).decode("utf-8", errors="replace")
    except Exception:
        return ""


def probe_hitv_metadata_endpoint(
    movie_id: str,
    timeout: float = ONLINE_LOOKUP_TIMEOUT,
) -> Optional[Tuple[str, Optional[int]]]:
    """
    Optional non-blocking `2.5s` probe of HiTV's public detail page for `movie_id`.
    Extracts `(clean_title, season_number_or_None)` from OpenGraph / `<title>` metadata
    when reachable without device-signed auth; returns `None` cleanly when offline or blocked.
    """
    mid = (movie_id or "").strip()
    if not mid.isdigit():
        return None

    page = _http_get_text(HITV_DETAIL_WEB_URL.format(movie_id=mid), timeout=timeout)
    if not page:
        return None

    raw_title = ""
    m_og = re.search(
        r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
        page,
        flags=re.IGNORECASE,
    )
    if m_og:
        raw_title = html.unescape(m_og.group(1)).strip()
    if not raw_title:
        m_t = re.search(r"<title[^>]*>([^<]+)</title>", page, flags=re.IGNORECASE)
        if m_t:
            raw_title = html.unescape(m_t.group(1)).strip()

    if not raw_title:
        return None

    # Strip trailing HiTV site branding ("Watch <Show> Online Free - HiTV", "| HiTV", etc.)
    cleaned = re.sub(r"\s*[\|\-–—]\s*HiTV.*$", "", raw_title, flags=re.IGNORECASE).strip()
    cleaned = re.sub(r"^(?:Watch\s+|مشاهدة\s+)", "", cleaned, flags=re.IGNORECASE).strip()
    cleaned = re.sub(r"\s+(?:Online\s+Free|Full\s+HD|Sub\s+Arabic).*$", "", cleaned, flags=re.IGNORECASE).strip()
    if not cleaned or cleaned.lower() in ("hitv", "404", "error", "not found") or len(cleaned) < 2:
        return None

    season_opt: Optional[int] = None
    m_sea = re.search(r"(?:Season|موسم|الموسم)\s*(\d{1,2})\b", cleaned, flags=re.IGNORECASE)
    if m_sea:
        season_opt = int(m_sea.group(1))
        cleaned = re.sub(r"\s*[\-–—:]?\s*(?:Season|موسم|الموسم)\s*\d{1,2}\b", "", cleaned, flags=re.IGNORECASE).strip()

    return (cleaned, season_opt) if cleaned else None


def extract_proper_noun_candidates(
    srt_texts: List[str],
    episode_durations: Optional[List[float]] = None,
    top_k: int = 5,
) -> List[str]:
    """
    Extract the top frequent mid-sentence proper nouns / character names from `.en` subtitles,
    automatically skipping recurring Opening/Ending Theme (OP/ED) lyrics, credits, and SFX.
    """
    if not srt_texts:
        return []

    all_cues = [parse_srt_cues(t or "") for t in srt_texts]
    op_lines, ed_lines = detect_op_ed_lines(all_cues, episode_durations)

    counts: Counter[str] = Counter()
    for idx, cues in enumerate(all_cues):
        dur = (
            float(episode_durations[idx])
            if (episode_durations and idx < len(episode_durations))
            else 0.0
        )
        clean_cues = strip_op_ed_cues(cues, op_lines=op_lines, ed_lines=ed_lines, duration_sec=dur)
        for _st, _en, txt in clean_cues:
            # Count uppercase speaker tags like 'FRY:' or 'LEELA:' before stripping
            m_spk = re.match(r"^\s*([A-Z][A-Za-z]{2,15})\s*:", txt)
            if m_spk:
                spk_name = m_spk.group(1).capitalize()
                if spk_name not in _NON_NAME_CAPITALIZED:
                    counts[spk_name] += 1

            line = re.sub(r"[\(\[][^)\]]*[\)\]]", " ", txt)
            for clause in _SENTENCE_SPLIT_RE.split(line):
                words = clause.strip(" \"'“”‘’—–-").split()
                if len(words) < 2:
                    continue
                for raw_w in words[1:]:
                    m = _CAP_TOKEN_RE.match(raw_w.strip(",;:!?'\"()[]"))
                    if not m:
                        continue
                    tok = m.group(1)
                    if tok in _NON_NAME_CAPITALIZED:
                        continue
                    counts[tok] += 1

    ranked = [name for name, cnt in counts.most_common(top_k * 2) if cnt >= 2]
    return ranked[:top_k]


_REJECTED_TITLE_PREFIXES = (
    "list of ",
    "lists of ",
    "index of ",
    "glossary of ",
    "outline of ",
    "timeline of ",
    "category:",
    "wikipedia:",
    "template:",
    "portal:",
)
_REJECTED_GENERIC_LIST_RE = re.compile(
    r"(?:\b(?:films|movies|television\s+series|programs|shows|anime)\s+of\s+(?:the\s+)?\d{4}s?\b"
    r"|^\d{4}\s+in\s+(?:film|television|anime|american\s+television)\b)",
    flags=re.IGNORECASE,
)


def is_rejected_candidate_title(title: str) -> bool:
    """
    Reject generic Wikipedia/online list, index, or year-catalog pages
    (e.g. 'List of Kannada films of 2023', 'List of animated television series').
    """
    raw = html.unescape(title or "").strip()
    if len(raw) < 2:
        return True
    low = raw.lower()
    if low.startswith(_REJECTED_TITLE_PREFIXES):
        return True
    if _REJECTED_GENERIC_LIST_RE.search(raw):
        return True
    return False


def _clean_wikipedia_media_title(raw_title: str) -> str:
    t = html.unescape(raw_title or "").strip()
    if is_rejected_candidate_title(t):
        return ""
    t = _PAREN_SUFFIX_RE.sub("", t).strip()
    t = re.sub(r"\s*\([^)]*(?:series|film|movie|anime)[^)]*\)\s*$", "", t, flags=re.IGNORECASE).strip()
    if is_rejected_candidate_title(t):
        return ""
    return t


def discover_candidate_titles_online(
    proper_nouns: List[str],
    is_series: bool,
    timeout: float = ONLINE_LOOKUP_TIMEOUT,
) -> List[str]:
    """
    Given top character/proper names from subtitles, discover candidate official Movie or
    Series/Anime titles using fast `2.5s`-timeout TVMaze, Wikipedia Media Search, and Jikan
    (100% free, zero API keys).
    """
    if not proper_nouns:
        return []

    candidates: List[str] = []

    def _add(title: str) -> None:
        if is_rejected_candidate_title(title):
            return
        c = _clean_wikipedia_media_title(title)
        if len(c) >= 2 and not is_rejected_candidate_title(c) and all(c.lower() != x.lower() for x in candidates):
            candidates.append(c)

    # 1. Fast TVMaze direct query (`2.5s` timeout) for Series when noun 0 is an eponymous title/character
    if is_series:
        tv_q = " ".join(proper_nouns[:2])
        tv_hits = _http_get_json(f"{TVMAZE_SEARCH_URL}?q={urllib.parse.quote(tv_q)}", timeout=timeout)
        if isinstance(tv_hits, list):
            for hit in tv_hits[:2]:
                sh = (hit or {}).get("show") or {}
                nm = str(sh.get("name") or "").strip()
                summ = str(sh.get("summary") or "").lower()
                if nm and any(p.lower() in nm.lower() or p.lower() in summ for p in proper_nouns[:3]):
                    _add(nm)

    # 2. Wikipedia Search combining top 2-3 character names + media type hint (`2.5s` timeout)
    top_terms = " ".join(f'"{w}"' for w in proper_nouns[:3])
    type_hint = '("television series" OR "anime" OR "episodes")' if is_series else '("film" OR "movie")'
    wiki_q = f"{top_terms} {type_hint}"
    wiki_url = (
        f"{WIKIPEDIA_SEARCH_URL}?action=query&list=search"
        f"&srsearch={urllib.parse.quote(wiki_q)}&format=json&srlimit=5"
    )
    wiki_data = _http_get_json(wiki_url, timeout=timeout)
    if isinstance(wiki_data, dict):
        hits = ((wiki_data.get("query") or {}).get("search")) or []
        for h in hits:
            raw_t = str(h.get("title") or "")
            snippet = str(h.get("snippet") or "").lower()
            if is_series and any(k in raw_t.lower() or k in snippet for k in ("series", "episode", "season", "anime", "sitcom", "show")):
                _add(raw_t)
            elif not is_series and any(k in raw_t.lower() or k in snippet for k in ("film", "movie", "animated", "directed", "starring")):
                _add(raw_t)

    if not candidates and len(proper_nouns) >= 2:
        wiki_q2 = f'"{proper_nouns[0]}" "{proper_nouns[1]}" ' + ("series" if is_series else "film")
        wiki_url2 = (
            f"{WIKIPEDIA_SEARCH_URL}?action=query&list=search"
            f"&srsearch={urllib.parse.quote(wiki_q2)}&format=json&srlimit=4"
        )
        wiki_data2 = _http_get_json(wiki_url2, timeout=timeout)
        if isinstance(wiki_data2, dict):
            for h in ((wiki_data2.get("query") or {}).get("search")) or []:
                _add(str(h.get("title") or ""))

    # 3. Jikan Character -> Anime lookup (`2.5s` timeout — catches anime character names like Ataru, Lum)
    if len(candidates) < 2 and proper_nouns:
        ch_url = f"{JIKAN_CHAR_SEARCH_URL}?q={urllib.parse.quote(proper_nouns[0])}&order_by=favorites&sort=desc&limit=2"
        ch_data = _http_get_json(ch_url, timeout=timeout)
        ch_rows = (ch_data.get("data") if isinstance(ch_data, dict) else None) or []
        for ch in ch_rows[:1]:
            mal_cid = ch.get("mal_id")
            if not mal_cid:
                continue
            an_data = _http_get_json(JIKAN_CHAR_ANIME_URL.format(char_id=mal_cid), timeout=timeout)
            for ar in ((an_data.get("data") if isinstance(an_data, dict) else None) or [])[:3]:
                anime_obj = ar.get("anime") or {}
                if anime_obj.get("title"):
                    _add(str(anime_obj["title"]))

    return candidates[:4]


def auto_identify_group(
    group: MediaGroup,
    episodes_sub_data: List[dict],
    candidate_finder_fn: Optional[Callable[[List[str], bool], List[str]]] = None,
    season_resolver_fn: Optional[Callable[[str, List[dict]], dict]] = None,
    hitv_prober_fn: Optional[Callable[[str], Optional[Tuple[str, Optional[int]]]]] = None,
    timeout: float = ONLINE_LOOKUP_TIMEOUT,
) -> Optional[dict]:
    """
    3-Layer Non-Blocking (`2.5s` timeout) Group Identifier supporting BOTH English & Arabic-only SRTs:
      1. Checks offline subtitle header/credit regex (`extract_offline_header_title_and_season`).
      2. Probes optional HiTV public metadata endpoint (`probe_hitv_metadata_endpoint`, `2.5s` timeout)
         when no custom `candidate_finder_fn` override is supplied.
      3. Extracts English proper nouns (or recurring Arabic character tokens resolved via Wikidata/MyMemory
         when `.en` subtitles are absent!) and verifies exact Season + Episode titles via TVMaze/Jikan.
    Returns `{ "show_name": str, "season_number": int, "episodes": dict }` or None.
    """
    en_texts = [str(e.get("srt_text") or "") for e in episodes_sub_data if e.get("srt_text")]
    ar_texts = [str(e.get("ar_srt_text") or "") for e in episodes_sub_data if e.get("ar_srt_text")]
    durs = [float(e.get("duration_sec") or 0.0) for e in episodes_sub_data if (e.get("srt_text") or e.get("ar_srt_text"))]
    if not en_texts and not ar_texts:
        return None

    cand_titles: List[str] = []
    offline_title, offline_season = extract_offline_header_title_and_season(en_texts, ar_texts)
    if offline_title and not is_rejected_candidate_title(offline_title):
        cand_titles.append(offline_title)

    # Optional HiTV metadata endpoint probe (`2.5s` timeout) when running live online discovery
    if candidate_finder_fn is None:
        prober = hitv_prober_fn or (lambda mid: probe_hitv_metadata_endpoint(mid, timeout=timeout))
        hitv_hit = prober(group.movie_id)
        if hitv_hit and hitv_hit[0] and not is_rejected_candidate_title(hitv_hit[0]):
            ht_title, ht_season = hitv_hit
            if all(ht_title.lower() != c.lower() for c in cand_titles):
                cand_titles.insert(0, ht_title)
            if not group.is_series:
                return {"show_name": ht_title, "season_number": 0, "episodes": {}}
            if offline_season is None and ht_season:
                offline_season = ht_season

    nouns = extract_proper_noun_candidates(en_texts, episode_durations=durs[: len(en_texts)], top_k=5) if en_texts else []
    if not nouns and ar_texts:
        ar_tokens = extract_arabic_character_tokens(ar_texts, episode_durations=durs[: len(ar_texts)], top_k=4)
        for ar_tok in ar_tokens[:2]:
            for resolved_q in resolve_bilingual_queries(ar_tok, timeout=timeout):
                if resolved_q != ar_tok and len(resolved_q) >= 3:
                    nouns.append(resolved_q)
            if len(nouns) >= 3:
                break

    if nouns:
        finder = candidate_finder_fn or (lambda ns, is_s: discover_candidate_titles_online(ns, is_s, timeout=timeout))
        for found_t in finder(nouns, group.is_series):
            if is_rejected_candidate_title(found_t):
                continue
            cleaned_t = _clean_wikipedia_media_title(found_t)
            if cleaned_t and all(cleaned_t.lower() != c.lower() for c in cand_titles):
                cand_titles.append(cleaned_t)

    if not cand_titles:
        return None

    if group.is_series:
        eval_sub_data = [
            {
                "episode_id": e.get("episode_id"),
                "duration_sec": e.get("duration_sec", 0.0),
                "srt_text": e.get("srt_text") or e.get("ar_srt_text") or "",
            }
            for e in episodes_sub_data
        ]
        resolver = season_resolver_fn or (lambda t, eps: identify_season_from_subtitles(t, eps, timeout=timeout))
        best_res: Optional[dict] = None
        for cand_t in cand_titles[:3]:
            try:
                res = resolver(cand_t, eval_sub_data)
                if best_res is None or float(res.get("score", -1e9)) > float(best_res.get("score", -1e9)):
                    best_res = res
            except Exception:
                continue
        if best_res is not None:
            return best_res
        if offline_title:
            return {
                "show_name": offline_title,
                "season_number": int(offline_season or group.season_number or 1),
                "episodes": {},
            }
        return None

    return {
        "show_name": cand_titles[0],
        "season_number": 0,
        "episodes": {},
    }


class AutoTitleWorker(QThread):
    """
    Background QThread that auto-identifies uncached Non-Root Movies & Series from `.en` or `.ar`
    subtitles with strict `2.5s` non-blocking HTTP timeouts, propagating resolved show titles
    across multi-season franchise clusters and persisting into `ProbeCache`.
    """

    group_auto_identified = Signal(str, object)  # (movie_id, result_dict)
    status_message = Signal(str)

    def __init__(
        self,
        adb: AdbClient,
        device: DeviceInfo,
        groups: List[MediaGroup],
        cache: Optional[ProbeCache] = None,
        parent=None,
    ):
        super().__init__(parent)
        self.adb = adb
        self.device = device
        self.groups = list(groups)
        self.cache = cache or ProbeCache()
        self._cancelled = False

    def request_cancel(self) -> None:
        self._cancelled = True

    def _pull_group_subtitles(self, grp: MediaGroup, max_eps: int = 6) -> List[dict]:
        sample_eps = [e for e in grp.episodes if ("en" in e.subtitles or "ar" in e.subtitles)][:max_eps]
        if not sample_eps:
            return []
        lines: List[str] = []
        for ep in sample_eps:
            if "en" in ep.subtitles:
                lines.append(f"echo '>>>ASUB|{ep.episode_id}|en'")
                lines.append(f"base64 -w 0 '{ep.subtitles['en'].remote_path}' 2>/dev/null; echo ''")
            elif "ar" in ep.subtitles:
                lines.append(f"echo '>>>ASUB|{ep.episode_id}|ar'")
                lines.append(f"base64 -w 0 '{ep.subtitles['ar'].remote_path}' 2>/dev/null; echo ''")

        out = self.adb.shell_stdin_bytes(
            self.device.serial,
            "\n".join(lines),
            as_root=self.device.is_rooted,
            timeout=25,
        ).decode("ascii", errors="replace").splitlines()

        en_by_ep: Dict[str, str] = {}
        ar_by_ep: Dict[str, str] = {}
        k = 0
        while k < len(out):
            ln = out[k].strip()
            if ln.startswith(">>>ASUB|") and k + 1 < len(out):
                parts = ln.split("|")
                if len(parts) >= 3:
                    eid, lg = parts[1], parts[2]
                    try:
                        txt = base64.b64decode(out[k + 1].strip()).decode("utf-8-sig", errors="replace")
                        if lg == "en":
                            en_by_ep[eid] = txt
                        else:
                            ar_by_ep[eid] = txt
                    except Exception:
                        pass
                k += 2
            else:
                k += 1

        if not en_by_ep and not ar_by_ep:
            return []
        return [
            {
                "episode_id": ep.episode_id,
                "duration_sec": ep.duration_sec,
                "srt_text": en_by_ep.get(ep.episode_id, ""),
                "ar_srt_text": ar_by_ep.get(ep.episode_id, ""),
            }
            for ep in grp.episodes
        ]

    def run(self) -> None:
        cached_meta = self.cache.load_title_metadata(self.device.serial)
        targets = [
            g for g in self.groups
            if not g.is_ghost
            and not g.movie_id.startswith("unpaired_")
            and g.movie_id not in cached_meta
            and any(("en" in e.subtitles or "ar" in e.subtitles) for e in g.episodes)
        ]
        if not targets:
            return

        resolved_cluster_titles: Dict[str, str] = {}
        for grp in targets:
            if self._cancelled:
                return
            try:
                ep_payload = self._pull_group_subtitles(grp)
                if self._cancelled or not ep_payload:
                    continue

                cluster_id = grp.franchise_cluster_id
                if cluster_id and cluster_id in resolved_cluster_titles and grp.is_series:
                    known_show = resolved_cluster_titles[cluster_id]
                    eval_subs = [
                        {
                            "episode_id": e["episode_id"],
                            "duration_sec": e["duration_sec"],
                            "srt_text": e.get("srt_text") or e.get("ar_srt_text") or "",
                        }
                        for e in ep_payload
                    ]
                    try:
                        res = identify_season_from_subtitles(known_show, eval_subs, timeout=ONLINE_LOOKUP_TIMEOUT)
                    except Exception:
                        res = {
                            "show_name": known_show,
                            "season_number": grp.season_number,
                            "episodes": {},
                        }
                else:
                    res = auto_identify_group(grp, ep_payload, timeout=ONLINE_LOOKUP_TIMEOUT)

                if self._cancelled or not res or not res.get("show_name"):
                    continue

                show_name = str(res["show_name"]).strip()
                if is_rejected_candidate_title(show_name):
                    continue
                s_num = int(res.get("season_number") or 0)
                if cluster_id and show_name:
                    resolved_cluster_titles[cluster_id] = show_name

                self.cache.save_titles(
                    self.device.serial,
                    {grp.movie_id: show_name},
                    seasons=({grp.movie_id: s_num} if s_num > 0 else None),
                )
                self.group_auto_identified.emit(grp.movie_id, res)

                # Back-propagate franchise title to any sibling seasons in the same cluster
                if cluster_id and show_name:
                    for sib in self.groups:
                        if (
                            sib.movie_id != grp.movie_id
                            and sib.franchise_cluster_id == cluster_id
                            and sib.title.startswith("Series #")
                        ):
                            sib_s = int(sib.season_number or 0)
                            self.cache.save_titles(
                                self.device.serial,
                                {sib.movie_id: show_name},
                                seasons=({sib.movie_id: sib_s} if sib_s > 0 else None),
                            )
                            self.group_auto_identified.emit(
                                sib.movie_id,
                                {"show_name": show_name, "season_number": sib_s, "episodes": {}},
                            )
            except Exception:
                continue
