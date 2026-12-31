"""4K playback pipeline, fMP4 HEVC remux, VideoToolbox transcode & side-tap tests."""

from __future__ import annotations

import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

PROJECT = Path(__file__).resolve().parents[1]
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))

import playback
from playback import (
    PlaybackManager,
    detect_ffmpeg_capabilities,
    find_ffmpeg,
    parse_tracks,
    plan_playback,
)
import subtitles


def _parse_tfdt(path: Path) -> int | None:
    data = path.read_bytes()
    idx = data.find(b"tfdt")
    if idx < 0:
        return None
    version = data[idx + 4]
    if version == 1:
        return struct.unpack(">Q", data[idx + 8 : idx + 16])[0]
    return struct.unpack(">I", data[idx + 8 : idx + 12])[0]


class ParseTracksAndPlanTests(unittest.TestCase):
    def test_parse_tracks_extracts_4k_hdr_skips_attached_pic_and_resets_sections(self):
        diagnostic = """Input #0, matroska,webm, from 'dune_4k.mkv':
  Duration: 02:35:24.00, start: 0.042000, bitrate: 24512 kb/s
  Stream #0:0: Video: png, rgb24(pc, gbr/unknown/unknown), 600x900, 90k tbr, 90k tbn (attached pic)
  Stream #0:1: Video: hevc (Main 10), yuv420p10le(tv, bt2020nc/bt2020/smpte2084, progressive), 3840x1608 [SAR 1:1 DAR 160:67], 23.98 fps, 23.98 tbr, 1k tbn (default)
  Stream #0:2(tr-TR): Audio: eac3, 48000 Hz, 5.1(side), fltp, 448 kb/s (default)
    Metadata:
      title           : Türkçe 5.1 Dublaj
  Stream #0:3(en-US): Subtitle: subrip (default)
    Metadata:
      title           : English Full
  Stream #0:4(tr-TR): Subtitle: hdmv_pgs_subtitle
  Stream #0:5(und): Subtitle: dvb_teletext
  Stream #0:6(en-US): Subtitle: dvd_subtitle
  Chapters:
    Chapter #0:0: start 0.000000, end 300.000000
      Metadata:
        title           : Chapter 1 - Caladan
    Chapter #0:1: start 300.000000, end 742.500000
      Metadata:
        title           : Çöl Fırtınası
"""
        parsed = parse_tracks(diagnostic)
        self.assertTrue(parsed["scanned"])
        self.assertEqual(parsed["videoCodec"], "hevc")
        self.assertEqual(parsed["videoIndex"], 1)
        self.assertEqual(parsed["pixelFormat"], "yuv420p10le")
        self.assertEqual((parsed["width"], parsed["height"]), (3840, 1608))
        self.assertTrue(parsed["hdr"])
        self.assertEqual(parsed["hdrFormat"], "hdr10")
        self.assertEqual(parsed["colorTransfer"], "smpte2084")
        self.assertEqual(parsed["colorPrimaries"], "bt2020")
        self.assertEqual(parsed["colorSpace"], "bt2020nc")
        self.assertEqual(parsed["bitDepth"], 10)
        self.assertAlmostEqual(parsed["fps"], 23.98, places=2)
        self.assertAlmostEqual(parsed["containerStart"], 0.042, places=3)
        self.assertEqual(parsed["bitrateKbps"], 24512)

        self.assertEqual(len(parsed["audio"]), 1)
        self.assertEqual(parsed["audio"][0]["language"], "tur")
        self.assertEqual(parsed["audio"][0]["channelCount"], 6)
        self.assertEqual(parsed["audio"][0]["title"], "Türkçe 5.1 Dublaj")

        self.assertEqual(len(parsed["subtitles"]), 4)
        self.assertEqual(parsed["subtitles"][0]["language"], "eng")
        self.assertEqual(parsed["subtitles"][0]["kind"], "text")
        self.assertEqual(parsed["subtitles"][0]["subtitleIndex"], 0)
        self.assertTrue(parsed["subtitles"][0]["supported"])
        self.assertTrue(parsed["subtitles"][0]["overlaySupported"])
        self.assertFalse(parsed["subtitles"][0]["burnInRequired"])

        # HDMV PGS supports zero-blackout RGBA PNG overlays (no forced burn-in!).
        self.assertEqual(parsed["subtitles"][1]["language"], "tur")
        self.assertEqual(parsed["subtitles"][1]["kind"], "bitmap")
        self.assertTrue(parsed["subtitles"][1]["bitmap"])
        self.assertTrue(parsed["subtitles"][1]["overlaySupported"])
        self.assertFalse(parsed["subtitles"][1]["burnInRequired"])
        self.assertEqual(parsed["subtitles"][1]["subtitleIndex"], 1)

        self.assertEqual(parsed["subtitles"][2]["kind"], "unsupported")
        self.assertFalse(parsed["subtitles"][2]["supported"])
        self.assertFalse(parsed["subtitles"][2]["overlaySupported"])

        # Non-PGS bitmap subtitle (dvd_subtitle) still requires burn-in.
        self.assertEqual(parsed["subtitles"][3]["kind"], "bitmap")
        self.assertTrue(parsed["subtitles"][3]["bitmap"])
        self.assertFalse(parsed["subtitles"][3]["overlaySupported"])
        self.assertTrue(parsed["subtitles"][3]["burnInRequired"])
        # Chapter title MUST NOT bleed into the preceding subtitle stream.
        self.assertEqual(parsed["subtitles"][3]["title"], "")

        # Chapters parsed cleanly with exact timestamps and Turkish titles.
        self.assertEqual(parsed["chapters"], [
            {"index": 0, "start": 0.0, "end": 300.0, "title": "Chapter 1 - Caladan"},
            {"index": 1, "start": 300.0, "end": 742.5, "title": "Çöl Fırtınası"},
        ])

    def test_parse_tracks_detects_dolby_vision_and_hlg(self):
        dovi8_diag = """  Stream #0:0: Video: hevc (Main 10), yuv420p10le(tv, bt2020nc/bt2020/smpte2084), 3840x2160, 24 fps
    Side data:
      DOVI configuration record: version: 1.0, profile: 8, level: 6, rpu flag: 1, el flag: 0, bl flag: 1, compatibility id: 1
"""
        dovi8 = parse_tracks(dovi8_diag)
        self.assertTrue(dovi8["hdr"])
        self.assertEqual(dovi8["hdrFormat"], "dovi")
        self.assertEqual(dovi8["doviProfile"], 8)
        self.assertEqual(dovi8["doviCompatId"], 1)
        self.assertFalse(dovi8["doviHasEl"])
        self.assertEqual((dovi8["width"], dovi8["height"]), (3840, 2160))

        dovi7_diag = """  Stream #0:0: Video: hevc (Main 10), yuv420p10le(tv, bt2020nc/bt2020/smpte2084), 3840x2160, 23.98 fps
    Side data:
      DOVI configuration record: version: 1.0, profile: 7, level: 6, rpu flag: 1, el_present_flag: 1, bl flag: 1, bl_signal_compatibility_id: 6
"""
        dovi7 = parse_tracks(dovi7_diag)
        self.assertTrue(dovi7["hdr"])
        self.assertEqual(dovi7["hdrFormat"], "dovi")
        self.assertEqual(dovi7["doviProfile"], 7)
        self.assertEqual(dovi7["doviCompatId"], 6)
        self.assertTrue(dovi7["doviHasEl"])

        dovi5_diag = """  Stream #0:0: Video: hevc (Main 10), yuv420p10le(tv), 3840x2160, 24 fps
    Side data:
      DOVI configuration record: version: 1.0, profile: 5, level: 6, rpu flag: 1, el flag: 0, bl flag: 1, compatibility id: 0
"""
        dovi5 = parse_tracks(dovi5_diag)
        self.assertTrue(dovi5["hdr"])
        self.assertEqual(dovi5["hdrFormat"], "dovi")
        self.assertEqual(dovi5["doviProfile"], 5)
        self.assertEqual(dovi5["doviCompatId"], 0)
        self.assertFalse(dovi5["doviHasEl"])

        hlg_diag = "  Stream #0:0: Video: hevc (Main 10), yuv420p10le(tv, bt2020nc/bt2020/arib-std-b67), 3840x2160, 50 fps\n"
        hlg = parse_tracks(hlg_diag)
        self.assertTrue(hlg["hdr"])
        self.assertEqual(hlg["hdrFormat"], "hlg")
        self.assertIsNone(hlg["doviProfile"])
        self.assertIsNone(hlg["doviCompatId"])
        self.assertFalse(hlg["doviHasEl"])

    def test_dolby_vision_max_quality_fast_probe_and_fmp4_command_options(self):
        macos_caps = {"hevc": True, "hevc10": True, "fmp4": True}
        firefox_caps = {"hevc": False, "hevc10": False, "fmp4": True}
        mac_ff = {
            "hevc_videotoolbox": True,
            "h264_videotoolbox": True,
            "aac_at": True,
            "libx264": True,
            "zscale": True,
            "tonemap": True,
            "dovi_rpu": True,
            "noise": True,
        }

        # 1. 'max' quality maps to full native source quality with ZERO downscale.
        dovi7_video = {
            "scanned": True,
            "videoCodec": "hevc",
            "pixelFormat": "yuv420p10le",
            "width": 3840,
            "height": 1608,
            "hdr": True,
            "hdrFormat": "dovi",
            "colorTransfer": "smpte2084",
            "bitDepth": 10,
            "doviProfile": 7,
            "doviCompatId": 6,
            "doviHasEl": True,
        }
        p_dv7 = plan_playback("remux", "max", dovi7_video, macos_caps, mac_ff)
        self.assertEqual(p_dv7["mode"], "remux")
        self.assertEqual(p_dv7["packaging"], "fmp4")
        self.assertEqual(p_dv7["video_tag"], "hvc1")
        self.assertEqual(p_dv7["video_bsf"], "dovi_rpu=strip=1")
        self.assertTrue(p_dv7["fast_probe"])
        self.assertIsNone(p_dv7["scale_filter"])
        self.assertEqual((p_dv7["target_width"], p_dv7["target_height"]), (3840, 1608))

        # 2. Dolby Vision Profile 5 with hevc10 => remux with -tag:v dvh1.
        dovi5_video = dict(dovi7_video, doviProfile=5, doviCompatId=0, doviHasEl=False, colorTransfer="")
        p_dv5 = plan_playback("remux", "max", dovi5_video, macos_caps, mac_ff)
        self.assertEqual(p_dv5["mode"], "remux")
        self.assertEqual(p_dv5["video_tag"], "dvh1")
        self.assertEqual(p_dv5["video_bsf"], "")

        # 3. Dolby Vision Profile 8 (compat_id == 1) => remux with -c:v copy -tag:v hvc1 (no strip).
        dovi8_video = dict(dovi7_video, doviProfile=8, doviCompatId=1, doviHasEl=False)
        p_dv8 = plan_playback("remux", "max", dovi8_video, macos_caps, mac_ff)
        self.assertEqual(p_dv8["mode"], "remux")
        self.assertEqual(p_dv8["video_tag"], "hvc1")
        self.assertEqual(p_dv8["video_bsf"], "")

        # 4. Dolby Vision HDR->SDR fallback transcode MUST enable tonemap for both smpte2084 and "".
        for vinfo in (dovi8_video, dovi5_video):
            p_sdr = plan_playback("remux", "max", vinfo, firefox_caps, mac_ff)
            self.assertEqual(p_sdr["mode"], "transcode")
            self.assertEqual(p_sdr["output_codec"], "h264")
            self.assertFalse(p_sdr["output_hdr"])
            self.assertTrue(p_sdr["tonemap"], vinfo)

        # 5. Verify _command() emits -max_interleave_delta 0, -hls_segment_options,
        #    dovi_rpu=strip=1, and fast_probe 2M/5M vs unprobed 10M/20M!
        with tempfile.TemporaryDirectory() as tmp:
            mgr = PlaybackManager(Path(tmp), ffmpeg_path="/usr/bin/true")
            try:
                mgr._ffmpeg = "/usr/bin/true"
                mgr._ffmpeg_caps = dict(mac_ff)

                cmd_dv7 = mgr._command("local.mkv", Path(tmp), "remux", 0, False, plan=p_dv7)
                self.assertEqual(cmd_dv7[cmd_dv7.index("-bsf:v") + 1], "dovi_rpu=strip=1")
                self.assertEqual(cmd_dv7[cmd_dv7.index("-tag:v") + 1], "hvc1")
                self.assertEqual(cmd_dv7[cmd_dv7.index("-max_interleave_delta") + 1], "0")
                self.assertLess(cmd_dv7.index("-max_interleave_delta"), cmd_dv7.index("-f"))
                self.assertEqual(
                    cmd_dv7[cmd_dv7.index("-hls_segment_options") + 1],
                    "movflags=+negative_cts_offsets:use_editlist=0",
                )
                self.assertEqual(cmd_dv7[cmd_dv7.index("-analyzeduration") + 1], "2000000")
                self.assertEqual(cmd_dv7[cmd_dv7.index("-probesize") + 1], "5000000")

                # Seeking chains open-GOP RASL drop filter alongside dovi_rpu=strip=1.
                cmd_dv7_seek = mgr._command("local.mkv", Path(tmp), "remux", 12.5, False, plan=p_dv7)
                self.assertEqual(
                    cmd_dv7_seek[cmd_dv7_seek.index("-bsf:v") + 1],
                    "dovi_rpu=strip=1,noise=drop='lt(pts,startpts)'",
                )

                # Unprobed fallback keeps 10M / 20M.
                unprobed_plan = plan_playback(
                    "remux", "original", dict(dovi8_video, scanned=False), macos_caps, mac_ff
                )
                cmd_unprobed = mgr._command("local.mkv", Path(tmp), "remux", 0, False, plan=unprobed_plan)
                self.assertEqual(cmd_unprobed[cmd_unprobed.index("-analyzeduration") + 1], "10000000")
                self.assertEqual(cmd_unprobed[cmd_unprobed.index("-probesize") + 1], "20000000")

                # Explicit PGS track without burn-in stays remux (no -filter_complex!).
                cmd_pgs = mgr._command(
                    "local.mkv", Path(tmp), "remux", 0, False,
                    subtitle_index=4, subtitle_codec="hdmv_pgs_subtitle",
                )
                self.assertNotIn("-filter_complex", cmd_pgs)
                self.assertIn("copy", cmd_pgs)
            finally:
                mgr.close()

    def test_plan_playback_matrix(self):
        dune = {
            "videoCodec": "hevc",
            "pixelFormat": "yuv420p10le",
            "width": 3840,
            "height": 1608,
            "hdr": True,
            "hdrFormat": "hdr10",
            "colorTransfer": "smpte2084",
            "bitDepth": 10,
        }
        macos_caps = {"hevc": True, "hevc10": True, "fmp4": True, "av1": True, "vp9": True, "dpr": 2}
        mac_ff = {
            "hevc_videotoolbox": True,
            "h264_videotoolbox": True,
            "aac_at": True,
            "libx264": True,
            "zscale": True,
            "tonemap": True,
        }
        linux_ff = {
            "hevc_videotoolbox": False,
            "h264_videotoolbox": False,
            "aac_at": False,
            "libx264": True,
            "zscale": True,
            "tonemap": True,
        }

        # 1. macOS WKWebView + Original quality => zero-reencode 4K fMP4 HEVC copy!
        p1 = plan_playback("remux", "original", dune, macos_caps, mac_ff)
        self.assertEqual(p1["mode"], "remux")
        self.assertEqual(p1["packaging"], "fmp4")
        self.assertEqual(p1["video_encoder"], "copy")
        self.assertEqual(p1["video_tag"], "hvc1")
        self.assertEqual(p1["output_codec"], "hevc")
        self.assertTrue(p1["output_hdr"])
        self.assertIsNone(p1["scale_filter"])
        self.assertEqual((p1["target_width"], p1["target_height"]), (3840, 1608))

        # 2. macOS WKWebView + explicit 1080p => hardware hevc_videotoolbox preserving HDR10!
        p2 = plan_playback("remux", "1080p", dune, macos_caps, mac_ff)
        self.assertEqual(p2["mode"], "transcode")
        self.assertEqual(p2["video_encoder"], "hevc_videotoolbox")
        self.assertEqual(p2["packaging"], "fmp4")
        self.assertTrue(p2["output_hdr"])
        self.assertEqual((p2["target_width"], p2["target_height"]), (1920, 804))
        self.assertIn("min(1920,iw)", p2["scale_filter"])

        # 3. macOS WKWebView + bitmap PGS burn-in + Original => FULL 4K hevc_videotoolbox!
        p3 = plan_playback("remux", "original", dune, macos_caps, mac_ff, bitmap_subtitle=True)
        self.assertEqual(p3["mode"], "transcode")
        self.assertEqual(p3["video_encoder"], "hevc_videotoolbox")
        self.assertIsNone(p3["scale_filter"])
        self.assertEqual((p3["target_width"], p3["target_height"]), (3840, 1608))

        # 4. Non-HEVC browser + Original => 4K h264_videotoolbox with HDR->SDR tone-mapping (NO 720p crush!)
        firefox_caps = {"hevc": False, "hevc10": False, "fmp4": True}
        p4 = plan_playback("remux", "original", dune, firefox_caps, mac_ff)
        self.assertEqual(p4["mode"], "transcode")
        self.assertEqual(p4["video_encoder"], "h264_videotoolbox")
        self.assertEqual(p4["output_codec"], "h264")
        self.assertFalse(p4["output_hdr"])
        self.assertTrue(p4["tonemap"])
        self.assertIsNone(p4["scale_filter"])
        self.assertEqual((p4["target_width"], p4["target_height"]), (3840, 1608))
        self.assertEqual(p4["tier"], "4k")

        # 5. Software libx264 fallback has no -tune zerolatency or -threads 2 or 720p crush!
        p5 = plan_playback("remux", "original", dune, firefox_caps, linux_ff)
        self.assertEqual(p5["video_encoder"], "libx264")
        self.assertIsNone(p5["scale_filter"])
        with tempfile.TemporaryDirectory() as tmp:
            mgr = PlaybackManager(Path(tmp), ffmpeg_path="/usr/bin/true")
            try:
                mgr._ffmpeg = "/usr/bin/true"
                mgr._ffmpeg_caps = dict(linux_ff)
                cmd = mgr._command("local.mkv", Path(tmp), "transcode", 0, False, plan=p5)
                self.assertNotIn("zerolatency", cmd)
                self.assertNotIn("1280", " ".join(cmd))
                self.assertIn("libx264", cmd)
                t_idx = cmd.index("-threads")
                self.assertEqual(cmd[t_idx + 1], "0")
            finally:
                mgr.close()

        # 6. Legacy caller (capabilities=None) on H.264 8-bit (including nv12!) keeps MPEG-TS remux for compat.
        for pix in ("yuv420p", "yuvj420p", "nv12"):
            h264_4k = {"videoCodec": "avc1", "pixelFormat": pix, "width": 3840, "height": 2160}
            p6 = plan_playback("remux", "original", h264_4k, None, mac_ff)
            self.assertEqual(p6["mode"], "remux", pix)
            self.assertEqual(p6["packaging"], "mpegts", pix)
            self.assertEqual(p6["video_encoder"], "copy", pix)
            self.assertFalse(p6["preserve_10bit"], pix)

        # 7. Invalid quality raises ValueError.
        with self.assertRaises(ValueError):
            plan_playback("remux", "480p", h264_4k, macos_caps, mac_ff)

    def test_enable_sidetap_false_omits_subs_mks_prewarm_and_probe_args(self):
        sample_subs = [
            {
                "index": 2,
                "codec": "subrip",
                "kind": "text",
                "bitmap": False,
                "overlaySupported": True,
                "burnInRequired": False,
                "language": "tur",
                "title": "Türkçe",
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            mgr = PlaybackManager(Path(tmp), ffmpeg_path="/usr/bin/true")
            try:
                # Pre-warm thread should start for a valid executable and finish cleanly.
                self.assertIsNotNone(mgr._caps_thread)
                mgr._caps_thread.join(timeout=5)
                self.assertFalse(mgr._caps_thread.is_alive())
                self.assertIsNotNone(mgr._ffmpeg_caps)

                tmap_off: dict[int, int] = {}
                cmd_off = mgr._command(
                    "local.mkv", Path(tmp), "remux", 11.762, False,
                    sidetap_tracks=sample_subs,
                    sidetap_track_map=tmap_off,
                    enable_sidetap=False,
                )
                self.assertFalse(any("subs.mks" in str(arg) for arg in cmd_off), cmd_off)
                self.assertEqual(tmap_off, {})

                tmap_on: dict[int, int] = {}
                cmd_on = mgr._command(
                    "local.mkv", Path(tmp), "remux", 11.762, False,
                    sidetap_tracks=sample_subs,
                    sidetap_track_map=tmap_on,
                    enable_sidetap=True,
                )
                self.assertTrue(any("subs.mks" in str(arg) for arg in cmd_on), cmd_on)
                self.assertEqual(tmap_on, {1: 2})

                # Verify probe() uses faster 4M / 10M limits.
                fake_proc = mock.Mock(stderr=b"")
                with mock.patch.object(playback.subprocess, "run", return_value=fake_proc) as mock_run:
                    mgr.probe("http://example.invalid/movie.mkv")
                probe_cmd = mock_run.call_args[0][0]
                self.assertEqual(probe_cmd[probe_cmd.index("-analyzeduration") + 1], "4000000")
                self.assertEqual(probe_cmd[probe_cmd.index("-probesize") + 1], "10000000")
            finally:
                mgr.close()

        # When FFmpeg is unavailable, __init__ must not spawn a pre-warm thread.
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(playback, "find_ffmpeg", return_value=None):
                mgr_none = PlaybackManager(Path(tmp))
                try:
                    self.assertIsNone(mgr_none._ffmpeg)
                    self.assertIsNone(mgr_none._caps_thread)
                finally:
                    mgr_none.close()


class Real4KPlaybackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ffmpeg = find_ffmpeg()
        if not cls.ffmpeg:
            raise unittest.SkipTest("FFmpeg is not installed")
        cls.fcaps = detect_ffmpeg_capabilities(cls.ffmpeg)
        cls.temp = tempfile.TemporaryDirectory(prefix="mavie-4k-test-")
        cls.root = Path(cls.temp.name)

        # Subtitle 1: Turkish UTF-8 SRT (5s GOP alignment test cues across 0..12s)
        cls.tr_utf8 = cls.root / "tr_utf8.srt"
        cls.tr_utf8.write_text(
            "1\n00:00:01,000 --> 00:00:03,000\nÇöl gezegeni Arrakis: ğüşiöçĞÜŞİÖÇ\n\n"
            "2\n00:00:06,000 --> 00:00:08,500\nKorkmamalıyım, korku akıl katilidir.\n\n"
            "3\n00:00:09,500 --> 00:00:11,500\nBaharat akmalı ŞĞİÖÜç.\n",
            encoding="utf-8",
        )
        # Subtitle 2: Raw Windows-1254 (CP1254) Turkish SRT (would crash naive ffmpeg -c:s webvtt!)
        cls.tr_cp1254 = cls.root / "tr_cp1254.srt"
        cls.tr_cp1254.write_bytes(
            (
                "1\r\n00:00:01,500 --> 00:00:03,500\r\nTürkçe CP1254: ğüşiöçĞÜŞİÖÇ\r\n\r\n"
                "2\r\n00:00:06,500 --> 00:00:09,000\r\nİkinci satır ışıl ışıl\r\n"
            ).encode("cp1254")
        )
        # Subtitle 3: English ASS
        cls.en_ass = cls.root / "en.ass"
        cls.en_ass.write_text(
            "[Script Info]\nScriptType: v4.00+\nPlayResX: 1920\nPlayResY: 1080\n\n"
            "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
            "Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H64000000,0,0,0,0,100,100,0,0,1,2,0,2,10,10,10,1\n\n"
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            "Dialogue: 0,0:00:01.00,0:00:03.50,Default,,0,0,0,,{\\an8}DUNE PART ONE\n"
            "Dialogue: 0,0:00:06.00,0:00:09.00,Default,,0,0,0,,{\\i1}Fear is the mind-killer.{\\i0}\n",
            encoding="utf-8",
        )

        # Build realistic 12s 4K CinemaScope (3840x1608) 10-bit HEVC HDR10 + EAC3 5.1 + 3 subs MKV (5s GOP = 120 frames @ 24fps)
        cls.dune_4k = cls.root / "dune_4k_hdr10.mkv"
        if cls.fcaps.get("hevc_videotoolbox"):
            v_enc = [
                "-vf", "setparams=color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc:range=tv",
                "-c:v", "hevc_videotoolbox", "-profile:v", "main10", "-pix_fmt", "p010le",
                "-b:v", "12M", "-g", "120",
                "-color_primaries", "bt2020", "-color_trc", "smpte2084", "-colorspace", "bt2020nc",
            ]
        else:
            v_enc = [
                "-vf", "setparams=color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc:range=tv",
                "-c:v", "libx265", "-preset", "ultrafast", "-pix_fmt", "yuv420p10le",
                "-x265-params", "log-level=error:keyint=120:min-keyint=120:scenecut=0:hdr10=1:repeat-headers=1:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc",
                "-color_primaries", "bt2020", "-color_trc", "smpte2084", "-colorspace", "bt2020nc",
            ]
        subprocess.run(
            [
                cls.ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "testsrc2=size=3840x1608:rate=24:duration=12",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=12",
                "-i", str(cls.tr_utf8),
                "-i", str(cls.tr_cp1254),
                "-i", str(cls.en_ass),
                "-map", "0:v:0", "-map", "1:a:0", "-map", "2:s:0", "-map", "3:s:0", "-map", "4:s:0",
                *v_enc,
                "-c:a", "eac3", "-ac", "6", "-b:a", "384k",
                "-c:s", "copy",
                "-metadata:s:a:0", "language=eng",
                "-metadata:s:s:0", "language=tur", "-metadata:s:s:0", "title=Türkçe UTF-8",
                "-metadata:s:s:1", "language=tur", "-metadata:s:s:1", "title=Türkçe CP1254",
                "-metadata:s:s:2", "language=eng", "-metadata:s:s:2", "title=English ASS",
                str(cls.dune_4k),
            ],
            check=True,
            timeout=90,
        )

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "temp"):
            cls.temp.cleanup()

    def _probe_segment(self, directory: Path, seg_name: str, packaging: str) -> str:
        if packaging == "fmp4":
            combo = directory / f"_probe_{seg_name}.mp4"
            combo.write_bytes((directory / "init.mp4").read_bytes() + (directory / seg_name).read_bytes())
            target = combo
        else:
            target = directory / seg_name
        return subprocess.run(
            [self.ffmpeg, "-hide_banner", "-i", str(target)],
            capture_output=True, text=True, timeout=20,
        ).stderr

    def test_4k_hevc_10bit_zero_reencode_fmp4_remux_and_sidetap_cues(self):
        cleanup_calls: list[tuple[str, bool]] = []
        with tempfile.TemporaryDirectory() as tmp:
            mgr = PlaybackManager(
                Path(tmp),
                self.ffmpeg,
                on_session_cleanup=lambda sid, eof: cleanup_calls.append((sid, eof)),
            )
            store = subtitles.SubtitleStore()
            try:
                probed = mgr.probe(str(self.dune_4k))
                self.assertTrue(probed["scanned"])
                self.assertEqual(probed["videoCodec"], "hevc")
                self.assertEqual((probed["width"], probed["height"]), (3840, 1608))
                self.assertEqual(probed["bitDepth"], 10)
                self.assertTrue(probed["hdr"], probed)
                self.assertEqual(probed["hdrFormat"], "hdr10", probed)
                self.assertEqual(len(probed["subtitles"]), 3)
                self.assertEqual(probed["audio"][0]["channelCount"], 6)

                macos_caps = {"hevc": True, "hevc10": True, "fmp4": True}
                res = mgr.start(
                    str(self.dune_4k),
                    mode="remux",
                    start=0,
                    duration=12,
                    quality="original",
                    capabilities=macos_caps,
                    video_info=probed,
                    subtitle_tracks=probed["subtitles"],
                )
                sid = res["sessionId"]
                self.assertEqual(res["mode"], "remux")
                self.assertEqual(res["url"], f"/media/{sid}/index.m3u8")
                self.assertEqual(res["videoInfo"]["packaging"], "fmp4")
                self.assertEqual(res["videoInfo"]["encoder"], "copy")
                self.assertEqual(res["videoInfo"]["codec"], "hevc")
                self.assertEqual((res["videoInfo"]["targetWidth"], res["videoInfo"]["targetHeight"]), (3840, 1608))
                self.assertAlmostEqual(res["actualStartOffset"], 0.0, delta=0.1)

                # Decoupled: no legacy master.m3u8 or index_vtt.m3u8!
                with self.assertRaises(FileNotFoundError):
                    mgr.get_file(sid, "master.m3u8")
                with self.assertRaises(FileNotFoundError):
                    mgr.get_file(sid, "index_vtt.m3u8")
                # Security: private side-tap / diagnostics must NOT be served by get_file!
                for forbidden in ("subs.mks", "start_pts.txt", "ffmpeg.log", "../config.json"):
                    with self.assertRaises(FileNotFoundError):
                        mgr.get_file(sid, forbidden)

                playlist = mgr.get_file(sid, "index.m3u8").read_text(encoding="utf-8")
                self.assertIn('#EXT-X-MAP:URI="init.mp4"', playlist)
                seg0 = next(l.strip() for l in playlist.splitlines() if l.strip() and not l.startswith("#"))
                self.assertTrue(seg0.endswith(".m4s"))
                self.assertTrue(mgr.get_file(sid, "init.mp4").stat().st_size > 0)
                self.assertEqual(_parse_tfdt(mgr.get_file(sid, seg0)), 0)

                seg_info = self._probe_segment(mgr.get_file(sid, "init.mp4").parent, seg0, "fmp4")
                self.assertIn("3840x1608", seg_info)
                self.assertIn("hevc", seg_info.lower())
                self.assertIn("hvc1", seg_info.lower())
                self.assertIn("aac", seg_info.lower())
                self.assertIn("stereo", seg_info.lower())

                # Verify decoupled subs.mks captured ALL 3 tracks including raw CP1254 without crashing!
                tap = res["sidetap"]
                self.assertIsNotNone(tap)
                self.assertEqual(len(tap["trackMap"]), 3)
                store.register_session(
                    sid, "vod:dune4k", tap["path"], tap["trackMap"],
                    start_offset=res["actualStartOffset"],
                    track_languages={t["index"]: t["language"] for t in tap["tracks"]},
                )
                # Wait briefly for FFmpeg to finish writing 12s (takes <0.5s on remux)
                sess = mgr._sessions[sid]
                sess.process.wait(timeout=15)
                self.assertEqual(sess.process.returncode, 0)

                # Track 0: UTF-8 TR SRT
                cues_utf8 = store.get_cues("vod:dune4k", f"stream:{probed['subtitles'][0]['index']}", session_id=sid)
                self.assertTrue(any("ğüşiöçĞÜŞİÖÇ" in c["text"] for c in cues_utf8["cues"]), cues_utf8)
                # Track 1: Raw CP1254 TR SRT decoded cleanly!
                cues_cp1254 = store.get_cues("vod:dune4k", f"stream:{probed['subtitles'][1]['index']}", session_id=sid)
                self.assertTrue(any("ğüşiöçĞÜŞİÖÇ" in c["text"] for c in cues_cp1254["cues"]), cues_cp1254)
                # Track 2: English ASS with {\an8} top alignment!
                cues_ass = store.get_cues("vod:dune4k", f"stream:{probed['subtitles'][2]['index']}", session_id=sid)
                self.assertTrue(any(c["align"] == "top" and "DUNE PART ONE" in c["text"] for c in cues_ass["cues"]), cues_ass)

                mgr.stop(sid)
                self.assertEqual(len(cleanup_calls), 1)
                self.assertEqual(cleanup_calls[0][0], sid)
            finally:
                mgr.close()

    def test_seek_actual_start_offset_av_sync_and_absolute_sidetap_timestamps(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr = PlaybackManager(Path(tmp), self.ffmpeg)
            store = subtitles.SubtitleStore()
            try:
                probed = mgr.probe(str(self.dune_4k))
                macos_caps = {"hevc": True, "hevc10": True, "fmp4": True}

                # 1. fMP4 remux seek to 7.5s on a 5s GOP (keyframes at 0s, 5s, 10s) => snaps to 5.0s!
                res = mgr.start(
                    str(self.dune_4k),
                    mode="remux",
                    start=7.5,
                    duration=12,
                    quality="original",
                    capabilities=macos_caps,
                    video_info=probed,
                    subtitle_tracks=probed["subtitles"],
                )
                sid = res["sessionId"]
                self.assertEqual(res["startOffset"], 7.5)
                self.assertAlmostEqual(res["actualStartOffset"], 5.0, delta=0.25)

                seg0_path = mgr.get_file(sid, "seg_000000000.m4s")
                # Output 1 MUST start at tfdt=0 so video.currentTime starts at 0 (no double offset!)
                self.assertEqual(_parse_tfdt(seg0_path), 0)
                seg_info = self._probe_segment(seg0_path.parent, "seg_000000000.m4s", "fmp4")
                # Audio start must align near 0.0s thanks to -noaccurate_seek (NOT 2.5s silence!)
                audio_line = next(l for l in seg_info.splitlines() if "Audio:" in l)
                m_start = re.search(r"start\s+([0-9.]+)", audio_line)
                if m_start:
                    self.assertLess(float(m_start[1]), 0.3, audio_line)

                # Verify subs.mks kept exact absolute movie cue timestamps (6.0s and 9.5s)!
                tap = res["sidetap"]
                store.register_session(sid, "vod:seek", tap["path"], tap["trackMap"], start_offset=res["actualStartOffset"])
                mgr._sessions[sid].process.wait(timeout=15)
                cues = store.get_cues("vod:seek", f"stream:{probed['subtitles'][0]['index']}", session_id=sid)["cues"]
                starts = [round(c["start"], 1) for c in cues]
                self.assertTrue(any(abs(s - 6.0) <= 0.2 for s in starts), starts)
                self.assertTrue(any(abs(s - 9.5) <= 0.2 for s in starts), starts)
                mgr.stop(sid)

                # 2. Transcode seek to 7.5s trims accurately to 7.5s!
                res_tx = mgr.start(
                    str(self.dune_4k),
                    mode="transcode",
                    start=7.5,
                    duration=12,
                    quality="1080p",
                    capabilities=macos_caps,
                    video_info=probed,
                    subtitle_tracks=probed["subtitles"],
                )
                self.assertEqual(res_tx["mode"], "transcode")
                self.assertAlmostEqual(res_tx["actualStartOffset"], 7.5, delta=0.1)
                seg0_tx = mgr.get_file(res_tx["sessionId"], "seg_000000000.m4s")
                self.assertEqual(_parse_tfdt(seg0_tx), 0)
                mgr.stop(res_tx["sessionId"])
            finally:
                mgr.close()

    def test_4k_transcode_preserves_resolution_hdr_tonemap_and_quality_ladder(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr = PlaybackManager(Path(tmp), self.ffmpeg)
            try:
                probed = mgr.probe(str(self.dune_4k))
                self.assertTrue(probed["hdr"])
                probed_hdr = probed

                # 1. Non-HEVC client + Original quality => FULL 3840x1608 H.264 BT.709 SDR (NOT 1280x536!)
                non_hevc = {"hevc": False, "hevc10": False, "fmp4": True}
                res_4k_h264 = mgr.start(
                    str(self.dune_4k),
                    mode="remux",
                    start=0,
                    duration=12,
                    quality="original",
                    capabilities=non_hevc,
                    video_info=probed_hdr,
                )
                self.assertEqual(res_4k_h264["mode"], "transcode")
                self.assertEqual(res_4k_h264["videoInfo"]["codec"], "h264")
                self.assertFalse(res_4k_h264["videoInfo"]["hdr"])
                seg_dir = mgr.get_file(res_4k_h264["sessionId"], "init.mp4").parent
                seg_info = self._probe_segment(seg_dir, "seg_000000000.m4s", "fmp4")
                self.assertIn("3840x1608", seg_info)
                self.assertIn("h264", seg_info.lower())
                self.assertIn("yuv420p", seg_info.lower())
                self.assertIn("bt709", seg_info.lower())
                self.assertNotIn("smpte2084", seg_info.lower())
                mgr.stop(res_4k_h264["sessionId"])

                # 2. Explicit 1080p quality => 1920x804
                macos_caps = {"hevc": True, "hevc10": True, "fmp4": True}
                res_1080 = mgr.start(
                    str(self.dune_4k),
                    mode="remux",
                    start=0,
                    duration=12,
                    quality="1080p",
                    capabilities=macos_caps,
                    video_info=probed_hdr,
                )
                self.assertEqual(res_1080["mode"], "transcode")
                seg_dir_1080 = mgr.get_file(res_1080["sessionId"], "init.mp4").parent
                info_1080 = self._probe_segment(seg_dir_1080, "seg_000000000.m4s", "fmp4")
                self.assertIn("1920x804", info_1080)
                if self.fcaps.get("hevc_videotoolbox"):
                    self.assertEqual(res_1080["videoInfo"]["encoder"], "hevc_videotoolbox")
                    self.assertIn("hevc", info_1080.lower())
                    self.assertIn("smpte2084", info_1080.lower())
                mgr.stop(res_1080["sessionId"])

                # 3. Explicit 720p quality => 1280x536
                res_720 = mgr.start(
                    str(self.dune_4k),
                    mode="remux",
                    start=0,
                    duration=12,
                    quality="720p",
                    capabilities=macos_caps,
                    video_info=probed_hdr,
                )
                seg_dir_720 = mgr.get_file(res_720["sessionId"], "init.mp4").parent
                info_720 = self._probe_segment(seg_dir_720, "seg_000000000.m4s", "fmp4")
                self.assertIn("1280x536", info_720)
                mgr.stop(res_720["sessionId"])
            finally:
                mgr.close()

    def test_bitmap_burnin_command_uses_scale2ref_and_keeps_4k_on_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr = PlaybackManager(Path(tmp), self.ffmpeg)
            try:
                probed = {
                    "videoCodec": "hevc", "pixelFormat": "yuv420p10le",
                    "width": 3840, "height": 1608, "hdr": True, "hdrFormat": "hdr10", "bitDepth": 10,
                }
                macos_caps = {"hevc": True, "hevc10": True, "fmp4": True}
                plan = plan_playback("remux", "original", probed, macos_caps, mgr.capabilities, bitmap_subtitle=True)
                cmd = mgr._command(
                    str(self.dune_4k), Path(tmp), "transcode", 0, False,
                    subtitle_index=4, subtitle_codec="hdmv_pgs_subtitle", plan=plan,
                )
                fc = cmd[cmd.index("-filter_complex") + 1]
                self.assertIn("[0:4][base]scale2ref[sub][vid]", fc)
                self.assertIn("overlay=eof_action=pass:shortest=0", fc)
                self.assertNotIn("1280", fc)
                self.assertNotIn("720", fc)
            finally:
                mgr.close()

    @staticmethod
    def _build_minimal_pgs_sup(out_path: Path) -> None:
        """Build a valid 2-event HDMV PGS (.sup) stream: display 20x10 box at 1.0s, clear at 4.0s."""
        def seg(pts_90k: int, seg_type: int, payload: bytes) -> bytes:
            return b"PG" + struct.pack(">IIBH", pts_90k, 0, seg_type, len(payload)) + payload

        # Event 1 @ 1.0s (90000 ticks): 1920x1080 screen, 20x10 solid white-ish object at (100, 900)
        # PCS layout: width(2), height(2), fps(1), comp_num(2), comp_state(1),
        # palette_update(1), palette_id(1), num_objs(1), obj_id(2), win_id(1), cropped(1), x(2), y(2)
        t1 = 90000
        pcs1 = struct.pack(">HHBHBBBBHBBHH", 1920, 1080, 0x10, 1, 0x80, 0, 0, 1, 0, 0, 0, 100, 900)
        wds1 = struct.pack(">BBHHHH", 1, 0, 100, 900, 20, 10)
        # Palette ID 0, version 0, entry 1: Y=235, Cr=128, Cb=128, Alpha=255
        pds1 = struct.pack(">BBBBBB", 0, 0, 1, 235, 128, 128) + bytes([255])
        # RLE for 20x10 pixels of color 1: each line = (0x00, 0x80 | 20, 1, 0x00, 0x00)
        rle_line = bytes([0x00, 0x80 | 20, 1, 0x00, 0x00])
        rle = rle_line * 10
        ods_data = struct.pack(">HH", 20, 10) + rle
        ods1 = struct.pack(">HBB", 0, 0, 0xC0) + len(ods_data).to_bytes(3, "big") + ods_data

        # Event 2 @ 4.0s (360000 ticks): empty PCS clear-screen event
        t2 = 360000
        pcs2 = struct.pack(">HHBHBBBB", 1920, 1080, 0x10, 2, 0x00, 0, 0, 0)

        data = (
            seg(t1, 0x16, pcs1)
            + seg(t1, 0x17, wds1)
            + seg(t1, 0x14, pds1)
            + seg(t1, 0x15, ods1)
            + seg(t1, 0x80, b"")
            + seg(t2, 0x16, pcs2)
            + seg(t2, 0x80, b"")
        )
        out_path.write_bytes(data)

    def test_31_sparse_subs_fmp4_continuous_audio_zero_elst_seeks_and_media_window(self):
        # Build a realistic 75s HEVC 10-bit B-frame (bframes=3) + EAC3 5.1 + 31 sparse subs
        # + embedded MKV chapters fixture so we can verify seek=0, 12.5, and 68.7!
        mkv_31 = self.root / "dune_31subs_75s.mkv"
        sub_inputs: list[str] = []
        sub_maps: list[str] = []
        for i in range(31):
            sp = self.root / f"sparse_{i}.srt"
            if i == 0:
                sp.write_text(
                    "1\n00:00:01,000 --> 00:00:03,000\nArrakis açılış\n\n"
                    "2\n00:00:14,000 --> 00:00:16,000\nOrta sahne\n\n"
                    "3\n00:01:10,000 --> 00:01:13,000\nFinal sahnesi\n",
                    encoding="utf-8",
                )
            else:
                # Sparse late cues at 71s to maximize interleaving pressure!
                sp.write_text(
                    f"1\n00:01:11,000 --> 00:01:13,000\nSparse track {i}\n",
                    encoding="utf-8",
                )
            sub_inputs += ["-i", str(sp)]
            sub_maps += ["-map", f"{i + 2}:s:0"]

        meta_file = self.root / "chapters.ffmeta"
        meta_file.write_text(
            ";FFMETADATA1\n"
            "[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=30000\ntitle=Bölüm 1 - Caladan\n"
            "[CHAPTER]\nTIMEBASE=1/1000\nSTART=30000\nEND=75000\ntitle=Bölüm 2 - Arrakis\n",
            encoding="utf-8",
        )
        subprocess.run(
            [
                self.ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "testsrc2=size=320x160:rate=24:duration=75",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=75",
                *sub_inputs,
                "-i", str(meta_file),
                "-map_metadata", str(33),
                "-map_chapters", str(33),
                "-map", "0:v:0", "-map", "1:a:0", *sub_maps,
                "-c:v", "libx265", "-preset", "ultrafast", "-pix_fmt", "yuv420p10le",
                "-x265-params", "log-level=error:keyint=72:min-keyint=72:scenecut=0:bframes=3:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc",
                "-c:a", "eac3", "-ac", "6", "-b:a", "384k",
                "-c:s", "copy",
                str(mkv_31),
            ],
            check=True,
            timeout=90,
        )

        with tempfile.TemporaryDirectory() as tmp:
            mgr = PlaybackManager(Path(tmp), self.ffmpeg)
            try:
                probed = mgr.probe(str(mkv_31))
                self.assertTrue(probed["scanned"])
                self.assertEqual(len(probed["subtitles"]), 31)
                self.assertEqual(len(probed["chapters"]), 2)
                self.assertEqual(probed["chapters"][0]["title"], "Bölüm 1 - Caladan")
                self.assertEqual(probed["chapters"][1]["title"], "Bölüm 2 - Arrakis")

                macos_caps = {"hevc": True, "hevc10": True, "fmp4": True}

                for seek in (0.0, 12.5, 68.7):
                    with self.subTest(seek=seek):
                        hook_events: list[tuple] = []
                        hook_window_checks: list[dict | None] = []
                        hook_seen = threading.Event()

                        def on_seg(sid_, directory_, pkg_, seg_path_, seg_s_, seg_e_, actual_off_):
                            hook_events.append((sid_, directory_, pkg_, seg_path_, seg_s_, seg_e_, actual_off_))
                            # Calling get_session_media_window() inside the hook must NEVER deadlock!
                            hook_window_checks.append(mgr.get_session_media_window(sid_))
                            hook_seen.set()

                        mgr.set_segment_hook(on_seg)
                        res = mgr.start(
                            str(mkv_31),
                            mode="remux",
                            start=seek,
                            duration=75.0,
                            quality="max",
                            capabilities=macos_caps,
                            video_info=probed,
                            subtitle_tracks=probed["subtitles"],
                        )
                        sid = res["sessionId"]
                        self.assertEqual(res["mode"], "remux")
                        self.assertEqual(res["videoInfo"]["packaging"], "fmp4")
                        # Keyframe-snapped actualStartOffset (3s GOP => multiples of 3.0s, <= seek + 0.1)
                        self.assertLessEqual(res["actualStartOffset"], seek + 0.1)
                        if seek > 0:
                            expected_kf = float(int(seek // 3.0) * 3.0)
                            self.assertAlmostEqual(res["actualStartOffset"], expected_kf, delta=0.35)
                        else:
                            self.assertAlmostEqual(res["actualStartOffset"], 0.0, delta=0.1)

                        # Wait briefly for several segments (or EOF on seek=68.7 which has ~9s left)
                        sess = mgr._sessions[sid]
                        deadline = time.monotonic() + (15.0 if os.environ.get("CI") else 5.0)
                        while time.monotonic() < deadline:
                            if sess.process.poll() is not None or sess.flow_paused:
                                break
                            if len(list(sess.directory.glob("seg_*.m4s"))) >= 4:
                                break
                            time.sleep(0.05)

                        self.assertTrue(hook_seen.wait(timeout=8.0), "Segment hook did not fire")
                        self.assertGreaterEqual(len(hook_events), 1)
                        self.assertEqual(hook_events[0][0], sid)
                        self.assertEqual(hook_events[0][2], "fmp4")
                        self.assertAlmostEqual(hook_events[0][6], res["actualStartOffset"], places=2)
                        self.assertTrue(any(w is not None and w["sessionId"] == sid for w in hook_window_checks))

                        win = mgr.get_session_media_window(sid)
                        self.assertIsNotNone(win)
                        self.assertEqual(win["sessionId"], sid)
                        self.assertEqual(win["packaging"], "fmp4")
                        self.assertFalse(win["live"])
                        self.assertAlmostEqual(win["actualStartOffset"], res["actualStartOffset"], places=2)
                        self.assertGreaterEqual(len(win["segments"]), 2)
                        prev_end = win["actualStartOffset"] - 0.01
                        for s_item in win["segments"]:
                            self.assertTrue(Path(s_item["path"]).is_file())
                            self.assertGreater(s_item["end"], s_item["start"])
                            self.assertGreaterEqual(s_item["start"], prev_end - 0.05)
                            prev_end = s_item["end"]

                        sdir = Path(win["directory"])
                        init_bytes = (sdir / "init.mp4").read_bytes()
                        # ZERO elst boxes!
                        self.assertNotIn(b"elst", init_bytes)

                        # Inspect EVERY generated segment (up to first 6):
                        # 0 elst boxes, continuous audio + video packets in EVERY seg_0..N,
                        # and non-negative first video DTS!
                        seg_files = sorted(sdir.glob("seg_*.m4s"))
                        self.assertGreaterEqual(len(seg_files), 2)
                        for idx, seg_path in enumerate(seg_files[:6]):
                            seg_bytes = seg_path.read_bytes()
                            self.assertNotIn(b"elst", seg_bytes, f"elst found in {seg_path.name}")
                            tfdt = _parse_tfdt(seg_path)
                            self.assertIsNotNone(tfdt)
                            self.assertGreaterEqual(tfdt, 0)
                            if idx == 0:
                                self.assertEqual(tfdt, 0)

                            combo = sdir / f"_verify_{seg_path.name}.mp4"
                            combo.write_bytes(init_bytes + seg_bytes)
                            try:
                                fc = subprocess.run(
                                    [
                                        self.ffmpeg, "-hide_banner", "-loglevel", "error",
                                        "-i", str(combo),
                                        "-map", "0:v?", "-map", "0:a?", "-c", "copy",
                                        "-f", "framecrc", "-",
                                    ],
                                    capture_output=True, text=True, check=True, timeout=15,
                                ).stdout
                            finally:
                                combo.unlink(missing_ok=True)
                            v_lines = [l for l in fc.splitlines() if l.startswith("0,")]
                            a_lines = [l for l in fc.splitlines() if l.startswith("1,")]
                            self.assertGreater(len(v_lines), 0, f"{seg_path.name} missing video at seek={seek}")
                            self.assertGreater(
                                len(a_lines), 0,
                                f"{seg_path.name} DROPPED AUDIO at seek={seek}!",
                            )
                            if idx == 0:
                                first_v_dts = int(v_lines[0].split(",")[1].strip())
                                self.assertGreaterEqual(
                                    first_v_dts, 0,
                                    f"Negative first video DTS ({first_v_dts}) in seg_0 at seek={seek}",
                                )

                        mgr.stop(sid)
            finally:
                mgr.close()

    def test_pgs_bitmap_sidetap_zero_blackout_remux_and_png_decode(self):
        sup_path = self.root / "sample.sup"
        self._build_minimal_pgs_sup(sup_path)
        pgs_mkv = self.root / "with_pgs.mkv"
        subprocess.run(
            [
                self.ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=6",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=6",
                "-i", str(sup_path),
                "-map", "0:v:0", "-map", "1:a:0", "-map", "2:s:0",
                "-c:v", "libx265", "-preset", "ultrafast", "-pix_fmt", "yuv420p10le",
                "-x265-params", "log-level=error:keyint=48:no-open-gop=1",
                "-c:a", "aac", "-c:s", "copy",
                "-metadata:s:s:0", "language=eng",
                "-metadata:s:s:0", "title=English PGS",
                str(pgs_mkv),
            ],
            check=True,
            timeout=60,
        )

        with tempfile.TemporaryDirectory() as tmp:
            mgr = PlaybackManager(Path(tmp), self.ffmpeg)
            store = subtitles.SubtitleStore()
            try:
                probed = mgr.probe(str(pgs_mkv))
                self.assertEqual(len(probed["subtitles"]), 1)
                pgs_track = probed["subtitles"][0]
                self.assertEqual(pgs_track["codec"], "hdmv_pgs_subtitle")
                self.assertTrue(pgs_track["overlaySupported"])
                self.assertFalse(pgs_track["burnInRequired"])

                macos_caps = {"hevc": True, "hevc10": True, "fmp4": True}
                res = mgr.start(
                    str(pgs_mkv),
                    mode="remux",
                    start=0,
                    duration=6.0,
                    quality="max",
                    capabilities=macos_caps,
                    video_info=probed,
                    subtitle_index=pgs_track["index"],
                    subtitle_codec=pgs_track["codec"],
                    subtitle_tracks=probed["subtitles"],
                )
                sid = res["sessionId"]
                # Zero-blackout: PGS stays in zero-reencode remux!
                self.assertEqual(res["mode"], "remux")
                self.assertEqual(res["videoInfo"]["encoder"], "copy")
                tap = res["sidetap"]
                self.assertIsNotNone(tap)
                self.assertTrue(any(t["index"] == pgs_track["index"] for t in tap["tracks"]))

                mgr._sessions[sid].process.wait(timeout=15)
                store.register_session(
                    sid, "vod:pgs-test", tap["path"], tap["trackMap"],
                    start_offset=res["actualStartOffset"],
                    track_languages={t["index"]: t["language"] for t in tap["tracks"]},
                )
                cues_res = store.get_cues("vod:pgs-test", f"stream:{pgs_track['index']}", session_id=sid)
                self.assertGreaterEqual(len(cues_res["cues"]), 1, cues_res)
                cue0 = cues_res["cues"][0]
                self.assertTrue(cue0["bitmap"])
                png = store.get_bitmap("vod:pgs-test", f"stream:{pgs_track['index']}", cue0["id"])
                self.assertIsNotNone(png)
                self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
                mgr.stop(sid)
            finally:
                mgr.close()

    def test_seek_silent_subtitle_intro_faststart_with_enable_sidetap_false(self):
        silent_srt = self.root / "silent_intro_45s.srt"
        silent_srt.write_text(
            "1\n00:00:45,000 --> 00:00:48,000\nLate first cue after 45s silent intro\n\n"
            "2\n00:00:52,000 --> 00:00:56,000\nSecond late cue\n",
            encoding="utf-8",
        )
        silent_mkv = self.root / "silent_intro_60s.mkv"
        subprocess.run(
            [
                self.ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=60",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=60",
                "-i", str(silent_srt),
                "-map", "0:v:0", "-map", "1:a:0", "-map", "2:s:0",
                "-c:v", "libx265", "-preset", "ultrafast", "-pix_fmt", "yuv420p10le",
                "-x265-params", "log-level=error:keyint=72:min-keyint=72:scenecut=0",
                "-c:a", "eac3", "-ac", "6", "-b:a", "384k",
                "-c:s", "copy",
                "-metadata:s:s:0", "language=tur",
                "-metadata:s:s:0", "title=Turkish Late",
                str(silent_mkv),
            ],
            check=True,
            timeout=90,
        )

        with tempfile.TemporaryDirectory() as tmp:
            mgr = PlaybackManager(Path(tmp), self.ffmpeg)
            try:
                probed = mgr.probe(str(silent_mkv))
                self.assertTrue(probed["scanned"])
                self.assertEqual(len(probed["subtitles"]), 1)

                macos_caps = {"hevc": True, "hevc10": True, "fmp4": True}
                t0 = time.monotonic()
                res = mgr.start(
                    str(silent_mkv),
                    mode="remux",
                    start=11.762,
                    duration=60.0,
                    quality="max",
                    capabilities=macos_caps,
                    video_info=probed,
                    subtitle_tracks=probed["subtitles"],
                    enable_sidetap=False,
                )
                elapsed = time.monotonic() - t0
                sid = res["sessionId"]
                max_seek_sec = 18.0 if os.environ.get("CI") else 8.0
                self.assertLess(elapsed, max_seek_sec, f"Seek startup stalled: {elapsed:.2f}s")
                self.assertNotIn("sidetap", res)
                self.assertEqual(res["mode"], "remux")
                self.assertEqual(res["videoInfo"]["packaging"], "fmp4")

                init_path = mgr.get_file(sid, "init.mp4")
                seg0_path = mgr.get_file(sid, "seg_000000000.m4s")
                self.assertGreater(init_path.stat().st_size, 0)
                self.assertGreater(seg0_path.stat().st_size, 0)
                self.assertFalse((init_path.parent / "subs.mks").exists())
                self.assertEqual(_parse_tfdt(seg0_path), 0)

                # Verify video and audio packets are present and their initial PTS align cleanly.
                combo = init_path.parent / "_verify_silent_seg0.mp4"
                combo.write_bytes(init_path.read_bytes() + seg0_path.read_bytes())
                try:
                    fc = subprocess.run(
                        [
                            self.ffmpeg, "-hide_banner", "-loglevel", "error",
                            "-i", str(combo),
                            "-map", "0:v?", "-map", "0:a?", "-c", "copy",
                            "-f", "framecrc", "-",
                        ],
                        capture_output=True, text=True, check=True, timeout=15,
                    ).stdout
                finally:
                    combo.unlink(missing_ok=True)
                tb_lines = [l for l in fc.splitlines() if l.startswith("#tb ")]
                tb_map: dict[int, float] = {}
                for l in tb_lines:
                    parts = l.split()
                    idx = int(parts[1].rstrip(":"))
                    num, den = parts[2].split("/")
                    tb_map[idx] = float(num) / float(den)
                v_lines = [l for l in fc.splitlines() if l.startswith("0,")]
                a_lines = [l for l in fc.splitlines() if l.startswith("1,")]
                self.assertGreater(len(v_lines), 0, "seg_0 missing video packets")
                self.assertGreater(len(a_lines), 0, "seg_0 missing audio packets")
                first_v_pts = int(v_lines[0].split(",")[2].strip()) * tb_map.get(0, 1.0 / 1000.0)
                first_a_pts = int(a_lines[0].split(",")[2].strip()) * tb_map.get(1, 1.0 / 48000.0)
                self.assertLess(
                    abs(first_v_pts - first_a_pts), 0.35,
                    f"Audio/video PTS misaligned: v={first_v_pts:.3f}s, a={first_a_pts:.3f}s",
                )
                mgr.stop(sid)
            finally:
                mgr.close()


if __name__ == "__main__":
    unittest.main()
