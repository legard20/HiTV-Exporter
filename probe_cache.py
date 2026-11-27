from __future__ import annotations

from contextlib import closing
from datetime import datetime
import json
import os
import sqlite3
from typing import Dict, Iterable, List, Optional, Tuple

from paths import resolve_runtime_data_dir


def default_probe_cache_path() -> str:
    return os.path.join(resolve_runtime_data_dir(ensure_exists=True), "probe_cache.db")


def _norm_serial(device_serial: str) -> str:
    return (device_serial or "").strip()


def _norm_root(downloads_root: str) -> str:
    return (downloads_root or "").strip().replace("\\", "/").rstrip("/")


class ProbeCache:
    """
    Persistent local SQLite cache for probed MPEG-TS segment headers and device titles,
    strictly isolated per `(device_serial, downloads_root, cache_id, total_size, ts_ms)`
    and `(device_serial, movie_id)` so switching between different phones never reuses
    stale segment mappings, episode pairings, or cached titles.
    """

    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path or default_probe_cache_path()
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        self._init_schema()

    def _init_schema(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as con:
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS ts_probe_cache_v2 (
                    device_serial  TEXT NOT NULL,
                    downloads_root TEXT NOT NULL DEFAULT '',
                    cache_id       INTEGER NOT NULL,
                    total_size     INTEGER NOT NULL,
                    ts_ms          INTEGER NOT NULL,
                    is_mpegts      INTEGER NOT NULL,
                    is_fmp4        INTEGER NOT NULL,
                    sps            TEXT,
                    start_pts      INTEGER,
                    end_pts        INTEGER,
                    first_cc_json  TEXT,
                    last_cc_json   TEXT,
                    PRIMARY KEY (device_serial, downloads_root, cache_id, total_size, ts_ms)
                )
                """
            )
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS title_cache (
                    device_serial TEXT NOT NULL,
                    movie_id      TEXT NOT NULL,
                    real_title    TEXT NOT NULL,
                    season_number INTEGER NOT NULL DEFAULT 0,
                    updated_at    TEXT NOT NULL,
                    PRIMARY KEY (device_serial, movie_id)
                )
                """
            )
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS audio_pair_cache (
                    device_serial TEXT NOT NULL,
                    movie_id      TEXT NOT NULL,
                    m3u8_cid      INTEGER NOT NULL,
                    episode_id    TEXT NOT NULL,
                    updated_at    TEXT NOT NULL,
                    PRIMARY KEY (device_serial, movie_id, m3u8_cid)
                )
                """
            )
            cols = {r[1] for r in con.execute("PRAGMA table_info(title_cache)").fetchall()}
            if "season_number" not in cols:
                con.execute("ALTER TABLE title_cache ADD COLUMN season_number INTEGER NOT NULL DEFAULT 0")
            # Clean out any legacy blank-serial rows if present
            con.execute("DELETE FROM ts_probe_cache_v2 WHERE TRIM(device_serial) = ''")
            con.execute("DELETE FROM title_cache WHERE TRIM(device_serial) = ''")
            con.execute("DELETE FROM audio_pair_cache WHERE TRIM(device_serial) = ''")
            con.commit()

    def load_titles(self, device_serial: str) -> Dict[str, str]:
        """Return cached `{movie_id: real_title}` mapping strictly scoped to `device_serial`."""
        meta = self.load_title_metadata(device_serial)
        return {mid: str(info["title"]) for mid, info in meta.items() if info.get("title")}

    def load_title_metadata(self, device_serial: str) -> Dict[str, Dict[str, object]]:
        """Return cached `{movie_id: {'title': str, 'season_number': int}}` strictly scoped to `device_serial`."""
        serial = _norm_serial(device_serial)
        if not serial:
            return {}
        with closing(sqlite3.connect(self.db_path)) as con:
            rows = con.execute(
                "SELECT movie_id, real_title, season_number FROM title_cache WHERE device_serial = ?",
                (serial,),
            ).fetchall()
        return {
            str(r[0]): {"title": str(r[1]), "season_number": int(r[2] or 0)}
            for r in rows
            if r[1]
        }

    def save_titles(
        self,
        device_serial: str,
        titles: Dict[str, str],
        seasons: Optional[Dict[str, int]] = None,
    ) -> None:
        """Persist `{movie_id: real_title}` and optional `{movie_id: season_number}` scoped to `device_serial`."""
        serial = _norm_serial(device_serial)
        if not serial or not titles:
            return
        now = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
        existing = self.load_title_metadata(serial)
        season_map = seasons or {}
        rows = []
        for mid, title in titles.items():
            clean_t = str(title).strip()
            if not mid or not clean_t:
                continue
            s_num = int(season_map.get(mid, existing.get(str(mid), {}).get("season_number", 0)) or 0)
            rows.append((serial, str(mid), clean_t, s_num, now))
        if not rows:
            return
        with closing(sqlite3.connect(self.db_path)) as con:
            con.executemany(
                """
                INSERT OR REPLACE INTO title_cache (device_serial, movie_id, real_title, season_number, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                rows,
            )
            con.commit()

    def load_audio_pairs(self, device_serial: str, movie_id: str) -> Dict[int, str]:
        """Return cached `{m3u8_cid: episode_id}` audio-verified pairings for `(device_serial, movie_id)`."""
        serial = _norm_serial(device_serial)
        mid = (movie_id or "").strip()
        if not serial or not mid:
            return {}
        with closing(sqlite3.connect(self.db_path)) as con:
            rows = con.execute(
                "SELECT m3u8_cid, episode_id FROM audio_pair_cache WHERE device_serial = ? AND movie_id = ?",
                (serial, mid),
            ).fetchall()
        return {int(r[0]): str(r[1]) for r in rows if r[1]}

    def save_audio_pairs(self, device_serial: str, movie_id: str, pairs: Dict[int, str]) -> None:
        """Persist `{m3u8_cid: episode_id}` audio-verified pairings for `(device_serial, movie_id)`."""
        serial = _norm_serial(device_serial)
        mid = (movie_id or "").strip()
        if not serial or not mid or not pairs:
            return
        now = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
        rows = [(serial, mid, int(mcid), str(eid), now) for mcid, eid in pairs.items() if eid]
        if not rows:
            return
        with closing(sqlite3.connect(self.db_path)) as con:
            con.executemany(
                """
                INSERT OR REPLACE INTO audio_pair_cache (device_serial, movie_id, m3u8_cid, episode_id, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                rows,
            )
            con.commit()

    def load_many(
        self,
        device_serial: str,
        keys: Iterable[Tuple[int, int, int]],  # (cache_id, total_size, ts_ms)
        downloads_root: str = "",
    ) -> Dict[int, dict]:
        """Return `{cache_id: probe_dict}` strictly matching `(device_serial, downloads_root)`."""
        serial = _norm_serial(device_serial)
        dl_root = _norm_root(downloads_root)
        if not serial:
            return {}
        key_list = list(keys)
        if not key_list:
            return {}
        found: Dict[int, dict] = {}
        with closing(sqlite3.connect(self.db_path)) as con:
            cur = con.cursor()
            for i in range(0, len(key_list), 200):
                batch = key_list[i : i + 200]
                cids = [int(k[0]) for k in batch]
                wanted = {(int(k[0]), int(k[1]), int(k[2])) for k in batch}
                placeholders = ",".join("?" for _ in cids)
                rows = cur.execute(
                    f"""
                    SELECT cache_id, total_size, ts_ms, is_mpegts, is_fmp4,
                           sps, start_pts, end_pts, first_cc_json, last_cc_json
                    FROM ts_probe_cache_v2
                    WHERE device_serial = ? AND downloads_root = ? AND cache_id IN ({placeholders})
                    """,
                    [serial, dl_root] + cids,
                ).fetchall()
                for r in rows:
                    cid, tsz, ts_ms, is_ts, is_fmp4, sps, spts, epts, fcc, lcc = r
                    if (cid, tsz, ts_ms) not in wanted:
                        continue
                    try:
                        f_cc_d = {int(k): int(v) for k, v in json.loads(fcc or "{}").items()}
                        l_cc_d = {int(k): int(v) for k, v in json.loads(lcc or "{}").items()}
                    except Exception:
                        f_cc_d, l_cc_d = {}, {}
                    found[cid] = {
                        "device_serial": serial,
                        "downloads_root": dl_root,
                        "cid": cid,
                        "size": tsz,
                        "ts_ms": ts_ms,
                        "is_mpegts": bool(is_ts),
                        "is_fmp4": bool(is_fmp4),
                        "sps": sps,
                        "start_pts": spts,
                        "end_pts": epts,
                        "first_cc": f_cc_d,
                        "last_cc": l_cc_d,
                    }
        return found

    def save_many(
        self,
        device_serial: str,
        probes: Iterable[dict],
        downloads_root: str = "",
    ) -> None:
        serial = _norm_serial(device_serial)
        dl_root = _norm_root(downloads_root)
        if not serial:
            return
        rows: List[tuple] = []
        for p in probes:
            rows.append((
                serial,
                dl_root,
                int(p["cid"]),
                int(p["size"]),
                int(p["ts_ms"]),
                1 if p.get("is_mpegts", False) else 0,
                1 if p.get("is_fmp4", False) else 0,
                p.get("sps"),
                p.get("start_pts"),
                p.get("end_pts"),
                json.dumps(p.get("first_cc") or {}),
                json.dumps(p.get("last_cc") or {}),
            ))
        if not rows:
            return
        with closing(sqlite3.connect(self.db_path)) as con:
            con.executemany(
                """
                INSERT OR REPLACE INTO ts_probe_cache_v2 (
                    device_serial, downloads_root, cache_id, total_size, ts_ms,
                    is_mpegts, is_fmp4, sps, start_pts, end_pts,
                    first_cc_json, last_cc_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            con.commit()
