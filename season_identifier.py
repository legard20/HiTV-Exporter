from __future__ import annotations

import base64
import html
import json
import math
import re
from typing import Dict, List, Optional, Set, Tuple
import urllib.parse
import urllib.request

from adb_client import AdbClient
from models import DeviceInfo, MediaGroup
from nonroot_scanner import (
    FRANCHISE_JACCARD_THRESHOLD,
    cluster_franchise_seasons_offline,
    detect_op_ed_lines,
    parse_srt_cues,
    strip_op_ed_cues,
)


TVMAZE_SEARCH_URL = "https://api.tvmaze.com/search/shows"
TVMAZE_SHOW_EPS_URL = "https://api.tvmaze.com/shows/{show_id}/episodes"
JIKAN_ANIME_SEARCH_URL = "https://api.jikan.moe/v4/anime"
JIKAN_ANIME_EPS_URL = "https://api.jikan.moe/v4/anime/{mal_id}/episodes"
WIKIDATA_SEARCH_URL = "https://www.wikidata.org/w/api.php"
MYMEMORY_TRANSLATE_URL = "https://api.mymemory.translated.net/get"

_USER_AGENT = "HiTV-Exporter/2.1 (Offline Media Studio)"
_ARABIC_RE = re.compile(r"[\u0600-\u06FF]")
_WORD_RE = re.compile(r"[a-zA-Z]{4,}|[\u0600-\u06FF]{3,}")
_HTML_TAG_RE = re.compile(r"<[^>]+>")

_STOPWORDS = {
    "that", "this", "with", "from", "they", "them", "their", "there", "where", "when", "what",
    "which", "while", "about", "after", "before", "into", "over", "under", "again", "very",
    "just", "have", "has", "had", "been", "being", "were", "will", "would", "could", "should",
    "must", "might", "shall", "your", "yours", "ours", "himself", "herself", "itself", "themselves",
    "some", "more", "most", "other", "such", "only", "also", "then", "than", "here", "make",
    "made", "take", "took", "come", "came", "know", "knew", "think", "thought", "look", "want",
    "give", "good", "well", "back", "still", "even", "much", "down", "find", "tell", "told",
    "going", "dont", "cant", "wont", "didnt", "isnt", "arent", "wasnt", "werent", "youre", "theyre",
    "thats", "whats", "heres", "theres", "yeah", "okay", "right", "really", "little", "something",
    "nothing", "everything", "someone", "everyone", "anyone", "never", "always", "maybe", "please",
    "thank", "thanks", "sorry", "hello", "wait", "stop", "mean", "sure", "actually", "because",
    "through", "between", "against", "during", "without", "episode", "season", "series", "show",
}


def _http_get_json(url: str, timeout: float = 8.0) -> Optional[object]:
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return None


def _tokenize_keywords(text: str) -> Set[str]:
    clean = _HTML_TAG_RE.sub(" ", html.unescape(text or ""))
    words = {w.lower() for w in _WORD_RE.findall(clean)}
    return {w for w in words if w not in _STOPWORDS}


def resolve_bilingual_queries(show_query: str, timeout: float = 8.0) -> List[str]:
    """
    Accept English, Romaji, OR Arabic show names (e.g. 'اوروسي', 'هجوم العمالقة', 'Futurama').
    If Arabic characters are present, automatically resolves canonical English/Romaji titles
    via Wikidata Search API + MyMemory translation API (free, no API key) so downstream
    Jikan & TVMaze searches never fail with HTTP 404.
    """
    q = (show_query or "").strip()
    if not q:
        return []
    candidates: List[str] = []

    def _add(term: str) -> None:
        t = re.sub(r"\s+", " ", (term or "").strip())
        if len(t) >= 2 and all(t.lower() != c.lower() for c in candidates):
            candidates.append(t)

    if _ARABIC_RE.search(q):
        # 1. Wikidata bilingual entity search (excellent for anime/TV Arabic -> official English/Romaji!)
        wd_url = (
            f"{WIKIDATA_SEARCH_URL}?action=wbsearchentities"
            f"&search={urllib.parse.quote(q)}&language=ar&uselang=en&format=json&limit=5"
        )
        wd_data = _http_get_json(wd_url, timeout=timeout)
        if isinstance(wd_data, dict):
            for item in wd_data.get("search") or []:
                label = str(item.get("label") or "").strip()
                desc = str(item.get("description") or "").lower()
                # Prioritize media/anime/TV/manga/film entities first
                if label and not _ARABIC_RE.search(label):
                    if any(k in desc for k in ("anime", "television", "tv", "series", "manga", "film", "sitcom", "animated")):
                        _add(label)
            for item in wd_data.get("search") or []:
                label = str(item.get("label") or "").strip()
                if label and not _ARABIC_RE.search(label):
                    _add(label)

        # 2. MyMemory free Arabic -> English translation fallback
        mm_url = f"{MYMEMORY_TRANSLATE_URL}?q={urllib.parse.quote(q)}&langpair=ar|en"
        mm_data = _http_get_json(mm_url, timeout=timeout)
        if isinstance(mm_data, dict):
            trans = str((mm_data.get("responseData") or {}).get("translatedText") or "").strip()
            if trans and not _ARABIC_RE.search(trans) and "MYMEMORY WARNING" not in trans.upper():
                _add(trans)

    _add(q)
    return candidates


