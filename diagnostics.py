from __future__ import annotations

import base64
from contextlib import closing
from datetime import datetime
import json
import os
import platform
import re
import sqlite3
import sys
import tempfile
from typing import Dict, Iterable, List, Optional
import zipfile

from adb_client import AdbClient, HITV_PKG
from models import DeviceInfo
from paths import APP_VERSION
from root_scanner import RootScanner


_WIN_USER_RE = re.compile(r"([A-Za-z]:\\Users\\)([^\\\s\"']+)", flags=re.IGNORECASE)
_UNIX_USER_RE = re.compile(r"(/(?:home|Users)/)([^/\s\"']+)")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_QUERY_TOKEN_RE = re.compile(r"(\?)([^\s\"'<>]+)")
_SD_UUID_RE = re.compile(r"(/(?:storage|mnt/media_rw)/)([0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}|[0-9A-Fa-f-]{8,})")


def sanitize_text(text: str, extra_secrets: Optional[Iterable[str]] = None) -> str:
    """Scrub local usernames, device serials, emails, IPs, SD UUIDs, and URL auth tokens."""
    out = text or ""
    if extra_secrets:
        for secret in extra_secrets:
            if secret and len(secret) >= 4:
                out = out.replace(secret, "<REDACTED>")
    out = _WIN_USER_RE.sub(r"\1<USER>", out)
    out = _UNIX_USER_RE.sub(r"\1<USER>", out)
    out = _SD_UUID_RE.sub(r"\1<STORAGE_VOL>", out)
    out = _EMAIL_RE.sub("<EMAIL>", out)
    out = _IPV4_RE.sub("<IP>", out)
    out = _QUERY_TOKEN_RE.sub(r"\1<REDACTED_QUERY>", out)
    return out


def anonymize_m3u8(m3u8_text: str) -> str:
    """
    Preserve HLS structural directives (#EXTM3U, #EXTINF, #EXT-X-ENDLIST, key METHOD)
    while stripping all CDN hosts, paths, key URIs, IVs, and signed tokens.
    """
    out_lines: List[str] = []
    seg_idx = 0
    for raw_ln in (m3u8_text or "").splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        if ln.startswith("#EXT-X-KEY:"):
            m_meth = re.search(r"METHOD=([A-Za-z0-9_-]+)", ln)
            meth = m_meth.group(1) if m_meth else "UNKNOWN"
            out_lines.append(f"#EXT-X-KEY:METHOD={meth},URI=\"<REDACTED>\"")
        elif ln.startswith("#EXT-X-MAP:"):
            out_lines.append("#EXT-X-MAP:URI=\"<REDACTED_INIT>\"")
        elif ln.startswith("#"):
            out_lines.append(sanitize_text(ln))
        else:
            seg_idx += 1
            out_lines.append(f"segment_{seg_idx:04d}.ts")
    return "\n".join(out_lines) + ("\n" if out_lines else "")


def _collect_rooted_sqlite_schema(adb: AdbClient, device: DeviceInfo) -> Dict[str, Dict[str, List[Dict[str, str]]]]:
    """
    Read-only extraction of SQLite table names and column names/types ONLY (zero row data).
    """
    schemas: Dict[str, Dict[str, List[Dict[str, str]]]] = {}
    if not device.is_rooted:
        return schemas

    active_pkg = (device.hitv_pkg or HITV_PKG).strip()
    db_dir = f"/data/data/{active_pkg}/databases"
    with tempfile.TemporaryDirectory(prefix="hitv_diag_schema_") as td:
        for db_name in RootScanner.DB_FILES:
            local_db = os.path.join(td, db_name)
            try:
                raw = adb.exec_out_bytes(device.serial, f"cat '{db_dir}/{db_name}'", as_root=True, timeout=20)
                if not raw:
                    continue
                with open(local_db, "wb") as f:
                    f.write(raw)
                tables_map: Dict[str, List[Dict[str, str]]] = {}
                with closing(sqlite3.connect(local_db)) as conn:
                    rows = conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                    ).fetchall()
                    for (tbl_name,) in rows:
                        # Anonymize dynamic ExoPlayer hex UID suffix if present
                        anon_tbl = re.sub(r"[0-9a-fA-F]{12,}$", "<UID>", tbl_name)
                        cols = conn.execute(f'PRAGMA table_info("{tbl_name}")').fetchall()
                        tables_map[anon_tbl] = [
                            {"name": str(c[1]), "type": str(c[2])}
                            for c in cols
                        ]
                schemas[db_name] = tables_map
            except Exception:
                continue
    return schemas


