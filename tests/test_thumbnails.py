"""Unit and real FFmpeg 9.0 integration tests for thumbnails.ThumbnailStore."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import playback
import thumbnails


def _require_ffmpeg() -> str:
    exe = playback.find_ffmpeg()
    if not exe or not os.path.isfile(exe):
        raise unittest.SkipTest("FFmpeg binary not available")
    return exe


def _generate_4k_mkv(ffmpeg: str, out_path: Path, duration_sec: int = 12) -> None:
    """Generate a real 4K (3840x2160) MKV test video quickly."""
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size=3840x2160:rate=10:duration={duration_sec}",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-tune",
        "stillimage",
        "-g",
        "10",
        "-pix_fmt",
        "yuv420p",
        str(out_path),
    ]
    res = subprocess.run(cmd, capture_output=True, timeout=60, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"Failed to generate 4K MKV: {res.stderr.decode(errors='replace')}")


def _generate_fmp4_hls(ffmpeg: str, out_dir: Path, duration_sec: int = 12) -> list[dict]:
    """Generate real fMP4 HLS (init.mp4 + seg_N.m4s) segments on disk."""
    out_dir.mkdir(parents=True, exist_ok=True)
    playlist = out_dir / "index.m3u8"
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size=640x360:rate=15:duration={duration_sec}",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-g",
        "30",
        "-sc_threshold",
        "0",
        "-pix_fmt",
        "yuv420p",
        "-f",
        "hls",
        "-hls_time",
        "4",
        "-hls_list_size",
        "0",
        "-hls_segment_type",
        "fmp4",
        "-hls_fmp4_init_filename",
        "init.mp4",
        "-hls_segment_filename",
        str(out_dir / "seg_%09d.m4s"),
        str(playlist),
    ]
    res = subprocess.run(cmd, capture_output=True, timeout=60, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"Failed to generate fMP4 HLS: {res.stderr.decode(errors='replace')}")

    segments: list[dict] = []
    cur = 0.0
    idx = 0
    for line in playlist.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("#EXTINF:"):
            dur = float(line.split(":", 1)[1].split(",", 1)[0])
            segments.append({"index": idx, "start": round(cur, 3), "end": round(cur + dur, 3)})
            cur += dur
        elif line and not line.startswith("#") and segments:
            segments[-1]["name"] = line
            segments[-1]["path"] = str(out_dir / line)
            idx += 1
    return segments


def _generate_ts_hls(ffmpeg: str, out_dir: Path, duration_sec: int = 8) -> list[dict]:
    """Generate real MPEG-TS HLS (seg_N.ts) segments on disk."""
    out_dir.mkdir(parents=True, exist_ok=True)
    playlist = out_dir / "index.m3u8"
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size=640x360:rate=15:duration={duration_sec}",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-g",
        "30",
        "-sc_threshold",
        "0",
        "-pix_fmt",
        "yuv420p",
        "-f",
        "hls",
        "-hls_time",
        "4",
        "-hls_list_size",
        "0",
        "-hls_segment_filename",
        str(out_dir / "seg_%09d.ts"),
        str(playlist),
    ]
    res = subprocess.run(cmd, capture_output=True, timeout=60, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"Failed to generate TS HLS: {res.stderr.decode(errors='replace')}")

    segments: list[dict] = []
    cur = 0.0
    idx = 0
    for line in playlist.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("#EXTINF:"):
            dur = float(line.split(":", 1)[1].split(",", 1)[0])
            segments.append({"index": idx, "start": round(cur, 3), "end": round(cur + dur, 3)})
            cur += dur
        elif line and not line.startswith("#") and segments:
            segments[-1]["name"] = line
            segments[-1]["path"] = str(out_dir / line)
            idx += 1
    return segments


class ThumbnailStoreUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = thumbnails.ThumbnailStore(ffmpeg_getter=lambda: "/fake/ffmpeg", max_entries=5, max_item_dirs=2)

    def tearDown(self) -> None:
        self.store.close()

    def test_quantize_and_chapter_lookup(self) -> None:
        self.assertEqual(thumbnails.quantize_timestamp(0.0, 2.0), 0.0)
        self.assertEqual(thumbnails.quantize_timestamp(-5.0, 2.0), 0.0)
        self.assertEqual(thumbnails.quantize_timestamp(1.9, 2.0), 2.0)
        self.assertEqual(thumbnails.quantize_timestamp(7.4, 5.0), 5.0)
        self.assertEqual(thumbnails.quantize_timestamp(7.6, 5.0), 10.0)

        chapters = [
            {"index": 0, "start": 0.0, "end": 120.0, "title": "Opening"},
            {"index": 1, "start": 120.0, "end": 420.0, "title": "Arrakis"},
            {"index": 2, "start": 420.0, "end": 900.0, "title": "Finale"},
        ]
        self.assertEqual(thumbnails.find_chapter_title(chapters, 0.0), "Opening")
        self.assertEqual(thumbnails.find_chapter_title(chapters, 120.0), "Arrakis")
        self.assertEqual(thumbnails.find_chapter_title(chapters, 900.0), "Finale")
        self.assertEqual(thumbnails.find_chapter_title(chapters, 1500.0), "")

    def test_single_connection_safe_policy_zero_ffmpeg_calls(self) -> None:
        chapters = [{"index": 0, "start": 0.0, "end": 600.0, "title": "Chapter 1"}]
        with mock.patch.object(self.store, "_run_ffmpeg_jpeg") as mock_ff:
            t0 = time.monotonic()
            res = self.store.get_preview(
                "iptv-item-1",
                360.0,
                source_url="http://127.0.0.1:9/live/stream.mkv",
                is_local=False,
                allow_remote=False,
                chapters=chapters,
            )
            elapsed_ms = (time.monotonic() - t0) * 1000.0

        mock_ff.assert_not_called()
        self.assertFalse(res["available"])
        self.assertIsNone(res["data"])
        self.assertEqual(res["reason"], "single_connection")
        self.assertEqual(res["source"], "none")
        self.assertEqual(res["chapterTitle"], "Chapter 1")
        self.assertLess(elapsed_ms, 50.0)

    def test_single_connection_wider_cache_fallback_within_10s(self) -> None:
        fake_jpg = b"\xff\xd8\xff\xe0FAKEJPEG"
        self.store._cache_put("iptv-1", 100.0, fake_jpg, exact_time=100.0, source="harvest")

        with mock.patch.object(self.store, "_run_ffmpeg_jpeg") as mock_ff:
            # Within 4s -> primary cache hit
            hit1 = self.store.get_preview("iptv-1", 103.0, source_url="http://example/m.mkv", allow_remote=False)
            self.assertTrue(hit1["available"])
            self.assertEqual(hit1["source"], "cache")
            self.assertEqual(hit1["data"], fake_jpg)

            # 8.5s away -> wider fallback (<=10s) still hits cache without remote FFmpeg
            hit2 = self.store.get_preview("iptv-1", 108.5, source_url="http://example/m.mkv", allow_remote=False)
            self.assertTrue(hit2["available"])
            self.assertEqual(hit2["source"], "cache")

            # 15s away -> safe miss
            miss = self.store.get_preview("iptv-1", 115.0, source_url="http://example/m.mkv", allow_remote=False)
            self.assertFalse(miss["available"])
            self.assertEqual(miss["reason"], "single_connection")

        mock_ff.assert_not_called()

    def test_lru_bounds_and_clear_item(self) -> None:
        jpg = b"\xff\xd8\xff\xe0DATA"
        for i in range(6):
            self.store._cache_put("item-a", float(i * 10), jpg, exact_time=float(i * 10), source="local")
        # max_entries=5 -> oldest bucket 0.0 evicted
        self.assertEqual(self.store.stats()["entries"], 5)
        self.assertFalse(self.store._cache_has_exact_bucket("item-a", 0.0))
        self.assertTrue(self.store._cache_has_exact_bucket("item-a", 50.0))

        # max_item_dirs=2 -> adding item-b and item-c evicts item-a
        self.store._cache_put("item-b", 10.0, jpg, exact_time=10.0, source="local")
        self.store._cache_put("item-c", 10.0, jpg, exact_time=10.0, source="local")
        self.assertEqual(self.store.stats()["items"], 2)
        self.assertFalse(self.store._cache_has_exact_bucket("item-a", 50.0))

        removed = self.store.clear_item("item-b")
        self.assertEqual(removed, 1)
        self.assertFalse(self.store._cache_has_exact_bucket("item-b", 10.0))

    def test_coalescing_single_flight_and_latest_wins(self) -> None:
        store = thumbnails.ThumbnailStore(ffmpeg_getter=lambda: "/fake/ffmpeg")
        self.addCleanup(store.close)

        calls: list[float] = []
        calls_lock = threading.Lock()
        first_started = threading.Event()
        release_first = threading.Event()

        def fake_remote(url: str, target_sec: float, *, timeout: float = 5.0) -> bytes:
            with calls_lock:
                calls.append(target_sec)
                call_num = len(calls)
            if call_num == 1:
                first_started.set()
                release_first.wait(timeout=3.0)
            else:
                time.sleep(0.02)
            return b"\xff\xd8\xff\xe0" + f"{target_sec:.1f}".encode()

        with mock.patch.object(store, "_extract_remote_frame", side_effect=fake_remote):
            # 1) Single-flight on same bucket: 8 concurrent callers -> 1 extraction
            with ThreadPoolExecutor(max_workers=8) as pool:
                futs = [
                    pool.submit(
                        store.get_preview,
                        "same-item",
                        20.0,
                        source_url="http://example/v.mkv",
                        allow_remote=True,
                    )
                    for _ in range(8)
                ]
                self.assertTrue(first_started.wait(timeout=2.0))
                release_first.set()
                results = [f.result(timeout=5.0) for f in futs]

            self.assertEqual(len(calls), 1)
            self.assertTrue(all(r["available"] and r["data"].startswith(b"\xff\xd8\xff") for r in results))

            # 2) Latest-wins sweep across 12 distinct buckets -> far fewer than 12 extractions!
            calls.clear()
            first_started.clear()
            release_first.clear()

            with ThreadPoolExecutor(max_workers=12) as pool:
                sweep_futs = []
                # Start request #1 (blocks on release_first)
                sweep_futs.append(
                    pool.submit(
                        store.get_preview,
                        "sweep-item",
                        10.0,
                        source_url="http://example/v.mkv",
                        allow_remote=True,
                    )
                )
                self.assertTrue(first_started.wait(timeout=2.0))
                # Fire 11 more distinct buckets while #1 is in flight
                for idx in range(1, 12):
                    sweep_futs.append(
                        pool.submit(
                            store.get_preview,
                            "sweep-item",
                            float((idx + 1) * 10),
                            source_url="http://example/v.mkv",
                            allow_remote=True,
                        )
                    )
                # Give threads a moment to enqueue into the latest-wins slot
                time.sleep(0.08)
                release_first.set()
                sweep_results = [f.result(timeout=5.0) for f in sweep_futs]

            # Must have coalesced: at most 2 extractions (first + final pending), NEVER 12!
            self.assertLessEqual(len(calls), 3)
            self.assertGreaterEqual(len(calls), 2)
            coalesced_count = sum(1 for r in sweep_results if r["reason"] == "coalesced")
            self.assertGreaterEqual(coalesced_count, 8)

    def test_harvest_missing_file_never_raises(self) -> None:
        count = self.store.harvest_segment(
            "ghost-item",
            "/nonexistent/path/seg_000000000.m4s",
            0.0,
            4.0,
            packaging="fmp4",
        )
        self.assertEqual(count, 0)


class ThumbnailStoreFFmpegIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ffmpeg = _require_ffmpeg()
        cls.tmpdir = Path(tempfile.mkdtemp(prefix="mavie_thumb_test_"))
        cls.mkv_4k = cls.tmpdir / "sample_4k.mkv"
        cls.fmp4_dir = cls.tmpdir / "hls_fmp4"
        cls.ts_dir = cls.tmpdir / "hls_ts"
        _generate_4k_mkv(cls.ffmpeg, cls.mkv_4k, duration_sec=10)
        cls.fmp4_segments = _generate_fmp4_hls(cls.ffmpeg, cls.fmp4_dir, duration_sec=12)
        cls.ts_segments = _generate_ts_hls(cls.ffmpeg, cls.ts_dir, duration_sec=8)

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def setUp(self) -> None:
        self.store = thumbnails.ThumbnailStore(ffmpeg_getter=lambda: self.ffmpeg)

    def tearDown(self) -> None:
        self.store.close()

    def test_local_4k_mkv_extraction_fast_and_valid_jpeg(self) -> None:
        chapters = [
            {"index": 0, "start": 0.0, "end": 5.0, "title": "Intro"},
            {"index": 1, "start": 5.0, "end": 10.0, "title": "Main"},
        ]
        # Warm up once or measure direct extraction (<0.5s target)
        t0 = time.monotonic()
        res = self.store.get_preview(
            "local-4k",
            6.0,
            is_local=True,
            local_path=self.mkv_4k,
            chapters=chapters,
        )
        elapsed = time.monotonic() - t0

        self.assertTrue(res["available"], f"Expected available frame, got: {res}")
        self.assertEqual(res["source"], "local")
        self.assertEqual(res["contentType"], "image/jpeg")
        self.assertEqual(res["chapterTitle"], "Main")
        self.assertIsNotNone(res["data"])
        self.assertTrue(res["data"].startswith(b"\xff\xd8\xff"))
        self.assertGreater(len(res["data"]), 500)
        max_elapsed = 3.0 if os.environ.get("CI") else 0.5
        self.assertLess(elapsed, max_elapsed, f"4K local thumbnail took {elapsed:.3f}s (expected <{max_elapsed}s)")

        # Second lookup nearby must be instant cache hit
        t1 = time.monotonic()
        cached = self.store.get_preview(
            "local-4k",
            6.4,
            is_local=True,
            local_path=self.mkv_4k,
            chapters=chapters,
        )
        cache_elapsed = time.monotonic() - t1
        self.assertTrue(cached["available"])
        self.assertEqual(cached["source"], "cache")
        self.assertEqual(cached["data"], res["data"])
        self.assertLess(cache_elapsed, 0.05)

    def test_fmp4_segment_window_and_harvest_survives_segment_deletion(self) -> None:
        # Copy fMP4 directory so we can safely delete seg_0.m4s without affecting other tests
        work_dir = self.tmpdir / "hls_fmp4_rolloff"
        shutil.copytree(self.fmp4_dir, work_dir)
        segs = []
        for s in self.fmp4_segments:
            copied = dict(s)
            copied["path"] = str(work_dir / s["name"])
            segs.append(copied)

        actual_offset = 100.0
        session_window = {
            "sessionId": "a" * 32,
            "directory": str(work_dir),
            "packaging": "fmp4",
            "actualStartOffset": actual_offset,
            "cacheStart": actual_offset + segs[0]["start"],
            "cacheEnd": actual_offset + segs[-1]["end"],
            "live": False,
            "segments": segs,
        }

        # 1) On-demand extraction from disk segment (seg_1.m4s) with allow_remote=False (0 HTTP!)
        res_seg = self.store.get_preview(
            "fmp4-item",
            actual_offset + segs[1]["start"] + 1.0,
            source_url="http://127.0.0.1:9/should_never_be_called.mkv",
            allow_remote=False,
            session_window=session_window,
        )
        self.assertTrue(res_seg["available"])
        self.assertEqual(res_seg["source"], "segment")
        self.assertTrue(res_seg["data"].startswith(b"\xff\xd8\xff"))

        # 2) Harvest seg_0.m4s, THEN DELETE seg_0.m4s from disk (simulating HLS rolling delete_segments)
        seg0 = segs[0]
        harvested = self.store.harvest_segment(
            "fmp4-harvest-item",
            seg0["path"],
            seg0["start"],
            seg0["end"],
            actual_start_offset=actual_offset,
            packaging="fmp4",
            directory=work_dir,
        )
        self.assertGreaterEqual(harvested, 1)

        # Delete seg_0.m4s from disk!
        os.unlink(seg0["path"])
        self.assertFalse(os.path.exists(seg0["path"]))

        # Lookup on the rolled-off watched timestamp MUST STILL return the harvested JPEG!
        rolled_off = self.store.get_preview(
            "fmp4-harvest-item",
            actual_offset + seg0["start"] + 0.5,
            source_url="http://127.0.0.1:9/should_never_be_called.mkv",
            allow_remote=False,
            session_window=None,
        )
        self.assertTrue(rolled_off["available"])
        self.assertEqual(rolled_off["source"], "cache")
        self.assertTrue(rolled_off["data"].startswith(b"\xff\xd8\xff"))

    def test_ts_segment_and_async_harvest(self) -> None:
        seg0 = self.ts_segments[0]
        ok = self.store.harvest_segment_async(
            "ts-item",
            seg0["path"],
            seg0["start"],
            seg0["end"],
            actual_start_offset=0.0,
            packaging="mpegts",
        )
        self.assertTrue(ok)
        self.assertTrue(self.store.flush_harvest(timeout=5.0))

        res = self.store.get_preview("ts-item", 0.5, allow_remote=False)
        self.assertTrue(res["available"])
        self.assertEqual(res["source"], "cache")
        self.assertTrue(res["data"].startswith(b"\xff\xd8\xff"))

    def test_remote_http_policy_zero_hits_when_single_connection_and_works_when_multi(self) -> None:
        mkv_bytes = self.mkv_4k.read_bytes()
        hits = {"count": 0}
        hits_lock = threading.Lock()

        class _RangeHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                with hits_lock:
                    hits["count"] += 1
                size = len(mkv_bytes)
                rng = self.headers.get("Range")
                if rng and rng.startswith("bytes="):
                    spec = rng.split("=", 1)[1].split(",", 1)[0]
                    start_s, end_s = spec.split("-", 1)
                    start = int(start_s) if start_s else 0
                    end = int(end_s) if end_s else size - 1
                    end = min(end, size - 1)
                    chunk = mkv_bytes[start : end + 1]
                    self.send_response(206)
                    self.send_header("Content-Type", "video/x-matroska")
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                    self.send_header("Content-Length", str(len(chunk)))
                    self.end_headers()
                    try:
                        self.wfile.write(chunk)
                    except OSError:
                        pass
                else:
                    self.send_response(200)
                    self.send_header("Content-Type", "video/x-matroska")
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Length", str(size))
                    self.end_headers()
                    try:
                        self.wfile.write(mkv_bytes)
                    except OSError:
                        pass

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), _RangeHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{port}/movie.mkv"

            # Single-connection (allow_remote=False): ZERO HTTP requests!
            blocked = self.store.get_preview("remote-test", 5.0, source_url=url, allow_remote=False)
            self.assertFalse(blocked["available"])
            self.assertEqual(blocked["reason"], "single_connection")
            self.assertEqual(hits["count"], 0)

            # Multi-connection (allow_remote=True): fetches & caches JPEG!
            allowed = self.store.get_preview("remote-test", 5.0, source_url=url, allow_remote=True)
            self.assertTrue(allowed["available"])
            self.assertEqual(allowed["source"], "remote")
            self.assertTrue(allowed["data"].startswith(b"\xff\xd8\xff"))
            self.assertGreaterEqual(hits["count"], 1)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