def fetch_tvmaze_show_and_episodes(
    show_query: str,
    timeout: float = 8.0,
) -> Optional[Tuple[str, Dict[int, List[dict]]]]:
    """
    Query the free TVMaze Search API (`/search/shows?q=...` — never 404s) + `/shows/{id}/episodes`.
    Returns (official_show_name, {season_num: [ {season, number, title, summary, runtime}, ... ]})
    or None if no show matched.
    """
    q = (show_query or "").strip()
    if not q:
        return None
    search_url = f"{TVMAZE_SEARCH_URL}?q={urllib.parse.quote(q)}"
    hits = _http_get_json(search_url, timeout=timeout)
    if not isinstance(hits, list) or not hits:
        return None

    best_show = (hits[0] or {}).get("show") or {}
    show_id = best_show.get("id")
    if not show_id:
        return None
    show_name = str(best_show.get("name") or q).strip()

    eps_data = _http_get_json(TVMAZE_SHOW_EPS_URL.format(show_id=show_id), timeout=timeout)
    if not isinstance(eps_data, list) or not eps_data:
        return None

    seasons: Dict[int, List[dict]] = {}
    for ep in eps_data:
        s_num = ep.get("season")
        e_num = ep.get("number")
        if s_num is None or e_num is None:
            continue
        s_i, e_i = int(s_num), int(e_num)
        if s_i <= 0 or e_i <= 0:
            continue
        summary_clean = _HTML_TAG_RE.sub(" ", html.unescape(str(ep.get("summary") or ""))).strip()
        seasons.setdefault(s_i, []).append({
            "season": s_i,
            "number": e_i,
            "title": str(ep.get("name") or f"Episode {e_i}").strip(),
            "summary": summary_clean,
            "runtime": int(ep.get("runtime") or 0),
        })

    for s_i in seasons:
        seasons[s_i].sort(key=lambda x: x["number"])
    return (show_name, seasons) if seasons else None


def _infer_jikan_season_number(title: str, fallback_idx: int) -> int:
    t = (title or "").strip()
    m1 = re.search(r"(?:season|cour|part)\s*(\d{1,2})\b", t, flags=re.IGNORECASE)
    if m1:
        return int(m1.group(1))
    m2 = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)\s+season\b", t, flags=re.IGNORECASE)
    if m2:
        return int(m2.group(1))
    if re.search(r"\bII\b", t):
        return 2
    if re.search(r"\bIII\b", t):
        return 3
    if re.search(r"\bIV\b", t):
        return 4
    return fallback_idx