def _collect_device_samples(adb: AdbClient, device: DeviceInfo) -> tuple[str, str]:
    """
    Collect a small anonymized directory listing sample and 1 anonymized #EXTM3U sample
    (strictly read-only, zero media content or PII).
    """
    if not device.hitv_roots:
        return "", ""

    dl_root = device.hitv_roots[0]
    exo_root = f"{dl_root}/downloads"
    script = f"""
echo '===DIR==='
ls -la '{dl_root}' 2>/dev/null | head -n 30
if [ -d '{exo_root}' ]; then
  echo '===EXO_SAMPLE==='
  find '{exo_root}' -type f -name '*.v3.exo' -exec stat -c "%n\t%s" {{}} + 2>/dev/null | head -n 25
  echo '===M3U8_SAMPLE==='
  m=$(find '{exo_root}' -type f -name '*.v3.exo' -size -160k -exec grep -l -m 1 '^#EXTM3U' {{}} + 2>/dev/null | head -n 1)
  if [ -n "$m" ]; then
    base64 -w 0 "$m" 2>/dev/null; echo ""
  fi
fi
"""
    try:
        out = adb.shell_stdin_bytes(device.serial, script, as_root=device.is_rooted, timeout=20).decode(
            "utf-8", errors="replace"
        )
    except Exception:
        return "", ""

    dir_lines: List[str] = []
    m3u8_b64 = ""
    section = ""
    for ln in out.splitlines():
        s = ln.strip()
        if s in ("===DIR===", "===EXO_SAMPLE===", "===M3U8_SAMPLE==="):
            section = s
            continue
        if section in ("===DIR===", "===EXO_SAMPLE==="):
            if s:
                dir_lines.append(sanitize_text(s, extra_secrets=[device.serial]))
        elif section == "===M3U8_SAMPLE===" and s and not m3u8_b64:
            m3u8_b64 = s

    anon_m3u8 = ""
    if m3u8_b64:
        try:
            decoded = base64.b64decode(m3u8_b64).decode("utf-8", errors="replace")
            anon_m3u8 = anonymize_m3u8(decoded)
        except Exception:
            anon_m3u8 = ""

    return "\n".join(dir_lines) + ("\n" if dir_lines else ""), anon_m3u8


def export_diagnostics_zip(
    zip_path: str,
    app_logs: str,
    adb: Optional[AdbClient] = None,
    device: Optional[DeviceInfo] = None,
) -> str:
    """
    Create a sanitized diagnostics .zip bundle containing:
      - system_info.json (OS, Python, Android version, Root/Non-Root mode; NO serial/PII)
      - app_logs.txt (sanitized activity log)
      - sqlite_schema.json (table & column names ONLY if rooted; zero row data)
      - directory_sample.txt (anonymized listing sample if connected)
      - sample_playlist_anonymized.m3u8 (anonymized #EXTM3U sample if present)
    """
    secrets: List[str] = []
    if device and device.serial:
        secrets.append(device.serial)

    sys_info = {
        "app_version": APP_VERSION,
        "generated_utc": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "host_os": platform.platform(),
        "python_version": sys.version.split()[0],
        "device_connected": bool(device),
        "android_version": device.android_version if device else None,
        "android_sdk": device.sdk_int if device else None,
        "mode": ("Root" if device.is_rooted else "Non-Root") if device else "Disconnected",
        "hitv_storage_roots_count": len(device.hitv_roots) if device else 0,
    }

    sanitized_logs = sanitize_text(app_logs or "", extra_secrets=secrets)
    sqlite_schema: Dict[str, Dict[str, List[Dict[str, str]]]] = {}
    dir_sample = ""
    m3u8_sample = ""

    if adb is not None and device is not None:
        if device.is_rooted:
            sqlite_schema = _collect_rooted_sqlite_schema(adb, device)
        dir_sample, m3u8_sample = _collect_device_samples(adb, device)

    os.makedirs(os.path.dirname(os.path.abspath(zip_path)), exist_ok=True)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("system_info.json", json.dumps(sys_info, indent=2))
        zf.writestr("app_logs.txt", sanitized_logs)
        if sqlite_schema:
            zf.writestr("sqlite_schema.json", json.dumps(sqlite_schema, indent=2))
        if dir_sample:
            zf.writestr("directory_sample.txt", dir_sample)
        if m3u8_sample:
            zf.writestr("sample_playlist_anonymized.m3u8", m3u8_sample)

    return zip_path
