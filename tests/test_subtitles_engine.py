"""Unit and real-FFmpeg integration tests for the decoupled subtitle engine (subtitles.py) and local_media.py."""

from __future__ import annotations

import concurrent.futures
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import zlib

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import local_media
from playback import find_ffmpeg
import subtitles


class SubtitleClassificationAndLanguageTests(unittest.TestCase):
    def test_classify_subtitle_codec(self):
        for c in ('subrip', 'srt', 'ass', 'ssa', 'webvtt', 'mov_text', 'tx3g', 'text', 'eia_608', ''):
            self.assertEqual(subtitles.classify_subtitle_codec(c), 'text', c)
        for c in ('hdmv_pgs_subtitle', 'pgssub', 'dvd_subtitle', 'dvdsub', 'dvb_subtitle', 'dvbsub', 'xsub'):
            self.assertEqual(subtitles.classify_subtitle_codec(c), 'bitmap', c)
        for c in ('dvb_teletext', 'arib_caption', 'hdmv_text_subtitle', 'unknown_codec_xyz'):
            self.assertEqual(subtitles.classify_subtitle_codec(c), 'unsupported', c)

        # PGS overlay capability vs legacy burn-in bitmap codecs
        for c in ('hdmv_pgs_subtitle', 'pgssub'):
            caps = subtitles.subtitle_codec_capabilities(c)
            self.assertTrue(caps['overlaySupported'])
            self.assertFalse(caps['burnInRequired'])
            self.assertTrue(subtitles.is_overlay_bitmap_codec(c))
            self.assertFalse(subtitles.is_burnin_bitmap_codec(c))
        for c in ('dvd_subtitle', 'dvdsub', 'dvb_subtitle', 'dvbsub', 'xsub'):
            caps = subtitles.subtitle_codec_capabilities(c)
            self.assertFalse(caps['overlaySupported'])
            self.assertTrue(caps['burnInRequired'])
            self.assertFalse(subtitles.is_overlay_bitmap_codec(c))
            self.assertTrue(subtitles.is_burnin_bitmap_codec(c))

    def test_normalize_language_bcp47_and_titles(self):
        cases = [
            ('tr-TR', '', 'tur'),
            ('TR', '', 'tur'),
            ('tur', '', 'tur'),
            ('en-US', '', 'eng'),
            ('pt-BR', '', 'por'),
            ('zh-Hans', '', 'zho'),
            ('fre', '', 'fra'),
            ('ger', '', 'deu'),
            ('und', 'Türkçe (Tam)', 'tur'),
            ('und', 'İngilizce Orijinal', 'eng'),
            ('', 'Movie.2025.tr', 'tur'),
            ('und', 'Random Track 1', 'und'),
        ]
        for raw, title, expected in cases:
            self.assertEqual(subtitles.normalize_language(raw, title), expected, (raw, title))

    def test_select_sidetap_tracks_prioritizes_and_filters(self):
        tracks = [
            {'index': 2, 'codec': 'hdmv_pgs_subtitle', 'language': 'tur', 'bitmap': True},
            {'index': 3, 'codec': 'dvb_teletext', 'language': 'tur'},
            {'index': 4, 'codec': 'subrip', 'language': 'spa'},
            {'index': 5, 'codec': 'ass', 'language': 'eng'},
            {'index': 6, 'codec': 'subrip', 'language': 'tr-TR'},
            {'index': 7, 'codec': 'subrip', 'language': 'fra', 'default': True},
            {'index': 8, 'codec': 'mov_text', 'language': 'deu'},
            {'index': 6, 'codec': 'subrip', 'language': 'tur'},  # duplicate index
        ]
        selected = subtitles.select_sidetap_tracks(tracks, preferred_idx=8, max_tracks=4)
        self.assertEqual([t['index'] for t in selected], [8, 6, 5, 7])
        self.assertEqual(selected[1]['language'], 'tur')

        # PGS tracks ARE included up to max_tracks (with overlaySupported=True, burnInRequired=False),
        # and prioritized first when explicitly selected via preferred_idx; dvd_subtitle stays excluded.
        tracks_with_dvd = tracks + [{'index': 9, 'codec': 'dvd_subtitle', 'language': 'tur', 'bitmap': True}]
        selected_all = subtitles.select_sidetap_tracks(tracks_with_dvd, preferred_idx=2, max_tracks=32)
        indices = [t['index'] for t in selected_all]
        self.assertEqual(indices[0], 2)
        self.assertNotIn(3, indices)  # dvb_teletext excluded
        self.assertNotIn(9, indices)  # dvd_subtitle excluded (burn-in fallback)
        self.assertTrue(selected_all[0]['overlaySupported'])
        self.assertFalse(selected_all[0]['burnInRequired'])

    def test_build_sidetap_and_start_pts_args(self):
        tracks = [
            {'index': 3, 'codec': 'subrip'},
            {'index': 4, 'codec': 'mov_text'},
            {'index': 5, 'codec': 'ass'},
            {'index': 6, 'codec': 'hdmv_pgs_subtitle'},
            {'index': 7, 'codec': 'dvd_subtitle'},  # burn-in only, skipped
        ]
        args, tmap = subtitles.build_sidetap_ffmpeg_args(tracks, '/tmp/subs.mks')
        self.assertEqual(tmap, {1: 3, 2: 4, 3: 5, 4: 6})
        self.assertIn('-c:s:0', args)
        self.assertEqual(args[args.index('-c:s:0') + 1], 'copy')
        self.assertEqual(args[args.index('-c:s:1') + 1], 'srt')
        self.assertEqual(args[args.index('-c:s:2') + 1], 'copy')
        self.assertEqual(args[args.index('-c:s:3') + 1], 'copy')
        self.assertIn('-live', args)
        self.assertIn('-cluster_size_limit', args)
        self.assertEqual(args[-2:], ['matroska', '/tmp/subs.mks'])
        self.assertEqual(subtitles.build_sidetap_ffmpeg_args([], '/tmp/subs.mks'), ([], {}))

        pts_args = subtitles.build_start_pts_ffmpeg_args('/tmp/start_pts.txt')
        self.assertIn('0:V:0?', pts_args)
        self.assertIn('framecrc', pts_args)

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'pts.txt'
            p.write_text('#tb 0: 1/1000\n0,       9917,      10000,       41,     8588, 0x1234\n', encoding='utf-8')
            self.assertAlmostEqual(subtitles.parse_start_pts_file(p), 10.0, places=5)
            self.assertIsNone(subtitles.parse_start_pts_file(Path(tmp) / 'missing.txt'))


class EncodingAndParsingTests(unittest.TestCase):
    TURKISH_SAMPLE = 'Şafak vakti çöl ışıkları: ğüşiöç ĞÜŞİÖÇ!'

    def test_decode_multi_encodings(self):
        for enc_in, expected_enc in (
            ('utf-8', 'utf-8'),
            ('utf-8-sig', 'utf-8'),
            ('utf-16', 'utf-16'),
            ('cp1254', 'cp1254'),
            ('iso-8859-9', 'cp1254'),
        ):
            raw = self.TURKISH_SAMPLE.encode(enc_in)
            text, detected = subtitles.decode_subtitle_bytes(raw, language='tur')
            self.assertEqual(text, self.TURKISH_SAMPLE, enc_in)
            self.assertEqual(detected, expected_enc, enc_in)

        # Cyrillic fallback when language='rus'
        ru_sample = 'Привет, мир!'
        text, enc = subtitles.decode_subtitle_bytes(ru_sample.encode('cp1251'), language='rus')
        self.assertEqual(text, ru_sample)
        self.assertEqual(enc, 'cp1251')

    def test_parse_srt_single_digit_hours_xss_and_turkish_cp1254(self):
        srt = (
            "1\r\n"
            "0:00:01,250 --> 0:00:04,500\r\n"
            "{\\an8}<i>Şafak</i> <script>alert(1)</script><b>vakti</b>\r\n"
            "ğüşiöç ĞÜŞİÖÇ\r\n\r\n"
            "2\r\n"
            "00:00:05,000 --> 00:00:08,000\r\n"
            "<font color=\"#ffff00\">İkinci satır</font> <img src=x onerror=alert(1)>\r\n"
        ).encode('cp1254')
        cues, enc = subtitles.parse_subtitle_bytes(srt, fmt_hint='.srt', language='tur')
        self.assertEqual(enc, 'cp1254')
        self.assertEqual(len(cues), 2)
        self.assertEqual(cues[0]['start'], 1.25)
        self.assertEqual(cues[0]['end'], 4.5)
        self.assertEqual(cues[0]['align'], 'top')
        self.assertIn('ğüşiöç ĞÜŞİÖÇ', cues[0]['text'])
        self.assertNotIn('<script>', cues[0]['html'])
        self.assertNotIn('<img', cues[1]['html'])
        self.assertIn('<i>Şafak</i>', cues[0]['html'])
        self.assertIn('<b>vakti</b>', cues[0]['html'])

    def test_parse_ass_strips_vector_drawings_and_preserves_styles_and_align(self):
        ass_doc = """[Script Info]
Title: Test
PlayResY: 1080

[V4+ Styles]
Format: Name, Fontname, Fontsize, Bold, Italic, Alignment
Style: Default,Arial,48,0,0,2
Style: Sign,Arial,36,-1,0,8

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Comment: 0,0:00:00.00,0:00:01.00,Default,,0,0,0,,Should not appear
Dialogue: 0,0:00:01.25,0:00:03.50,Default,,0,0,0,,{\\i1}Merhaba\\NDünya{\\i0}
Dialogue: 0,0:00:04.00,0:00:06.00,Default,,0,0,0,,{\\p1}m 0 0 l 100 0 100 100 0 100{\\p0}
Dialogue: 0,0:00:07.00,0:00:10.00,Sign,,0,0,0,,ARRAKİS
Dialogue: 0,0:00:11.00,0:00:13.00,Default,,0,0,0,,{\\be1\\b1}Korku{\\r} bitti.
""".encode('utf-8')
        cues, enc = subtitles.parse_subtitle_bytes(ass_doc, fmt_hint='.ass')
        self.assertEqual(enc, 'utf-8')
        # Comment and vector drawing are both dropped!
        self.assertEqual(len(cues), 3)
        self.assertEqual(cues[0]['text'], 'Merhaba\nDünya')
        self.assertEqual(cues[0]['html'], '<i>Merhaba<br>Dünya</i>')
        self.assertEqual(cues[0]['align'], 'bottom')
        self.assertEqual(cues[1]['text'], 'ARRAKİS')
        self.assertEqual(cues[1]['align'], 'top')
        self.assertIn('<b>ARRAKİS</b>', cues[1]['html'])
        self.assertEqual(cues[2]['text'], 'Korku bitti.')
        self.assertEqual(cues[2]['html'], '<b>Korku</b> bitti.')

        vtt = subtitles.cues_to_vtt(cues)
        self.assertTrue(vtt.startswith('WEBVTT\n'))
        self.assertIn('00:00:01.250 --> 00:00:03.500\n<i>Merhaba\nDünya</i>', vtt)
        self.assertIn('00:00:07.000 --> 00:00:10.000 line:10%', vtt)

    def test_parse_vtt_skips_note_and_style_blocks(self):
        vtt = (
            "WEBVTT\n\n"
            "STYLE\n::cue { color: white; }\n\n"
            "NOTE editor comment\n\n"
            "00:01.500 --> 00:03.250 line:10%\n"
            "Top caption\n"
        ).encode('utf-8')
        cues, _ = subtitles.parse_subtitle_bytes(vtt, fmt_hint='.vtt')
        self.assertEqual(len(cues), 1)
        self.assertEqual(cues[0]['start'], 1.5)
        self.assertEqual(cues[0]['end'], 3.25)
        self.assertEqual(cues[0]['align'], 'top')
        self.assertEqual(cues[0]['text'], 'Top caption')


class SubtitleStoreRealFfmpegTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ffmpeg = find_ffmpeg()
        if not cls.ffmpeg:
            raise unittest.SkipTest('FFmpeg not found')
        cls.tmp = tempfile.TemporaryDirectory(prefix='mavie-sub-engine-')
        cls.root = Path(cls.tmp.name)

        # Build a realistic 30s, 5s-GOP MKV with:
        # - Stream 0: H.264 video (5s GOP, B-frames)
        # - Stream 1: AAC audio
        # - Stream 2: UTF-8 Turkish SRT
        # - Stream 3: Raw Windows-1254 Turkish SRT (crashes old -c:s webvtt!)
        # - Stream 4: English ASS with {\i1}, {\an8}, and {\p1} vector drawing
        srt_utf8 = cls.root / 'tr_utf8.srt'
        srt_utf8.write_text(
            "1\n00:00:01,000 --> 00:00:03,500\nTürkçe UTF-8 giriş: ğüşiöç\n\n"
            "2\n00:00:11,500 --> 00:00:14,000\nKöprü diyaloğu 11.5s\n\n"
            "3\n00:00:16,000 --> 00:00:19,000\nOrta sahne 16s: ĞÜŞİÖÇ\n\n"
            "4\n00:00:22,000 --> 00:00:25,000\nSon sahne 22s\n",
            encoding='utf-8',
        )
        srt_1254 = cls.root / 'tr_1254.srt'
        srt_1254.write_bytes(
            (
                "1\n00:00:01,200 --> 00:00:03,700\nŞehir ışıkları: ğüşiöç ĞÜŞİÖÇ\n\n"
                "2\n00:00:16,200 --> 00:00:19,200\nÇöl fırtınası başlıyor!\n"
            ).encode('cp1254')
        )
        ass_en = cls.root / 'en.ass'
        ass_en.write_text("""[Script Info]
Title: Dune QA
ScriptType: v4.00+
PlayResY: 1080

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H64000000,0,0,0,0,100,100,0,0,1,2,1,2,10,10,30,1
Style: Sign,Arial,36,&H0000FFFF,&H000000FF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,2,0,8,10,10,30,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:02.00,0:00:05.00,Default,,0,0,0,,{\\i1}Fear is the mind-killer.{\\i0}\\NSecond line
Dialogue: 0,0:00:11.50,0:00:15.00,Sign,,0,0,0,,ARRAKIS — 10191
Dialogue: 0,0:00:17.00,0:00:19.00,Default,,0,0,0,,{\\p1}m 0 0 l 80 0 80 80{\\p0}
Dialogue: 0,0:00:23.00,0:00:26.00,Default,,0,0,0,,{\\an8}Final English cue
""", encoding='utf-8')

        cls.mkv = cls.root / 'multi.mkv'
        subprocess.run([
            cls.ffmpeg, '-v', 'error', '-y',
            '-f', 'lavfi', '-i', 'testsrc2=s=320x180:r=24:d=30',
            '-f', 'lavfi', '-i', 'sine=duration=30',
            '-i', str(srt_utf8), '-i', str(srt_1254), '-i', str(ass_en),
            '-map', '0:v', '-map', '1:a', '-map', '2:s', '-map', '3:s', '-map', '4:s',
            '-c:v', 'libx264', '-preset', 'ultrafast', '-bf', '2',
            '-g', '120', '-keyint_min', '120', '-sc_threshold', '0',
            '-c:a', 'aac', '-c:s', 'copy',
            str(cls.mkv),
        ], check=True, capture_output=True, timeout=60)

        cls.mp4 = cls.root / 'movtext.mp4'
        subprocess.run([
            cls.ffmpeg, '-v', 'error', '-y',
            '-f', 'lavfi', '-i', 'color=black:s=160x90:r=10:d=26',
            '-f', 'lavfi', '-i', 'sine=duration=26',
            '-i', str(srt_utf8),
            '-map', '0:v', '-map', '1:a', '-map', '2:s',
            '-c:v', 'libx264', '-preset', 'ultrafast', '-g', '20',
            '-c:a', 'aac', '-c:s', 'mov_text',
            str(cls.mp4),
        ], check=True, capture_output=True, timeout=60)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_dual_output_sidetap_preserves_cp1254_exact_seek_pts_and_persists_across_restarts(self):
        store = subtitles.SubtitleStore()
        tracks_meta = [
            {'index': 2, 'codec': 'subrip', 'language': 'tur'},
            {'index': 3, 'codec': 'subrip', 'language': 'tur'},
            {'index': 4, 'codec': 'ass', 'language': 'eng'},
        ]

        # Session 1: seek to 12.5s on a 5s-GOP MKV -> snaps to 10.0s keyframe!
        s1_dir = self.root / 'sess1'
        s1_dir.mkdir()
        mks1 = s1_dir / 'subs.mks'
        pts1 = s1_dir / 'start_pts.txt'
        sidetap_args, tmap = subtitles.build_sidetap_ffmpeg_args(tracks_meta, mks1)
        pts_args = subtitles.build_start_pts_ffmpeg_args(pts1)

        cmd1 = [
            self.ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin', '-y',
            '-copyts', '-start_at_zero', '-fflags', '+genpts+discardcorrupt',
            '-ss', '12.500', '-i', str(self.mkv),
            '-map', '0:V:0?', '-map', '0:a:0?', '-sn', '-dn',
            '-c:v', 'copy', '-c:a', 'aac', '-avoid_negative_ts', 'make_zero',
            '-f', 'hls', '-hls_time', '2', '-hls_list_size', '64',
            '-hls_segment_filename', str(s1_dir / 'seg_%09d.ts'), str(s1_dir / 'index.m3u8'),
            *sidetap_args,
            *pts_args,
        ]
        res1 = subprocess.run(cmd1, capture_output=True, text=True, timeout=30)
        self.assertEqual(res1.returncode, 0, res1.stderr)

        # Verify exact keyframe-snapped PTS = 10.0s (NOT requested 12.5s!)
        actual_start = subtitles.parse_start_pts_file(pts1)
        self.assertIsNotNone(actual_start)
        self.assertAlmostEqual(actual_start, 10.0, delta=0.1)

        # Stress-test IncrementalMksReader with tiny 17-byte chunks!
        raw_mks = mks1.read_bytes()
        chunked_reader = subtitles.IncrementalMksReader()
        chunked_packets = []
        for i in range(0, len(raw_mks), 17):
            chunked_packets.extend(chunked_reader.feed(raw_mks[i:i + 17]))
        self.assertGreaterEqual(len(chunked_packets), 6)

        # Register session in SubtitleStore, poll cues, check CP1254 + ASS + absolute timestamps
        store.register_session('sess1', 'vod:dune', mks1, tmap, start_offset=actual_start, track_languages={2: 'tur', 3: 'tur', 4: 'eng'})
        r_utf8 = store.get_cues('vod:dune', 'stream:2', session_id='sess1')
        self.assertEqual([c['start'] for c in r_utf8['cues']], [11.5, 16.0, 22.0])
        self.assertIn('ĞÜŞİÖÇ', r_utf8['cues'][1]['text'])

        # Incremental delta poll with since_version == version returns 0 new cues
        delta_empty = store.get_cues('vod:dune', 'stream:2', since_version=r_utf8['version'], session_id='sess1')
        self.assertEqual(delta_empty['cues'], [])
        self.assertEqual(delta_empty['totalCount'], 3)

        # Raw Windows-1254 track decoded cleanly with zero crash!
        r_1254 = store.get_cues('vod:dune', 'stream:3', session_id='sess1')
        self.assertEqual(r_1254['encoding'], 'cp1254')
        self.assertTrue(any('Çöl fırtınası başlıyor!' in c['text'] for c in r_1254['cues']))

        # ASS track: vector drawing dropped, Sign style has align='top', {\an8} has align='top'
        r_ass = store.get_cues('vod:dune', 'stream:4', session_id='sess1')
        ass_texts = [c['text'] for c in r_ass['cues']]
        self.assertIn('ARRAKIS — 10191', ass_texts)
        self.assertIn('Final English cue', ass_texts)
        self.assertFalse(any('m 0 0 l 80' in t for t in ass_texts))
        for cue in r_ass['cues']:
            self.assertEqual(cue['align'], 'top')

        # Finish session 1 AND delete sess1 directory -> cues MUST persist in SubtitleStore!
        store.finish_session('sess1')
        for p in list(s1_dir.iterdir()):
            p.unlink()
        s1_dir.rmdir()
        persisted = store.get_cues('vod:dune', 'stream:2')
        self.assertEqual(persisted['totalCount'], 3)
        self.assertEqual([c['start'] for c in persisted['cues']], [11.5, 16.0, 22.0])

        # Session 2: seek back to 0.0s -> merges early cues WITHOUT duplicating 11.5/16/22!
        s2_dir = self.root / 'sess2'
        s2_dir.mkdir()
        mks2 = s2_dir / 'subs.mks'
        sidetap_args2, tmap2 = subtitles.build_sidetap_ffmpeg_args(tracks_meta, mks2)
        cmd2 = [
            self.ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin', '-y',
            '-copyts', '-start_at_zero', '-i', str(self.mkv),
            *sidetap_args2,
        ]
        subprocess.run(cmd2, check=True, capture_output=True, timeout=30)
        prev_ver = persisted['version']
        store.register_session('sess2', 'vod:dune', mks2, tmap2, start_offset=0.0, track_languages={2: 'tur', 3: 'tur', 4: 'eng'})
        delta_new = store.get_cues('vod:dune', 'stream:2', since_version=prev_ver, session_id='sess2')
        # Only the newly discovered 1.0s cue is sent in the delta!
        self.assertEqual([c['start'] for c in delta_new['cues']], [1.0])
        self.assertEqual(delta_new['totalCount'], 4)
        all_cues = store.get_cues('vod:dune', 'stream:2', session_id='sess2')
        self.assertEqual([c['start'] for c in all_cues['cues']], [1.0, 11.5, 16.0, 22.0])

        # Verify CP1254 early cue with full Turkish alphabet also merged cleanly
        r_1254_full = store.get_cues('vod:dune', 'stream:3', session_id='sess2')
        self.assertTrue(any('Şehir ışıkları: ğüşiöç ĞÜŞİÖÇ' in c['text'] for c in r_1254_full['cues']))
        store.finish_session('sess2', completed_eof=True)
        final_utf8 = store.get_cues('vod:dune', 'stream:2')
        self.assertTrue(final_utf8['complete'])
        self.assertEqual(final_utf8['status'], 'ready')

    def test_extract_local_track_mkv_cp1254_and_mp4_mov_text(self):
        store = subtitles.SubtitleStore()
        res_cp = store.extract_local_track(
            self.ffmpeg, self.mkv, 'vod:loc1', 'stream:3', stream_index=3, codec='subrip', language='tur'
        )
        self.assertEqual(res_cp['status'], 'ready')
        self.assertTrue(res_cp['complete'])
        self.assertEqual(res_cp['encoding'], 'cp1254')
        self.assertEqual(res_cp['totalCount'], 2)
        self.assertIn('ğüşiöç ĞÜŞİÖÇ', res_cp['cues'][0]['text'])

        res_mp4 = store.extract_local_track(
            self.ffmpeg, self.mp4, 'vod:loc2', 'stream:2', stream_index=2, codec='mov_text', language='tur'
        )
        self.assertEqual(res_mp4['status'], 'ready')
        self.assertTrue(res_mp4['complete'])
        self.assertEqual(res_mp4['totalCount'], 4)
        self.assertIn('ĞÜŞİÖÇ', res_mp4['cues'][2]['text'])

        vtt = store.export_vtt('vod:loc2', 'stream:2')
        self.assertTrue(vtt.startswith('WEBVTT\n'))
        self.assertIn('Orta sahne 16s: ĞÜŞİÖÇ', vtt)

    def test_upload_external_sidecar_bitmap_and_lru_eviction(self):
        store = subtitles.SubtitleStore(max_items=2)
        # Legacy burn-in bitmap (dvd_subtitle) returns status='bitmap'; PGS returns overlay stream state
        bm = store.get_cues('vod:bm', 'stream:5', track_meta={'codec': 'dvd_subtitle', 'bitmap': True})
        self.assertEqual(bm['status'], 'bitmap')
        pgs_meta = store.get_cues('vod:bm', 'stream:4', track_meta={'codec': 'hdmv_pgs_subtitle', 'bitmap': True})
        self.assertEqual(pgs_meta['status'], 'empty')
        unsup = store.get_cues('vod:bm', 'stream:6', track_meta={'codec': 'dvb_teletext'})
        self.assertEqual(unsup['status'], 'unsupported')

        # Upload external CP1254 SRT
        raw_srt = "1\n00:00:02,000 --> 00:00:05,000\nHarici Türkçe: ğüşiöç\n".encode('cp1254')
        meta = store.upload_external('vod:item1', 'Dune.tr.srt', raw_srt)
        self.assertTrue(meta['id'].startswith('external:'))
        self.assertEqual(meta['language'], 'tur')
        self.assertEqual(meta['encoding'], 'cp1254')
        self.assertEqual(len(store.list_external('vod:item1')), 1)

        cues = store.get_cues('vod:item1', meta['id'])
        self.assertEqual(cues['status'], 'ready')
        self.assertEqual(cues['cues'][0]['text'], 'Harici Türkçe: ğüşiöç')

        # Invalid uploads rejected cleanly
        with self.assertRaises(ValueError):
            store.upload_external('vod:item1', 'bad.exe', b'hello')
        with self.assertRaises(ValueError):
            store.upload_external('vod:item1', 'empty.srt', b'not a subtitle file')
        with self.assertRaises(ValueError):
            store.upload_external('vod:item1', 'empty.srt', b'')

        # Sidecar loading + cache hit + mtime update
        sidecar = self.root / 'sidecar.tr.srt'
        sidecar.write_bytes("1\n00:00:01,000 --> 00:00:03,000\nİlk sürüm\n".encode('utf-8'))
        s_res1 = store.load_sidecar_file('vod:item2', 'sidecar:0', sidecar, language='tur')
        self.assertEqual(s_res1['cues'][0]['text'], 'İlk sürüm')
        time.sleep(0.02)
        sidecar.write_bytes("1\n00:00:01,000 --> 00:00:03,000\nGüncel sürüm\n".encode('utf-8'))
        s_res2 = store.load_sidecar_file('vod:item2', 'sidecar:0', sidecar, language='tur')
        self.assertEqual(s_res2['cues'][0]['text'], 'Güncel sürüm')

        # LRU eviction: item1 evicted when item3 added (since max_items=2 and item1 has no active session)
        store.upload_external('vod:item3', 'sub.srt', raw_srt)
        self.assertEqual(store.list_external('vod:item1'), [])
        self.assertTrue(store.has_track_cache('vod:item2', 'sidecar:0'))
        self.assertEqual(len(store.list_external('vod:item3')), 1)


