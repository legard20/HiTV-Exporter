from __future__ import annotations

import os
import re
import sqlite3
import tempfile
import urllib.parse
from typing import Callable, Dict, List, Optional, Tuple

from adb_client import AdbClient, CancelledError
from models import ChunkRef, DeviceInfo, EpisodeItem, MediaGroup, SubtitleTrack


LANG_NAMES = {
    "ar": "Arabic",
    "en": "English",
    "es": "Spanish",
    "fr": "French",
    "pt": "Portuguese",
    "tr": "Turkish",
    "ru": "Russian",
    "in_ID": "Indonesian",
    "ms": "Malay",
    "fil": "Filipino",
    "vi": "Vietnamese",
    "th": "Thai",
    "fa": "Persian",
    "zh_CN": "Chinese (Simplified)",
    "zh_TW": "Chinese (Traditional)",
}


def infer_clean_title_and_season(raw_movie_name: str, online_sub_hints: List[str]) -> Tuple[str, Optional[int]]:
    """
    Derive a clean show/movie title and season number using CDN subtitle filenames
    (e.g. '1778394902235_From Season 4_4_en.srt' or '1660631507262_The-Boondocks-S03E03-1080p...')
    with fallback to `exo_video_download_table.movieName`.
    """
    for hint in online_sub_hints:
        if not hint:
            continue
        base = os.path.basename(urllib.parse.urlparse(hint).path)
        # Strip leading numeric timestamp/ID prefix like '1778394902235_'
        base = re.sub(r"^\d{4,}_", "", base)

        # Pattern A: '<Show Name> Season <N>_<ep>_<lang>.srt' (note '_' is \w, so use explicit delimiter instead of \b)
        m_sea = re.match(r"^(.+?)[.\s_-]+Season[.\s_-]*(\d{1,2})(?:[.\s_-]|$)", base, flags=re.IGNORECASE)
        if m_sea:
            show = m_sea.group(1).replace("-", " ").replace(".", " ").strip(" _-")
            show = re.sub(r"\s+", " ", show)
            if show:
                return show, int(m_sea.group(2))

        # Pattern B: '<Show-Name>-S03E05-...' or '<Show.Name>.S03E05...'
        m_sxx = re.match(r"^(.+?)[.\s_-]+[Ss](\d{1,2})[Ee]\d{1,3}(?:[.\s_-]|$)", base)
        if m_sxx:
            show = re.sub(r"[._-]+", " ", m_sxx.group(1)).strip()
            show = re.sub(r"\s+", " ", show)
            if show:
                return show, int(m_sxx.group(2))

    # Fallback: parse season number from localized movieName (e.g. 'موسم 3' or 'Season 2')
    season_num: Optional[int] = None
    m_loc = re.search(r"(?:Season|موسم)\s*(\d{1,2})", raw_movie_name or "", flags=re.IGNORECASE)
    if m_loc:
        season_num = int(m_loc.group(1))
    else:
        m_trail = re.search(r"[^\d](\d{1,2})$", (raw_movie_name or "").strip())
        if m_trail and len((raw_movie_name or "").strip()) <= 8:
            season_num = int(m_trail.group(1))

    clean_raw = (raw_movie_name or "Untitled").strip()
    return clean_raw, season_num