def fetch_jikan_anime_seasons(
    show_query: str,
    target_ep_count: int = 0,
    timeout: float = 8.0,
) -> Optional[Tuple[str, Dict[int, List[dict]]]]:
    """
    Query the free, no-key Jikan API v4 (`https://api.jikan.moe/v4/anime?q=...`) for anime series
    and fetch episode lists for matching TV seasons.
    """
    q = (show_query or "").strip()
    if not q:
        return None
    search_url = f"{JIKAN_ANIME_SEARCH_URL}?q={urllib.parse.quote(q)}&type=tv&limit=6"
    payload = _http_get_json(search_url, timeout=timeout)
    entries = (payload.get("data") if isinstance(payload, dict) else None) or []
    if not entries:
        return None

    # Sort franchise entries chronologically by aired year so Season 1, 2, 3 order naturally
    def _air_key(it: dict) -> Tuple[int, int]:
        yr = int(it.get("year") or 0)
        if not yr:
            aired_from = str(((it.get("aired") or {}).get("from")) or "")
            m_y = re.match(r"(\d{4})", aired_from)
            yr = int(m_y.group(1)) if m_y else 9999
        return yr, int(it.get("mal_id") or 0)

    # Filter entries sharing the primary show root name
    primary_title = str(entries[0].get("title_english") or entries[0].get("title") or q).strip()
    base_name = re.sub(
        r"\s*(?:\(\d{4}\)|season\s*\d+|\d+(?:st|nd|rd|th)\s+season|part\s*\d+|[:\-]\s*.*$)",
        "",
        primary_title,
        flags=re.IGNORECASE,
    ).strip() or primary_title

    tv_entries = [e for e in entries if (e.get("episodes") or 0) >= 2]
    if not tv_entries:
        tv_entries = entries[:3]
    tv_entries.sort(key=_air_key)

    # Prioritize entries whose episode count is closest to target_ep_count (fetch up to 3 MAL seasons)
    if target_ep_count > 0 and len(tv_entries) > 3:
        tv_entries.sort(key=lambda e: (abs(int(e.get("episodes") or 0) - target_ep_count), _air_key(e)))
        tv_entries = sorted(tv_entries[:3], key=_air_key)
    else:
        tv_entries = tv_entries[:3]

    seasons: Dict[int, List[dict]] = {}
    next_s = 1
    for item in tv_entries:
        mal_id = item.get("mal_id")
        if not mal_id:
            continue
        it_title = str(item.get("title_english") or item.get("title") or "").strip()
        s_num = _infer_jikan_season_number(it_title, next_s)
        while s_num in seasons:
            s_num += 1
        next_s = max(next_s + 1, s_num + 1)

        ep_resp = _http_get_json(JIKAN_ANIME_EPS_URL.format(mal_id=mal_id), timeout=timeout)
        ep_rows = (ep_resp.get("data") if isinstance(ep_resp, dict) else None) or []
        synopsis = str(item.get("synopsis") or "")

        ep_list: List[dict] = []
        if ep_rows:
            for idx_e, er in enumerate(ep_rows, 1):
                num = int(er.get("mal_id") or idx_e)
                ep_t = str(er.get("title") or er.get("title_romanji") or f"Episode {num}").strip()
                ep_list.append({
                    "season": s_num,
                    "number": num,
                    "title": ep_t,
                    "summary": synopsis if idx_e == 1 else "",
                    "runtime": 24,
                })
        else:
            n_eps = int(item.get("episodes") or 0)
            for num in range(1, n_eps + 1):
                ep_list.append({
                    "season": s_num,
                    "number": num,
                    "title": f"Episode {num}",
                    "summary": synopsis if num == 1 else "",
                    "runtime": 24,
                })

        if ep_list:
            ep_list.sort(key=lambda x: x["number"])
            seasons[s_num] = ep_list

    return (base_name, seasons) if seasons else None


def extract_three_zone_keywords(
    srt_text: str,
    duration_sec: float,
    op_lines: Optional[Set[str]] = None,
    ed_lines: Optional[Set[str]] = None,
) -> Dict[str, Set[str]]:
    """
    Extract non-OP/non-ED dialogue keywords from 3 story zones of an episode:
      - post_op: 01:30–05:00 (90s..300s)
      - mid:     40%–60% of episode duration
      - pre_ed:  75%–88% of episode duration
    """
    cues = parse_srt_cues(srt_text or "")
    story_cues = strip_op_ed_cues(cues, op_lines=op_lines, ed_lines=ed_lines, duration_sec=duration_sec)
    if not story_cues:
        return {"post_op": set(), "mid": set(), "pre_ed": set()}

    dur = duration_sec if duration_sec > 0 else max(en for _st, en, _t in story_cues)
    mid_lo, mid_hi = dur * 0.40, dur * 0.60
    ed_lo, ed_hi = dur * 0.75, dur * 0.88

    z_post_op: List[str] = []
    z_mid: List[str] = []
    z_pre_ed: List[str] = []

    for st, _en, txt in story_cues:
        if 90.0 <= st <= 300.0:
            z_post_op.append(txt)
        if mid_lo <= st <= mid_hi:
            z_mid.append(txt)
        if ed_lo <= st <= ed_hi:
            z_pre_ed.append(txt)

    if not z_post_op and not z_mid and not z_pre_ed:
        all_txt = " ".join(txt for _s, _e, txt in story_cues)
        kw = _tokenize_keywords(all_txt)
        return {"post_op": kw, "mid": kw, "pre_ed": kw}

    return {
        "post_op": _tokenize_keywords(" ".join(z_post_op)),
        "mid": _tokenize_keywords(" ".join(z_mid)),
        "pre_ed": _tokenize_keywords(" ".join(z_pre_ed)),
    }