class LocalMediaSubfolderSidecarTests(unittest.TestCase):
    def test_subs_subfolder_discovery_and_symlink_containment(self):
        with tempfile.TemporaryDirectory(prefix='mavie-local-subs-') as tmp:
            root = Path(tmp) / 'library'
            movie_dir = root / 'Dune.2021.2160p'
            subs_dir = movie_dir / 'Subs'
            subs_dir.mkdir(parents=True)
            (movie_dir / 'Dune.2021.2160p.mkv').write_bytes(b'MKV')
            (movie_dir / 'Dune.2021.2160p.tr.srt').write_text('1\n00:00:01,000 --> 00:00:02,000\nRoot\n', encoding='utf-8')
            (subs_dir / '2_Turkish.srt').write_text('1\n00:00:01,000 --> 00:00:02,000\nSub\n', encoding='utf-8')
            (subs_dir / '3_English.ass').write_text('[Events]\n', encoding='utf-8')

            # Outside symlink must be rejected
            outside = Path(tmp) / 'secret.srt'
            outside.write_text('1\n00:00:01,000 --> 00:00:02,000\nSecret\n', encoding='utf-8')
            os.symlink(outside, subs_dir / 'escape.srt')

            # Multi-video dir: only matching stem or Subs/<stem>/ matched
            series_dir = root / 'Series'
            series_subs = series_dir / 'Subtitles'
            (series_subs / 'Show.S01E01').mkdir(parents=True)
            (series_dir / 'Show.S01E01.mkv').write_bytes(b'EP1')
            (series_dir / 'Show.S01E02.mkv').write_bytes(b'EP2')
            (series_subs / 'Show.S01E01.tr.srt').write_text('ep1', encoding='utf-8')
            (series_subs / 'Show.S01E01' / 'en.srt').write_text('ep1en', encoding='utf-8')
            (series_subs / 'Show.S01E02.tr.srt').write_text('ep2', encoding='utf-8')
            (series_subs / 'unrelated.srt').write_text('nope', encoding='utf-8')

            scanned = local_media.scan_local_folder(str(root))
            by_name = {Path(i['localPath']).name: [Path(s).name for s in i['subtitles']] for i in scanned['items']}
            self.assertEqual(
                by_name['Dune.2021.2160p.mkv'],
                ['Dune.2021.2160p.tr.srt', '2_Turkish.srt', '3_English.ass'],
            )
            self.assertEqual(by_name['Show.S01E01.mkv'], ['Show.S01E01.tr.srt', 'en.srt'])
            self.assertEqual(by_name['Show.S01E02.mkv'], ['Show.S01E02.tr.srt'])

    def test_large_subs_pack_prioritizes_turkish_and_english_and_case_insensitive_stems(self):
        with tempfile.TemporaryDirectory(prefix='mavie-local-pack-') as tmp:
            root = Path(tmp) / 'lib'
            movie_dir = root / 'Interstellar.2014'
            subs_dir = movie_dir / 'Subs'
            subs_dir.mkdir(parents=True)
            (movie_dir / 'Interstellar.2014.mkv').write_bytes(b'MKV')
            # Case-insensitive same-dir match (while keeping strict '.'/'_' stem boundary)
            (movie_dir / 'interstellar.2014.tr.srt').write_text('1\n00:00:01,000 --> 00:00:02,000\nTR\n', encoding='utf-8')
            (movie_dir / 'Interstellar.2014 2.srt').write_text('sequel must not match', encoding='utf-8')
            # 25 languages in Subs/ where Turkish is alphabetically last
            for idx in range(25):
                (subs_dir / f'{idx:02d}_Lang{idx:02d}.srt').write_text('x', encoding='utf-8')
            (subs_dir / '28_Turkish.srt').write_text('tr', encoding='utf-8')
            (subs_dir / '29_English.srt').write_text('en', encoding='utf-8')

            scanned = local_media.scan_local_folder(str(root))
            subs_names = [Path(s).name for s in scanned['items'][0]['subtitles']]
            self.assertEqual(subs_names[0], 'interstellar.2014.tr.srt')
            self.assertEqual(subs_names[1], '28_Turkish.srt')
            self.assertEqual(subs_names[2], '29_English.srt')
            self.assertNotIn('Interstellar.2014 2.srt', subs_names)