def parse_m3u8_manifest(m3u8_text: str) -> Tuple[List[str], float, bool, bool]:
    """
    Return (segment_urls, total_duration_sec, has_endlist, is_encrypted) from an HLS playlist.
    """
    has_endlist = "#EXT-X-ENDLIST" in m3u8_text
    is_encrypted = False
    for ln in m3u8_text.splitlines():
        if ln.startswith("#EXT-X-KEY:"):
            if "METHOD=NONE" not in ln.upper():
                is_encrypted = True

    extinfs = [float(m.group(1)) for m in re.finditer(r"#EXTINF:([0-9.]+)", m3u8_text)]
    seg_urls = [
        ln.strip()
        for ln in m3u8_text.splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    return seg_urls, sum(extinfs), has_endlist, is_encrypted


class RootScanner:
    """Exact SQLite DB-driven scanner for rooted Android devices."""

    DB_FILES = [
        "exo_video_download_database",
        "exo_video_download_database-wal",
        "exo_video_download_database-shm",
        "exoplayer_internal.db",
        "exoplayer_internal.db-wal",
        "exoplayer_internal.db-shm",
        "subtitle_download.db",
        "subtitle_download.db-wal",
        "subtitle_download.db-shm",
    ]

    def __init__(self, adb: AdbClient):
        self.adb = adb

    def scan(
        self,
        device: DeviceInfo,
        progress_cb: Optional[Callable[[str], None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> List[MediaGroup]:
        if not device.hitv_roots:
            return []

        with tempfile.TemporaryDirectory(prefix="hitv_root_dbs_") as tmp_dir:
            if progress_cb:
                progress_cb("Streaming HiTV SQLite metadata databases (read-only)...")

            active_pkg = (device.hitv_pkg or "com.hitv.savita").strip()
            for db_name in self.DB_FILES:
                if cancel_check and cancel_check():
                    raise CancelledError("Scan cancelled.")
                remote_db = f"/data/data/{active_pkg}/databases/{db_name}"
                try:
                    data = self.adb.exec_out_bytes(
                        device.serial,
                        f"[ -f '{remote_db}' ] && cat '{remote_db}' || true",
                        as_root=True,
                        timeout=20,
                    )
                    if data:
                        with open(os.path.join(tmp_dir, db_name), "wb") as f:
                            f.write(data)
                except Exception:
                    pass

            exo_dl_db = os.path.join(tmp_dir, "exo_video_download_database")
            exo_int_db = os.path.join(tmp_dir, "exoplayer_internal.db")
            sub_db = os.path.join(tmp_dir, "subtitle_download.db")
            if not os.path.isfile(exo_dl_db) or not os.path.isfile(exo_int_db):
                return []

            # Index physical files across all discovered HiTV roots
            root_inventories: Dict[str, Tuple[Optional[str], Dict[str, str], set]] = {}
            for dl_root in device.hitv_roots:
                if cancel_check and cancel_check():
                    raise CancelledError("Scan cancelled.")
                if progress_cb:
                    progress_cb(f"Indexing ExoPlayer cache in {dl_root}...")
                exo_dir = f"{dl_root}/downloads"
                inv_script = f"""
if [ -d '{exo_dir}' ]; then
  ls -1 '{exo_dir}'/*.uid 2>/dev/null | head -n 1
  echo '===EXO_FILES==='
  find '{exo_dir}' -type f -name '*.v3.exo' 2>/dev/null
fi
echo '===TOP_FILES==='
ls -1 '{dl_root}' 2>/dev/null
"""
                out = self.adb.shell_text(device.serial, inv_script, as_root=True, timeout=30)
                uid_hex: Optional[str] = None
                rel_exo_map: Dict[str, str] = {}
                top_files: set = set()
                section = "UID"
                prefix = exo_dir.rstrip("/") + "/"
                for ln in out.splitlines():
                    ln = ln.strip()
                    if not ln:
                        continue
                    if ln == "===EXO_FILES===":
                        section = "EXO"
                        continue
                    if ln == "===TOP_FILES===":
                        section = "TOP"
                        continue
                    if section == "UID" and ln.endswith(".uid"):
                        uid_hex = os.path.basename(ln)[:-4]
                    elif section == "EXO":
                        rel = ln[len(prefix):] if ln.startswith(prefix) else ln
                        rel_exo_map[os.path.basename(rel)] = rel
                    elif section == "TOP":
                        top_files.add(ln)
                root_inventories[dl_root] = (uid_hex, rel_exo_map, top_files)

            def fetch_m3u8_text(dl_root_path: str, rel_chunk_path: str) -> str:
                raw = self.adb.exec_out_bytes(
                    device.serial,
                    f"cat '{dl_root_path}/downloads/{rel_chunk_path}'",
                    as_root=True,
                    timeout=15,
                )
                return raw.decode("utf-8", errors="replace")

            return self.parse_databases(
                exo_dl_db_path=exo_dl_db,
                exo_internal_db_path=exo_int_db,
                sub_db_path=sub_db if os.path.isfile(sub_db) else None,
                root_inventories=root_inventories,
                fetch_m3u8_fn=fetch_m3u8_text,
                progress_cb=progress_cb,
                cancel_check=cancel_check,
            )

    @staticmethod
    def parse_databases(
        exo_dl_db_path: str,
        exo_internal_db_path: str,
        sub_db_path: Optional[str],
        root_inventories: Dict[str, Tuple[Optional[str], Dict[str, str], set]],
        fetch_m3u8_fn: Callable[[str, str], str],
        progress_cb: Optional[Callable[[str], None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> List[MediaGroup]:
        """Pure relational join parser (callable directly in unit tests with fixture DBs)."""
        con_dl = sqlite3.connect(exo_dl_db_path)
        con_int = sqlite3.connect(exo_internal_db_path)
        con_sub = sqlite3.connect(sub_db_path) if sub_db_path and os.path.isfile(sub_db_path) else None

        try:
            # Discover all ExoPlayerCacheIndex<uid> tables
            int_tables = {
                r[0]
                for r in con_int.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }

            # Load cache tables per UID
            uid_cache: Dict[str, Tuple[Dict[int, List[Tuple[int, str, int]]], List[Tuple[int, str]], Dict[str, int]]] = {}
            for tbl in int_tables:
                if tbl.startswith("ExoPlayerCacheIndex"):
                    uid = tbl[len("ExoPlayerCacheIndex"):]
                    meta_tbl = f"ExoPlayerCacheFileMetadata{uid}"
                    if meta_tbl not in int_tables:
                        continue
                    fmap: Dict[int, List[Tuple[int, str, int]]] = {}
                    for name, length, _ts in con_int.execute(
                        f'SELECT name, length, last_touch_timestamp FROM "{meta_tbl}"'
                    ):
                        parts = name.split(".")
                        if len(parts) >= 4:
                            cid = int(parts[0])
                            boff = int(parts[1])
                            fmap.setdefault(cid, []).append((boff, name, int(length)))
                    for cid in fmap:
                        fmap[cid].sort(key=lambda x: x[0])

                    idx_rows = [
                        (int(cid), str(key))
                        for cid, key in con_int.execute(f'SELECT id, key FROM "{tbl}"')
                    ]
                    if not idx_rows and not fmap:
                        continue
                    global_base: Dict[str, int] = {}
                    for cid, key in idx_rows:
                        b = os.path.basename(urllib.parse.urlparse(key).path)
                        if b:
                            global_base[b] = cid
                    uid_cache[uid] = (fmap, idx_rows, global_base)

            # Subtitle lookup by episodeID
            sub_by_ep: Dict[str, List[Tuple[str, str, str, str]]] = {}
            if con_sub is not None:
                sub_tables = {
                    r[0]
                    for r in con_sub.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                if "subtitleTable" in sub_tables:
                    for ep_id_s, lang_name, lang_abbr, sub_path, online_path in con_sub.execute(
                        "SELECT episodeID, language, languageAbbr, subtitlePath, onlineSubtitlePath FROM subtitleTable"
                    ):
                        sub_by_ep.setdefault(str(ep_id_s), []).append(
                            (str(lang_abbr or ""), str(lang_name or ""), str(sub_path or ""), str(online_path or ""))
                        )

            dl_rows = con_dl.execute(
                "SELECT episodeId, movieId, movieName, episodeName, seriesNo, episodeCount, videoSize, mediaUrl "
                "FROM exo_video_download_table ORDER BY movieId, seriesNo, episodeId"
            ).fetchall()

            grouped_eps: Dict[str, List[Tuple[tuple, EpisodeItem, List[str]]]] = {}

            for row_idx, row in enumerate(dl_rows, 1):
                if cancel_check and cancel_check():
                    raise CancelledError("Scan cancelled.")
                ep_id, mv_id, mv_name, ep_name, series_no, ep_count, vid_size, media_url = row
                ep_id_str = str(ep_id)
                mv_id_str = str(mv_id)
                if progress_cb:
                    progress_cb(f"Resolving metadata [{row_idx}/{len(dl_rows)}]: {mv_name} ({ep_name})...")

                m3u8_url_path = urllib.parse.urlparse(str(media_url or "")).path
                dir_prefix = os.path.dirname(m3u8_url_path)

                # Match which DownloadRoot + UID holds this episode's m3u8
                matched_dl_root: Optional[str] = None
                matched_uid: Optional[str] = None
                m3u8_cid: Optional[int] = None

                for dl_root, (root_uid, rel_exo_map, _top_files) in root_inventories.items():
                    candidate_uids = [root_uid] if (root_uid and root_uid in uid_cache) else list(uid_cache.keys())
                    for u in candidate_uids:
                        fmap, idx_rows, _gbase = uid_cache[u]
                        for cid, key in idx_rows:
                            if m3u8_url_path and m3u8_url_path in key and cid in fmap:
                                fname0 = fmap[cid][0][1]
                                if fname0 in rel_exo_map:
                                    matched_dl_root = dl_root
                                    matched_uid = u
                                    m3u8_cid = cid
                                    break
                        if m3u8_cid is not None:
                            break
                    if m3u8_cid is not None:
                        break

                chunks_out: List[ChunkRef] = []
                total_segs = 0
                matched_segs = 0
                dur_sec = 0.0
                status = "Partial"

                if matched_dl_root and matched_uid and m3u8_cid is not None:
                    fmap, idx_rows, global_base = uid_cache[matched_uid]
                    _, rel_exo_map, top_files = root_inventories[matched_dl_root]
                    m3u8_rel = rel_exo_map[fmap[m3u8_cid][0][1]]
                    m3u8_text = fetch_m3u8_fn(matched_dl_root, m3u8_rel)
                    seg_urls, dur_sec, has_endlist, is_encrypted = parse_m3u8_manifest(m3u8_text)
                    total_segs = len(seg_urls)

                    # Scoped segment key lookup
                    scoped_map: Dict[str, int] = {}
                    if dir_prefix and dir_prefix != "/":
                        needle = f"{dir_prefix}/"
                        for cid, key in idx_rows:
                            if needle in key:
                                b = os.path.basename(urllib.parse.urlparse(key).path)
                                if b:
                                    scoped_map[b] = cid

                    for surl in seg_urls:
                        base = os.path.basename(urllib.parse.urlparse(surl).path)
                        scid = scoped_map.get(base) or global_base.get(base)
                        if scid is None or scid not in fmap:
                            continue
                        seg_ok = True
                        seg_chunks: List[ChunkRef] = []
                        for boff, fname, flen in fmap[scid]:
                            rrel = rel_exo_map.get(fname)
                            if not rrel:
                                seg_ok = False
                                break
                            seg_chunks.append(ChunkRef(cache_id=scid, byte_offset=boff, length=flen, rel_path=rrel))
                        if seg_ok and seg_chunks:
                            matched_segs += 1
                            chunks_out.extend(seg_chunks)

                    if is_encrypted:
                        status = "Protected"
                    elif total_segs > 0 and matched_segs == total_segs and has_endlist:
                        status = "Ready"
                    else:
                        status = "Partial"
                else:
                    matched_dl_root = device_first_root = next(iter(root_inventories.keys()))
                    top_files = root_inventories[device_first_root][2]

                # Resolve subtitles on disk (preferring ar & en, keeping any other valid tracks too)
                subs_dict: Dict[str, SubtitleTrack] = {}
                online_hints: List[str] = []
                for lang_abbr, lang_name, sub_path, online_path in sub_by_ep.get(ep_id_str, []):
                    if online_path:
                        online_hints.append(online_path)
                    if not lang_abbr:
                        continue
                    cand_name = f"{mv_id_str}.{ep_id_str}.{lang_abbr}"
                    if cand_name in top_files:
                        remote_p = f"{matched_dl_root}/{cand_name}"
                    elif sub_path and os.path.basename(sub_path) in top_files:
                        remote_p = f"{matched_dl_root}/{os.path.basename(sub_path)}"
                    else:
                        continue
                    subs_dict[lang_abbr] = SubtitleTrack(
                        lang_abbr=lang_abbr,
                        lang_name=lang_name or LANG_NAMES.get(lang_abbr, lang_abbr.upper()),
                        remote_path=remote_p,
                        online_hint=online_path,
                    )

                # Also check direct '<movieId>.<episodeId>.ar/.en' on disk even if missing from subtitleTable
                for fallback_lang in ("ar", "en"):
                    if fallback_lang not in subs_dict:
                        cand_name = f"{mv_id_str}.{ep_id_str}.{fallback_lang}"
                        if cand_name in top_files:
                            subs_dict[fallback_lang] = SubtitleTrack(
                                lang_abbr=fallback_lang,
                                lang_name=LANG_NAMES[fallback_lang],
                                remote_path=f"{matched_dl_root}/{cand_name}",
                            )

                computed_bytes = sum(c.length for c in chunks_out) or int(vid_size or 0)
                ep_item = EpisodeItem(
                    episode_id=ep_id_str,
                    movie_id=mv_id_str,
                    index_in_group=0,
                    native_ep_num=int(series_no) if series_no is not None else None,
                    raw_episode_name=str(ep_name or f"Episode {series_no}"),
                    duration_sec=dur_sec,
                    size_bytes=computed_bytes,
                    status=status,
                    total_segments=total_segs,
                    matched_segments=matched_segs,
                    chunks=chunks_out,
                    subtitles=subs_dict,
                    downloads_root=f"{matched_dl_root}/downloads",
                    selected=False,
                )
                grouped_eps.setdefault(mv_id_str, []).append((row, ep_item, online_hints))

            media_groups: List[MediaGroup] = []
            for mv_id_str, items in grouped_eps.items():
                first_row = items[0][0]
                raw_mv_name = str(first_row[2] or f"Title {mv_id_str}")
                ep_count_db = int(first_row[5] or 1)
                all_hints = [h for _r, _ep, hints in items for h in hints]
                clean_title, season_opt = infer_clean_title_and_season(raw_mv_name, all_hints)

                eps_list = [it[1] for it in items]
                eps_list.sort(key=lambda e: (e.native_ep_num if e.native_ep_num is not None else 9999, int(e.episode_id) if e.episode_id.isdigit() else 0))
                for idx, e in enumerate(eps_list):
                    e.index_in_group = idx

                is_series = (len(eps_list) > 1) or (ep_count_db > 1) or (season_opt is not None)
                start_ep = eps_list[0].native_ep_num if (eps_list and eps_list[0].native_ep_num) else 1

                media_groups.append(
                    MediaGroup(
                        movie_id=mv_id_str,
                        title=clean_title,
                        raw_title=raw_mv_name,
                        is_series=is_series,
                        season_number=season_opt or 1,
                        start_ep_num=start_ep,
                        use_start_ep_override=False,
                        is_nonroot_heuristic=False,
                        episodes=eps_list,
                    )
                )

            media_groups.sort(key=lambda g: (not g.is_series, g.title.lower(), g.season_number))
            return media_groups
        finally:
            con_dl.close()
            con_int.close()
            if con_sub is not None:
                con_sub.close()
