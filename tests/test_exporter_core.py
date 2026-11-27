from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from adb_client import WIN_NO_WINDOW
from diagnostics import anonymize_m3u8, export_diagnostics_zip, sanitize_text
from exporter import (
    build_ffsubsync_cmd,
    build_output_path,
    inspect_media_streams,
    is_ffsubsync_available,
    normalize_srt_bytes,
    probe_media_file,
    remux_media_lossless,
    verify_exported_media,
)
from i18n import STRINGS, load_app_settings, save_app_settings, tr
from main import resolve_tool_paths
from models import ChunkRef, DeviceInfo, EpisodeItem, MediaGroup, SubtitleTrack
from nonroot_scanner import (
    detect_op_ed_lines,
    extract_subtitle_hint,
    inspect_mpegts_buffer,
    match_screen_titles_to_groups,
    pair_playlists_to_subtitles,
    parse_hitv_ui_xml,
    parse_pes_pts_dts,
    parse_srt_cues,
    parse_srt_last_timestamp_sec,
    separate_and_order_segments,
    strip_op_ed_cues,
)
from probe_cache import ProbeCache
from root_scanner import RootScanner, infer_clean_title_and_season
from season_identifier import extract_three_zone_keywords, identify_season_from_subtitles
from thumbnailer import extract_thumbnail_from_ts


def _encode_pes_pts(pts_90k: int) -> bytes:
    """Build a minimal 5-byte PTS field per ISO/IEC 13818-1."""
    b0 = 0x20 | (((pts_90k >> 30) & 0x07) << 1) | 0x01
    b1 = (pts_90k >> 22) & 0xFF
    b2 = (((pts_90k >> 15) & 0x7F) << 1) | 0x01
    b3 = (pts_90k >> 7) & 0xFF
    b4 = ((pts_90k & 0x7F) << 1) | 0x01
    return bytes([b0, b1, b2, b3, b4])


def _make_ts_packet(pid: int, cc: int, pusi: bool, payload: bytes) -> bytes:
    b1 = (0x40 if pusi else 0x00) | ((pid >> 8) & 0x1F)
    b2 = pid & 0xFF
    if len(payload) >= 184:
        body = payload[:184]
        b3 = 0x10 | (cc & 0x0F)
        return bytes([0x47, b1, b2, b3]) + body
    pad_needed = 184 - len(payload)
    if pad_needed == 1:
        b3 = 0x30 | (cc & 0x0F)
        return bytes([0x47, b1, b2, b3, 0x00]) + payload
    b3 = 0x30 | (cc & 0x0F)
    stuff = bytes([pad_needed - 1, 0x00]) + (b"\xFF" * (pad_needed - 2))
    return bytes([0x47, b1, b2, b3]) + stuff + payload