def _pg_sup_segment(pts_sec: float, seg_type: int, payload: bytes) -> bytes:
    pts90 = int(round(pts_sec * 90000))
    return b'PG' + struct.pack('>IIBH', pts90, 0, seg_type, len(payload)) + payload


def _build_synthetic_pgs_sup() -> bytes:
    """Build a realistic multi-cue Blu-ray `.sup` with:
    - Cue 1 (1.5s -> clear at 4.5s): single-fragment ODS, 100x40 with 10px transparent border
      and 80x20 colored interior (white + red in BT.709) positioned at (910, 950) on 1920x1080.
      After transparent-margin trimming, expected bbox is x=920, y=960, w=80, h=20.
    - Cue 2 (6.0s -> clear at 9.5s): multi-fragment ODS (0x80 first -> 0x00 intermediate -> 0x40 last)
      at top of screen (x=760, y=80, 120x30 solid green) -> align='top'.
    """
    out = bytearray()

    # Cue 1 at 1.5s
    pcs1 = struct.pack('>HHBHBBBBHBBHH', 1920, 1080, 0x10, 1, 0x80, 0, 0, 1, 0, 0, 0, 910, 950)
    wds1 = struct.pack('>BBHHHH', 1, 0, 910, 950, 100, 40)
    pds1 = (
        struct.pack('>BB', 0, 0)
        + struct.pack('>BBBBB', 0, 16, 128, 128, 0)      # transparent
        + struct.pack('>BBBBB', 1, 235, 128, 128, 255)   # BT.709 white
        + struct.pack('>BBBBB', 2, 63, 240, 102, 255)    # BT.709 red
    )
    blank_row = bytes([0x00, 0x40, 100, 0x00, 0x00])
    # 10 transparent + 40 white + 40 red + 10 transparent = 100px
    color_row = bytes([
        0x00, 10,
        0x00, 0x80 | 40, 1,
        0x00, 0x80 | 40, 2,
        0x00, 10,
        0x00, 0x00,
    ])
    rle1 = blank_row * 10 + color_row * 20 + blank_row * 10
    ods1 = struct.pack('>HBB', 0, 0, 0xC0) + (4 + len(rle1)).to_bytes(3, 'big') + struct.pack('>HH', 100, 40) + rle1

    out += _pg_sup_segment(1.5, 0x16, pcs1)
    out += _pg_sup_segment(1.5, 0x17, wds1)
    out += _pg_sup_segment(1.5, 0x14, pds1)
    out += _pg_sup_segment(1.5, 0x15, ods1)
    out += _pg_sup_segment(1.5, 0x80, b'')

    # Clear cue 1 at 4.5s
    pcs_clear1 = struct.pack('>HHBHBBBB', 1920, 1080, 0x10, 2, 0x00, 0, 0, 0)
    out += _pg_sup_segment(4.5, 0x16, pcs_clear1)
    out += _pg_sup_segment(4.5, 0x80, b'')

    # Cue 2 at 6.0s with 3-fragment ODS (0x80 -> 0x00 -> 0x40) at top of frame
    pcs2 = struct.pack('>HHBHBBBBHBBHH', 1920, 1080, 0x10, 3, 0x80, 0, 0, 1, 1, 0, 0, 760, 80)
    wds2 = struct.pack('>BBHHHH', 1, 0, 760, 80, 120, 30)
    pds2 = (
        struct.pack('>BB', 0, 0)
        + struct.pack('>BBBBB', 0, 16, 128, 128, 0)
        + struct.pack('>BBBBB', 3, 173, 34, 42, 255)     # BT.709 green
    )
    # 120px wide green using 14-bit long colored run (0xC0)
    green_row = bytes([0x00, 0xC0, 120, 3, 0x00, 0x00])
    rle2 = green_row * 30
    cut1 = len(rle2) // 3
    cut2 = (2 * len(rle2)) // 3
    ods2_a = struct.pack('>HBB', 1, 0, 0x80) + (4 + len(rle2)).to_bytes(3, 'big') + struct.pack('>HH', 120, 30) + rle2[:cut1]
    ods2_b = struct.pack('>HBB', 1, 0, 0x00) + rle2[cut1:cut2]
    ods2_c = struct.pack('>HBB', 1, 0, 0x40) + rle2[cut2:]

    out += _pg_sup_segment(6.0, 0x16, pcs2)
    out += _pg_sup_segment(6.0, 0x17, wds2)
    out += _pg_sup_segment(6.0, 0x14, pds2)
    out += _pg_sup_segment(6.0, 0x15, ods2_a)
    out += _pg_sup_segment(6.0, 0x15, ods2_b)
    out += _pg_sup_segment(6.0, 0x15, ods2_c)
    out += _pg_sup_segment(6.0, 0x80, b'')

    # Clear cue 2 at 9.5s
    pcs_clear2 = struct.pack('>HHBHBBBB', 1920, 1080, 0x10, 4, 0x00, 0, 0, 0)
    out += _pg_sup_segment(9.5, 0x16, pcs_clear2)
    out += _pg_sup_segment(9.5, 0x80, b'')
    return bytes(out)


def _decode_png_for_test(png_bytes: bytes) -> tuple[int, int, int, int, bytes]:
    """Minimal PNG validator/decoder for tests -> `(width, height, bit_depth, color_type, rgba)`."""
    assert png_bytes.startswith(b'\x89PNG\r\n\x1a\n'), 'Missing PNG signature'
    pos = 8
    width = height = bit_depth = color_type = 0
    idat_parts: list[bytes] = []
    seen_iend = False
    while pos + 12 <= len(png_bytes):
        length = struct.unpack('>I', png_bytes[pos:pos + 4])[0]
        ctype = png_bytes[pos + 4:pos + 8]
        data = png_bytes[pos + 8:pos + 8 + length]
        crc_got = struct.unpack('>I', png_bytes[pos + 8 + length:pos + 12 + length])[0]
        crc_exp = zlib.crc32(ctype + data) & 0xFFFFFFFF
        assert crc_got == crc_exp, f'CRC mismatch on {ctype!r}'
        pos += 12 + length
        if ctype == b'IHDR':
            width, height, bit_depth, color_type, comp, flt, inter = struct.unpack('>IIBBBBB', data)
            assert (comp, flt, inter) == (0, 0, 0)
        elif ctype == b'IDAT':
            idat_parts.append(data)
        elif ctype == b'IEND':
            seen_iend = True
            break
    assert seen_iend and width > 0 and height > 0
    raw = zlib.decompress(b''.join(idat_parts))
    stride = width * 4
    assert len(raw) == (stride + 1) * height
    rgba = bytearray()
    for row in range(height):
        off = row * (stride + 1)
        assert raw[off] == 0
        rgba.extend(raw[off + 1:off + 1 + stride])
    return width, height, bit_depth, color_type, bytes(rgba)


def _ebml_vint_size(n: int) -> bytes:
    if n < 0x7F:
        return bytes([0x80 | n])
    if n < 0x3FFF:
        return struct.pack('>H', 0x4000 | n)
    return struct.pack('>I', 0x10000000 | n)


def _ebml_elem(eid: int, payload: bytes) -> bytes:
    if eid <= 0xFF:
        id_bytes = bytes([eid])
    elif eid <= 0xFFFF:
        id_bytes = struct.pack('>H', eid)
    elif eid <= 0xFFFFFF:
        id_bytes = eid.to_bytes(3, 'big')
    else:
        id_bytes = struct.pack('>I', eid)
    return id_bytes + _ebml_vint_size(len(payload)) + payload