def _score_candidate_catalog(
    show_name: str,
    seasons: Dict[int, List[dict]],
    episodes_sub_data: List[dict],
    local_zones: List[Set[str]],
    op_count: int,
    ed_count: int,
    source_label: str,
) -> dict:
    doc_freq: Dict[str, int] = {}
    total_tv_eps = 0
    tv_ep_tokens: Dict[Tuple[int, int], Tuple[Set[str], Set[str]]] = {}
    for s_num, ep_list in seasons.items():
        for tv_ep in ep_list:
            total_tv_eps += 1
            t_kw = _tokenize_keywords(tv_ep["title"])
            s_kw = _tokenize_keywords(tv_ep["summary"])
            tv_ep_tokens[(s_num, tv_ep["number"])] = (t_kw, s_kw)
            for w in (t_kw | s_kw):
                doc_freq[w] = doc_freq.get(w, 0) + 1

    def _idf(w: str) -> float:
        return math.log((total_tv_eps + 1.0) / (doc_freq.get(w, 1) + 0.5)) + 0.5

    n_local = len(episodes_sub_data)
    best_score = -1e9
    best_season = min(seasons.keys())
    best_offset = 0

    for s_num, tv_eps in sorted(seasons.items()):
        n_tv = len(tv_eps)
        if n_tv == 0:
            continue

        if n_local == n_tv:
            cnt_bonus = 6.0
        elif n_local < n_tv:
            cnt_bonus = 2.0 - (n_tv - n_local) * 0.15
        else:
            cnt_bonus = -10.0 * (n_local - n_tv)

        max_off = max(0, n_tv - n_local)
        for off in range(0, min(max_off + 1, 15)):
            overlap_score = 0.0
            matched_eps = 0
            n_cmp = min(n_local, n_tv - off)
            for i in range(n_cmp):
                loc_kw = local_zones[i]
                if not loc_kw:
                    continue
                tv_ep = tv_eps[off + i]
                t_kw, s_kw = tv_ep_tokens[(s_num, tv_ep["number"])]
                title_hits = loc_kw & t_kw
                sum_hits = loc_kw & s_kw
                ep_sc = sum(_idf(w) * 3.0 for w in title_hits) + sum(_idf(w) * 1.2 for w in sum_hits)
                if ep_sc > 0:
                    matched_eps += 1
                    overlap_score += ep_sc

            total_sc = cnt_bonus + (overlap_score / max(1, n_cmp)) * 4.0 + (matched_eps * 0.8) - (off * 0.35)
            if total_sc > best_score:
                best_score = total_sc
                best_season = s_num
                best_offset = off

    chosen_tv_eps = seasons[best_season]
    ep_mapping: Dict[str, dict] = {}
    for i, loc_ep in enumerate(episodes_sub_data):
        ep_id = str(loc_ep["episode_id"])
        tv_idx = best_offset + i
        if tv_idx < len(chosen_tv_eps):
            tv_ep = chosen_tv_eps[tv_idx]
            ep_mapping[ep_id] = {
                "season": best_season,
                "number": int(tv_ep["number"]),
                "title": str(tv_ep["title"]),
            }
        else:
            ep_mapping[ep_id] = {
                "season": best_season,
                "number": best_offset + i + 1,
                "title": "",
            }

    return {
        "show_name": show_name,
        "season_number": best_season,
        "start_offset": best_offset,
        "score": round(best_score, 2),
        "source": source_label,
        "op_lines_skipped": op_count,
        "ed_lines_skipped": ed_count,
        "episodes": ep_mapping,
    }