class HiTVExporterCoreTests(unittest.TestCase):
    def test_01_title_and_bom_helpers(self) -> None:
        title1, s1 = infer_clean_title_and_season("من4", ["https://cdn/1778394902235_From Season 4_4_en.srt"])
        self.assertEqual(title1, "From")
        self.assertEqual(s1, 4)

        title2, s2 = infer_clean_title_and_season(
            "نعمة من السماء موسم 3",
            ["https://subtitles.hitv.ltd/subtitles/20220816/1660631507262_The-Boondocks-S03E03-1080p-WEB.srt"],
        )
        self.assertEqual(title2, "The Boondocks")
        self.assertEqual(s2, 3)

        bom_srt = b"\xef\xbb\xbf1\r\n00:00:01,000 --> 00:00:03,500\r\n\xd9\x85\xd8\xb1\xd8\xad\xd8\xa8\xd8\xa7\r\n"
        cleaned = normalize_srt_bytes(bom_srt)
        self.assertFalse(cleaned.startswith("\ufeff"))
        self.assertIn("مرحبا", cleaned)
        self.assertAlmostEqual(parse_srt_last_timestamp_sec(cleaned), 3.5, places=2)

    def test_02_mpegts_binary_parser_and_interleaved_solver(self) -> None:
        sps_a = bytes.fromhex("640020acc8501a81")
        pes_start = (
            b"\x00\x00\x01\xe0\x00\x00\x80\x80\x05"
            + _encode_pes_pts(900_000)
            + b"\x00\x00\x01\x67"
            + sps_a
            + b"\x00\x00\x01\x68\xee\x3c\x80"
        )
        pkt0 = _make_ts_packet(0x0100, cc=5, pusi=True, payload=pes_start)
        pkt1 = _make_ts_packet(0x0100, cc=6, pusi=False, payload=b"\xAA" * 40)
        info = inspect_mpegts_buffer(pkt0 + pkt1)
        self.assertTrue(info["is_mpegts"])
        self.assertEqual(info["sps"], sps_a.hex())
        self.assertEqual(info["first_v_pts"], 900_000)
        self.assertEqual(info["first_cc"][0x100], 5)
        self.assertEqual(info["last_cc"][0x100], 6)

        # Test separating TWO episodes sharing IDENTICAL H.264 SPS interleaved in the same minute!
        playlists = [
            {"m3u8_cid": 100, "ts_ms": 1_000_000, "extinfs": [10.0, 10.0, 4.0], "duration_sec": 24.0, "is_encrypted": False},
            {"m3u8_cid": 200, "ts_ms": 1_005_000, "extinfs": [10.0, 10.0, 10.0, 8.0], "duration_sec": 38.0, "is_encrypted": False},
        ]
        # Episode A (3 segs, CC chain 1->4, 5->9, 10->12) interleaved with Episode B (4 segs, CC chain 11->14, 15->2, 3->7, 8->10)
        seg_probes = {
            101: {"cid": 101, "ts_ms": 1_001_000, "size": 500, "is_mpegts": True, "sps": "64001f", "start_pts": 90_000, "end_pts": 986_400, "first_cc": {256: 1}, "last_cc": {256: 4}},
            201: {"cid": 201, "ts_ms": 1_006_000, "size": 500, "is_mpegts": True, "sps": "64001f", "start_pts": 90_000, "end_pts": 986_400, "first_cc": {256: 11}, "last_cc": {256: 14}},
            102: {"cid": 102, "ts_ms": 1_007_000, "size": 500, "is_mpegts": True, "sps": "64001f", "start_pts": 990_000, "end_pts": 1_886_400, "first_cc": {256: 5}, "last_cc": {256: 9}},
            202: {"cid": 202, "ts_ms": 1_008_000, "size": 500, "is_mpegts": True, "sps": "64001f", "start_pts": 990_000, "end_pts": 1_886_400, "first_cc": {256: 15}, "last_cc": {256: 2}},
            103: {"cid": 103, "ts_ms": 1_009_000, "size": 250, "is_mpegts": True, "sps": "64001f", "start_pts": 1_890_000, "end_pts": 2_250_000, "first_cc": {256: 10}, "last_cc": {256: 12}},
            203: {"cid": 203, "ts_ms": 1_010_000, "size": 500, "is_mpegts": True, "sps": "64001f", "start_pts": 1_890_000, "end_pts": 2_786_400, "first_cc": {256: 3}, "last_cc": {256: 7}},
            204: {"cid": 204, "ts_ms": 1_011_000, "size": 400, "is_mpegts": True, "sps": "64001f", "start_pts": 2_790_000, "end_pts": 3_510_000, "first_cc": {256: 8}, "last_cc": {256: 10}},
        }
        solved = separate_and_order_segments(playlists, seg_probes)
        self.assertEqual(solved[100], [101, 102, 103])
        self.assertEqual(solved[200], [201, 202, 203, 204])

    def test_03_root_sqlite_relational_scanner(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dl_db = os.path.join(td, "exo_video_download_database")
            int_db = os.path.join(td, "exoplayer_internal.db")
            sub_db = os.path.join(td, "subtitle_download.db")
            uid = "5ca67e35f0225fe5"

            c1 = sqlite3.connect(dl_db)
            c1.execute(
                "CREATE TABLE exo_video_download_table ("
                "episodeId INTEGER, movieId TEXT, movieName TEXT, episodeName TEXT, "
                "seriesNo INTEGER, episodeCount INTEGER, videoSize INTEGER, mediaUrl TEXT)"
            )
            c1.execute(
                "INSERT INTO exo_video_download_table VALUES (?,?,?,?,?,?,?,?)",
                (501, "99", "من4", "Ep 4", 4, 10, 3_000_000, "https://cdn.hitv.ltd/dirA/master-sd.m3u8?token=1"),
            )
            c1.commit()
            c1.close()

            c2 = sqlite3.connect(int_db)
            c2.execute(f'CREATE TABLE "ExoPlayerCacheIndex{uid}" (id INTEGER, key TEXT, metadata BLOB)')
            c2.execute(f'CREATE TABLE "ExoPlayerCacheFileMetadata{uid}" (name TEXT, length INTEGER, last_touch_timestamp INTEGER)')
            c2.executemany(
                f'INSERT INTO "ExoPlayerCacheIndex{uid}" VALUES (?,?,?)',
                [
                    (10, "https://cdn.hitv.ltd/dirA/master-sd.m3u8?token=1", b""),
                    (11, "/dirA/seg-00001.ts", b""),
                    (12, "/dirA/seg-00002.ts", b""),
                ],
            )
            # Note multi-part byte_offset chunk on cache_id 11 (offset 1048576 before 0 in insertion order to test sorting!)
            c2.executemany(
                f'INSERT INTO "ExoPlayerCacheFileMetadata{uid}" VALUES (?,?,?)',
                [
                    ("10.0.1700000000.v3.exo", 500, 1700000000),
                    ("11.1048576.1700000002.v3.exo", 450_000, 1700000002),
                    ("11.0.1700000001.v3.exo", 1_048_576, 1700000001),
                    ("12.0.1700000003.v3.exo", 900_000, 1700000003),
                ],
            )
            c2.commit()
            c2.close()

            c3 = sqlite3.connect(sub_db)
            c3.execute(
                "CREATE TABLE subtitleTable (id INTEGER, episodeID TEXT, language TEXT, languageAbbr TEXT, subtitlePath TEXT, onlineSubtitlePath TEXT)"
            )
            c3.execute(
                "INSERT INTO subtitleTable VALUES (1, '501', 'Arabic', 'ar', '/sdcard/Download/99.501.ar', 'https://cdn/1778_From Season 4_4_ar.srt')"
            )
            c3.commit()
            c3.close()

            rel_exo = {
                "10.0.1700000000.v3.exo": "0/10.0.1700000000.v3.exo",
                "11.0.1700000001.v3.exo": "1/11.0.1700000001.v3.exo",
                "11.1048576.1700000002.v3.exo": "1/11.1048576.1700000002.v3.exo",
                "12.0.1700000003.v3.exo": "2/12.0.1700000003.v3.exo",
            }
            inventories = {"/mnt/sd/Download": (uid, rel_exo, {"99.501.ar", "99.501.en"})}
            m3u8_sample = "#EXTM3U\n#EXTINF:10.0,\nseg-00001.ts?sig=x\n#EXTINF:8.5,\nseg-00002.ts?sig=x\n#EXT-X-ENDLIST\n"

            groups = RootScanner.parse_databases(
                exo_dl_db_path=dl_db,
                exo_internal_db_path=int_db,
                sub_db_path=sub_db,
                root_inventories=inventories,
                fetch_m3u8_fn=lambda _r, _p: m3u8_sample,
            )
            self.assertEqual(len(groups), 1)
            g = groups[0]
            self.assertEqual(g.title, "From")
            self.assertEqual(g.season_number, 4)
            self.assertEqual(len(g.episodes), 1)
            ep = g.episodes[0]
            self.assertEqual(ep.status, "Ready")
            self.assertAlmostEqual(ep.duration_sec, 18.5, places=2)
            # Verify multi-part chunks on cid 11 are sorted 0 then 1048576, followed by cid 12
            self.assertEqual([ (c.cache_id, c.byte_offset) for c in ep.chunks ], [(11, 0), (11, 1048576), (12, 0)])
            self.assertIn("ar", ep.subtitles)
            self.assertIn("en", ep.subtitles)

    def test_04_ffmpeg_thumbnail_and_lossless_mkv_mp4_remux(self) -> None:
        tools = resolve_tool_paths(PROJECT_ROOT)
        if not tools.ffmpeg or not os.path.isfile(tools.ffmpeg):
            self.skipTest("ffmpeg.exe not available on test host")

        with tempfile.TemporaryDirectory() as td:
            sample_ts = os.path.join(td, "sample.ts")
            subprocess.run(
                [
                    tools.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc=duration=2.5:size=640x360:rate=24",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=2.5",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                    "-f", "mpegts", sample_ts,
                ],
                check=True,
                creationflags=WIN_NO_WINDOW,
            )

            thumb_jpg = os.path.join(td, "thumb.jpg")
            self.assertTrue(extract_thumbnail_from_ts(tools.ffmpeg, sample_ts, thumb_jpg))
            self.assertGreater(os.path.getsize(thumb_jpg), 1000)

            ar_srt = os.path.join(td, "sub.ar.srt")
            en_srt = os.path.join(td, "sub.en.srt")
            with open(ar_srt, "w", encoding="utf-8") as f:
                f.write("1\n00:00:00,200 --> 00:00:02,000\nاختبار الترجمة العربية\n")
            with open(en_srt, "w", encoding="utf-8") as f:
                f.write("1\n00:00:00,200 --> 00:00:02,000\nEnglish subtitle test\n")

            for ext in ("mkv", "mp4"):
                out_media = os.path.join(td, f"out.{ext}")
                sidecars = remux_media_lossless(
                    ffmpeg_path=tools.ffmpeg,
                    ts_path=sample_ts,
                    sub_paths={"ar": ar_srt, "en": en_srt},
                    out_path=out_media,
                    meta_title="Unit Test Movie",
                    container_ext=ext,
                )
                self.assertTrue(os.path.isfile(out_media))
                self.assertEqual(len(sidecars), 2)
                self.assertTrue(os.path.isfile(os.path.join(td, "out.ar.srt")))
                self.assertTrue(os.path.isfile(os.path.join(td, "out.en.srt")))
                dur, streams = probe_media_file(tools.ffprobe, out_media)
                if tools.ffprobe:
                    self.assertAlmostEqual(dur, 2.5, delta=0.4)
                    self.assertEqual(streams, 2)  # video + audio only (subtitles saved externally)

    def test_05_gui_clean_cards_live_disconnect_and_multi_device(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        from app_gui import MainWindow, SubtitlePreviewDialog

        app = QApplication.instance() or QApplication([])
        tools = resolve_tool_paths(PROJECT_ROOT)
        win = MainWindow(tools=tools, default_output_dir=r"D:\HiTV_Exports", enable_device_monitor=False, initial_lang="en")
        win.show()
        app.processEvents()

        # Verify initial red Disconnected state & clean minimal top bar with Settings button
        self.assertEqual(win.stack.currentIndex(), 0)
        self.assertFalse(win.btn_export.isEnabled())
        self.assertEqual(win.lbl_mode_badge.text(), "DISCONNECTED")
        self.assertIn("Disconnected", win.lbl_device.text())
        self.assertTrue(win.btn_settings.isEnabled())
        self.assertFalse(win.chk_show_incomplete.isChecked())
        # Secondary controls live in Settings dialog, keeping top bar uncluttered
        self.assertFalse(hasattr(win, "btn_audio_enhanced"))
        self.assertFalse(hasattr(win, "btn_auto_sync"))
        self.assertFalse(hasattr(win, "btn_diagnostics"))

        # Populate with realistic Non-Root Movie + Series items
        dev = DeviceInfo(
            serial="TESTDEV01",
            model="GenericPhone",
            android_version="15",
            sdk_int=35,
            is_rooted=False,
            hitv_roots=["/sdcard/Android/data/com.hitv.savita/files/Download"],
        )
        movie_grp = MediaGroup(
            movie_id="25782",
            title="Sample Movie",
            raw_title="Movie #25782",
            is_series=False,
            is_nonroot_heuristic=True,
            download_date="2026-10-01 · 12:00",
            subtitle_hint="Welcome back to town",
            episodes=[
                EpisodeItem(
                    episode_id="155421",
                    movie_id="25782",
                    index_in_group=0,
                    native_ep_num=None,
                    raw_episode_name="ID 155421",
                    duration_sec=5973.7,
                    size_bytes=1_229_470_553,
                    status="Ready",
                    total_segments=598,
                    matched_segments=598,
                    chunks=[ChunkRef(23188, 0, 1_792_204, "7/23188.0.1794657145882.v3.exo")],
                    subtitles={
                        "ar": SubtitleTrack("ar", "Arabic", "/sdcard/Download/25782.155421.ar"),
                        "en": SubtitleTrack("en", "English", "/sdcard/Download/25782.155421.en"),
                    },
                    downloads_root="/sdcard/Download/downloads",
                )
            ],
        )
        series_grp = MediaGroup(
            movie_id="132450",
            title="Sample Show",
            raw_title="Series #132450",
            is_series=True,
            season_number=1,
            start_ep_num=1,
            use_start_ep_override=True,
            is_nonroot_heuristic=True,
            download_date="2026-10-02 · 14:30",
            subtitle_hint="Pilot opening dialogue line",
            episodes=[
                EpisodeItem("1374996", "132450", 0, None, "ID 1374996", 3121.5, 191_058_948, "Ready", 312, 312,
                            subtitles={"ar": SubtitleTrack("ar", "Arabic", "a"), "en": SubtitleTrack("en", "English", "b")}),
                EpisodeItem("1406756", "132450", 1, None, "ID 1406756", 3180.0, 206_600_000, "Ready", 318, 318,
                            subtitles={"ar": SubtitleTrack("ar", "Arabic", "a"), "en": SubtitleTrack("en", "English", "b")}),
                EpisodeItem("1463045", "132450", 2, None, "ID 1463045", 1420.0, 74_000_000, "Partial", 310, 142,
                            subtitles={"ar": SubtitleTrack("ar", "Arabic", "a")}, selected=False),
            ],
        )
        win.populate_library(dev, [movie_grp, series_grp])
        app.processEvents()

        self.assertEqual(win.stack.currentIndex(), 1)
        # Zero-default selection on scan finish: nothing auto-selected!
        self.assertFalse(win.btn_export.isEnabled())
        self.assertEqual(len(win._selected_jobs()), 0)
        self.assertEqual(win.lbl_mode_badge.text(), "NON-ROOT MODE")
        self.assertTrue(win.btn_fetch_titles.isVisible())

        # Clicking Select All selects ONLY 100% Ready items (not Partial!)
        win._bulk_select(True, ready_only=True)
        app.processEvents()
        self.assertTrue(win.btn_export.isEnabled())
        self.assertEqual(len(win._selected_jobs()), 3)  # 1 movie + 2 Ready eps (Partial ep skipped)

        # Verify clean Series card has NO Season / Start Ep # spinboxes or Verify/Probe button
        s_card = win.cards["132450"]
        self.assertFalse(hasattr(s_card, "spin_season"))
        self.assertFalse(hasattr(s_card, "spin_start_ep"))
        self.assertFalse(hasattr(s_card, "btn_probe"))
        self.assertTrue(hasattr(s_card, "btn_preview"))
        self.assertTrue(hasattr(s_card, "btn_expand"))
        s_card.toggle_expanded()
        app.processEvents()

        out_p, meta_t = build_output_path(r"D:\HiTV_Exports", series_grp, series_grp.episodes[0], "mkv")
        self.assertTrue(out_p.endswith(r"Sample Show - Season 01\Sample Show - S01E01.mkv"))
        self.assertEqual(meta_t, "Sample Show - S01E01")

        # Simulate multi-device attachment -> QComboBox selector appears
        win._on_device_poll_finished(
            [("TESTDEV01", "device", "GenericPhone"), ("TESTDEV02", "device", "GenericTablet")],
            dev,
        )
        app.processEvents()
        self.assertTrue(win.cmb_devices.isVisible())
        self.assertEqual(win.cmb_devices.count(), 2)

        # Simulate unplugging all devices -> immediately turns RED & clears stale state!
        win._on_device_poll_finished([], None)
        app.processEvents()
        self.assertEqual(win.lbl_mode_badge.text(), "DISCONNECTED")
        self.assertIn("Disconnected", win.lbl_device.text())
        self.assertEqual(win.stack.currentIndex(), 0)
        self.assertEqual(len(win.cards), 0)
        self.assertFalse(win.cmb_devices.isVisible())
        self.assertFalse(win.btn_export.isEnabled())

        dlg = SubtitlePreviewDialog("Sample Movie", "1\n00:01:04 --> 00:01:07\nاختبار عربي", "1\n00:01:04 --> 00:01:07\nEnglish test")
        dlg.show()
        app.processEvents()
        dlg.close()
        win.close()

    def test_06_probe_cache_and_ep1_two_minute_opening_cue(self) -> None:
        # Subtitle hint skips translator credits, pure SFX, and cues starting after 120s (2 minutes)
        en_sample = (
            "1\n00:00:01,000 --> 00:00:03,000\nSubtitles by OpenSubtitles.org\n\n"
            "2\n00:00:04,000 --> 00:00:05,000\n(BOYS CHATTERING)\n\n"
            "3\n00:00:16,000 --> 00:00:18,000\nSeventh-grader.\n\n"
            "4\n00:02:15,000 --> 00:02:18,000\nLate cue after two minutes should be ignored.\n"
        )
        ar_sample = "1\n00:00:01,000 --> 00:00:03,000\nترجمة || اختبار ||\n"
        hint = extract_subtitle_hint(en_sample, ar_sample, max_start_sec=120.0)
        self.assertIn("Seventh-grader", hint)
        self.assertNotIn("OpenSubtitles", hint)
        self.assertNotIn("CHATTERING", hint)
        self.assertNotIn("after two minutes", hint)

        # ProbeCache round-trip persistence by (serial, cid, size, ts_ms)
        with tempfile.TemporaryDirectory() as td:
            pc = ProbeCache(os.path.join(td, "test_cache.db"))
            entry = {
                "cid": 23188,
                "size": 1792204,
                "ts_ms": 1794657145882,
                "is_mpegts": True,
                "is_fmp4": False,
                "sps": "640020acc8501a81",
                "start_pts": 133200,
                "end_pts": 1026000,
                "first_cc": {256: 0, 257: 3},
                "last_cc": {256: 12, 257: 9},
            }
            pc.save_many("TESTSER01", [entry])
            loaded = pc.load_many("TESTSER01", [(23188, 1792204, 1794657145882), (99999, 100, 100)])
            self.assertIn(23188, loaded)
            self.assertNotIn(99999, loaded)
            self.assertEqual(loaded[23188]["sps"], "640020acc8501a81")
            self.assertEqual(loaded[23188]["first_cc"][256], 0)
            self.assertEqual(pc.load_many("TESTSER01", [(23188, 999, 1794657145882)]), {})

    def test_07_identical_duration_out_of_order_pairing_and_sorting(self) -> None:
        # 5 IDENTICAL 22m 50s (1370.0s) anime episodes downloaded completely out of order:
        # Ep 5 -> Ep 2 -> Ep 4 -> Ep 1 -> Ep 3.
        # Their ending-song dialogue last cues vary slightly (1305..1342s), which would scramble
        # duration-first matching, whereas Co-Creation Timestamp Pairing First must match 5/5!
        playlists = [
            {"m3u8_cid": 50, "ts_ms": 1_700_000_100_400, "mtime_sec": 1_700_000_100.4, "duration_sec": 1370.0, "extinfs": [10.0]},  # Ep 5
            {"m3u8_cid": 20, "ts_ms": 1_700_000_220_300, "mtime_sec": 1_700_000_220.3, "duration_sec": 1370.0, "extinfs": [10.0]},  # Ep 2
            {"m3u8_cid": 40, "ts_ms": 1_700_000_340_200, "mtime_sec": 1_700_000_340.2, "duration_sec": 1370.0, "extinfs": [10.0]},  # Ep 4
            {"m3u8_cid": 10, "ts_ms": 1_700_000_460_500, "mtime_sec": 1_700_000_460.5, "duration_sec": 1370.0, "extinfs": [10.0]},  # Ep 1
            {"m3u8_cid": 30, "ts_ms": 1_700_000_580_100, "mtime_sec": 1_700_000_580.1, "duration_sec": 1370.0, "extinfs": [10.0]},  # Ep 3
        ]
        sub_episodes = [
            {"movie_id": "500", "episode_id": "1001", "episode_num_int": 1001, "mtime_sec": 1_700_000_460.0, "last_cue_sec": 1340.0, "lmap": {}},
            {"movie_id": "500", "episode_id": "1002", "episode_num_int": 1002, "mtime_sec": 1_700_000_220.0, "last_cue_sec": 1315.0, "lmap": {}},
            {"movie_id": "500", "episode_id": "1003", "episode_num_int": 1003, "mtime_sec": 1_700_000_580.0, "last_cue_sec": 1332.0, "lmap": {}},
            {"movie_id": "500", "episode_id": "1004", "episode_num_int": 1004, "mtime_sec": 1_700_000_340.0, "last_cue_sec": 1308.0, "lmap": {}},
            {"movie_id": "500", "episode_id": "1005", "episode_num_int": 1005, "mtime_sec": 1_700_000_100.0, "last_cue_sec": 1326.0, "lmap": {}},
        ]
        matched = pair_playlists_to_subtitles(playlists, sub_episodes)
        self.assertEqual(matched[50]["episode_id"], "1005")
        self.assertEqual(matched[20]["episode_id"], "1002")
        self.assertEqual(matched[40]["episode_id"], "1004")
        self.assertEqual(matched[10]["episode_id"], "1001")
        self.assertEqual(matched[30]["episode_id"], "1003")

        # Sorting paired episodes strictly by ascending numeric episodeId restores exact 1, 2, 3, 4, 5 order
        ordered_ids = sorted([m["episode_id"] for m in matched.values()], key=lambda x: int(x))
        self.assertEqual(ordered_ids, ["1001", "1002", "1003", "1004", "1005"])

        # Enforce duration validity constraint: subtitle exceeding video_duration + 45s is rejected!
        bad_pair = pair_playlists_to_subtitles(
            [{"m3u8_cid": 99, "ts_ms": 1_700_000_100_000, "mtime_sec": 1_700_000_100.0, "duration_sec": 1370.0, "extinfs": [10.0]}],
            [{"movie_id": "500", "episode_id": "9999", "episode_num_int": 9999, "mtime_sec": 1_700_000_100.0, "last_cue_sec": 5800.0, "lmap": {}}],
        )
        self.assertEqual(bad_pair, {})

    def test_08_extinf_and_timestamp_bounded_same_sps_isolation(self) -> None:
        # Part A: 2 interleaved episodes with identical SPS, CC=0 reset, same segment count,
        # differing ONLY in #EXTINF duration profiles -> zero chunk bleeding!
        playlists = [
            {"m3u8_cid": 500, "ts_ms": 2_000_000, "mtime_sec": 2000.0, "extinfs": [10.0, 9.2, 10.8, 4.5], "duration_sec": 34.5, "is_encrypted": False},
            {"m3u8_cid": 600, "ts_ms": 2_001_000, "mtime_sec": 2001.0, "extinfs": [10.0, 10.6, 9.4, 7.2], "duration_sec": 37.2, "is_encrypted": False},
        ]
        def _p(sec: float) -> int:
            return int(round(sec * 90000))

        seg_probes = {
            501: {"cid": 501, "ts_ms": 2_001_500, "mtime_sec": 2001.5, "size": 500, "is_mpegts": True, "sps": "64001f", "start_pts": _p(1.0), "end_pts": _p(10.96), "first_cc": {256: 0}, "last_cc": {256: 12}},
            601: {"cid": 601, "ts_ms": 2_001_600, "mtime_sec": 2001.6, "size": 500, "is_mpegts": True, "sps": "64001f", "start_pts": _p(1.0), "end_pts": _p(10.96), "first_cc": {256: 0}, "last_cc": {256: 14}},
            502: {"cid": 502, "ts_ms": 2_002_000, "mtime_sec": 2002.0, "size": 500, "is_mpegts": True, "sps": "64001f", "start_pts": _p(11.0), "end_pts": _p(20.16), "first_cc": {256: 0}, "last_cc": {256: 8}},
            602: {"cid": 602, "ts_ms": 2_002_100, "mtime_sec": 2002.1, "size": 500, "is_mpegts": True, "sps": "64001f", "start_pts": _p(11.0), "end_pts": _p(21.56), "first_cc": {256: 0}, "last_cc": {256: 9}},
            503: {"cid": 503, "ts_ms": 2_002_500, "mtime_sec": 2002.5, "size": 500, "is_mpegts": True, "sps": "64001f", "start_pts": _p(20.2), "end_pts": _p(30.96), "first_cc": {256: 0}, "last_cc": {256: 7}},
            603: {"cid": 603, "ts_ms": 2_002_600, "mtime_sec": 2002.6, "size": 500, "is_mpegts": True, "sps": "64001f", "start_pts": _p(21.6), "end_pts": _p(30.96), "first_cc": {256: 0}, "last_cc": {256: 5}},
            504: {"cid": 504, "ts_ms": 2_003_000, "mtime_sec": 2003.0, "size": 220, "is_mpegts": True, "sps": "64001f", "start_pts": _p(31.0), "end_pts": _p(35.46), "first_cc": {256: 0}, "last_cc": {256: 3}},
            604: {"cid": 604, "ts_ms": 2_003_100, "mtime_sec": 2003.1, "size": 360, "is_mpegts": True, "sps": "64001f", "start_pts": _p(31.0), "end_pts": _p(38.16), "first_cc": {256: 0}, "last_cc": {256: 6}},
        }
        solved = separate_and_order_segments(playlists, seg_probes)
        self.assertEqual(solved[500][1:], [502, 503, 504])
        self.assertEqual(solved[600][1:], [602, 603, 604])

        # Part B: 2 IDENTICAL-duration, identical-SPS, CC=0 episodes downloaded 2 minutes apart ->
        # timestamp-bounded isolation keeps each episode's chunks strictly in its own window!
        pls_same = [
            {"m3u8_cid": 700, "ts_ms": 3_000_000, "mtime_sec": 3000.0, "extinfs": [10.0, 10.0, 5.0], "duration_sec": 25.0, "is_encrypted": False},
            {"m3u8_cid": 800, "ts_ms": 3_120_000, "mtime_sec": 3120.0, "extinfs": [10.0, 10.0, 5.0], "duration_sec": 25.0, "is_encrypted": False},
        ]
        probes_same = {
            701: {"cid": 701, "ts_ms": 3_001_000, "mtime_sec": 3001.0, "size": 500, "is_mpegts": True, "sps": "64001f", "start_pts": _p(1.0), "end_pts": _p(10.96), "first_cc": {256: 0}, "last_cc": {256: 5}},
            702: {"cid": 702, "ts_ms": 3_003_000, "mtime_sec": 3003.0, "size": 500, "is_mpegts": True, "sps": "64001f", "start_pts": _p(11.0), "end_pts": _p(20.96), "first_cc": {256: 0}, "last_cc": {256: 5}},
            703: {"cid": 703, "ts_ms": 3_005_000, "mtime_sec": 3005.0, "size": 250, "is_mpegts": True, "sps": "64001f", "start_pts": _p(21.0), "end_pts": _p(25.96), "first_cc": {256: 0}, "last_cc": {256: 5}},
            801: {"cid": 801, "ts_ms": 3_121_000, "mtime_sec": 3121.0, "size": 500, "is_mpegts": True, "sps": "64001f", "start_pts": _p(1.0), "end_pts": _p(10.96), "first_cc": {256: 0}, "last_cc": {256: 5}},
            802: {"cid": 802, "ts_ms": 3_123_000, "mtime_sec": 3123.0, "size": 500, "is_mpegts": True, "sps": "64001f", "start_pts": _p(11.0), "end_pts": _p(20.96), "first_cc": {256: 0}, "last_cc": {256: 5}},
            803: {"cid": 803, "ts_ms": 3_125_000, "mtime_sec": 3125.0, "size": 250, "is_mpegts": True, "sps": "64001f", "start_pts": _p(21.0), "end_pts": _p(25.96), "first_cc": {256: 0}, "last_cc": {256: 5}},
        }
        solved_same = separate_and_order_segments(pls_same, probes_same)
        self.assertEqual(solved_same[700], [701, 702, 703])
        self.assertEqual(solved_same[800], [801, 802, 803])

    def test_09_enhanced_audio_copy_audio_and_clean_arabic_srt(self) -> None:
        # Test WebVTT stripping, HTML tag removal, overlap repair, and Arabic U+202B embedding
        dirty_ar = (
            b"\xef\xbb\xbfWEBVTT\r\nKind: captions\r\n\r\n"
            b"00:00:01.000 --> 00:00:05.000 align:start\r\n"
            b"<i>\xd9\x85\xd8\xb1\xd8\xad\xd8\xa8\xd8\xa7 (HiTV)!</i>\r\n\r\n"
            b"00:00:03.500 --> 00:00:06.000\r\n"
            b"<b>\xd9\x83\xd9\x8a\xd9\x81 \xd8\xad\xd8\xa7\xd9\x84\xd9\x83\xd8\x9f</b>\r\n"
        )
        cleaned_ar = normalize_srt_bytes(dirty_ar, lang="ar")
        self.assertNotIn("WEBVTT", cleaned_ar)
        self.assertNotIn("<i>", cleaned_ar)
        self.assertNotIn("<b>", cleaned_ar)
        # First cue's overlapping end (00:00:05,000) must be clamped cleanly before 00:00:03,500
        self.assertIn("00:00:01,000 --> 00:00:03,490", cleaned_ar)
        # Arabic lines must begin with Unicode Right-to-Left Embedding (U+202B)
        self.assertIn("\u202Bمرحبا (HiTV)!", cleaned_ar)
        self.assertIn("\u202Bكيف حالك؟", cleaned_ar)

        tools = resolve_tool_paths(PROJECT_ROOT)
        if not tools.ffmpeg or not os.path.isfile(tools.ffmpeg) or not tools.ffprobe or not os.path.isfile(tools.ffprobe):
            self.skipTest("ffmpeg/ffprobe not available on test host")

        with tempfile.TemporaryDirectory() as td:
            shifted_ts = os.path.join(td, "shifted.ts")
            subprocess.run(
                [
                    tools.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc=duration=2.5:size=320x180:rate=24",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=2.5",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                    "-output_ts_offset", "15.0",
                    "-f", "mpegts", shifted_ts,
                ],
                check=True,
                creationflags=WIN_NO_WINDOW,
            )
            raw_stats = inspect_media_streams(tools.ffprobe, shifted_ts)
            self.assertGreater(float(raw_stats["start_time"]), 10.0)

            ar_srt = os.path.join(td, "sub.ar.srt")
            en_srt = os.path.join(td, "sub.en.srt")
            with open(ar_srt, "w", encoding="utf-8") as f:
                f.write(cleaned_ar)
            with open(en_srt, "w", encoding="utf-8") as f:
                f.write("1\n00:00:00,200 --> 00:00:02,000\nSynced English cue\n")

            for audio_mode in ("copy", "enhanced"):
                for ext in ("mkv", "mp4"):
                    out_media = os.path.join(td, f"synced_{audio_mode}.{ext}")
                    sidecars = remux_media_lossless(
                        ffmpeg_path=tools.ffmpeg,
                        ts_path=shifted_ts,
                        sub_paths={"ar": ar_srt, "en": en_srt},
                        out_path=out_media,
                        meta_title=f"Synced {audio_mode}",
                        container_ext=ext,
                        audio_mode=audio_mode,
                    )
                    verified = verify_exported_media(tools.ffprobe, out_media, expected_sub_count=0)
                    self.assertEqual(verified["video_streams"], 1)
                    self.assertEqual(verified["audio_streams"], 1)
                    self.assertEqual(verified["subtitle_streams"], 0)
                    self.assertLess(abs(float(verified["start_time"])), 0.25)
                    self.assertEqual(len(sidecars), 2)
                    self.assertTrue(os.path.isfile(os.path.join(td, f"synced_{audio_mode}.ar.srt")))
                    self.assertTrue(os.path.isfile(os.path.join(td, f"synced_{audio_mode}.en.srt")))

                    with self.assertRaises(RuntimeError):
                        verify_exported_media(tools.ffprobe, out_media, expected_sub_count=1)

    def test_10_sanitized_diagnostics_bundle(self) -> None:
        import zipfile

        dirty_logs = (
            "[12:00:01] Connected serial ABCD987654 at C:\\Users\\AliceSmith\\Desktop\\test\n"
            "[12:00:02] Contact: alice@example.com from 192.168.1.45\n"
            "[12:00:03] URL: https://cdn.example/video.m3u8?hdnts=exp=123~hmac=deadbeef\n"
            "[12:00:04] Root: /mnt/media_rw/3F2A-9B1C/Android/data/com.hitv.savita/files/Download\n"
        )
        m3u8_dirty = (
            "#EXTM3U\n"
            "#EXT-X-VERSION:3\n"
            '#EXT-X-KEY:METHOD=AES-128,URI="https://secret.cdn/key?token=xyz",IV=0x1234\n'
            "#EXTINF:10.000,\n"
            "https://cdn.example/private/seg1.ts?hdntl=secret\n"
            "#EXT-X-ENDLIST\n"
        )
        anon_m = anonymize_m3u8(m3u8_dirty)
        self.assertIn("#EXTINF:10.000,", anon_m)
        self.assertIn("segment_0001.ts", anon_m)
        self.assertNotIn("secret.cdn", anon_m)
        self.assertNotIn("hdntl=secret", anon_m)

        with tempfile.TemporaryDirectory() as td:
            zpath = os.path.join(td, "diag.zip")
            dev = DeviceInfo("ABCD987654", "GenericDevice", "15", 35, False, [])
            export_diagnostics_zip(zpath, dirty_logs, adb=None, device=dev)
            self.assertTrue(os.path.isfile(zpath))
            with zipfile.ZipFile(zpath, "r") as zf:
                names = zf.namelist()
                self.assertIn("system_info.json", names)
                self.assertIn("app_logs.txt", names)
                sys_txt = zf.read("system_info.json").decode("utf-8")
                log_txt = zf.read("app_logs.txt").decode("utf-8")
                for secret in ("ABCD987654", "AliceSmith", "alice@example.com", "192.168.1.45", "deadbeef", "3F2A-9B1C"):
                    self.assertNotIn(secret, sys_txt)
                    self.assertNotIn(secret, log_txt)

    def test_11_fetch_real_titles_xml_parser_matcher_and_cache(self) -> None:
        sample_xml = """<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
        <hierarchy rotation="0">
          <node class="android.widget.FrameLayout" text="">
            <node class="android.widget.TextView" text="Downloads" bounds="[20,40][300,100]" />
            <node class="android.widget.TextView" text="Edit" bounds="[900,40][1050,100]" />
            <node class="androidx.recyclerview.widget.RecyclerView" text="">
              <node class="android.view.ViewGroup" text="" bounds="[0,120][1080,320]">
                <node class="android.widget.TextView" text="Attack on Titan Season 2" bounds="[220,140][900,200]" />
                <node class="android.widget.TextView" text="12 Episodes" bounds="[220,210][450,260]" />
                <node class="android.widget.TextView" text="2.40 GB" bounds="[500,210][700,260]" />
              </node>
              <node class="android.view.ViewGroup" text="" bounds="[0,340][1080,540]">
                <node class="android.widget.TextView" text="Spirited Away" bounds="[220,360][900,420]" />
                <node class="android.widget.TextView" text="1.20 GB" bounds="[220,430][450,480]" />
              </node>
            </node>
          </node>
        </hierarchy>
        """
        items = parse_hitv_ui_xml(sample_xml)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["title"], "Attack on Titan Season 2")
        self.assertEqual(items[0]["episode_count"], 12)
        self.assertEqual(items[1]["title"], "Spirited Away")
        self.assertEqual(items[1]["episode_count"], 0)

        grp_series = MediaGroup(
            movie_id="88001",
            title="Series #88001",
            raw_title="Series #88001",
            is_series=True,
            is_nonroot_heuristic=True,
            episodes=[
                EpisodeItem(str(i), "88001", i, None, f"ID {i}", 1370.0, 210_000_000, "Fast", 137, 137)
                for i in range(12)
            ],
        )
        grp_movie = MediaGroup(
            movie_id="88002",
            title="Movie #88002",
            raw_title="Movie #88002",
            is_series=False,
            is_nonroot_heuristic=True,
            episodes=[
                EpisodeItem("900", "88002", 0, None, "ID 900", 7500.0, 1_250_000_000, "Ready", 750, 750)
            ],
        )
        matched = match_screen_titles_to_groups(items, [grp_series, grp_movie])
        self.assertEqual(matched.get("88001"), "Attack on Titan Season 2")
        self.assertEqual(matched.get("88002"), "Spirited Away")

        with tempfile.TemporaryDirectory() as td:
            pc = ProbeCache(os.path.join(td, "titles.db"))
            pc.save_titles("DEV01", matched)
            loaded = pc.load_titles("DEV01")
            self.assertEqual(loaded["88001"], "Attack on Titan Season 2")
            self.assertEqual(loaded["88002"], "Spirited Away")

    def test_12_bilingual_arabic_rtl_ui_tooltips_and_open_exported(self) -> None:
        # Every translation key must have both non-empty English and Arabic strings
        for key, langs in STRINGS.items():
            self.assertTrue(langs.get("en", "").strip(), f"Missing EN string for {key}")
            self.assertTrue(langs.get("ar", "").strip(), f"Missing AR string for {key}")

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QApplication
        from app_gui import MainWindow

        app = QApplication.instance() or QApplication([])
        tools = resolve_tool_paths(PROJECT_ROOT)
        win = MainWindow(tools=tools, default_output_dir=r"D:\HiTV_Exports", enable_device_monitor=False, initial_lang="en")
        win.show()
        app.processEvents()

        # Verify LTR + English tooltips on minimal top bar
        self.assertEqual(win.layoutDirection(), Qt.LeftToRight)
        for widget in (win.btn_scan, win.edit_output, win.btn_browse, win.btn_settings, win.btn_fetch_titles):
            self.assertTrue(bool(widget.toolTip().strip()))

        # Populate a movie + series with per-episode opening snippet
        dev = DeviceInfo("DEV99", "GenericPhone", "15", 35, False, ["/sdcard/Download"])
        mv = MediaGroup(
            movie_id="701", title="Movie #701", raw_title="Movie #701", is_series=False,
            is_nonroot_heuristic=True,
            episodes=[EpisodeItem("9001", "701", 0, None, "ID 9001", 5400.0, 900_000_000, "Ready", 540, 540)],
        )
        sr = MediaGroup(
            movie_id="702", title="Series #702", raw_title="Series #702", is_series=True,
            is_nonroot_heuristic=True,
            episodes=[
                EpisodeItem("9101", "702", 0, None, "ID 9101", 1370.0, 200_000_000, "Ready", 137, 137, opening_snippet="First real story line"),
                EpisodeItem("9102", "702", 1, None, "ID 9102", 1370.0, 200_000_000, "Partial", 137, 12, opening_snippet="Second episode line"),
            ],
        )
        win.populate_library(dev, [mv, sr])
        app.processEvents()

        # Verify episode 1 snippet renders on row & in-progress episode is hidden until toggled
        s_card = win.cards["702"]
        s_card.toggle_expanded()
        app.processEvents()
        self.assertIn("First real story line", s_card._ep_rows[0][3].text())
        self.assertFalse(s_card._ep_rows[1][0].isVisible())
        win.chk_show_incomplete.setChecked(True)
        app.processEvents()
        self.assertTrue(s_card._ep_rows[1][0].isVisible())

        # Switch to Arabic (RTL) dynamically without persisting test state
        win.apply_language("ar", persist=False)
        app.processEvents()
        self.assertEqual(win.layoutDirection(), Qt.RightToLeft)
        self.assertEqual(win.btn_scan.text(), tr("btn_scan", "ar"))
        self.assertEqual(win.btn_settings.text(), tr("btn_settings", "ar"))
        self.assertEqual(win.btn_browse.text(), tr("btn_browse", "ar"))
        self.assertNotIn("...", win.btn_browse.text())
        self.assertEqual(win.btn_fetch_titles.text(), tr("btn_fetch_titles", "ar"))
        self.assertEqual(win.cards["702"].btn_identify.text(), tr("btn_identify_season", "ar"))
        self.assertEqual(win.cards["701"].btn_movie_sub.text(), tr("btn_add_sub", "ar"))
        # Verify clear Downloading status text in Arabic
        self.assertIn("قيد التحميل", s_card._ep_rows[1][5].text())

        # Verify disconnected bottom bar is fully translated in Arabic
        win.set_disconnected_state(clear_library=True)
        app.processEvents()
        self.assertEqual(win.lbl_progress_status.text(), tr("stats_disconnected", "ar"))

        # Simulate export completion -> instant Open Exported Folder revealed!
        win.populate_library(dev, [mv])
        win._on_episode_exported("9001", True, r"D:\HiTV_Exports\Movie #701\Movie #701.mkv")
        win._on_export_finished(1, 1, False)
        app.processEvents()
        self.assertTrue(win.btn_open_exported.isVisible())
        self.assertEqual(win.btn_open_exported.text(), tr("btn_open_exported_folder", "ar"))
        self.assertTrue(win.cards["701"].btn_movie_open.isVisible())
        win.close()

    def test_13_strict_type_screen_title_matching_never_crosses_series_and_movie(self) -> None:
        # Series on screen (13 episodes, 1.20 GB) MUST NEVER match a single-file Movie of identical 1.20 GB size!
        series_on_screen = [{"title": "Futurama Season 1", "episode_count": 13, "size_bytes": 1_200_000_000}]
        local_movie = MediaGroup(
            movie_id="9001", title="Movie #9001", raw_title="Movie #9001", is_series=False,
            is_nonroot_heuristic=True,
            episodes=[EpisodeItem("1", "9001", 0, None, "ID 1", 5900.0, 1_200_000_000, "Ready", 590, 590)],
        )
        self.assertEqual(match_screen_titles_to_groups(series_on_screen, [local_movie]), {})

        # Single Movie on screen (1 episode, 1.20 GB) MUST NEVER match a multi-episode Series of identical 1.20 GB size!
        movie_on_screen = [{"title": "Inception", "episode_count": 1, "size_bytes": 1_200_000_000}]
        local_series = MediaGroup(
            movie_id="9002", title="Series #9002", raw_title="Series #9002", is_series=True,
            is_nonroot_heuristic=True,
            episodes=[
                EpisodeItem(str(i), "9002", i, None, f"ID {i}", 1370.0, 200_000_000, "Ready", 137, 137)
                for i in range(6)
            ],
        )
        self.assertEqual(match_screen_titles_to_groups(movie_on_screen, [local_series]), {})

    def test_14_op_ed_skipping_and_post_op_opening_cue(self) -> None:
        ep1_srt = (
            "1\n00:00:10,000 --> 00:00:18,000\n♪ Fly away into the shining sky ♪\n\n"
            "2\n00:00:20,000 --> 00:00:28,000\nWe will never give up on our dream\n\n"
            "3\n00:01:40,000 --> 00:01:45,000\nChapter 1: The Forgotten Kingdom\n\n"
            "4\n00:01:47,000 --> 00:01:52,000\nCaptain, the radar detected an unknown ship!\n\n"
            "5\n00:21:20,000 --> 00:21:30,000\nGoodbye until tomorrow morning star\n"
        )
        ep2_srt = (
            "1\n00:00:10,000 --> 00:00:18,000\n♪ Fly away into the shining sky ♪\n\n"
            "2\n00:00:20,000 --> 00:00:28,000\nWe will never give up on our dream\n\n"
            "3\n00:01:42,000 --> 00:01:47,000\nChapter 2: Crossing the Storm\n\n"
            "4\n00:21:22,000 --> 00:21:32,000\nGoodbye until tomorrow morning star\n"
        )
        ep3_srt = (
            "1\n00:00:10,000 --> 00:00:18,000\n♪ Fly away into the shining sky ♪\n\n"
            "2\n00:00:20,000 --> 00:00:28,000\nWe will never give up on our dream\n\n"
            "3\n00:01:41,000 --> 00:01:46,000\nChapter 3: Return to Harbor\n\n"
            "4\n00:21:25,000 --> 00:21:35,000\nGoodbye until tomorrow morning star\n"
        )
        cues_list = [parse_srt_cues(s) for s in (ep1_srt, ep2_srt, ep3_srt)]
        op_lines, ed_lines = detect_op_ed_lines(cues_list, [1370.0, 1370.0, 1370.0])
        self.assertIn("we will never give up on our dream", op_lines)
        self.assertIn("goodbye until tomorrow morning star", ed_lines)

        hint = extract_subtitle_hint(ep1_srt, "", max_start_sec=270.0, op_lines=op_lines)
        self.assertIn("Chapter 1: The Forgotten Kingdom", hint)
        self.assertNotIn("Fly away", hint)
        self.assertNotIn("never give up", hint)

        stripped = strip_op_ed_cues(cues_list[0], op_lines=op_lines, ed_lines=ed_lines, duration_sec=1370.0)
        stripped_txt = " ".join(t for _s, _e, t in stripped)
        self.assertIn("unknown ship", stripped_txt)
        self.assertNotIn("never give up", stripped_txt)
        self.assertNotIn("tomorrow morning star", stripped_txt)

    def test_15_ffsubsync_cmd_and_external_srt_ass_embedding(self) -> None:
        tools = resolve_tool_paths(PROJECT_ROOT)
        cmd = build_ffsubsync_cmd("video.ts", "in.srt", "out.srt", ffmpeg_path=tools.ffmpeg, ffsubsync_bin="ffsubsync.exe")
        self.assertEqual(cmd[0], "ffsubsync.exe")
        self.assertIn("-i", cmd)
        self.assertIn("in.srt", cmd)
        self.assertIn("-o", cmd)
        self.assertIn("out.srt", cmd)
        self.assertTrue(is_ffsubsync_available())

        if not tools.ffmpeg or not os.path.isfile(tools.ffmpeg) or not tools.ffprobe or not os.path.isfile(tools.ffprobe):
            self.skipTest("ffmpeg/ffprobe not available on test host")

        with tempfile.TemporaryDirectory() as td:
            sample_ts = os.path.join(td, "clip.ts")
            subprocess.run(
                [
                    tools.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc=duration=2.0:size=320x180:rate=24",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=2.0",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                    "-f", "mpegts", sample_ts,
                ],
                check=True,
                creationflags=WIN_NO_WINDOW,
            )
            ar_srt = os.path.join(td, "ar.srt")
            with open(ar_srt, "w", encoding="utf-8") as f:
                f.write("1\n00:00:00,200 --> 00:00:01,500\n\u202Bترجمة عربية\u202C\n")

            ext_ass = os.path.join(td, "custom.ass")
            with open(ext_ass, "w", encoding="utf-8") as f:
                f.write(
                    "[Script Info]\nScriptType: v4.00+\nPlayResX: 640\nPlayResY: 360\n\n"
                    "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
                    "Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,0,2,10,10,10,1\n\n"
                    "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
                    "Dialogue: 0,0:00:00.20,0:00:01.60,Default,,0,0,0,,External ASS subtitle line\n"
                )

            out_mkv = os.path.join(td, "with_ext_ass.mkv")
            sidecars = remux_media_lossless(
                ffmpeg_path=tools.ffmpeg,
                ts_path=sample_ts,
                sub_paths={"ar": ar_srt, "ext": ext_ass},
                out_path=out_mkv,
                meta_title="External ASS Test",
                container_ext="mkv",
                audio_mode="copy",
            )
            stats = verify_exported_media(tools.ffprobe, out_mkv, expected_sub_count=0)
            self.assertEqual(stats["video_streams"], 1)
            self.assertEqual(stats["subtitle_streams"], 0)
            self.assertEqual(len(sidecars), 2)
            self.assertTrue(os.path.isfile(os.path.join(td, "with_ext_ass.ar.srt")))
            self.assertTrue(os.path.isfile(os.path.join(td, "with_ext_ass.ext.ass")))

    def test_16_tvmaze_three_zone_season_identification(self) -> None:
        mock_tvmaze = (
            "Galactic Couriers",
            {
                1: [
                    {"season": 1, "number": 1, "title": "Space Pilot", "summary": "A courier wakes up in the future city.", "runtime": 22},
                    {"season": 1, "number": 2, "title": "Moon Crater", "summary": "The crew delivers crates to a lunar amusement park.", "runtime": 22},
                    {"season": 1, "number": 3, "title": "Robot Apartment", "summary": "Finding a tiny closet apartment for a bending robot.", "runtime": 22},
                ],
                2: [
                    {"season": 2, "number": 1, "title": "Volcano Express", "summary": "Emergency magma cooling expedition on a molten volcano planet.", "runtime": 22},
                    {"season": 2, "number": 2, "title": "Clockwork Pirates", "summary": "Time-traveling clockwork pirates raid the orbital museum vault.", "runtime": 22},
                    {"season": 2, "number": 3, "title": "Penguin Sanctuary", "summary": "Rescuing arctic penguins after an oil tanker spill on Pluto.", "runtime": 22},
                ],
            },
        )
        # 3 episodes with shared OP & ED plus 3-zone story dialogue matching Season 2!
        op_ed = (
            "1\n00:00:15,000 --> 00:00:25,000\nGalactic Couriers flying through space theme\n\n"
            "9\n00:21:30,000 --> 00:21:45,000\nCredits rolling over the stars ending song\n\n"
        )
        sub_data = [
            {
                "episode_id": "201", "duration_sec": 1320.0,
                "srt_text": op_ed
                + "2\n00:02:10,000 --> 00:02:20,000\nPrepare the magma cooling shields for the volcano landing.\n\n"
                + "3\n00:10:30,000 --> 00:10:40,000\nThe molten lava river is rising across the expedition base!\n\n"
                + "4\n00:17:40,000 --> 00:17:50,000\nEmergency cooling succeeded, the volcano is stable.\n",
            },
            {
                "episode_id": "202", "duration_sec": 1320.0,
                "srt_text": op_ed
                + "2\n00:02:15,000 --> 00:02:25,000\nClockwork pirates just breached the orbital museum!\n\n"
                + "3\n00:11:00,000 --> 00:11:10,000\nLock the museum vault before they escape through time.\n\n"
                + "4\n00:18:00,000 --> 00:18:10,000\nWe recovered the ancient artifacts from the pirates.\n",
            },
            {
                "episode_id": "203", "duration_sec": 1320.0,
                "srt_text": op_ed
                + "2\n00:02:20,000 --> 00:02:30,000\nAn oil tanker spill is threatening the penguin sanctuary on Pluto!\n\n"
                + "3\n00:10:45,000 --> 00:10:55,000\nGather every arctic penguin before the ice melts.\n\n"
                + "4\n00:17:50,000 --> 00:18:00,000\nThe Pluto penguins are safe again.\n",
            },
        ]
        res = identify_season_from_subtitles("Galactic Couriers", sub_data, tvmaze_data=mock_tvmaze)
        self.assertEqual(res["show_name"], "Galactic Couriers")
        self.assertEqual(res["season_number"], 2)
        self.assertGreaterEqual(res["op_lines_skipped"], 1)
        self.assertGreaterEqual(res["ed_lines_skipped"], 1)
        self.assertEqual(res["episodes"]["201"]["title"], "Volcano Express")
        self.assertEqual(res["episodes"]["202"]["title"], "Clockwork Pirates")
        self.assertEqual(res["episodes"]["203"]["title"], "Penguin Sanctuary")

        # Verify build_output_path formats official S02Exx - Episode Title cleanly
        grp = MediaGroup(
            movie_id="555", title="Galactic Couriers", raw_title="Series #555",
            is_series=True, season_number=2, use_start_ep_override=False,
            episodes=[
                EpisodeItem("201", "555", 0, 1, "ID 201", 1320.0, 200_000_000, "Ready", 132, 132, official_title="Volcano Express")
            ],
        )
        out_p, meta_t = build_output_path(r"D:\HiTV_Exports", grp, grp.episodes[0], "mkv")
        self.assertTrue(out_p.endswith(r"Galactic Couriers - Season 02\Galactic Couriers - S02E01 - Volcano Express.mkv"))
        self.assertEqual(meta_t, "Galactic Couriers - S02E01 - Volcano Express")

    def test_17_windows_explorer_normpath_reveal(self) -> None:
        from app_gui import build_explorer_reveal_args

        self.assertEqual(tr("btn_add_sub", "ar"), "إضافة ترجمة")
        norm, argv = build_explorer_reveal_args("D:/HiTV_Exports/Show - Season 02/Show - S02E01.mkv")
        if sys.platform == "win32":
            self.assertNotIn("/", norm)
            self.assertEqual(norm, r"D:\HiTV_Exports\Show - Season 02\Show - S02E01.mkv")
            self.assertEqual(argv, ["explorer.exe", "/select,", r"D:\HiTV_Exports\Show - Season 02\Show - S02E01.mkv"])

    def test_18_settings_dialog_and_qsettings_persistence(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        from app_gui import SettingsDialog

        app = QApplication.instance() or QApplication([])
        save_app_settings("ar", "mp4", "copy", True, org="HiTVExporterTestOrg", app="HiTVExporterTestApp")
        loaded = load_app_settings(org="HiTVExporterTestOrg", app="HiTVExporterTestApp")
        self.assertEqual(loaded["ui_language"], "ar")
        self.assertEqual(loaded["container_ext"], "mp4")
        self.assertEqual(loaded["audio_mode"], "copy")
        self.assertTrue(loaded["auto_sync_subs"])

        dlg = SettingsDialog(
            lang="ar",
            container_ext="mp4",
            audio_mode="copy",
            auto_sync_subs=True,
            ffsubsync_ok=True,
            tools=resolve_tool_paths(PROJECT_ROOT),
            diagnostics_cb=lambda: None,
        )
        vals = dlg.values()
        self.assertEqual(vals["ui_language"], "ar")
        self.assertEqual(vals["container_ext"], "mp4")
        self.assertEqual(vals["audio_mode"], "copy")
        self.assertTrue(vals["auto_sync_subs"])
        dlg.close()

    def test_19_xml_bounding_box_series_movie_and_detail_screen(self) -> None:
        # Part A: Outer HiTV Downloads list with sibling TextViews & NO episode-count badge on Series card
        outer_xml = """<?xml version='1.0' encoding='UTF-8' ?>
        <hierarchy rotation="0">
          <node class="android.widget.FrameLayout" bounds="[0,0][1080,2400]">
            <node class="android.widget.TextView" text="12:45" bounds="[20,10][120,60]" />
            <node class="android.widget.TextView" text="التنزيلات" bounds="[40,110][300,170]" />
            <node class="android.widget.TextView" text="Urusei Yatsura" bounds="[280,240][920,300]" />
            <node class="android.widget.TextView" text="4.60 GB" bounds="[280,310][500,360]" />
            <node class="android.widget.TextView" text="Spirited Away" bounds="[280,540][920,600]" />
            <node class="android.widget.TextView" text="1.20 GB" bounds="[280,610][500,660]" />
          </node>
        </hierarchy>
        """
        parsed_outer = parse_hitv_ui_xml(outer_xml)
        self.assertEqual(len(parsed_outer), 2)
        self.assertEqual(parsed_outer[0]["title"], "Urusei Yatsura")
        self.assertEqual(parsed_outer[1]["title"], "Spirited Away")

        grp_series = MediaGroup(
            movie_id="26160", title="Series #26160", raw_title="Series #26160", is_series=True,
            is_nonroot_heuristic=True,
            episodes=[
                EpisodeItem(str(i), "26160", i, None, f"ID {i}", 1370.0, 210_000_000, "Fast", 137, 137)
                for i in range(23)  # ~4.83 GB (~4.50 GiB)
            ],
        )
        grp_movie = MediaGroup(
            movie_id="25782", title="Movie #25782", raw_title="Movie #25782", is_series=False,
            is_nonroot_heuristic=True,
            episodes=[EpisodeItem("1", "25782", 0, None, "ID 1", 7200.0, 1_260_000_000, "Ready", 720, 720)],
        )
        matched = match_screen_titles_to_groups(parsed_outer, [grp_series, grp_movie])
        self.assertEqual(matched.get("26160"), "Urusei Yatsura")
        self.assertEqual(matched.get("25782"), "Spirited Away")

        # Part B: Open Series Detail Screen (Arabic episode rows like 'الحلقة رقم 12', 'الحلقة رقم 13')
        detail_xml = """<?xml version='1.0' encoding='UTF-8' ?>
        <hierarchy rotation="0">
          <node class="android.widget.FrameLayout" bounds="[0,0][1080,2400]">
            <node class="android.widget.TextView" text="Urusei Yatsura Season 2" bounds="[120,120][900,190]" />
            <node class="android.widget.TextView" text="الحلقة رقم 12" bounds="[260,300][700,360]" />
            <node class="android.widget.TextView" text="205 MB" bounds="[260,370][460,420]" />
            <node class="android.widget.TextView" text="الحلقة رقم 13" bounds="[260,550][700,610]" />
            <node class="android.widget.TextView" text="210 MB" bounds="[260,620][460,670]" />
          </node>
        </hierarchy>
        """
        parsed_detail = parse_hitv_ui_xml(detail_xml)
        self.assertEqual(len(parsed_detail), 1)
        self.assertTrue(parsed_detail[0]["is_series_detail"])
        self.assertEqual(parsed_detail[0]["title"], "Urusei Yatsura Season 2")
        detail_match = match_screen_titles_to_groups(parsed_detail, [grp_series, grp_movie])
        # Must match the Series, NEVER the Movie!
        self.assertEqual(detail_match.get("26160"), "Urusei Yatsura Season 2")
        self.assertNotIn("25782", detail_match)

    def test_20_bilingual_jikan_tvmaze_identifier_and_season_badge_cache(self) -> None:
        mock_jikan = (
            "Urusei Yatsura",
            {
                1: [
                    {"season": 1, "number": 1, "title": "Young Love on the Run", "summary": "Ataru plays tag with Lum the oni alien.", "runtime": 24},
                    {"season": 1, "number": 2, "title": "Town Trap", "summary": "Ten arrives in Tomobiki.", "runtime": 24},
                ],
                2: [
                    {"season": 2, "number": 1, "title": "Bubblegum Fantasy", "summary": "Ran brings magical bubblegum to school.", "runtime": 24},
                    {"season": 2, "number": 2, "title": "Electric Jungle", "summary": "An electric jungle grows inside the classroom.", "runtime": 24},
                ],
            },
        )
        sub_data = [
            {"episode_id": "1", "duration_sec": 1370.0, "srt_text": "1\n00:02:10,000 --> 00:02:20,000\nMagical bubblegum fantasy at school!\n"},
            {"episode_id": "2", "duration_sec": 1370.0, "srt_text": "1\n00:02:10,000 --> 00:02:20,000\nAn electric jungle took over the classroom!\n"},
        ]
        res = identify_season_from_subtitles("اوروسي", sub_data, jikan_data=mock_jikan)
        self.assertEqual(res["show_name"], "Urusei Yatsura")
        self.assertEqual(res["season_number"], 2)
        self.assertEqual(res["source"], "Jikan")

        # Verify ProbeCache persists both title AND season_number
        with tempfile.TemporaryDirectory() as td:
            pc = ProbeCache(os.path.join(td, "season_cache.db"))
            pc.save_titles("DEV01", {"26160": "Urusei Yatsura"}, seasons={"26160": 2})
            meta = pc.load_title_metadata("DEV01")
            self.assertEqual(meta["26160"]["title"], "Urusei Yatsura")
            self.assertEqual(meta["26160"]["season_number"], 2)

        # Verify Season X / الموسم X badge renders on Series card
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        from app_gui import MediaCardWidget
        app = QApplication.instance() or QApplication([])
        grp = MediaGroup(
            movie_id="26160", title="Series #26160", raw_title="Series #26160", is_series=True,
            episodes=[
                EpisodeItem("1", "26160", 0, None, "ID 1", 1370.0, 200_000_000, "Ready", 137, 137),
                EpisodeItem("2", "26160", 1, None, "ID 2", 1370.0, 200_000_000, "Ready", 137, 137),
            ],
        )
        card = MediaCardWidget(grp, lang="en")
        card.show()
        card.apply_season_identification(res)
        app.processEvents()
        self.assertTrue(card.pill_season.isVisible())
        self.assertEqual(card.pill_season.text(), "Season 2")
        card.apply_language("ar")
        self.assertEqual(card.pill_season.text(), "الموسم 2")
        card.close()

    def test_21_dynamic_hitv_package_and_activity_resolver(self) -> None:
        from adb_client import parse_resolved_activity

        out_android14 = (
            "priority=0 preferredOrder=0 match=0x108000 specificIndex=-1 isDefault=true\n"
            "com.hitv.drama/.ui.splash.SplashActivity\n"
        )
        self.assertEqual(
            parse_resolved_activity(out_android14, "com.hitv.drama"),
            "com.hitv.drama/.ui.splash.SplashActivity",
        )
        self.assertIsNone(parse_resolved_activity("No activity found\n", "com.hitv.drama"))

        dev = DeviceInfo("S1", "Phone", "15", 35, False, ["/sdcard/Android/data/com.hitv.drama/files/Download"], hitv_pkg="com.hitv.drama")
        self.assertEqual(dev.hitv_pkg, "com.hitv.drama")

    def test_22_auto_namer_proper_nouns_and_settings_toggle(self) -> None:
        from auto_namer import auto_identify_group, extract_proper_noun_candidates
        from app_gui import SettingsDialog
        from PySide6.QtWidgets import QApplication

        # Recurring OP lyrics mention 'Shining' & 'Dreamer' at sentence/mid-sentence,
        # which MUST be skipped by OP/ED filter while story character names ('Greg', 'Rodrick', 'Rowley') win!
        ep1 = (
            "1\n00:00:12,000 --> 00:00:22,000\nSing along with Shining Dreamer tonight\n\n"
            "2\n00:02:10,000 --> 00:02:16,000\nListen to me, Greg, because Rodrick hid your diary!\n\n"
            "3\n00:05:20,000 --> 00:05:26,000\nDid you tell Rowley what Rodrick did to Greg?\n"
        )
        ep2 = (
            "1\n00:00:12,000 --> 00:00:22,000\nSing along with Shining Dreamer tonight\n\n"
            "2\n00:02:30,000 --> 00:02:36,000\nCome on, Rowley, help Greg find Rodrick before dinner!\n"
        )
        nouns = extract_proper_noun_candidates([ep1, ep2], [1370.0, 1370.0], top_k=5)
        self.assertIn("Greg", nouns)
        self.assertIn("Rodrick", nouns)
        self.assertIn("Rowley", nouns)
        self.assertNotIn("Shining", nouns)
        self.assertNotIn("Dreamer", nouns)

        grp_mv = MediaGroup(
            movie_id="77001", title="Movie #77001", raw_title="Movie #77001", is_series=False,
            episodes=[EpisodeItem("1", "77001", 0, None, "ID 1", 5900.0, 900_000_000, "Ready", 590, 590)],
        )
        res_mv = auto_identify_group(
            grp_mv,
            [{"episode_id": "1", "duration_sec": 5900.0, "srt_text": ep1 + "\n" + ep2}],
            candidate_finder_fn=lambda ns, is_s: ["Diary of a Wimpy Kid: Rodrick Rules"] if "Rodrick" in ns and not is_s else [],
        )
        self.assertIsNotNone(res_mv)
        self.assertEqual(res_mv["show_name"], "Diary of a Wimpy Kid: Rodrick Rules")

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        _app = QApplication.instance() or QApplication([])
        dlg = SettingsDialog(
            lang="ar",
            container_ext="mkv",
            audio_mode="enhanced",
            auto_sync_subs=False,
            ffsubsync_ok=True,
            tools=resolve_tool_paths(PROJECT_ROOT),
            diagnostics_cb=lambda: None,
        )
        self.assertTrue(dlg.chk_auto_identify.isChecked())
        self.assertEqual(
            dlg.chk_auto_identify.text(),
            "التعرف التلقائي على أسماء الأفلام والمسلسلات من الترجمة (بدون روت)",
        )
        dlg.close()

    def test_23_frozen_paths_and_inproc_ffsubsync(self) -> None:
        from exporter import run_ffsubsync
        from paths import resolve_runtime_data_dir, resolve_tool_paths as resolve_paths_core

        with tempfile.TemporaryDirectory() as td:
            fake_exe_dir = os.path.join(td, "dist_app")
            fake_exe_path = os.path.join(fake_exe_dir, "HiTV_Exporter.exe")
            fake_meipass = os.path.join(td, "meipass_bundle")
            os.makedirs(os.path.join(fake_meipass, "tools"), exist_ok=True)
            for bname in ("adb.exe", "ffmpeg.exe", "ffprobe.exe"):
                with open(os.path.join(fake_meipass, "tools", bname), "wb") as fh:
                    fh.write(b"MZ")

            data_dir = resolve_runtime_data_dir(frozen=True, exe_path=fake_exe_path, ensure_exists=True)
            self.assertEqual(data_dir, os.path.join(fake_exe_dir, "data"))
            self.assertTrue(os.path.isdir(data_dir))

            f_tools = resolve_paths_core(app_dir=fake_exe_dir, frozen=True, meipass_dir=fake_meipass, exe_path=fake_exe_path)
            self.assertEqual(f_tools.adb, os.path.join(fake_meipass, "tools", "adb.exe"))
            self.assertEqual(f_tools.ffmpeg, os.path.join(fake_meipass, "tools", "ffmpeg.exe"))
            self.assertEqual(f_tools.ffprobe, os.path.join(fake_meipass, "tools", "ffprobe.exe"))

            # Verify in-process Python API ffsubsync works without spawning sys.executable
            real_tools = resolve_tool_paths(PROJECT_ROOT)
            if real_tools.ffmpeg and os.path.isfile(real_tools.ffmpeg):
                sample_ts = os.path.join(td, "speech.ts")
                subprocess.run(
                    [
                        real_tools.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", "testsrc=duration=5.0:size=320x180:rate=24",
                        "-f", "lavfi", "-i", "sine=frequency=440:duration=5.0",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                        "-f", "mpegts", sample_ts,
                    ],
                    check=True,
                    creationflags=WIN_NO_WINDOW,
                )
                sub_in = os.path.join(td, "in.srt")
                sub_out = os.path.join(td, "out.srt")
                with open(sub_in, "w", encoding="utf-8") as fh:
                    fh.write("1\n00:00:02,000 --> 00:00:04,200\nHello test dialogue line\n")
                ok, msg = run_ffsubsync(sample_ts, sub_in, sub_out, ffmpeg_path=real_tools.ffmpeg)
                self.assertTrue(ok, f"In-process ffsubsync failed: {msg}")
                self.assertTrue(os.path.isfile(sub_out))

    def test_24_twelve_episode_batch_export_cross_device_and_av_pts(self) -> None:
        import re
        from exporter import export_episode
        from nonroot_scanner import NonRootScanner

        # 1. Verify fresh Settings default to Original Copy ('copy') and Auto-Sync OFF (False)
        fresh_prefs = load_app_settings(org="HiTVFreshDefaultsTestOrg", app="HiTVFreshDefaultsTestApp")
        self.assertEqual(fresh_prefs["audio_mode"], "copy")
        self.assertFalse(fresh_prefs["auto_sync_subs"])

        tools = resolve_tool_paths(PROJECT_ROOT)
        if not tools.ffmpeg or not os.path.isfile(tools.ffmpeg) or not tools.ffprobe or not os.path.isfile(tools.ffprobe):
            self.skipTest("ffmpeg/ffprobe not available on test host")

        with tempfile.TemporaryDirectory() as td:
            # 2. Verify strict per-(device_serial, downloads_root) ProbeCache + title_cache isolation
            # AND verify m3u8_cid == 0 + >18s #EXTINF segments (from SM-A546E diagnostics!) resolve 100%!
            cache_db = os.path.join(td, "cross_device_probe.db")
            pc = ProbeCache(cache_db)
            dl_root = "/sdcard/Android/data/com.hitv.savita/files/Download/downloads"

            pc.save_titles("PHONE_SERIAL_A", {"39855": "Phone A Cached Series"}, seasons={"39855": 3})
            pc.save_titles("PHONE_SERIAL_B", {"39855": "A Sign of Affection"}, seasons={"39855": 1})
            self.assertEqual(pc.load_titles("PHONE_SERIAL_A")["39855"], "Phone A Cached Series")
            self.assertEqual(pc.load_titles("PHONE_SERIAL_B")["39855"], "A Sign of Affection")
            self.assertEqual(pc.load_title_metadata("PHONE_SERIAL_A")["39855"]["season_number"], 3)
            self.assertEqual(pc.load_title_metadata("PHONE_SERIAL_B")["39855"]["season_number"], 1)
            self.assertEqual(pc.load_titles(""), {})

            # Identical (cid=5, size=500000, ts_ms=1795613279757) on two phones MUST NOT collide!
            pc.save_many(
                "PHONE_SERIAL_A",
                [{"cid": 5, "size": 500_000, "ts_ms": 1795613279757, "is_mpegts": True, "sps": "64001f_phoneA", "start_pts": 90000, "end_pts": 990000}],
                downloads_root=dl_root,
            )
            pc.save_many(
                "PHONE_SERIAL_B",
                [
                    {"cid": 5, "size": 500_000, "ts_ms": 1795613279757, "is_mpegts": True, "sps": "640020_phoneB", "start_pts": 90000, "end_pts": 1_591_500},
                    {"cid": 6, "size": 600_000, "ts_ms": 1795613279881, "is_mpegts": True, "sps": "640020_phoneB", "start_pts": 1_594_500, "end_pts": 3_272_400},
                ],
                downloads_root=dl_root,
            )
            loaded_a = pc.load_many("PHONE_SERIAL_A", [(5, 500_000, 1795613279757)], downloads_root=dl_root)
            loaded_b = pc.load_many("PHONE_SERIAL_B", [(5, 500_000, 1795613279757), (6, 600_000, 1795613279881)], downloads_root=dl_root)
            self.assertEqual(loaded_a[5]["sps"], "64001f_phoneA")
            self.assertEqual(loaded_b[5]["sps"], "640020_phoneB")

            # Verify m3u8_cid == 0 with an 18.64s segment resolves cleanly via NonRootScanner.probe_session_for_groups
            sess_b = {
                "key": f"PHONE_SERIAL_B|{dl_root}|S1|0",
                "device_serial": "PHONE_SERIAL_B",
                "downloads_root": dl_root,
                "seg_cids": [5, 6],
                "by_cid": {
                    5: [(0, 1795613279757, 500_000, "3/5.0.1795613279757.v3.exo")],
                    6: [(0, 1795613279881, 600_000, "3/6.0.1795613279881.v3.exo")],
                },
                "cid_mtime": {5: 1795613279.7, 6: 1795613279.9},
                "playlists": [{
                    "m3u8_cid": 0,
                    "ts_ms": 1795613279496,
                    "mtime_sec": 1795613279.5,
                    "extinfs": [16.683333, 18.643622],
                    "seg_count": 2,
                    "duration_sec": 35.326955,
                    "has_endlist": True,
                    "is_encrypted": False,
                }],
            }
            ep_zero = EpisodeItem(
                episode_id="303262", movie_id="39855", index_in_group=0, native_ep_num=1,
                raw_episode_name="ID 303262", duration_sec=35.3, size_bytes=1_100_000,
                status="Fast", total_segments=2, matched_segments=2, downloads_root=dl_root,
                needs_probe=True, m3u8_cid=0, extinfs=[16.683333, 18.643622], session_key=sess_b["key"],
            )
            grp_zero = MediaGroup(
                movie_id="39855", title="A Sign of Affection", raw_title="Series #39855",
                is_series=True, episodes=[ep_zero], session_context=sess_b, session_contexts=[sess_b],
            )
            dev_b_scan = DeviceInfo("PHONE_SERIAL_B", "SM-A546E", "17", 37, False, [dl_root])
            NonRootScanner(adb=None, probe_cache=pc).probe_session_for_groups(dev_b_scan, [grp_zero], [grp_zero])  # type: ignore[arg-type]
            self.assertEqual([c.cache_id for c in ep_zero.chunks], [5, 6])
            self.assertEqual(ep_zero.status, "Ready")

            # 3. Build a realistic staggered A/V MPEG-TS source (video=10.000s, audio=10.240s -> +240ms offset + B-frames)
            v_raw = os.path.join(td, "v_stagger.ts")
            a_raw = os.path.join(td, "a_stagger.ts")
            staggered_ts = os.path.join(td, "staggered_src.ts")
            subprocess.run(
                [
                    tools.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc=duration=2.4:size=320x180:rate=24",
                    "-c:v", "libx264", "-profile:v", "high", "-bf", "3", "-pix_fmt", "yuv420p",
                    "-output_ts_offset", "10.000", v_raw,
                ],
                check=True,
                creationflags=WIN_NO_WINDOW,
            )
            subprocess.run(
                [
                    tools.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=2.4",
                    "-c:a", "aac", "-output_ts_offset", "10.240", a_raw,
                ],
                check=True,
                creationflags=WIN_NO_WINDOW,
            )
            subprocess.run(
                [
                    tools.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-copyts", "-i", v_raw, "-copyts", "-i", a_raw,
                    "-c", "copy", "-muxdelay", "0", "-muxpreload", "0", staggered_ts,
                ],
                check=True,
                creationflags=WIN_NO_WINDOW,
            )
            src_stats = inspect_media_streams(tools.ffprobe, staggered_ts)
            src_av_delta = float(src_stats["audio_start_time"]) - float(src_stats["video_start_time"])
            self.assertGreater(src_av_delta, 0.15)
            with open(staggered_ts, "rb") as tf:
                ts_bytes = tf.read()

            # Mock read-only AdbClient serving 12 distinct episodes across TWO phones (6 on PHONE_SERIAL_A, 6 on PHONE_SERIAL_B)
            class _FakeMultiPhoneAdb:
                def __init__(self, payload: bytes):
                    self.payload = payload

                def stream_chunks_to_file(self, serial, downloads_root, chunks, dst_file, **kwargs):
                    with open(dst_file, "wb") as fh:
                        fh.write(self.payload)
                    return len(self.payload)

                def exec_out_bytes(self, serial, command, **kwargs):
                    # Extract exact `<serial>:<ep_id>.<lg>` marker so any cross-episode or cross-device leak is caught!
                    m = re.search(r"/\d+\.(\d+)\.(ar|en)'", command)
                    assert m is not None, f"Unexpected subtitle command: {command}"
                    ep_num_s, lg = m.group(1), m.group(2)
                    if lg == "ar":
                        body = f"1\n00:00:00,400 --> 00:00:01,800\nترجمة خاصة {serial} الحلقة {ep_num_s}\n"
                    else:
                        body = f"1\n00:00:00,400 --> 00:00:01,800\nUNIQUE_SUB_{serial}_EP_{ep_num_s}\n"
                    return body.encode("utf-8")

            fake_adb = _FakeMultiPhoneAdb(ts_bytes)
            out_dir = os.path.join(td, "batch_exports")
            seen_temp_dirs = []
            exported_records = []

            for batch_idx in range(1, 13):
                serial = "PHONE_SERIAL_A" if batch_idx <= 6 else "PHONE_SERIAL_B"
                show_title = "Show Alpha" if batch_idx <= 6 else "Show Beta"
                dev = DeviceInfo(serial, f"Model_{serial[-1]}", "15", 35, False, [dl_root])
                ep_id_str = f"{1000 + batch_idx}"
                ep = EpisodeItem(
                    episode_id=ep_id_str,
                    movie_id="501" if batch_idx <= 6 else "502",
                    index_in_group=(batch_idx - 1) % 6,
                    native_ep_num=((batch_idx - 1) % 6) + 1,
                    raw_episode_name=f"Ep {batch_idx}",
                    duration_sec=float(src_stats["duration_sec"]),
                    size_bytes=len(ts_bytes),
                    status="Ready",
                    total_segments=1,
                    matched_segments=1,
                    chunks=[ChunkRef(batch_idx, 0, len(ts_bytes), f"0/{batch_idx}.0.100.v3.exo")],
                    subtitles={
                        "ar": SubtitleTrack("ar", "Arabic", f"/sdcard/Download/500.{ep_id_str}.ar"),
                        "en": SubtitleTrack("en", "English", f"/sdcard/Download/500.{ep_id_str}.en"),
                    },
                    downloads_root=dl_root,
                )
                grp = MediaGroup(
                    movie_id=ep.movie_id,
                    title=show_title,
                    raw_title=show_title,
                    is_series=True,
                    season_number=1,
                    episodes=[ep],
                )
                # Test BOTH Original Copy (default, eps 1..9) and Enhanced Audio dynaudnorm (eps 10..12)
                mode = "copy" if batch_idx <= 9 else "enhanced"
                out_file, v_stats, sub_keys, used_tdir = export_episode(
                    adb=fake_adb,  # type: ignore[arg-type]
                    ffmpeg_path=tools.ffmpeg,
                    ffprobe_path=tools.ffprobe,
                    device=dev,
                    group=grp,
                    episode=ep,
                    output_root=out_dir,
                    container_ext="mkv",
                    audio_mode=mode,
                    auto_sync_subs=False,
                )
                # Temp dir must include `hitv_ep_<episode_id>_`, be 100% unique, and be cleaned up in `finally:`!
                self.assertIn(f"hitv_ep_{ep_id_str}_", os.path.basename(used_tdir))
                self.assertFalse(os.path.exists(used_tdir), f"Temp dir leaked: {used_tdir}")
                seen_temp_dirs.append(used_tdir)

                # Zero A/V PTS shift check (both 'copy' and 'enhanced' dynaudnorm preserve exact source A/V offset!)
                out_av_delta = float(v_stats["audio_start_time"]) - float(v_stats["video_start_time"])
                self.assertLess(
                    abs(out_av_delta - src_av_delta),
                    0.030,
                    f"A/V PTS drift on ep {ep_id_str} ({mode}): got {out_av_delta:.4f}s vs src {src_av_delta:.4f}s",
                )
                self.assertEqual(v_stats["subtitle_streams"], 0)
                self.assertEqual(sub_keys, ["ar", "en"])
                exported_records.append((serial, ep_id_str, out_file))

            self.assertEqual(len(set(seen_temp_dirs)), 12)

            # Verify external sidecar AR & EN subtitles next to all 12 MKVs (zero embedded subs, zero collision!)
            for serial, ep_id_str, mkv_path in exported_records:
                stem = os.path.splitext(mkv_path)[0]
                ext_ar = f"{stem}.ar.srt"
                ext_en = f"{stem}.en.srt"
                self.assertTrue(os.path.isfile(ext_ar), f"Missing Arabic sidecar: {ext_ar}")
                self.assertTrue(os.path.isfile(ext_en), f"Missing English sidecar: {ext_en}")
                with open(ext_ar, encoding="utf-8") as fa, open(ext_en, encoding="utf-8") as fe:
                    ar_txt = fa.read()
                    en_txt = fe.read()
                self.assertIn(f"{serial} الحلقة {ep_id_str}", ar_txt)
                self.assertIn(f"UNIQUE_SUB_{serial}_EP_{ep_id_str}", en_txt)
                for _other_s, other_ep, _ in exported_records:
                    if other_ep != ep_id_str:
                        self.assertNotIn(f"EP_{other_ep}", en_txt)
                        self.assertNotIn(f"الحلقة {other_ep}", ar_txt)

    def test_25_concurrent_12ep_subtitle_pairing_and_post_export_disk_sync(self) -> None:
        from exporter import remux_media_lossless, sync_exported_file_subtitles
        from PySide6.QtWidgets import QApplication
        from app_gui import MainWindow

        # 1. 12-episode concurrent batch queue: Ep 1 downloaded earlier (15:28),
        # while Eps 2..12 all share the SAME minute/second mtime (20:42) with 1s jitter!
        base_t = 1_764_096_120.0
        playlists = [
            {
                "m3u8_cid": 10, "ts_ms": int((base_t - 18000) * 1000),
                "mtime_sec": base_t - 18000.0, "duration_sec": 1420.0, "extinfs": [10.0],
            }
        ] + [
            {
                "m3u8_cid": 20 + i * 10, "ts_ms": int((base_t + i * 2) * 1000),
                "mtime_sec": base_t + (i % 2),  # 1s mtime tie/jitter!
                "duration_sec": 1420.0, "extinfs": [10.0],
            }
            for i in range(1, 12)
        ]
        sub_episodes = [
            {
                "movie_id": "39855", "episode_id": "303262", "episode_num_int": 303262,
                "mtime_sec": base_t - 18000.0, "last_cue_sec": 1395.0, "lmap": {},
            }
        ] + [
            {
                "movie_id": "39855", "episode_id": str(303262 + i * 6000), "episode_num_int": 303262 + i * 6000,
                "mtime_sec": base_t + ((i + 1) % 2),  # inverted 1s jitter!
                "last_cue_sec": 1395.0, "lmap": {},
            }
            for i in range(1, 12)
        ]
        matched = pair_playlists_to_subtitles(playlists, sub_episodes)
        self.assertEqual(matched[10]["episode_id"], "303262")
        for i in range(1, 12):
            self.assertEqual(matched[20 + i * 10]["episode_id"], str(303262 + i * 6000))

        # Verify duration == 0 rows receive high cost >= 10,000 so they stay unpaired when real episodes exist
        pls_with_zero_dur = playlists + [
            {"m3u8_cid": 999, "ts_ms": int((base_t + 1) * 1000), "mtime_sec": base_t, "duration_sec": 0.0, "extinfs": []}
        ]
        matched_zero = pair_playlists_to_subtitles(pls_with_zero_dur, sub_episodes)
        self.assertNotIn(999, matched_zero)
        self.assertEqual(len(matched_zero), 12)

        # 2. Verify post-export in-place subtitle sync on external sidecars next to .mkv and .mp4 files
        tools = resolve_tool_paths(PROJECT_ROOT)
        if not tools.ffmpeg or not os.path.isfile(tools.ffmpeg) or not tools.ffprobe or not os.path.isfile(tools.ffprobe):
            self.skipTest("ffmpeg/ffprobe not available on test host")

        with tempfile.TemporaryDirectory() as td:
            sample_ts = os.path.join(td, "ref.ts")
            subprocess.run(
                [
                    tools.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc=duration=5.0:size=320x180:rate=24",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=5.0",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                    "-f", "mpegts", sample_ts,
                ],
                check=True,
                creationflags=WIN_NO_WINDOW,
            )
            ar_srt = os.path.join(td, "ar.srt")
            en_srt = os.path.join(td, "en.srt")
            with open(ar_srt, "w", encoding="utf-8") as fa:
                fa.write("1\n00:00:02,000 --> 00:00:04,200\n\u202Bمرحبا بكم في التجربة\u202C\n")
            with open(en_srt, "w", encoding="utf-8") as fe:
                fe.write("1\n00:00:02,000 --> 00:00:04,200\nHello test dialogue line\n")

            for ext in ("mkv", "mp4"):
                sub_dir = os.path.join(td, f"dir_{ext}")
                out_media = os.path.join(sub_dir, f"exported.{ext}")
                remux_media_lossless(
                    ffmpeg_path=tools.ffmpeg,
                    ts_path=sample_ts,
                    sub_paths={"ar": ar_srt, "en": en_srt},
                    out_path=out_media,
                    meta_title=f"Post Sync {ext}",
                    container_ext=ext,
                    audio_mode="copy",
                )
                self.assertTrue(os.path.isfile(os.path.join(sub_dir, "exported.ar.srt")))
                self.assertTrue(os.path.isfile(os.path.join(sub_dir, "exported.en.srt")))
                synced_cnt, sync_msg = sync_exported_file_subtitles(
                    ffmpeg_path=tools.ffmpeg,
                    ffprobe_path=tools.ffprobe,
                    media_path=out_media,
                )
                self.assertEqual(synced_cnt, 2, f"Expected 2 synced sidecar files on {ext}: {sync_msg}")
                v_stats = verify_exported_media(tools.ffprobe, out_media, expected_sub_count=0)
                self.assertEqual(v_stats["subtitle_streams"], 0)

            # 3. Verify UI Sync Subs buttons appear on exported Episode row, Series card, and Movie card
            os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
            app = QApplication.instance() or QApplication([])
            win = MainWindow(tools=tools, default_output_dir=td, enable_device_monitor=False, initial_lang="ar")
            win.show()
            dev = DeviceInfo("DEV99", "Phone", "15", 35, False, ["/sdcard/Download"])
            sr = MediaGroup(
                movie_id="39855", title="A Sign of Affection", raw_title="Series #39855", is_series=True,
                episodes=[EpisodeItem("303262", "39855", 0, 1, "Ep 1", 1420.0, 78_000_000, "Ready", 144, 144)],
            )
            win.populate_library(dev, [sr])
            dummy_mkv = os.path.join(td, "dir_mkv", "exported.mkv")
            win._on_episode_exported("303262", True, dummy_mkv)
            app.processEvents()
            s_card = win.cards["39855"]
            s_card.toggle_expanded()
            app.processEvents()
            self.assertTrue(s_card.btn_series_sync.isVisible())
            self.assertEqual(s_card.btn_series_sync.text(), tr("btn_sync_subs", "ar"))
            self.assertTrue(s_card._ep_rows[0][8].isVisible())
            self.assertEqual(s_card._ep_rows[0][8].text(), tr("btn_sync_subs", "ar"))
            win.close()

    def test_26_three_tier_retry_subtitle_recovery_and_movie_series_split(self) -> None:
        from nonroot_scanner import recover_and_group_subtitles

        raw_stats = [
            # Tier 1: <=15B broken stub anchor on 27485.172762.ar + valid retry.172762.{ar,en}
            ("27485.172762.ar", 0, 1_790_970_050),
            ("retry.172762.ar", 24_500, 1_790_970_100),
            ("retry.172762.en", 22_100, 1_790_970_101),
            # Tier 2: Contiguous episodeIds 172763..172765 (distance <= 15, within 86,400s) with NO <movieId>.* stub
            ("retry.172763.ar", 25_000, 1_790_970_110),
            ("retry.172763.en", 23_000, 1_790_970_111),
            ("retry.172764.ar", 25_200, 1_790_970_120),
            ("retry.172764.en", 23_400, 1_790_970_121),
            ("retry.172765.ar", 26_000, 1_790_970_130),
            ("retry.172765.en", 24_000, 1_790_970_131),
            # Unrelated retry 10 days later (outside 86,400s window) + pure-orphan Tier 3 cluster (900501, 900502)
            ("retry.172770.en", 19_000, 1_790_970_100 + 10 * 86_400),
            ("retry.900501.ar", 18_000, 1_792_000_000),
            ("retry.900501.en", 17_500, 1_792_000_002),
            ("retry.900502.ar", 18_200, 1_792_000_010),
            ("retry.900502.en", 17_800, 1_792_000_012),
            # Single standalone movie
            ("166128.990001.ar", 48_000, 1_790_500_000),
            ("166128.990001.en", 45_000, 1_790_500_001),
        ]
        sub_entries, retry_keys = recover_and_group_subtitles(raw_stats, "/sdcard/Download")

        for eid in ("172762", "172763", "172764", "172765"):
            self.assertIn(("27485", eid), sub_entries)
            self.assertIn("ar", sub_entries[("27485", eid)])
            self.assertIn("en", sub_entries[("27485", eid)])
            self.assertIn(("27485", eid), retry_keys)

        # Out-of-window retry (>86,400s) must NOT attach to 27485
        self.assertNotIn(("27485", "172770"), sub_entries)
        # Tier 3 pure-orphan cluster recovered cleanly under retry_900501
        self.assertIn(("retry_900501", "900501"), sub_entries)
        self.assertIn(("retry_900501", "900502"), sub_entries)
        # Standalone movie preserved with 1 episode
        mv_eps = [ep for (mv, ep) in sub_entries if mv == "166128"]
        self.assertEqual(mv_eps, ["990001"])

    def test_27_url_to_basename_dedup_and_endlist_shorter_stream_soft_penalty(self) -> None:
        from nonroot_scanner import url_to_basename

        u1 = "https://cdn-mirror1.hitv.com/hls/2026/54ac51d1-sd-00001.ts?hdntl=exp=1790_acl=/*_hmac=abc#frag"
        u2 = "https://cdn-mirror2.other.net/alt/path/54ac51d1-sd-00001.ts?token=xyz987"
        u3 = "54ac51d1-sd-00001.ts"
        self.assertEqual(url_to_basename(u1), "54ac51d1-sd-00001.ts")
        self.assertEqual(url_to_basename(u2), "54ac51d1-sd-00001.ts")
        self.assertEqual(url_to_basename(u3), "54ac51d1-sd-00001.ts")

        # 3-episode season where Ep 2 (S06E16 analog) is a valid 64-segment 632.96s #EXT-X-ENDLIST stream
        # while its SRT runs to 1278s -> soft penalty (+2,500) keeps 3==3 pairing intact!
        t0 = 1_792_146_989.0
        playlists = [
            {"m3u8_cid": 201, "ts_ms": int(t0 * 1000), "mtime_sec": t0, "duration_sec": 1299.2, "seg_count": 130, "has_endlist": True, "extinfs": [10.0] * 130},
            {"m3u8_cid": 202, "ts_ms": int((t0 + 20) * 1000), "mtime_sec": t0 + 20, "duration_sec": 632.96, "seg_count": 64, "has_endlist": True, "extinfs": [10.0] * 64},
            {"m3u8_cid": 203, "ts_ms": int((t0 + 40) * 1000), "mtime_sec": t0 + 40, "duration_sec": 1300.0, "seg_count": 130, "has_endlist": True, "extinfs": [10.0] * 130},
        ]
        subs = [
            {"movie_id": "27489", "episode_id": "173225", "episode_num_int": 173225, "mtime_sec": t0, "last_cue_sec": 1275.0, "lmap": {}},
            {"movie_id": "27489", "episode_id": "173226", "episode_num_int": 173226, "mtime_sec": t0 + 1, "last_cue_sec": 1278.0, "lmap": {}},
            {"movie_id": "27489", "episode_id": "173227", "episode_num_int": 173227, "mtime_sec": t0 + 2, "last_cue_sec": 1280.0, "lmap": {}},
        ]
        matched = pair_playlists_to_subtitles(playlists, subs)
        self.assertEqual(len(matched), 3)
        self.assertEqual(matched[201]["episode_id"], "173225")
        self.assertEqual(matched[202]["episode_id"], "173226")
        self.assertEqual(matched[203]["episode_id"], "173227")

    def test_28_min_cost_bipartite_4pid_dag_prevents_greedy_tail_steal(self) -> None:
        # Episode A's seg 1 (cid=10) lacks PSI PIDs (0/4096) in its tail probe and happens to match
        # Episode B's seg 2 (cid=21) on PID 256+257 AND has closer timestamp to cid=21 than to its true
        # 4-PID successor cid=11 — BUT Episode B's seg 1 (cid=20) ONLY connects to cid=21!
        # Greedy chaining from cid=10 would steal cid=21 and break Episode B; global bipartite max-match solves both!
        playlists = [
            {"m3u8_cid": 1, "ts_ms": 1_000_000, "extinfs": [10.0, 10.0], "duration_sec": 20.0, "is_encrypted": False},
            {"m3u8_cid": 2, "ts_ms": 1_002_000, "extinfs": [10.0, 10.0], "duration_sec": 20.0, "is_encrypted": False},
        ]
        seg_probes = {
            10: {
                "cid": 10, "ts_ms": 1_000_100, "size": 500, "is_mpegts": True, "sps": "64001f",
                "start_pts": 90_000, "end_pts": 986_400,
                "first_cc": {0: 1, 4096: 1, 256: 2, 257: 4},
                "last_cc": {256: 7, 257: 9},  # PSI missing in tail!
            },
            20: {
                "cid": 20, "ts_ms": 1_002_100, "size": 500, "is_mpegts": True, "sps": "64001f",
                "start_pts": 90_000, "end_pts": 986_400,
                "first_cc": {0: 5, 4096: 5, 256: 10, 257: 12},
                "last_cc": {0: 8, 4096: 8, 256: 7, 257: 9},  # Same 256/257 end CC (7, 9), plus PSI=8!
            },
            21: {
                "cid": 21, "ts_ms": 1_000_200, "size": 500, "is_mpegts": True, "sps": "64001f",
                "start_pts": 990_000, "end_pts": 1_886_400,
                "first_cc": {0: 9, 4096: 9, 256: 8, 257: 10},  # True successor of 20 (PSI 8->9), also compatible with 10!
                "last_cc": {0: 12, 4096: 12, 256: 3, 257: 1},
            },
            11: {
                "cid": 11, "ts_ms": 1_009_000, "size": 500, "is_mpegts": True, "sps": "64001f",
                "start_pts": 990_000, "end_pts": 1_886_400,
                "first_cc": {0: 3, 4096: 3, 256: 8, 257: 10},  # PSI=3 contradicts 20 (8->3 bad!), ONLY valid after 10!
                "last_cc": {0: 6, 4096: 6, 256: 14, 257: 5},
            },
        }
        solved = separate_and_order_segments(playlists, seg_probes)
        self.assertEqual(solved[1], [10, 11])
        self.assertEqual(solved[2], [20, 21])

    def test_29_gated_audio_matcher_fast_path_stt_tfidf_and_vad_envelope(self) -> None:
        import math as _m
        import struct
        from audio_matcher import (
            build_constrained_phrases,
            compute_stt_tfidf_similarity,
            compute_vad_envelope_similarity,
            detect_ambiguous_episode_subsets,
        )

        # 1. Fast Path: 4 sequential episodes (>60s apart, single session, no retry) -> [] (0s I/O!)
        seq_eps = [
            EpisodeItem(
                episode_id=str(100 + i), movie_id="500", index_in_group=i, native_ep_num=i + 1,
                raw_episode_name=f"Ep {i+1}", duration_sec=1350.0, size_bytes=100_000_000,
                status="Ready", total_segments=135, matched_segments=135,
                chunks=[ChunkRef(i + 1, 0, 1000, f"0/{i+1}.v3.exo")],
                subtitles={"en": SubtitleTrack("en", "English", f"/sd/{i}.en")},
                created_ts_ms=(1_790_000_000 + i * 120) * 1000,
                m3u8_cid=10 + i, session_key="S1", sub_mtime_sec=1_790_000_000.0 + i,
            )
            for i in range(4)
        ]
        self.assertEqual(detect_ambiguous_episode_subsets(seq_eps), [])

        # 2. Targeted Burst Trigger: only E03 & E04 (indices 2, 3) started within 3s of each other!
        burst_eps = [
            EpisodeItem(
                episode_id=str(ep.episode_id), movie_id=ep.movie_id, index_in_group=ep.index_in_group,
                native_ep_num=ep.native_ep_num, raw_episode_name=ep.raw_episode_name,
                duration_sec=ep.duration_sec, size_bytes=ep.size_bytes, status=ep.status,
                total_segments=ep.total_segments, matched_segments=ep.matched_segments,
                chunks=list(ep.chunks), subtitles=dict(ep.subtitles),
                created_ts_ms=(1_790_000_240_000 + (2000 if idx == 3 else 0)) if idx in (2, 3) else ep.created_ts_ms,
                m3u8_cid=ep.m3u8_cid, session_key="S1", sub_mtime_sec=1_790_000_000.0,
            )
            for idx, ep in enumerate(seq_eps)
        ]
        self.assertEqual(detect_ambiguous_episode_subsets(burst_eps), [[2, 3]])

        # 3. STT TF-IDF + char 5-gram homophone matching ("cannibal on" <-> "cannibalon")
        cues_a = [(35.0, 40.0, "Welcome to Cannibalon where space pirates feast!")]
        cues_b = [(35.0, 40.0, "Roboticon trade show sells mechanical deely boppers!")]
        phrases = build_constrained_phrases([cues_a, cues_b], 0.0, 120.0)
        self.assertTrue(any("Cannibalon" in p for p in phrases))
        sim_stt = compute_stt_tfidf_similarity(
            ["Welcome to Cannibalon where space pirates feast", "Roboticon trade show sells mechanical deely boppers"],
            ["roboticon trade show mechanical boppers", "welcome cannibal on space pirates"],  # reversed order!
        )
        self.assertGreater(sim_stt[0][1], sim_stt[0][0] * 3.0)
        self.assertGreater(sim_stt[1][0], sim_stt[1][1] * 3.0)

        # 4. Language-agnostic webrtcvad + numpy.fft speech-envelope fallback (e.g. Japanese Anime / Arabic-only)
        def _synth_pcm(intervals: list[tuple[float, float]], dur_s: float = 40.0) -> bytes:
            sr = 16000
            n = int(dur_s * sr)
            buf = bytearray(n * 2)
            for i in range(n):
                t = i / float(sr)
                active = any(a <= t <= b for a, b in intervals)
                if active:
                    # Rich voiced harmonic wave (fundamental 180Hz + formants 540Hz, 1100Hz) triggering WebRTC VAD
                    val = int(9000 * _m.sin(2 * _m.pi * 180 * t) + 5000 * _m.sin(2 * _m.pi * 540 * t) + 3000 * _m.sin(2 * _m.pi * 1100 * t))
                    struct.pack_into("<h", buf, i * 2, max(-32000, min(32000, val)))
            return bytes(buf)

        pat_ep1 = [(2.0, 6.0), (10.0, 15.0), (24.0, 30.0)]
        pat_ep2 = [(5.0, 7.0), (16.0, 22.0), (31.0, 37.0)]
        # Playlist 0 has Ep 2's audio; Playlist 1 has Ep 1's audio (swapped!)
        pcm_pl0 = _synth_pcm(pat_ep2, 40.0)
        pcm_pl1 = _synth_pcm(pat_ep1, 40.0)
        cues_ep1 = [(a, b, "حوار ١") for a, b in pat_ep1]
        cues_ep2 = [(a, b, "حوار ٢") for a, b in pat_ep2]

        vad_sim = compute_vad_envelope_similarity(
            [(pcm_pl0, 0.0), (pcm_pl1, 0.0)],
            [(cues_ep1, 40.0), (cues_ep2, 40.0)],
        )
        self.assertGreater(vad_sim[0][1], vad_sim[0][0] + 0.15)
        self.assertGreater(vad_sim[1][0], vad_sim[1][1] + 0.15)

    def test_30_three_layer_title_and_season_resolver_bilingual_jaccard_clustering(self) -> None:
        from auto_namer import auto_identify_group
        from nonroot_scanner import (
            cluster_franchise_seasons_offline,
            extract_bilingual_character_signature,
            extract_offline_header_title_and_season,
        )

        # 1. Offline subtitle header/credit regex (EN + AR)
        t_en, s_en = extract_offline_header_title_and_season(
            ["1\n00:00:01,000 --> 00:00:04,000\nSynced for Futurama - S03E01\n"], []
        )
        self.assertEqual(t_en, "Futurama")
        self.assertEqual(s_en, 3)

        t_ar, s_ar = extract_offline_header_title_and_season(
            [], ["1\n00:00:01,000 --> 00:00:04,000\nترجمة مسلسل هجوم العمالقة الموسم 2\n"]
        )
        self.assertEqual(t_ar, "هجوم العمالقة")
        self.assertEqual(s_ar, 2)

        # 2. Bilingual cross-season Jaccard (>= 0.35) clustering & title propagation (including Arabic-only!)
        ar_s1 = [
            "1\n00:01:00,000 --> 00:01:05,000\nاسمع يا فراي، بيندر وليلا ينتظران مع زويدبيرغ!\n",
            "1\n00:01:10,000 --> 00:01:15,000\nقال فراي إن بيندر وليلا ذهبا مع زويدبيرغ.\n",
        ]
        ar_s2 = [
            "1\n00:01:00,000 --> 00:01:05,000\nعودة فراي وبيندر وليلا إلى مختبر زويدبيرغ!\n",
            "1\n00:01:10,000 --> 00:01:15,000\nهل رأيت فراي أو بيندر أو ليلا اليوم؟\n",
        ]
        ar_other = [
            "1\n00:01:00,000 --> 00:01:05,000\nأتارو يركض خلف لام وميندو في المدرسة!\n",
            "1\n00:01:10,000 --> 00:01:15,000\nقالت لام إن أتارو وميندو هنا.\n",
        ]
        sig_s1 = extract_bilingual_character_signature([], ar_s1)
        sig_s2 = extract_bilingual_character_signature([], ar_s2)
        sig_other = extract_bilingual_character_signature([], ar_other)

        grp_s2 = MediaGroup(
            movie_id="27413", title="Series #27413", raw_title="Series #27413", is_series=True,
            episodes=[
                EpisodeItem("172349", "27413", 0, None, "ID 1", 1350.0, 100, "Ready", 135, 135, created_ts_ms=2000),
                EpisodeItem("172350", "27413", 1, None, "ID 2", 1350.0, 100, "Ready", 135, 135, created_ts_ms=2001),
            ],
            character_signature=sig_s2,
        )
        grp_s1 = MediaGroup(
            movie_id="16583", title="Futurama", raw_title="Series #16583", is_series=True,
            episodes=[
                EpisodeItem("94895", "16583", 0, None, "ID 1", 1350.0, 100, "Ready", 135, 135, created_ts_ms=1000),
                EpisodeItem("94896", "16583", 1, None, "ID 2", 1350.0, 100, "Ready", 135, 135, created_ts_ms=1001),
            ],
            character_signature=sig_s1,
        )
        grp_other = MediaGroup(
            movie_id="26160", title="Series #26160", raw_title="Series #26160", is_series=True,
            episodes=[
                EpisodeItem("161328", "26160", 0, None, "ID 1", 1370.0, 100, "Ready", 137, 137, created_ts_ms=3000),
                EpisodeItem("164355", "26160", 1, None, "ID 2", 1370.0, 100, "Ready", 137, 137, created_ts_ms=3001),
            ],
            character_signature=sig_other,
        )
        prop_titles, prop_seasons = cluster_franchise_seasons_offline([grp_s2, grp_s1, grp_other])
        self.assertEqual(grp_s1.season_number, 1)
        self.assertEqual(grp_s2.season_number, 2)
        self.assertEqual(grp_s2.title, "Futurama")
        self.assertEqual(prop_titles.get("27413"), "Futurama")
        self.assertEqual(prop_seasons.get("27413"), 2)
        # Unrelated series must NOT join Futurama's cluster!
        self.assertEqual(grp_other.title, "Series #26160")
        self.assertEqual(grp_other.franchise_cluster_id, "")

        # 3. Layer 3 non-blocking HiTV endpoint + season resolver integration
        res_id = auto_identify_group(
            grp_s2,
            [{"episode_id": "172349", "duration_sec": 1350.0, "ar_srt_text": ar_s2[0]}],
            hitv_prober_fn=lambda mid: ("Futurama", 2) if mid == "27413" else None,
            season_resolver_fn=lambda title, _eps: {"show_name": title, "season_number": 2, "score": 12.5, "episodes": {}},
            timeout=2.5,
        )
        self.assertIsNotNone(res_id)
        self.assertEqual(res_id["show_name"], "Futurama")
        self.assertEqual(res_id["season_number"], 2)

    def test_31_release_edge_cases_list_of_reject_movie_guard_jaccard_022_endlist_ready_and_portable_out(self) -> None:
        from auto_namer import _clean_wikipedia_media_title, auto_identify_group, is_rejected_candidate_title
        from nonroot_scanner import (
            FRANCHISE_JACCARD_THRESHOLD,
            NonRootScanner,
            cluster_franchise_seasons_offline,
            is_valid_completed_endlist_episode,
            pair_playlists_to_subtitles,
        )
        from paths import default_export_dir

        # 1A. Reject any Wikipedia/online candidate starting with "List of " (e.g. "List of Kannada films of 2023")
        self.assertTrue(is_rejected_candidate_title("List of Kannada films of 2023"))
        self.assertTrue(is_rejected_candidate_title("List of Futurama episodes"))
        self.assertTrue(is_rejected_candidate_title("List of animated television series"))
        self.assertEqual(_clean_wikipedia_media_title("List of Kannada films of 2023"), "")
        self.assertFalse(is_rejected_candidate_title("Diary of a Wimpy Kid: Rodrick Rules"))
        self.assertFalse(is_rejected_candidate_title("Futurama"))

        mv_grp = MediaGroup(
            movie_id="25782", title="Movie #25782", raw_title="Movie #25782", is_series=False,
            episodes=[EpisodeItem("99001", "25782", 0, 1, "ID 99001", 5800.0, 500_000_000, "Ready", 580, 580)],
        )
        res_mv = auto_identify_group(
            mv_grp,
            [{
                "episode_id": "99001",
                "duration_sec": 5800.0,
                "srt_text": (
                    "1\n00:01:00,000 --> 00:01:04,000\nMom said Rodrick and Greg are grounded.\n\n"
                    "2\n00:01:10,000 --> 00:01:14,000\nAsk Rodrick why Greg hid the diary.\n"
                ),
            }],
            candidate_finder_fn=lambda _nouns, _is_s: [
                "List of Kannada films of 2023",
                "List of American films of 2011",
                "Diary of a Wimpy Kid: Rodrick Rules",
            ],
            hitv_prober_fn=lambda _mid: None,
        )
        self.assertIsNotNone(res_mv)
        self.assertEqual(res_mv["show_name"], "Diary of a Wimpy Kid: Rodrick Rules")

        # 1B. Standalone movie subtitle (`is_single_movie=True`) NEVER pairs with leftover stream of another movieId / TV ep
        t_base = 1_791_000_000.0
        leftover_tv_pl = [{
            "m3u8_cid": 777,
            "ts_ms": int((t_base + 7200) * 1000),  # 2 hours later (or shorter TV episode)
            "mtime_sec": t_base + 7200.0,
            "duration_sec": 1320.0,
            "seg_count": 132,
            "has_endlist": True,
            "extinfs": [10.0] * 132,
        }]
        orphan_movie_sub = [{
            "movie_id": "25782",
            "episode_id": "99001",
            "episode_num_int": 99001,
            "mtime_sec": t_base,
            "last_cue_sec": 5400.0,
            "lmap": {},
            "is_single_movie": True,
        }]
        self.assertEqual(pair_playlists_to_subtitles(leftover_tv_pl, orphan_movie_sub), {})

        # Even if timestamps are close (within 5 min), a 22-min TV leftover stream never pairs with a 90-min single movie sub
        leftover_same_window = [{
            "m3u8_cid": 778,
            "ts_ms": int((t_base + 120) * 1000),
            "mtime_sec": t_base + 120.0,
            "duration_sec": 1320.0,
            "seg_count": 132,
            "has_endlist": True,
            "extinfs": [10.0] * 132,
        }]
        self.assertEqual(pair_playlists_to_subtitles(leftover_same_window, orphan_movie_sub), {})

        # 2. Transitive single-linkage Jaccard at 0.22 links shorter/later seasons (S01..S03 with ~0.25 pairwise Jaccard)
        self.assertAlmostEqual(FRANCHISE_JACCARD_THRESHOLD, 0.22)
        # S01 & S02 share {fry, leela} out of 8 unique -> 2/8 = 0.25 (< 0.35, >= 0.22!)
        # S02 & S03 share {bender, zoidberg} out of 8 unique -> 2/8 = 0.25 (S01 & S03 share 0 directly, linked transitively!)
        g1 = MediaGroup(
            movie_id="101", title="Series #101", raw_title="Series #101", is_series=True,
            episodes=[
                EpisodeItem("1001", "101", 0, None, "E1", 1300.0, 100, "Ready", 130, 130, created_ts_ms=1000),
                EpisodeItem("1002", "101", 1, None, "E2", 1300.0, 100, "Ready", 130, 130, created_ts_ms=1001),
            ],
            character_signature=["en:fry", "en:leela", "en:nibbler", "en:kif", "en:zapp"],
        )
        g2 = MediaGroup(
            movie_id="102", title="Futurama", raw_title="Series #102", is_series=True,
            episodes=[
                EpisodeItem("2001", "102", 0, None, "E1", 1300.0, 100, "Ready", 130, 130, created_ts_ms=2000),
                EpisodeItem("2002", "102", 1, None, "E2", 1300.0, 100, "Ready", 130, 130, created_ts_ms=2001),
            ],
            character_signature=["en:fry", "en:leela", "en:bender", "en:zoidberg", "en:hermes"],
        )
        g3 = MediaGroup(
            movie_id="103", title="Series #103", raw_title="Series #103", is_series=True,
            episodes=[
                EpisodeItem("3001", "103", 0, None, "E1", 1300.0, 100, "Ready", 130, 130, created_ts_ms=3000),
                EpisodeItem("3002", "103", 1, None, "E2", 1300.0, 100, "Ready", 130, 130, created_ts_ms=3001),
            ],
            character_signature=["en:bender", "en:zoidberg", "en:amy", "en:farnsworth", "en:scruffy"],
        )
        new_t, new_s = cluster_franchise_seasons_offline([g3, g1, g2])
        self.assertEqual([g1.season_number, g2.season_number, g3.season_number], [1, 2, 3])
        self.assertEqual([g1.title, g2.title, g3.title], ["Futurama", "Futurama", "Futurama"])
        self.assertEqual(new_t["101"], "Futurama")
        self.assertEqual(new_t["103"], "Futurama")
        self.assertEqual(new_s["101"], 1)
        self.assertEqual(new_s["103"], 3)

        # 3. Valid completed `#EXT-X-ENDLIST` shorter episodes (`seg_count >= 10`, `duration_sec >= 90s`) stay `Ready`
        self.assertTrue(is_valid_completed_endlist_episode(True, 64, 64, 632.96))
        self.assertTrue(is_valid_completed_endlist_episode(True, 64, 63, 632.96))
        self.assertFalse(is_valid_completed_endlist_episode(False, 64, 50, 632.96))
        self.assertFalse(is_valid_completed_endlist_episode(True, 64, 30, 632.96))

        with tempfile.TemporaryDirectory() as td:
            pc = ProbeCache(os.path.join(td, "short_ep.db"))
            dl_root = "/sdcard/Android/data/com.hitv.savita/files/Download/downloads"
            seg_cids = list(range(100, 112))  # 12 segments, 120s valid #EXT-X-ENDLIST shorter episode
            probes = [
                {
                    "cid": c,
                    "size": 400_000,
                    "ts_ms": 1_792_000_000_000 + (c - 100) * 500,
                    "is_mpegts": True,
                    "sps": "64001f",
                    "start_pts": 90_000 + (c - 100) * 900_000,
                    "end_pts": 90_000 + (c - 99) * 900_000 - 3_000,
                    "first_cc": {0: 1, 4096: 1, 256: 2, 257: 3},
                    "last_cc": {0: 0, 4096: 0, 256: 1, 257: 2},
                }
                for c in seg_cids
            ]
            pc.save_many("DEV_SHORT", probes, downloads_root=dl_root)
            sess_short = {
                "key": f"DEV_SHORT|{dl_root}|S1|50",
                "device_serial": "DEV_SHORT",
                "downloads_root": dl_root,
                "seg_cids": seg_cids,
                "by_cid": {c: [(0, 1_792_000_000_000 + (c - 100) * 500, 400_000, f"0/{c}.0.1.v3.exo")] for c in seg_cids},
                "cid_mtime": {c: 1_792_000_000.0 + (c - 100) * 0.5 for c in seg_cids},
                "playlists": [{
                    "m3u8_cid": 50,
                    "ts_ms": 1_792_000_000_000,
                    "mtime_sec": 1_792_000_000.0,
                    "extinfs": [10.0] * 12,
                    "seg_count": 12,
                    "duration_sec": 120.0,
                    "has_endlist": True,
                    "is_encrypted": False,
                }],
            }
            ep_short = EpisodeItem(
                episode_id="173226", movie_id="27489", index_in_group=0, native_ep_num=16,
                raw_episode_name="ID 173226", duration_sec=120.0, size_bytes=4_800_000,
                status="Partial", total_segments=12, matched_segments=12, downloads_root=dl_root,
                needs_probe=True, m3u8_cid=50, extinfs=[10.0] * 12, session_key=sess_short["key"],
            )
            grp_short = MediaGroup(
                movie_id="27489", title="Futurama", raw_title="Series #27489", is_series=True,
                season_number=6, episodes=[ep_short], session_context=sess_short, session_contexts=[sess_short],
            )
            dev_short = DeviceInfo("DEV_SHORT", "Phone", "15", 35, False, [dl_root])
            NonRootScanner(adb=None, probe_cache=pc).probe_session_for_groups(dev_short, [grp_short], [grp_short])  # type: ignore[arg-type]
            self.assertEqual(ep_short.status, "Ready")
            self.assertFalse(ep_short.is_ghost)
            self.assertEqual(ep_short.matched_segments, 12)

        # 4. Safe portable default output path on any Windows PC
        self.assertEqual(
            default_export_dir(drive_exists_fn=lambda d: d == "D:\\", home_dir=r"C:\Users\Friend"),
            r"D:\HiTV_Exports",
        )
        self.assertEqual(
            default_export_dir(drive_exists_fn=lambda _d: False, home_dir=r"C:\Users\Friend"),
            r"C:\Users\Friend\Downloads\HiTV_Exports",
        )

    def test_32_v110_reserved_filenames_and_path_length_guard(self) -> None:
        from auto_namer import MAX_SAFE_PATH_LEN, guard_output_path_length, sanitize_windows_filename
        from exporter import build_output_path
        from models import sanitize_filename
        from paths import APP_VERSION

        self.assertEqual(APP_VERSION, "1.1.0")
        for reserved in ("CON", "con", "PRN", "AUX", "NUL", "nul", "COM1", "com9", "LPT1", "lpt9"):
            san = sanitize_filename(reserved)
            self.assertTrue(san.endswith("_"), f"Expected trailing '_' for {reserved}, got {san}")
            self.assertEqual(sanitize_windows_filename(f"{reserved}.mkv"), f"{reserved}_.mkv")

        # Reserved movie title in build_output_path produces CON_.mkv inside CON_\
        ep = EpisodeItem("1", "10", 0, 1, "Ep 1", 1200.0, 1000, "Ready", 10, 10)
        grp_con = MediaGroup(movie_id="10", title="CON", raw_title="CON", is_series=False, episodes=[ep])
        out_con, _meta = build_output_path(r"D:\HiTV_Exports", grp_con, ep, "mkv")
        self.assertTrue(out_con.endswith(r"CON_\CON_.mkv"), f"Unexpected reserved output path: {out_con}")

        # Long show + episode titles stay strictly under 240 chars
        long_show = "Super Ultra Extremely Long Anime Series Title " * 5
        long_ep_title = "The Incredibly Verbose Episode Subtitle That Keeps Going Forever " * 5
        ep_long = EpisodeItem(
            "2", "20", 0, 1, "Ep 1", 1200.0, 1000, "Ready", 10, 10, official_title=long_ep_title
        )
        grp_long = MediaGroup(
            movie_id="20", title=long_show, raw_title=long_show, is_series=True, season_number=1, episodes=[ep_long]
        )
        out_long, _meta_long = build_output_path(r"D:\HiTV_Exports\Nested\Folder", grp_long, ep_long, "mkv")
        self.assertLess(len(out_long), MAX_SAFE_PATH_LEN)
        self.assertTrue(out_long.endswith(".mkv"))

        p_guarded, _stem = guard_output_path_length(r"D:\HiTV_Exports", "A" * 180, "B" * 180, "mp4")
        self.assertLess(len(p_guarded), 240)

    def test_33_v110_duplicate_episode_suffix_and_no_overwrite(self) -> None:
        from exporter import resolve_unique_output_path

        with tempfile.TemporaryDirectory() as td:
            base_p = os.path.join(td, "Show - S01E01.mkv")
            logs: list[str] = []

            p0, dup0 = resolve_unique_output_path(base_p, on_log=logs.append)
            self.assertEqual(p0, base_p)
            self.assertFalse(dup0)
            self.assertEqual(logs, [])

            with open(base_p, "wb") as f:
                f.write(b"ORIGINAL_EP_CONTENT")

            p1, dup1 = resolve_unique_output_path(base_p, on_log=logs.append)
            self.assertTrue(dup1)
            self.assertEqual(p1, os.path.join(td, "Show - S01E01_dup1.mkv"))
            self.assertTrue(any("WARNING" in ln and "_dup1" in ln for ln in logs))

            with open(p1, "wb") as f:
                f.write(b"SECOND_EP_CONTENT")

            p2, dup2 = resolve_unique_output_path(base_p, on_log=logs.append)
            self.assertTrue(dup2)
            self.assertEqual(p2, os.path.join(td, "Show - S01E01_dup2.mkv"))
            # Original file untouched
            with open(base_p, "rb") as f:
                self.assertEqual(f.read(), b"ORIGINAL_EP_CONTENT")

    def test_34_v110_missing_audio_verification_failure(self) -> None:
        tools = resolve_tool_paths(PROJECT_ROOT)
        if not tools.ffmpeg or not os.path.isfile(tools.ffmpeg) or not tools.ffprobe or not os.path.isfile(tools.ffprobe):
            self.skipTest("ffmpeg/ffprobe not available on test host")

        with tempfile.TemporaryDirectory() as td:
            # 1. Video-only MKV (no audio stream) MUST fail verify_exported_media with "Missing audio track"
            video_only_mkv = os.path.join(td, "no_audio.mkv")
            subprocess.run(
                [
                    tools.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc=duration=1.5:size=320x180:rate=24",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an", video_only_mkv,
                ],
                check=True,
                creationflags=WIN_NO_WINDOW,
            )
            with self.assertRaises(RuntimeError) as ctx:
                verify_exported_media(tools.ffprobe, video_only_mkv, expected_sub_count=0)
            self.assertIn("Missing audio track", str(ctx.exception))

            # 2. Valid video + audio MKV MUST pass
            av_mkv = os.path.join(td, "with_audio.mkv")
            subprocess.run(
                [
                    tools.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc=duration=1.5:size=320x180:rate=24",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=1.5",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", av_mkv,
                ],
                check=True,
                creationflags=WIN_NO_WINDOW,
            )
            stats = verify_exported_media(tools.ffprobe, av_mkv, expected_sub_count=0)
            self.assertGreaterEqual(int(stats["valid_audio_streams"]), 1)
            self.assertGreater(float(stats["audio_duration_sec"]), 0.0)

    def test_35_v110_subtitle_bak_backup_and_preserve_original(self) -> None:
        from exporter import backup_subtitle_file

        with tempfile.TemporaryDirectory() as td:
            srt_path = os.path.join(td, "movie.ar.srt")
            orig_content = "1\n00:00:01,000 --> 00:00:03,000\nOriginal subtitle text\n"
            with open(srt_path, "w", encoding="utf-8") as f:
                f.write(orig_content)

            bak_path = backup_subtitle_file(srt_path)
            self.assertEqual(bak_path, srt_path + ".bak")
            self.assertTrue(os.path.isfile(bak_path))
            with open(bak_path, encoding="utf-8") as fb:
                self.assertEqual(fb.read(), orig_content)

            # Mutate the .srt (simulating a second sync/shift) and verify original .bak is preserved untouched
            with open(srt_path, "w", encoding="utf-8") as f:
                f.write("1\n00:00:02,000 --> 00:00:04,000\nShifted subtitle text\n")
            bak_path_2 = backup_subtitle_file(srt_path)
            self.assertEqual(bak_path_2, bak_path)
            with open(bak_path, encoding="utf-8") as fb:
                self.assertEqual(fb.read(), orig_content)

    def test_36_v110_schema_mismatch_detection_and_settings_toggle(self) -> None:
        from models import ToolPaths
        from nonroot_scanner import NonRootScanner, SchemaMismatchError
        from app_gui import SettingsDialog
        from PySide6.QtWidgets import QApplication

        dl_root = "/sdcard/Android/data/com.hitv.savita/files/Download"
        dev = DeviceInfo("DEV_SCHEMA", "Phone", "15", 35, False, [dl_root])

        class _FakeAdb:
            def __init__(self, payload: str):
                self.payload = payload

            def shell_stdin_bytes(self, serial, script, as_root=False, timeout=60):
                return self.payload.encode("utf-8")

        with tempfile.TemporaryDirectory() as td:
            pc = ProbeCache(os.path.join(td, "schema_test.db"))

            # 1. Genuinely empty HiTV download folder -> returns [] cleanly
            empty_out = "===RAW_ENTRIES===\n===SUBS===\n===EXO===\n"
            groups_empty = NonRootScanner(adb=_FakeAdb(empty_out), probe_cache=pc).scan(dev)  # type: ignore[arg-type]
            self.assertEqual(groups_empty, [])

            # 2. Files/directories exist inside HiTV storage path, but 0 parsed items -> raises SchemaMismatchError
            changed_out = (
                "===RAW_ENTRIES===\n"
                f"{dl_root}/new_storage_v5/episode_01.bin\n"
                f"{dl_root}/catalog_v5.db\n"
                "===SUBS===\n"
                "===EXO===\n"
            )
            with self.assertRaises(SchemaMismatchError) as ctx:
                NonRootScanner(adb=_FakeAdb(changed_out), probe_cache=pc).scan(dev)  # type: ignore[arg-type]
            msg = str(ctx.exception).lower()
            self.assertIn("storage or database structure", msg)
            self.assertIn("diagnostic", msg)

        # 3. Online auto-naming toggle enabled by default in SettingsDialog with external API description
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        _app = QApplication.instance() or QApplication([])
        dlg = SettingsDialog(
            lang="en",
            container_ext="mkv",
            audio_mode="copy",
            auto_sync_subs=False,
            ffsubsync_ok=True,
            tools=ToolPaths(),
            diagnostics_cb=lambda: None,
        )
        self.assertTrue(dlg.chk_auto_identify.isChecked())
        desc_txt = dlg.lbl_auto_identify_desc.text()
        self.assertIn("Wikipedia", desc_txt)
        self.assertIn("TVMaze", desc_txt)
        dlg.close()

    def test_37_v110_hard_cancel_ffmpeg_cleans_partial_output(self) -> None:
        from adb_client import CancelledError
        from exporter import remux_media_lossless

        tools = resolve_tool_paths(PROJECT_ROOT)
        if not tools.ffmpeg or not os.path.isfile(tools.ffmpeg):
            self.skipTest("ffmpeg not available on test host")

        with tempfile.TemporaryDirectory() as td:
            sample_ts = os.path.join(td, "cancel_src.ts")
            subprocess.run(
                [
                    tools.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc=duration=4.0:size=320x180:rate=24",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=4.0",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                    "-f", "mpegts", sample_ts,
                ],
                check=True,
                creationflags=WIN_NO_WINDOW,
            )
            out_mkv = os.path.join(td, "partial_cancelled.mkv")
            seen_procs: list = []
            cancel_flag = [False]

            def _on_proc(p):
                if p is not None:
                    seen_procs.append(p)
                    cancel_flag[0] = True

            with self.assertRaises(CancelledError):
                remux_media_lossless(
                    ffmpeg_path=tools.ffmpeg,
                    ts_path=sample_ts,
                    sub_paths={},
                    out_path=out_mkv,
                    meta_title="Cancel Test",
                    container_ext="mkv",
                    audio_mode="enhanced",
                    cancel_check=lambda: cancel_flag[0],
                    on_process_start=_on_proc,
                )
            self.assertTrue(seen_procs, "Expected ffmpeg Popen process to be registered")
            self.assertIsNotNone(seen_procs[0].poll(), "Expected ffmpeg process to be terminated on cancel")
            self.assertFalse(os.path.exists(out_mkv), "Partial output file must not remain after cancel")


if __name__ == "__main__":
    unittest.main()