class PgsDecoderAndEbmlHardeningTests(unittest.TestCase):
    def test_pgs_decoder_sup_and_split_matroska_blocks_and_multi_fragment_ods(self):
        sup_bytes = _build_synthetic_pgs_sup()
        dec = subtitles.PgsStreamDecoder()
        events = dec.feed_sup(sup_bytes)
        self.assertEqual(len(events), 4)
        self.assertIsInstance(events[0], subtitles.PgsDecodedCue)
        self.assertIsInstance(events[1], subtitles.PgsClearEvent)
        self.assertIsInstance(events[2], subtitles.PgsDecodedCue)
        self.assertIsInstance(events[3], subtitles.PgsClearEvent)

        cue1: subtitles.PgsDecodedCue = events[0]
        self.assertAlmostEqual(cue1.pts, 1.5, places=3)
        # Transparent 10px margin trimmed accurately -> x=920, y=960, w=80, h=20
        self.assertEqual((cue1.x, cue1.y, cue1.width, cue1.height), (920, 960, 80, 20))
        self.assertEqual((cue1.screen_width, cue1.screen_height), (1920, 1080))
        self.assertEqual(cue1.align, 'bottom')
        w1, h1, bd1, ct1, rgba1 = _decode_png_for_test(cue1.png_bytes)
        self.assertEqual((w1, h1, bd1, ct1), (80, 20, 8, 6))
        # Left half is white (255,255,255,255), right half is BT.709 red (~255,0..2,0,255)
        self.assertEqual(tuple(rgba1[0:4]), (255, 255, 255, 255))
        red_px = tuple(rgba1[40 * 4:40 * 4 + 4])
        self.assertGreaterEqual(red_px[0], 250)
        self.assertLessEqual(red_px[1], 5)
        self.assertLessEqual(red_px[2], 5)
        self.assertEqual(red_px[3], 255)

        cue2: subtitles.PgsDecodedCue = events[2]
        self.assertAlmostEqual(cue2.pts, 6.0, places=3)
        self.assertEqual((cue2.x, cue2.y, cue2.width, cue2.height), (760, 80, 120, 30))
        self.assertEqual(cue2.align, 'top')
        w2, h2, _, _, rgba2 = _decode_png_for_test(cue2.png_bytes)
        self.assertEqual((w2, h2), (120, 30))
        green_px = tuple(rgba2[0:4])
        self.assertGreaterEqual(green_px[1], 245)
        self.assertEqual(green_px[3], 255)

        # Now feed the SAME segments stripped of 'PG' header, ONE segment per Matroska block!
        dec_split = subtitles.PgsStreamDecoder()
        split_events = []
        for seg_pts, seg_type, seg_data in subtitles.iter_pgs_segments(sup_bytes):
            mkv_block = struct.pack('>BH', seg_type, len(seg_data)) + seg_data
            split_events.extend(dec_split.feed_packet(mkv_block, pts=seg_pts))
        self.assertEqual(len(split_events), 4)
        self.assertEqual(split_events[0].png_bytes, cue1.png_bytes)
        self.assertEqual(split_events[2].png_bytes, cue2.png_bytes)
        self.assertAlmostEqual(split_events[1].pts, 4.5, places=3)
        self.assertAlmostEqual(split_events[3].pts, 9.5, places=3)

    def test_ebml_reader_timecode_scale_non_contiguous_clusters_zlib_and_lacing(self):
        # Build synthetic Matroska with TimecodeScale = 500_000 ns (0.5ms ticks),
        # Track 1 = zlib-compressed SRT, Track 2 = Xiph-laced SRT, non-contiguous clusters (10s -> 180s -> 5s).
        info = _ebml_elem(0x1549A966, _ebml_elem(0x2AD7B1, (500_000).to_bytes(4, 'big')))
        tr1_comp = _ebml_elem(0x6D80, _ebml_elem(0x6240, _ebml_elem(0x5034, _ebml_elem(0x4254, b'\x00'))))
        tr1 = _ebml_elem(0xAE, _ebml_elem(0xD7, b'\x01') + _ebml_elem(0x86, b'S_TEXT/UTF8') + tr1_comp)
        tr2 = _ebml_elem(0xAE, _ebml_elem(0xD7, b'\x02') + _ebml_elem(0x86, b'S_TEXT/UTF8'))
        tracks = _ebml_elem(0x1654AE6B, tr1 + tr2)

        def mk_block(track_num: int, rel_ts: int, flags: int, body: bytes) -> bytes:
            return bytes([0x80 | track_num]) + struct.pack('>hB', rel_ts, flags) + body

        # Cluster 1 at 10.0s (20000 ticks @ 0.5ms), BlockDuration = 4000 ticks (2.0s)
        z_payload = zlib.compress('Zlib Türkçe: ğüşiöç'.encode('utf-8'))
        bg1 = _ebml_elem(0xA0, _ebml_elem(0xA1, mk_block(1, 0, 0x00, z_payload)) + _ebml_elem(0x9B, (4000).to_bytes(2, 'big')))
        c1 = _ebml_elem(0x1F43B675, _ebml_elem(0xE7, (20000).to_bytes(4, 'big')) + bg1)

        # Cluster 2 jumps to 180.0s (360000 ticks), Track 2 Xiph-laced 2 frames
        f1, f2 = b'Laced A', b'Laced B'
        laced_body = bytes([1, len(f1)]) + f1 + f2
        sb2 = _ebml_elem(0xA3, mk_block(2, -200, 0x02, laced_body))  # rel_ts = -0.1s -> 179.9s
        c2 = _ebml_elem(0x1F43B675, _ebml_elem(0xE7, (360000).to_bytes(4, 'big')) + sb2)

        # Cluster 3 jumps backwards to 5.0s (10000 ticks) with stray leading padding byte 0x00
        bg3 = _ebml_elem(0xA0, _ebml_elem(0xA1, mk_block(1, 0, 0x00, zlib.compress(b'Back jump'))) + _ebml_elem(0x9B, (2000).to_bytes(2, 'big')))
        c3 = b'\x00' + _ebml_elem(0x1F43B675, _ebml_elem(0xE7, (10000).to_bytes(4, 'big')) + bg3)

        stream = _ebml_elem(0x18538067, info + tracks + c1 + c2 + c3)
        reader = subtitles.IncrementalMksReader()
        pkts = []
        # Feed 11-byte truncated chunks to stress streaming boundary reassembly
        for i in range(0, len(stream), 11):
            pkts.extend(reader.feed(stream[i:i + 11]))

        self.assertEqual(len(pkts), 4)
        self.assertEqual((pkts[0].start, pkts[0].end, pkts[0].payload.decode('utf-8')), (10.0, 12.0, 'Zlib Türkçe: ğüşiöç'))
        self.assertEqual((pkts[1].start, pkts[1].payload), (179.9, b'Laced A'))
        self.assertEqual((pkts[2].start, pkts[2].payload), (179.9, b'Laced B'))
        self.assertEqual((pkts[3].start, pkts[3].end, pkts[3].payload), (5.0, 6.0, b'Back jump'))

    def test_bitmap_store_lru_eviction_and_item_cleanup(self):
        store = subtitles.SubtitleStore(max_items=4, max_bitmaps=3)
        png = subtitles.encode_rgba_png(2, 2, b'\xff\x00\x00\xff' * 4)
        for i in range(1, 5):
            ev = subtitles.PgsDecodedCue(
                pts=float(i), x=10, y=20, width=2, height=2,
                screen_width=1920, screen_height=1080, align='top',
                png_bytes=png, digest=f'd{i}',
            )
            with store._lock:
                item = store._get_or_create_item('vod:lru')
                tc = store._get_or_create_track(item, 'stream:2')
                store._append_pgs_events_locked('vod:lru', 'stream:2', tc, [ev])
            if i == 2:
                # Touch cue 1 to refresh its LRU position before cue 4 forces eviction
                self.assertEqual(store.get_bitmap('vod:lru', 'stream:2', 1), png)

        # Cue 2 was least-recently-used and evicted; 1, 3, 4 remain
        self.assertIsNone(store.get_bitmap('vod:lru', 'stream:2', 2))
        self.assertEqual(store.get_bitmap('vod:lru', 'stream:2', 1), png)
        self.assertEqual(store.get_bitmap('vod:lru', 'stream:2', '3.png'), png)
        self.assertEqual(store.get_bitmap('vod:lru', 'stream:2', 4), png)
        self.assertIsNone(store.get_bitmap('vod:lru', 'stream:2', 'not-a-number'))

        # clear_item prunes bitmaps for that item
        store.clear_item('vod:lru')
        self.assertIsNone(store.get_bitmap('vod:lru', 'stream:2', 1))