def identify_season_from_subtitles(
    show_query: str,
    episodes_sub_data: List[dict],
    tvmaze_data: Optional[Tuple[str, Dict[int, List[dict]]]] = None,
    jikan_data: Optional[Tuple[str, Dict[int, List[dict]]]] = None,
    timeout: float = 8.0,
) -> dict:
    """
    Bilingual (Arabic & English) Season & Episode Identifier:
      - Automatically resolves Arabic queries to English/Romaji via Wikidata + MyMemory.
      - Queries BOTH TVMaze (`/search/shows`) and Jikan v4 (`/v4/anime`) with zero 404 failures.
      - Strips recurring OP/ED lyrics and compares 3-zone story keywords + episode counts to
        pick the exact Season number and official `SxxExx - Episode Title` names.
    """
    if not episodes_sub_data:
        raise ValueError("No episode subtitles provided for season identification.")

    all_cues = [parse_srt_cues(ep.get("srt_text") or "") for ep in episodes_sub_data]
    all_durs = [float(ep.get("duration_sec") or 0.0) for ep in episodes_sub_data]
    op_lines, ed_lines = detect_op_ed_lines(all_cues, all_durs)

    local_zones: List[Set[str]] = []
    for ep in episodes_sub_data:
        zones = extract_three_zone_keywords(
            ep.get("srt_text") or "",
            float(ep.get("duration_sec") or 0.0),
            op_lines=op_lines,
            ed_lines=ed_lines,
        )
        local_zones.append(zones["post_op"] | zones["mid"] | zones["pre_ed"])

    catalogs: List[Tuple[str, str, Dict[int, List[dict]]]] = []
    if tvmaze_data is not None:
        catalogs.append(("TVMaze", tvmaze_data[0], tvmaze_data[1]))
    if jikan_data is not None:
        catalogs.append(("Jikan", jikan_data[0], jikan_data[1]))

    if not catalogs:
        queries = resolve_bilingual_queries(show_query, timeout=timeout)
        n_local = len(episodes_sub_data)
        for q_cand in queries[:3]:
            tv_res = fetch_tvmaze_show_and_episodes(q_cand, timeout=timeout)
            if tv_res:
                catalogs.append(("TVMaze", tv_res[0], tv_res[1]))
            jk_res = fetch_jikan_anime_seasons(q_cand, target_ep_count=n_local, timeout=timeout)
            if jk_res:
                catalogs.append(("Jikan", jk_res[0], jk_res[1]))
            if catalogs:
                break

    if not catalogs:
        raise RuntimeError(
            f"No matching show or anime found on TVMaze or Jikan for '{show_query}'. "
            "Try entering the English or Romaji show title."
        )

    scored = [
        _score_candidate_catalog(
            show_name=s_name,
            seasons=s_map,
            episodes_sub_data=episodes_sub_data,
            local_zones=local_zones,
            op_count=len(op_lines),
            ed_count=len(ed_lines),
            source_label=src,
        )
        for src, s_name, s_map in catalogs
        if s_map
    ]
    if not scored:
        raise RuntimeError(f"No episodes found for '{show_query}'.")

    scored.sort(key=lambda r: float(r["score"]), reverse=True)
    return scored[0]


def read_series_subtitles_for_identification(
    adb: AdbClient,
    device: DeviceInfo,
    group: MediaGroup,
) -> List[dict]:
    """
    Read-only batched pull of `.en` (fallback `.ar`) subtitle text for every episode in `group`
    so 3-zone season identification runs cleanly off the main thread.
    """
    script_lines: List[str] = []
    ep_order: List[Tuple[str, float]] = []
    for ep in group.episodes:
        tr = ep.subtitles.get("en") or ep.subtitles.get("ar")
        ep_order.append((ep.episode_id, ep.duration_sec))
        if tr:
            script_lines.append(f"echo '>>>SUB|{ep.episode_id}'")
            script_lines.append(f"base64 -w 0 '{tr.remote_path}' 2>/dev/null; echo ''")

    sub_texts: Dict[str, str] = {}
    if script_lines:
        batch_sz = 40
        for i0 in range(0, len(script_lines), batch_sz):
            out = adb.shell_stdin_bytes(
                device.serial,
                "\n".join(script_lines[i0 : i0 + batch_sz]),
                as_root=device.is_rooted,
                timeout=45,
            ).decode("ascii", errors="replace").splitlines()
            k = 0
            while k < len(out):
                ln = out[k].strip()
                if ln.startswith(">>>SUB|") and k + 1 < len(out):
                    ep_id = ln.split("|", 1)[1]
                    try:
                        sub_texts[ep_id] = base64.b64decode(out[k + 1].strip()).decode("utf-8-sig", errors="replace")
                    except Exception:
                        sub_texts[ep_id] = ""
                    k += 2
                else:
                    k += 1

    return [
        {
            "episode_id": ep_id,
            "duration_sec": dur,
            "srt_text": sub_texts.get(ep_id, ""),
        }
        for ep_id, dur in ep_order
    ]