class PgsAnd31TrackRealFfmpegTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ffmpeg = find_ffmpeg()
        if not cls.ffmpeg:
            raise unittest.SkipTest('FFmpeg not found')
        cls.tmp = tempfile.TemporaryDirectory(prefix='mavie-pgs-31-')
        cls.root = Path(cls.tmp.name)

        cls.sup_path = cls.root / 'bluray.sup'
        cls.sup_path.write_bytes(_build_synthetic_pgs_sup())

        # Build an MKV with 31 subtitle streams:
        # - Stream 2: Turkish UTF-8 SRT
        # - Stream 3: Turkish CP1254 SRT
        # - Stream 4: English ASS with {\an8} + {\p1}
        # - Streams 5..31 (27 tracks): multilingual SRTs
        # - Stream 32: Blu-ray HDMV PGS (.sup) -> 31 total subtitle streams!
        srt_utf8 = cls.root / 'tr_utf8.srt'
        srt_utf8.write_text(
            "1\n00:00:01,000 --> 00:00:03,000\nTürkçe başlangıç ğüşiöç\n\n"
            "2\n00:00:06,500 --> 00:00:09,000\nİkinci diyalog ĞÜŞİÖÇ\n",
            encoding='utf-8',
        )
        srt_cp1254 = cls.root / 'tr_cp1254.srt'
        srt_cp1254.write_bytes(
            (
                "1\n00:00:01,500 --> 00:00:04,000\nŞehir ışıkları çöl fırtınası\n\n"
                "2\n00:00:07,000 --> 00:00:09,500\nGüneş doğuyor ğüşiöç\n"
            ).encode('cp1254')
        )
        ass_en = cls.root / 'en.ass'
        ass_en.write_text(
            "[Script Info]\nScriptType: v4.00+\nPlayResY: 1080\n\n"
            "[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, Bold, Italic, Alignment\n"
            "Style: Default,Arial,48,0,0,2\n\n"
            "[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            "Dialogue: 0,0:00:02.00,0:00:04.50,Default,,0,0,0,,{\\an8}Top ASS Sign\n"
            "Dialogue: 0,0:00:05.00,0:00:06.00,Default,,0,0,0,,{\\p1}m 0 0 l 50 50{\\p0}\n"
            "Dialogue: 0,0:00:07.50,0:00:10.00,Default,,0,0,0,,{\\an8\\i1}Seeked Top Line{\\i0}\n",
            encoding='utf-8',
        )
        extra_srt = cls.root / 'extra.srt'
        extra_srt.write_text("1\n00:00:02,500 --> 00:00:04,000\nTrack cue\n", encoding='utf-8')

        cmd = [
            cls.ffmpeg, '-v', 'error', '-y', '-copyts',
            '-f', 'lavfi', '-i', 'testsrc2=s=320x180:r=24:d=12',
            '-f', 'lavfi', '-i', 'sine=duration=12',
            '-i', str(srt_utf8),
            '-i', str(srt_cp1254),
            '-i', str(ass_en),
            '-i', str(extra_srt),
            '-i', str(cls.sup_path),
            '-map', '0:v', '-map', '1:a',
            '-map', '2:s', '-map', '3:s', '-map', '4:s',
        ]
        for _ in range(27):
            cmd += ['-map', '5:s']
        cmd += ['-map', '6:s']
        cmd += [
            '-c:v', 'libx264', '-preset', 'ultrafast', '-bf', '2',
            '-g', '96', '-keyint_min', '96', '-sc_threshold', '0',
            '-c:a', 'aac', '-c:s', 'copy',
            str(cls.root / 'pgs_31subs.mkv'),
        ]
        subprocess.run(cmd, check=True, capture_output=True, timeout=60)
        cls.mkv_31 = cls.root / 'pgs_31subs.mkv'

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_real_ffmpeg_pgs_sidetap_png_clear_lifecycle_and_31_tracks_with_seek(self):
        # Build 31 track descriptors matching streams 2..32 (stream 32 is hdmv_pgs_subtitle)
        tracks_meta = [
            {'index': 2, 'codec': 'subrip', 'language': 'tur'},
            {'index': 3, 'codec': 'subrip', 'language': 'tur'},
            {'index': 4, 'codec': 'ass', 'language': 'eng'},
        ]
        for idx in range(5, 32):
            tracks_meta.append({'index': idx, 'codec': 'subrip', 'language': 'fra'})
        tracks_meta.append({'index': 32, 'codec': 'hdmv_pgs_subtitle', 'language': 'eng', 'bitmap': True})

        selected = subtitles.select_sidetap_tracks(tracks_meta, preferred_idx=32, max_tracks=32)
        self.assertEqual(len(selected), 31)
        self.assertEqual(selected[0]['index'], 32)
        self.assertTrue(selected[0]['overlaySupported'])
        self.assertFalse(selected[0]['burnInRequired'])

        # Full pass from t=0 into subs.mks via real FFmpeg 9.0
        s_dir = self.root / 'run_full'
        s_dir.mkdir()
        mks_path = s_dir / 'subs.mks'
        pts_path = s_dir / 'start_pts.txt'
        sidetap_args, tmap = subtitles.build_sidetap_ffmpeg_args(selected, mks_path)
        pts_args = subtitles.build_start_pts_ffmpeg_args(pts_path)
        cmd = [
            self.ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin', '-y',
            '-copyts', '-start_at_zero', '-i', str(self.mkv_31),
            *sidetap_args,
            *pts_args,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
        self.assertEqual(res.returncode, 0, res.stderr)

        # Simulate live streaming growth of subs.mks in small increments to test clear-PCS end update!
        full_bytes = mks_path.read_bytes()
        live_mks = s_dir / 'live_subs.mks'
        live_mks.write_bytes(b'')
        store = subtitles.SubtitleStore(max_bitmaps=240)
        track_langs = {t['index']: t['language'] for t in selected}
        store.register_session('live1', 'vod:dune31', live_mks, tmap, start_offset=0.0, track_languages=track_langs)

        # Stream in ~400-byte increments while polling concurrently (dual-sub + PGS + bitmap)
        prev_pgs_ver = 0
        seen_provisional = False
        seen_updated_end = False
        for off in range(0, len(full_bytes), 400):
            with live_mks.open('ab') as f:
                f.write(full_bytes[off:off + 400])
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                f_tr = pool.submit(store.get_cues, 'vod:dune31', 'stream:2', 0, 'live1')
                f_ass = pool.submit(store.get_cues, 'vod:dune31', 'stream:4', 0, 'live1')
                f_pgs = pool.submit(store.get_cues, 'vod:dune31', 'stream:32', prev_pgs_ver, 'live1')
                f_tr.result()
                f_ass.result()
                pgs_delta = f_pgs.result()
            if pgs_delta['version'] > prev_pgs_ver:
                prev_pgs_ver = pgs_delta['version']
                for c in pgs_delta['cues']:
                    if c['id'] == 1 and abs(c['end'] - 7.5) < 0.05:
                        seen_provisional = True
                    if c['id'] == 1 and abs(c['end'] - 4.5) < 0.05:
                        seen_updated_end = True

        store.finish_session('live1', completed_eof=True)
        self.assertTrue(seen_provisional or seen_updated_end)

        # Verify final PGS cues & valid RGBA PNGs from SubtitleStore.get_bitmap()
        pgs_final = store.get_cues(
            'vod:dune31', 'stream:32',
            track_meta={'codec': 'hdmv_pgs_subtitle', 'bitmap': True, 'overlaySupported': True},
        )
        self.assertEqual(pgs_final['status'], 'ready')
        self.assertTrue(pgs_final['complete'])
        self.assertEqual(pgs_final['encoding'], 'pgs')
        self.assertEqual(pgs_final['totalCount'], 2)

        c1, c2 = pgs_final['cues']
        self.assertTrue(c1['bitmap'])
        self.assertEqual(c1['text'], '')
        self.assertEqual(c1['html'], '')
        self.assertAlmostEqual(c1['start'], 1.5, places=2)
        self.assertAlmostEqual(c1['end'], 4.5, places=2)
        self.assertEqual((c1['x'], c1['y'], c1['width'], c1['height']), (920, 960, 80, 20))
        self.assertEqual((c1['screenWidth'], c1['screenHeight']), (1920, 1080))
        self.assertEqual(c1['imageUrl'], f"/api/subtitles/vod%3Adune31/bitmap/stream%3A32/{c1['id']}.png")

        png1 = store.get_bitmap('vod:dune31', 'stream:32', c1['id'])
        self.assertIsNotNone(png1)
        w1, h1, bd1, ct1, rgba1 = _decode_png_for_test(png1)
        self.assertEqual((w1, h1, bd1, ct1), (80, 20, 8, 6))
        self.assertTrue(any(rgba1[i + 3] > 0 for i in range(0, len(rgba1), 4)))

        self.assertAlmostEqual(c2['start'], 6.0, places=2)
        self.assertAlmostEqual(c2['end'], 9.5, places=2)
        self.assertEqual((c2['x'], c2['y'], c2['width'], c2['height']), (760, 80, 120, 30))
        self.assertEqual(c2['align'], 'top')
        png2 = store.get_bitmap('vod:dune31', 'stream:32', c2['id'])
        self.assertIsNotNone(png2)
        w2, h2, _, _, _ = _decode_png_for_test(png2)
        self.assertEqual((w2, h2), (120, 30))

        # Verify CP1254 + ASS {\an8} + 30th track all survived 31-track muxing
        r_cp = store.get_cues('vod:dune31', 'stream:3')
        self.assertEqual(r_cp['encoding'], 'cp1254')
        self.assertIn('Şehir ışıkları çöl fırtınası', r_cp['cues'][0]['text'])
        r_ass = store.get_cues('vod:dune31', 'stream:4')
        self.assertEqual([c['text'] for c in r_ass['cues']], ['Top ASS Sign', 'Seeked Top Line'])
        self.assertTrue(all(c['align'] == 'top' for c in r_ass['cues']))
        r_last_text = store.get_cues('vod:dune31', 'stream:31')
        self.assertEqual(r_last_text['cues'][0]['text'], 'Track cue')

        # Seek test (-ss 5.0 on 4s-GOP 24fps MKV -> keyframe snaps to 4.0s!)
        s_seek = self.root / 'run_seek'
        s_seek.mkdir()
        seek_mks = s_seek / 'subs.mks'
        seek_pts = s_seek / 'start_pts.txt'
        s_args, s_tmap = subtitles.build_sidetap_ffmpeg_args(selected, seek_mks)
        p_args = subtitles.build_start_pts_ffmpeg_args(seek_pts)
        subprocess.run([
            self.ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin', '-y',
            '-copyts', '-start_at_zero', '-ss', '5.000', '-i', str(self.mkv_31),
            *s_args, *p_args,
        ], check=True, capture_output=True, timeout=45)
        actual_start = subtitles.parse_start_pts_file(seek_pts)
        self.assertIsNotNone(actual_start)
        self.assertAlmostEqual(actual_start, 4.0, delta=0.15)

        seek_store = subtitles.SubtitleStore()
        seek_store.register_session('seek1', 'vod:seek31', seek_mks, s_tmap, start_offset=actual_start, track_languages=track_langs)
        seek_pgs = seek_store.get_cues('vod:seek31', 'stream:32', session_id='seek1')
        self.assertTrue(any(abs(c['start'] - 6.0) < 0.05 and abs(c['end'] - 9.5) < 0.05 for c in seek_pgs['cues']))
        seek_ass = seek_store.get_cues('vod:seek31', 'stream:4', session_id='seek1')
        self.assertTrue(any(c['text'] == 'Seeked Top Line' and c['align'] == 'top' for c in seek_ass['cues']))
        seek_store.finish_session('seek1')

    def test_extract_local_track_pgs(self):
        store = subtitles.SubtitleStore()
        res = store.extract_local_track(
            self.ffmpeg, self.mkv_31, 'vod:local_pgs', 'stream:32',
            stream_index=32, codec='hdmv_pgs_subtitle', language='eng',
        )
        self.assertEqual(res['status'], 'ready')
        self.assertTrue(res['complete'])
        self.assertEqual(res['encoding'], 'pgs')
        self.assertEqual(res['totalCount'], 2)
        c1, c2 = res['cues']
        self.assertAlmostEqual(c1['start'], 1.5, places=2)
        self.assertAlmostEqual(c1['end'], 4.5, places=2)
        self.assertAlmostEqual(c2['start'], 6.0, places=2)
        self.assertAlmostEqual(c2['end'], 9.5, places=2)
        png1 = store.get_bitmap('vod:local_pgs', 'stream:32', c1['id'])
        self.assertIsNotNone(png1)
        self.assertTrue(png1.startswith(b'\x89PNG\r\n\x1a\n'))
        # VTT export on a bitmap track stays clean and never crashes
        self.assertEqual(store.export_vtt('vod:local_pgs', 'stream:32'), 'WEBVTT\n')


def _ebml_unknown_elem(eid: int, payload: bytes) -> bytes:
    """Build an EBML container element with unknown-size VINT (all-1s: 0x01FFFFFFFFFFFFFF)."""
    if eid <= 0xFF:
        id_bytes = bytes([eid])
    elif eid <= 0xFFFF:
        id_bytes = struct.pack('>H', eid)
    elif eid <= 0xFFFFFF:
        id_bytes = eid.to_bytes(3, 'big')
    else:
        id_bytes = struct.pack('>I', eid)
    return id_bytes + b'\x01\xff\xff\xff\xff\xff\xff\xff' + payload


class RawMkvStreamTapTests(unittest.TestCase):
    @staticmethod
    def _mk_block_payload(track_num: int, rel_ts: int, flags: int, body: bytes) -> bytes:
        return bytes([0x80 | track_num]) + struct.pack('>hB', rel_ts, flags) + body

    @classmethod
    def _build_synthetic_4k_mkv_parts(cls):
        ebml_hdr = _ebml_elem(
            0x1A45DFA3,
            _ebml_elem(0x4286, b'\x01')
            + _ebml_elem(0x4282, b'matroska')
            + _ebml_elem(0x4287, b'\x04'),
        )
        info = _ebml_elem(0x1549A966, _ebml_elem(0x2AD7B1, (1_000_000).to_bytes(4, 'big')))

        ass_private = (
            "[Script Info]\n"
            "ScriptType: v4.00+\n"
            "PlayResY: 1080\n\n"
            "[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, Bold, Italic, Alignment\n"
            "Style: Default,Arial,48,0,0,2\n"
            "Style: Sign,Arial,36,-1,0,8\n"
        ).encode('utf-8')

        # Exact 0-based TrackEntry order:
        # 0 -> TrackNumber 1: V_MPEGH/ISO/HEVC (video, skipped)
        # 1 -> TrackNumber 2: A_AC3 (audio, skipped)
        # 2 -> TrackNumber 3: S_TEXT/UTF8 (Turkish CP1254)
        # 3 -> TrackNumber 4: S_ASS (English ASS with CodecPrivate)
        # 4 -> TrackNumber 5: S_HDMV/PGS (Blu-ray PGS bitmap)
        tr_vid = _ebml_elem(0xAE, _ebml_elem(0xD7, b'\x01') + _ebml_elem(0x83, b'\x01') + _ebml_elem(0x86, b'V_MPEGH/ISO/HEVC'))
        tr_aud = _ebml_elem(0xAE, _ebml_elem(0xD7, b'\x02') + _ebml_elem(0x83, b'\x02') + _ebml_elem(0x86, b'A_AC3'))
        tr_srt = _ebml_elem(0xAE, _ebml_elem(0xD7, b'\x03') + _ebml_elem(0x83, b'\x11') + _ebml_elem(0x86, b'S_TEXT/UTF8'))
        tr_ass = _ebml_elem(
            0xAE,
            _ebml_elem(0xD7, b'\x04')
            + _ebml_elem(0x83, b'\x11')
            + _ebml_elem(0x86, b'S_ASS')
            + _ebml_elem(0x63A2, ass_private),
        )
        tr_pgs = _ebml_elem(0xAE, _ebml_elem(0xD7, b'\x05') + _ebml_elem(0x83, b'\x11') + _ebml_elem(0x86, b'S_HDMV/PGS'))
        tracks = _ebml_elem(0x1654AE6B, tr_vid + tr_aud + tr_srt + tr_ass + tr_pgs)

        # Pad header with Void to ~16KB like a real 4K MKV header
        void_pad = _ebml_elem(0xEC, b'\x00' * 14000)
        header_bytes = ebml_hdr + _ebml_unknown_elem(0x18538067, info + tracks + void_pad)

        # 512KB dummy HEVC video SimpleBlock + 512KB dummy video BlockGroup + dummy AC3 audio SimpleBlock
        big_video_512k = b'\xAA' * (512 * 1024)
        vid_sb = _ebml_elem(0xA3, cls._mk_block_payload(1, 0, 0x80, big_video_512k))
        vid_bg = _ebml_elem(0xA0, _ebml_elem(0xA1, cls._mk_block_payload(1, 40, 0x00, big_video_512k)))
        aud_sb = _ebml_elem(0xA3, cls._mk_block_payload(2, 0, 0x80, b'\x55' * 4096))

        # Silent intro Clusters at t=0.0s and t=20.0s (no subtitle blocks at all!)
        cluster_silent_0 = _ebml_elem(0x1F43B675, _ebml_elem(0xE7, (0).to_bytes(4, 'big')) + vid_sb + aud_sb)
        cluster_silent_20 = _ebml_elem(0x1F43B675, _ebml_elem(0xE7, (20_000).to_bytes(4, 'big')) + vid_bg + aud_sb)

        # Cluster at t=44.5s (44500 ms):
        # - 512KB video SimpleBlock
        # - Track 3 (stream:2): CP1254 Turkish subtitle at +500ms (45.0s -> 48.0s)
        # - Track 4 (stream:3): S_ASS Sign style at +1000ms (45.5s -> 49.0s)
        # - Track 5 (stream:4): S_HDMV/PGS Cue 1 at +1500ms (46.0s), Clear at +4500ms (49.0s)
        tr_cp1254_bytes = 'Çöl fırtınası başlıyor: ğüşiöç ĞÜŞİÖÇ!'.encode('cp1254')
        sub_srt_bg = _ebml_elem(
            0xA0,
            _ebml_elem(0xA1, cls._mk_block_payload(3, 500, 0x00, tr_cp1254_bytes))
            + _ebml_elem(0x9B, (3000).to_bytes(2, 'big')),
        )
        ass_payload = '1,0,Sign,,0,0,0,,ARRAKİS — 10191'.encode('utf-8')
        sub_ass_bg = _ebml_elem(
            0xA0,
            _ebml_elem(0xA1, cls._mk_block_payload(4, 1000, 0x00, ass_payload))
            + _ebml_elem(0x9B, (3500).to_bytes(2, 'big')),
        )

        # Build PGS display set 1 (cue at 46.0s) and clear display set (at 49.0s) from _build_synthetic_pgs_sup()
        sup_segs = subtitles.iter_pgs_segments(_build_synthetic_pgs_sup())
        pgs_cue1_blocks = bytearray()
        pgs_clear1_blocks = bytearray()
        for seg_pts, seg_type, seg_data in sup_segs:
            if abs((seg_pts or 0.0) - 1.5) < 0.01:
                mkv_pgs = struct.pack('>BH', seg_type, len(seg_data)) + seg_data
                pgs_cue1_blocks += _ebml_elem(0xA3, cls._mk_block_payload(5, 1500, 0x00, mkv_pgs))
            elif abs((seg_pts or 0.0) - 4.5) < 0.01:
                mkv_pgs = struct.pack('>BH', seg_type, len(seg_data)) + seg_data
                pgs_clear1_blocks += _ebml_elem(0xA3, cls._mk_block_payload(5, 4500, 0x00, mkv_pgs))

        cluster_44_5 = _ebml_elem(
            0x1F43B675,
            _ebml_elem(0xE7, (44_500).to_bytes(4, 'big'))
            + vid_sb
            + aud_sb
            + sub_srt_bg
            + sub_ass_bg
            + bytes(pgs_cue1_blocks)
            + bytes(pgs_clear1_blocks),
        )

        # Cluster at t=52.0s for mid-Cluster unaligned resync test
        tr_cp1254_2 = _ebml_elem(
            0xA0,
            _ebml_elem(0xA1, cls._mk_block_payload(3, 500, 0x00, 'Şafak söküyor: ışıl ışıl'.encode('cp1254')))
            + _ebml_elem(0x9B, (2500).to_bytes(2, 'big')),
        )
        cluster_52 = _ebml_elem(
            0x1F43B675,
            _ebml_elem(0xE7, (52_000).to_bytes(4, 'big')) + vid_sb + tr_cp1254_2,
        )

        # Tags & Cues junk at EOF
        tags_cues = (
            _ebml_elem(0x1C53BB6B, b'\xBB' * 32768)
            + _ebml_elem(0x1254C367, b'\xCC' * 16384)
        )
        return header_bytes, cluster_silent_0, cluster_silent_20, cluster_44_5, cluster_52, tags_cues

    def test_raw_mkv_stream_tap_4k_o1_skip_cp1254_ass_pgs_range_seek_and_resync(self):
        header_bytes, cl_0, cl_20, cl_44_5, cl_52, tags_cues = self._build_synthetic_4k_mkv_parts()
        store = subtitles.SubtitleStore()
        subtitle_tracks = [
            {'id': 'stream:2', 'index': 2, 'codec': 'subrip', 'language': 'tr-TR'},
            {'id': 'stream:3', 'index': 3, 'codec': 'ass', 'language': 'eng'},
            {'id': 'stream:4', 'index': 4, 'codec': 'hdmv_pgs_subtitle', 'language': 'eng', 'bitmap': True},
        ]
        tap = store.create_raw_mkv_tap('vod:4k-raw', 'tap-1', subtitle_tracks=subtitle_tracks, start_offset=0.0)
        self.assertFalse(tap.is_not_mkv)
        self.assertTrue(tap.active)

        # 1. Connection 0 at byte_offset == 0: stream header + silent intro clusters (0s & 20s) in 16KB chunks
        tap.open_stream('conn-0', 0)
        initial_stream = header_bytes + cl_0 + cl_20
        for off in range(0, len(initial_stream), 16384):
            tap.submit_chunk('conn-0', initial_stream[off:off + 16384])
        tap.end_stream('conn-0')

        # Wait briefly for worker to process header + silent intro clusters
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            snap = store.get_cues('vod:4k-raw', 'stream:2')
            if snap['status'] == 'streaming' and snap['coveredRanges'] and snap['coveredRanges'][-1][1] >= 20.0:
                break
            time.sleep(0.01)

        snap_silent = store.get_cues('vod:4k-raw', 'stream:2')
        self.assertEqual(snap_silent['status'], 'streaming')
        self.assertEqual(snap_silent['totalCount'], 0)
        self.assertTrue(any(r[0] <= 0.0 and r[1] >= 20.0 for r in snap_silent['coveredRanges']), snap_silent['coveredRanges'])

        # 2. Connection 1 at byte_offset > 0: Tags/Cues junk at EOF (must skip cleanly with 0 errors)
        tap.open_stream('conn-tags', 9_000_000)
        tap.submit_chunk('conn-tags', tags_cues)
        tap.end_stream('conn-tags')

        # 3. Connection 2 at byte_offset > 0: exact Cluster seek to t=44.5s
        tap.open_stream('conn-seek-exact', 4_000_000)
        for off in range(0, len(cl_44_5), 32768):
            tap.submit_chunk('conn-seek-exact', cl_44_5[off:off + 32768])
        tap.end_stream('conn-seek-exact')

        # 4. Connection 3 at byte_offset > 0: unaligned mid-Cluster resync with false-positive Cluster magic
        mid_garbage = b'\xDE\xAD\xBE\xEF' * 2048 + b'\x1f\x43\xb6\x75\x00\x99\x88' + b'\x1f\x43\xb6\x75\x85\x11\x22\x33' + b'\x77' * 1024
        tap.open_stream('conn-seek-mid', 6_000_000)
        unaligned_payload = mid_garbage + cl_52
        # Feed odd chunk size so 4-byte Cluster ID can even cross chunk boundaries
        for off in range(0, len(unaligned_payload), 13337):
            tap.submit_chunk('conn-seek-mid', unaligned_payload[off:off + 13337])
        tap.end_stream('conn-seek-mid')

        # Wait for all cues from both exact seek (45.0s) and mid-cluster resync (52.5s) to be ingested
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            s2 = store.get_cues('vod:4k-raw', 'stream:2')
            s4 = store.get_cues('vod:4k-raw', 'stream:4')
            if s2['totalCount'] >= 2 and s4['totalCount'] >= 1 and s4['cues'][0]['end'] <= 49.1:
                break
            time.sleep(0.01)

        # Verify O(1) video frame skipping: 512KB video blocks were NEVER buffered in conn.buf!
        self.assertLess(tap._max_buf_seen, 128 * 1024, f'Buffer grew too large: {tap._max_buf_seen}')

        # Verify stream:2 (CP1254 Turkish SRT)
        r_srt = store.get_cues('vod:4k-raw', 'stream:2')
        self.assertEqual(r_srt['status'], 'streaming')
        self.assertEqual(r_srt['encoding'], 'cp1254')
        self.assertEqual(r_srt['totalCount'], 2)
        self.assertAlmostEqual(r_srt['cues'][0]['start'], 45.0, places=2)
        self.assertAlmostEqual(r_srt['cues'][0]['end'], 48.0, places=2)
        self.assertEqual(r_srt['cues'][0]['text'], 'Çöl fırtınası başlıyor: ğüşiöç ĞÜŞİÖÇ!')
        self.assertAlmostEqual(r_srt['cues'][1]['start'], 52.5, places=2)
        self.assertAlmostEqual(r_srt['cues'][1]['end'], 55.0, places=2)
        self.assertEqual(r_srt['cues'][1]['text'], 'Şafak söküyor: ışıl ışıl')

        # Verify stream:3 (S_ASS with Sign style -> bold + align='top')
        r_ass = store.get_cues('vod:4k-raw', 'stream:3')
        self.assertEqual(r_ass['status'], 'streaming')
        self.assertEqual(r_ass['totalCount'], 1)
        self.assertAlmostEqual(r_ass['cues'][0]['start'], 45.5, places=2)
        self.assertAlmostEqual(r_ass['cues'][0]['end'], 49.0, places=2)
        self.assertEqual(r_ass['cues'][0]['text'], 'ARRAKİS — 10191')
        self.assertEqual(r_ass['cues'][0]['align'], 'top')
        self.assertIn('<b>ARRAKİS — 10191</b>', r_ass['cues'][0]['html'])

        # Verify stream:4 (S_HDMV/PGS bitmap queued via get_bitmap() + clear finalized end=49.0s)
        r_pgs = store.get_cues(
            'vod:4k-raw', 'stream:4',
            track_meta={'codec': 'hdmv_pgs_subtitle', 'bitmap': True, 'overlaySupported': True},
        )
        self.assertEqual(r_pgs['status'], 'streaming')
        self.assertEqual(r_pgs['encoding'], 'pgs')
        self.assertEqual(r_pgs['totalCount'], 1)
        pgs_cue = r_pgs['cues'][0]
        self.assertTrue(pgs_cue['bitmap'])
        self.assertAlmostEqual(pgs_cue['start'], 46.0, places=2)
        self.assertAlmostEqual(pgs_cue['end'], 49.0, places=2)
        self.assertEqual((pgs_cue['x'], pgs_cue['y'], pgs_cue['width'], pgs_cue['height']), (920, 960, 80, 20))
        png = store.get_bitmap('vod:4k-raw', 'stream:4', pgs_cue['id'])
        self.assertIsNotNone(png)
        w, h, bd, ct, rgba = _decode_png_for_test(png)
        self.assertEqual((w, h, bd, ct), (80, 20, 8, 6))
        self.assertEqual(tuple(rgba[0:4]), (255, 255, 255, 255))

        # Close cleanly (idempotent) -> status becomes 'ready' & worker thread exits with zero leaks
        store.close_raw_mkv_tap('vod:4k-raw', 'tap-1', completed_eof=True)
        tap.close(completed_eof=True)  # idempotent second call
        self.assertFalse(tap._worker.is_alive())
        self.assertFalse(tap.active)
        final_srt = store.get_cues('vod:4k-raw', 'stream:2')
        self.assertEqual(final_srt['status'], 'ready')
        self.assertTrue(final_srt['complete'])

    def test_raw_mkv_tap_non_mkv_noop_deferred_range_unknown_containers_and_cleanup(self):
        store = subtitles.SubtitleStore()

        # 1. Non-MKV detection (MP4 magic split across 2+2 byte chunks)
        mp4_tap = store.create_raw_mkv_tap('vod:mp4', 'mp4-1')
        mp4_tap.open_stream('c0', 0)
        mp4_tap.submit_chunk('c0', b'\x00\x00')
        self.assertFalse(mp4_tap.is_not_mkv)
        mp4_tap.submit_chunk('c0', b'\x00\x1cftypisom')
        self.assertTrue(mp4_tap.is_not_mkv)
        self.assertFalse(mp4_tap.active)
        # Subsequent submit_chunk calls are instant no-ops
        mp4_tap.submit_chunk('c0', b'ignored payload' * 100)
        store.close_raw_mkv_tap('vod:mp4', 'mp4-1')
        self.assertFalse(mp4_tap._worker.is_alive())

        # 2. Out-of-order Range connection arriving BEFORE byte_offset == 0 finishes Tracks
        #    + unknown-size Cluster/BlockGroup + zlib ContentEncodings
        ebml_hdr = _ebml_elem(0x1A45DFA3, _ebml_elem(0x4282, b'matroska'))
        info = _ebml_elem(0x1549A966, _ebml_elem(0x2AD7B1, (1_000_000).to_bytes(4, 'big')))
        tr_comp = _ebml_elem(0x6D80, _ebml_elem(0x6240, _ebml_elem(0x5034, _ebml_elem(0x4254, b'\x00'))))
        tr1 = _ebml_elem(0xAE, _ebml_elem(0xD7, b'\x01') + _ebml_elem(0x86, b'S_TEXT/UTF8') + tr_comp)
        tracks = _ebml_elem(0x1654AE6B, tr1)
        hdr = ebml_hdr + _ebml_unknown_elem(0x18538067, info + tracks)

        z_body = zlib.compress('Gecikmeli aralık testi: ğüşiöç'.encode('utf-8'))
        unk_bg = _ebml_unknown_elem(
            0xA0,
            _ebml_elem(0xA1, self._mk_block_payload(1, 0, 0x00, z_body))
            + _ebml_elem(0x9B, (2000).to_bytes(2, 'big')),
        )
        unk_cluster = _ebml_unknown_elem(0x1F43B675, _ebml_elem(0xE7, (10_000).to_bytes(4, 'big')) + unk_bg)

        tap2 = store.create_raw_mkv_tap('vod:deferred', 'def-1')
        # Range connection arrives FIRST before header!
        tap2.open_stream('range-early', 50000)
        tap2.submit_chunk('range-early', unk_cluster)
        tap2.end_stream('range-early')
        # Now header arrives at byte_offset == 0 -> replays deferred Range connection
        tap2.open_stream('hdr-0', 0)
        tap2.submit_chunk('hdr-0', hdr)
        tap2.end_stream('hdr-0')

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            res = store.get_cues('vod:deferred', 'stream:0')
            if res['totalCount'] >= 1:
                break
            time.sleep(0.01)

        res = store.get_cues('vod:deferred', 'stream:0')
        self.assertEqual(res['totalCount'], 1)
        self.assertEqual(res['cues'][0]['text'], 'Gecikmeli aralık testi: ğüşiöç')
        self.assertAlmostEqual(res['cues'][0]['start'], 10.0, places=2)
        self.assertAlmostEqual(res['cues'][0]['end'], 12.0, places=2)

        # clear_item and clear_all close active raw_taps cleanly without deadlock
        store.clear_item('vod:deferred')
        self.assertFalse(tap2._worker.is_alive())
        tap3 = store.create_raw_mkv_tap('vod:clearall', 'ca-1')
        store.clear_all()
        self.assertFalse(tap3._worker.is_alive())


if __name__ == '__main__':
    unittest.main()
