"""Fast, connection-safe seekbar hover frame preview engine for Mavie.

Implements Choice 3=A (100% Safe Mode):
- Bounded, thread-safe LRU in-memory JPEG cache (~320px wide frames, ~4-10 KB each).
- Timestamp quantization into configurable buckets for high hover cache hit rates.
- Per-item single-flight / latest-wins coalescing executor so rapid seekbar sweeps
  never spawn runaway concurrent FFmpeg processes.
- Zero-HTTP disk harvesting from active HLS segments (`init.mp4 + seg_N.m4s` or
  `seg_N.ts`) so watched and buffered scenes retain hover previews even after
  rolling segments are deleted from disk.
- Fast local file extraction for `local://` items.
- Multi-connection (`allow_remote=True`) coalesced remote extraction.
- Immediate (<1ms) safe fallback (`reason="single_connection"`) with ZERO upstream
  connections or FFmpeg invocations when `allow_remote=False` and unbuffered.
"""

from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass
import importlib
import math
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable


JPEG_MAGIC = b"\xff\xd8\xff"
CONTENT_TYPE_JPEG = "image/jpeg"


def _default_find_ffmpeg() -> str | None:
    """Resolve an FFmpeg executable using playback.find_ffmpeg, imageio_ffmpeg, or PATH."""
    try:
        playback_mod = importlib.import_module("playback")
        finder = getattr(playback_mod, "find_ffmpeg", None)
        if callable(finder):
            path = finder()
            if path:
                return str(path)
    except Exception:
        pass
    try:
        import imageio_ffmpeg  # type: ignore[import-not-found]

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and os.path.isfile(exe):
            return str(exe)
    except Exception:
        pass
    return shutil.which("ffmpeg")


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num):
        return default
    return num


def quantize_timestamp(target_sec: float, bucket_sec: float) -> float:
    """Quantize a timestamp onto the nearest non-negative bucket boundary."""
    t = max(0.0, _safe_float(target_sec, 0.0))
    step = _safe_float(bucket_sec, 0.0)
    if step <= 0.0:
        return round(t, 3)
    return round(round(t / step) * step, 3)


def find_chapter_title(chapters: list[dict] | None, target_sec: float) -> str:
    """Return the chapter title containing `target_sec`, or empty string."""
    if not chapters:
        return ""
    t = max(0.0, _safe_float(target_sec, 0.0))
    last_open_title = ""
    last_match_edge = ""
    for ch in chapters:
        if not isinstance(ch, dict):
            continue
        title = str(ch.get("title") or "").strip()
        start = max(0.0, _safe_float(ch.get("start"), 0.0))
        raw_end = ch.get("end")
        if raw_end is None:
            if t >= start:
                last_open_title = title
            continue
        end = max(start, _safe_float(raw_end, start))
        if start <= t < end:
            return title
        if t >= start and abs(t - end) <= 0.5:
            last_match_edge = title
    return last_match_edge or last_open_title


@dataclass(slots=True)
class _CacheEntry:
    data: bytes
    bucket_time: float
    exact_time: float
    source: str
    created_at: float


class _RequestHandle:
    """Wait handle shared by coalesced callers targeting the same bucket."""

    __slots__ = ("bucket_time", "event", "result", "superseded")

    def __init__(self, bucket_time: float) -> None:
        self.bucket_time = bucket_time
        self.event = threading.Event()
        self.result: dict[str, Any] | None = None
        self.superseded = False

    def resolve(self, payload: dict[str, Any], *, superseded: bool = False) -> None:
        self.result = payload
        self.superseded = superseded
        self.event.set()


class _ItemSlot:
    """Per-item single-flight + latest-wins execution slot."""

    __slots__ = ("running_bucket", "running_handle", "pending_bucket", "pending_handle", "pending_fn")

    def __init__(self) -> None:
        self.running_bucket: float | None = None
        self.running_handle: _RequestHandle | None = None
        self.pending_bucket: float | None = None
        self.pending_handle: _RequestHandle | None = None
        self.pending_fn: Callable[[], dict[str, Any]] | None = None


class ThumbnailStore:
    """Thread-safe bounded LRU seekbar preview store with safe single-connection policy."""

    def __init__(
        self,
        ffmpeg_getter: Callable[[], str | None] | None = None,
        max_entries: int = 300,
        max_item_dirs: int = 16,
        *,
        local_bucket_sec: float = 2.0,
        remote_bucket_sec: float = 5.0,
        harvest_bucket_sec: float = 5.0,
        cache_hit_tolerance_sec: float = 4.0,
        safe_fallback_tolerance_sec: float = 10.0,
        max_concurrent_ffmpeg: int = 2,
    ) -> None:
        self._ffmpeg_getter = ffmpeg_getter or _default_find_ffmpeg
        self._max_entries = max(1, int(max_entries))
        self._max_item_dirs = max(1, int(max_item_dirs))
        self._local_bucket_sec = max(0.5, float(local_bucket_sec))
        self._remote_bucket_sec = max(1.0, float(remote_bucket_sec))
        self._harvest_bucket_sec = max(1.0, float(harvest_bucket_sec))
        self._cache_hit_tolerance_sec = max(0.5, float(cache_hit_tolerance_sec))
        self._safe_fallback_tolerance_sec = max(
            self._cache_hit_tolerance_sec, float(safe_fallback_tolerance_sec)
        )

        # Bounded LRU cache:
        #   _global_lru: OrderedDict[(item_id, bucket_time), _CacheEntry]
        #   _items: OrderedDict[item_id, dict[bucket_time, _CacheEntry]]
        self._cache_lock = threading.Lock()
        self._global_lru: OrderedDict[tuple[str, float], _CacheEntry] = OrderedDict()
        self._items: OrderedDict[str, dict[float, _CacheEntry]] = OrderedDict()

        # Single-flight / latest-wins execution state per item.
        self._exec_lock = threading.Lock()
        self._slots: dict[str, _ItemSlot] = {}
        self._worker_threads: set[threading.Thread] = set()
        self._ffmpeg_sem = threading.Semaphore(max(1, int(max_concurrent_ffmpeg)))

        # Active subprocess tracking for clean shutdown (ResourceWarning-free).
        self._proc_lock = threading.Lock()
        self._active_procs: set[subprocess.Popen[bytes]] = set()
        self._closed = False

        # Background async harvest worker (single serialized thread, bounded queue).
        self._harvest_cond = threading.Condition()
        self._harvest_queue: deque[tuple[str, str | os.PathLike[str], float, float, dict[str, Any]]] = deque()
        self._harvest_max_queue = 16
        self._harvest_busy = False
        self._harvest_thread: threading.Thread | None = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def get_preview(
        self,
        item_id: str,
        target_sec: float,
        *,
        source_url: str = "",
        is_local: bool = False,
        local_path: str | os.PathLike[str] | None = None,
        session_window: dict[str, Any] | None = None,
        allow_remote: bool = False,
        chapters: list[dict] | None = None,
    ) -> dict[str, Any]:
        """Return a JPEG preview frame dict for `item_id` at `target_sec`."""
        clean_id = str(item_id or "").strip()
        t = max(0.0, _safe_float(target_sec, 0.0))
        chapter_title = find_chapter_title(chapters, t)

        if self._closed:
            return self._empty_response(
                bucket_sec=quantize_timestamp(t, self._local_bucket_sec),
                exact_time=t,
                reason="closed",
                chapter_title=chapter_title,
            )

        if not clean_id:
            return self._empty_response(
                bucket_sec=quantize_timestamp(t, self._local_bucket_sec),
                exact_time=t,
                reason="unavailable",
                chapter_title=chapter_title,
            )

        # Step 1 (Primary Cache Hit <= 4.0s)
        cached = self._cache_get_nearest(clean_id, t, self._cache_hit_tolerance_sec)
        if cached is not None:
            return self._hit_response(cached, source="cache", chapter_title=chapter_title)

        # Step 2 (Active HLS Session Disk Window — ZERO upstream HTTP)
        seg_match = self._find_covering_segment(session_window, t)
        if seg_match is not None:
            bucket_time = quantize_timestamp(t, self._local_bucket_sec)
            seg_path, init_path, packaging, offset_in_seg, abs_time = seg_match

            def _extract_from_segment() -> dict[str, Any]:
                # Re-check cache in case a concurrent harvest or previous slot filled it.
                recheck = self._cache_get_nearest(clean_id, t, self._cache_hit_tolerance_sec)
                if recheck is not None:
                    return self._hit_response(recheck, source="cache", chapter_title=chapter_title)
                jpeg = self._extract_segment_frame(
                    seg_path=seg_path,
                    packaging=packaging,
                    offset_in_seg=offset_in_seg,
                    init_path=init_path,
                    timeout=4.0,
                )
                if jpeg:
                    entry = self._cache_put(
                        clean_id,
                        bucket_time,
                        jpeg,
                        exact_time=abs_time,
                        source="segment",
                    )
                    return self._hit_response(entry, source="segment", chapter_title=chapter_title)
                return self._empty_response(
                    bucket_sec=bucket_time,
                    exact_time=t,
                    reason="unavailable",
                    chapter_title=chapter_title,
                )

            res = self._run_coalesced(clean_id, bucket_time, _extract_from_segment, chapter_title=chapter_title)
            if res["available"] or res["reason"] == "coalesced":
                return res

        # Step 3 (Local File `local://`)
        resolved_local = self._resolve_local_path(local_path) if is_local else None
        if resolved_local is not None:
            bucket_time = quantize_timestamp(t, self._local_bucket_sec)

            def _extract_from_local() -> dict[str, Any]:
                recheck = self._cache_get_nearest(clean_id, t, self._cache_hit_tolerance_sec)
                if recheck is not None:
                    return self._hit_response(recheck, source="cache", chapter_title=chapter_title)
                jpeg = self._extract_local_frame(resolved_local, bucket_time, timeout=4.0)
                if jpeg:
                    entry = self._cache_put(
                        clean_id,
                        bucket_time,
                        jpeg,
                        exact_time=bucket_time,
                        source="local",
                    )
                    return self._hit_response(entry, source="local", chapter_title=chapter_title)
                return self._empty_response(
                    bucket_sec=bucket_time,
                    exact_time=t,
                    reason="unavailable",
                    chapter_title=chapter_title,
                )

            return self._run_coalesced(clean_id, bucket_time, _extract_from_local, chapter_title=chapter_title)

        # Step 4 (Multi-Connection Remote Stream — ONLY when allow_remote=True)
        clean_url = str(source_url or "").strip()
        if allow_remote and clean_url and not clean_url.startswith("local://"):
            bucket_time = quantize_timestamp(t, self._remote_bucket_sec)

            def _extract_from_remote() -> dict[str, Any]:
                recheck = self._cache_get_nearest(clean_id, t, self._cache_hit_tolerance_sec)
                if recheck is not None:
                    return self._hit_response(recheck, source="cache", chapter_title=chapter_title)
                jpeg = self._extract_remote_frame(clean_url, bucket_time, timeout=5.0)
                if jpeg:
                    entry = self._cache_put(
                        clean_id,
                        bucket_time,
                        jpeg,
                        exact_time=bucket_time,
                        source="remote",
                    )
                    return self._hit_response(entry, source="remote", chapter_title=chapter_title)
                return self._empty_response(
                    bucket_sec=bucket_time,
                    exact_time=t,
                    reason="unavailable",
                    chapter_title=chapter_title,
                )

            return self._run_coalesced(clean_id, bucket_time, _extract_from_remote, chapter_title=chapter_title)

        # Step 5 (Single-Connection Safe Fallback: wider cache <= 10.0s, else instant safe miss)
        if not allow_remote:
            wider = self._cache_get_nearest(clean_id, t, self._safe_fallback_tolerance_sec)
            if wider is not None:
                return self._hit_response(wider, source="cache", chapter_title=chapter_title)
            return self._empty_response(
                bucket_sec=quantize_timestamp(t, self._remote_bucket_sec),
                exact_time=t,
                reason="single_connection",
                chapter_title=chapter_title,
            )

        return self._empty_response(
            bucket_sec=quantize_timestamp(t, self._remote_bucket_sec),
            exact_time=t,
            reason="unavailable",
            chapter_title=chapter_title,
        )

    def harvest_segment(
        self,
        item_id: str,
        seg_path: str | os.PathLike[str],
        seg_start: float,
        seg_end: float,
        *,
        actual_start_offset: float = 0.0,
        packaging: str = "",
        directory: str | os.PathLike[str] | None = None,
        init_path: str | os.PathLike[str] | None = None,
        bucket_sec: float | None = None,
    ) -> int:
        """Harvest lightweight JPEG frames from a disk HLS segment (ZERO HTTP requests).

        Returns the number of frames added to the cache. Never raises on missing or
        rolled-off segment files.
        """
        if self._closed:
            return 0
        clean_id = str(item_id or "").strip()
        if not clean_id or not seg_path:
            return 0

        try:
            path_obj = Path(seg_path)
            if not path_obj.is_file():
                return 0
        except OSError:
            return 0

        start_rel = max(0.0, _safe_float(seg_start, 0.0))
        end_rel = max(start_rel, _safe_float(seg_end, start_rel))
        offset = max(0.0, _safe_float(actual_start_offset, 0.0))
        abs_start = offset + start_rel
        abs_end = offset + end_rel
        seg_dur = max(0.0, abs_end - abs_start)

        step = max(1.0, _safe_float(bucket_sec, self._harvest_bucket_sec)) if bucket_sec is not None else self._harvest_bucket_sec
        resolved_pkg = self._normalize_packaging(packaging, path_obj)
        resolved_init = self._resolve_init_path(resolved_pkg, path_obj, directory, init_path)
        if resolved_pkg == "fmp4" and resolved_init is None:
            return 0

        # Compute target movie-timeline buckets falling inside [abs_start, abs_end].
        first_idx = int(math.ceil((abs_start - 1e-6) / step))
        targets: list[float] = []
        idx = first_idx
        while True:
            t_bucket = round(idx * step, 3)
            if t_bucket > abs_end + 1e-6:
                break
            if t_bucket >= abs_start - 1e-6:
                targets.append(t_bucket)
            idx += 1
            if len(targets) >= 12:
                break

        # Ensure at least one representative frame for segments shorter than `step`
        # if no bucket landed inside and nothing nearby is cached yet.
        if not targets:
            mid = round(abs_start + seg_dur * 0.5, 3)
            q_mid = quantize_timestamp(mid, step)
            if self._cache_get_nearest(clean_id, mid, step * 0.6) is None:
                targets.append(q_mid)

        harvested = 0
        for bucket_time in targets:
            if self._closed:
                break
            if self._cache_has_exact_bucket(clean_id, bucket_time):
                continue
            offset_in_seg = max(0.0, min(max(0.0, seg_dur - 0.05), bucket_time - abs_start))
            jpeg = self._extract_segment_frame(
                seg_path=path_obj,
                packaging=resolved_pkg,
                offset_in_seg=offset_in_seg,
                init_path=resolved_init,
                timeout=4.0,
            )
            if jpeg:
                exact_t = round(abs_start + offset_in_seg, 3)
                self._cache_put(
                    clean_id,
                    bucket_time,
                    jpeg,
                    exact_time=exact_t,
                    source="harvest",
                )
                harvested += 1
        return harvested

    def harvest_segment_async(
        self,
        item_id: str,
        seg_path: str | os.PathLike[str],
        seg_start: float,
        seg_end: float,
        *,
        actual_start_offset: float = 0.0,
        packaging: str = "",
        directory: str | os.PathLike[str] | None = None,
        init_path: str | os.PathLike[str] | None = None,
        bucket_sec: float | None = None,
    ) -> bool:
        """Non-blocking background segment harvest for PlaybackManager hooks."""
        if self._closed:
            return False
        kwargs: dict[str, Any] = {
            "actual_start_offset": actual_start_offset,
            "packaging": packaging,
            "directory": directory,
            "init_path": init_path,
            "bucket_sec": bucket_sec,
        }
        with self._harvest_cond:
            if self._closed:
                return False
            if len(self._harvest_queue) >= self._harvest_max_queue:
                self._harvest_queue.popleft()
            self._harvest_queue.append((item_id, seg_path, seg_start, seg_end, kwargs))
            if self._harvest_thread is None or not self._harvest_thread.is_alive():
                t = threading.Thread(
                    target=self._harvest_loop,
                    name="mavie-thumb-harvest",
                    daemon=True,
                )
                self._harvest_thread = t
                t.start()
            self._harvest_cond.notify()
        return True

    def flush_harvest(self, timeout: float = 5.0) -> bool:
        """Wait until all queued async harvest tasks complete."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._harvest_cond:
            while (self._harvest_queue or self._harvest_busy) and not self._closed:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._harvest_cond.wait(timeout=min(0.2, remaining))
            return not self._harvest_queue and not self._harvest_busy

    def clear_item(self, item_id: str) -> int:
        """Evict all cached frames and supersede any pending work for `item_id`."""
        clean_id = str(item_id or "").strip()
        if not clean_id:
            return 0
        removed = 0
        with self._cache_lock:
            buckets = self._items.pop(clean_id, None)
            if buckets:
                for b in buckets:
                    if self._global_lru.pop((clean_id, b), None) is not None:
                        removed += 1
        with self._exec_lock:
            slot = self._slots.get(clean_id)
            if slot is not None and slot.pending_handle is not None:
                slot.pending_handle.resolve(
                    self._empty_response(
                        bucket_sec=slot.pending_bucket or 0.0,
                        exact_time=slot.pending_bucket or 0.0,
                        reason="coalesced",
                        chapter_title="",
                    ),
                    superseded=True,
                )
                slot.pending_bucket = None
                slot.pending_handle = None
                slot.pending_fn = None
        return removed

    def close(self) -> None:
        """Shut down background threads, terminate active FFmpeg processes, and clear state."""
        self._closed = True

        # Wake and drain pending per-item hover slots.
        with self._exec_lock:
            for slot in self._slots.values():
                if slot.pending_handle is not None:
                    slot.pending_handle.resolve(
                        self._empty_response(
                            bucket_sec=slot.pending_bucket or 0.0,
                            exact_time=slot.pending_bucket or 0.0,
                            reason="closed",
                            chapter_title="",
                        ),
                        superseded=True,
                    )
                    slot.pending_bucket = None
                    slot.pending_handle = None
                    slot.pending_fn = None
            workers = list(self._worker_threads)

        # Wake harvest worker.
        with self._harvest_cond:
            self._harvest_queue.clear()
            self._harvest_cond.notify_all()
            harvest_thread = self._harvest_thread

        # Terminate any in-flight FFmpeg subprocesses cleanly.
        with self._proc_lock:
            procs = list(self._active_procs)
        for proc in procs:
            try:
                if proc.poll() is None:
                    proc.kill()
            except OSError:
                pass

        for worker in workers:
            if worker is not threading.current_thread():
                worker.join(timeout=2.0)
        if harvest_thread is not None and harvest_thread is not threading.current_thread():
            harvest_thread.join(timeout=2.0)

        with self._cache_lock:
            self._global_lru.clear()
            self._items.clear()

    def stats(self) -> dict[str, int]:
        """Return cache occupancy metrics for diagnostics/tests."""
        with self._cache_lock:
            total_bytes = sum(len(entry.data) for entry in self._global_lru.values())
            return {
                "entries": len(self._global_lru),
                "items": len(self._items),
                "bytes": total_bytes,
            }

    # ------------------------------------------------------------------
    # Cache Internals (Bounded LRU)
    # ------------------------------------------------------------------

    def _cache_put(
        self,
        item_id: str,
        bucket_time: float,
        data: bytes,
        *,
        exact_time: float,
        source: str,
    ) -> _CacheEntry:
        entry = _CacheEntry(
            data=data,
            bucket_time=bucket_time,
            exact_time=exact_time,
            source=source,
            created_at=time.monotonic(),
        )
        key = (item_id, bucket_time)
        with self._cache_lock:
            if item_id in self._items:
                self._items.move_to_end(item_id)
            else:
                while len(self._items) >= self._max_item_dirs:
                    evicted_id, evicted_buckets = self._items.popitem(last=False)
                    for b in evicted_buckets:
                        self._global_lru.pop((evicted_id, b), None)
                self._items[item_id] = {}

            self._items[item_id][bucket_time] = entry
            self._global_lru[key] = entry
            self._global_lru.move_to_end(key)

            while len(self._global_lru) > self._max_entries:
                (old_id, old_bucket), _ = self._global_lru.popitem(last=False)
                old_map = self._items.get(old_id)
                if old_map is not None:
                    old_map.pop(old_bucket, None)
                    if not old_map:
                        self._items.pop(old_id, None)
        return entry

    def _cache_has_exact_bucket(self, item_id: str, bucket_time: float) -> bool:
        with self._cache_lock:
            return (item_id, bucket_time) in self._global_lru

    def _cache_get_nearest(
        self,
        item_id: str,
        target_sec: float,
        tolerance_sec: float,
    ) -> _CacheEntry | None:
        with self._cache_lock:
            buckets = self._items.get(item_id)
            if not buckets:
                return None
            best_entry: _CacheEntry | None = None
            best_dist = tolerance_sec + 1e-9
            for entry in buckets.values():
                dist = min(
                    abs(entry.exact_time - target_sec),
                    abs(entry.bucket_time - target_sec),
                )
                if dist <= tolerance_sec + 1e-9 and dist < best_dist:
                    best_dist = dist
                    best_entry = entry
            if best_entry is not None:
                key = (item_id, best_entry.bucket_time)
                if key in self._global_lru:
                    self._global_lru.move_to_end(key)
                self._items.move_to_end(item_id)
            return best_entry

    # ------------------------------------------------------------------
    # Single-Flight / Latest-Wins Coalescing Executor
    # ------------------------------------------------------------------

    def _run_coalesced(
        self,
        item_id: str,
        bucket_time: float,
        fn: Callable[[], dict[str, Any]],
        *,
        chapter_title: str,
    ) -> dict[str, Any]:
        with self._exec_lock:
            if self._closed:
                return self._empty_response(
                    bucket_sec=bucket_time,
                    exact_time=bucket_time,
                    reason="closed",
                    chapter_title=chapter_title,
                )
            slot = self._slots.get(item_id)
            if slot is None:
                slot = _ItemSlot()
                self._slots[item_id] = slot

            # Case 1: Same bucket is currently running -> join its handle.
            if (
                slot.running_handle is not None
                and slot.running_bucket is not None
                and abs(slot.running_bucket - bucket_time) < 1e-6
            ):
                handle = slot.running_handle
            # Case 2: Same bucket is currently pending -> join its handle.
            elif (
                slot.pending_handle is not None
                and slot.pending_bucket is not None
                and abs(slot.pending_bucket - bucket_time) < 1e-6
            ):
                handle = slot.pending_handle
            # Case 3: Nothing running for this item -> start worker immediately.
            elif slot.running_handle is None:
                handle = _RequestHandle(bucket_time)
                slot.running_bucket = bucket_time
                slot.running_handle = handle
                worker = threading.Thread(
                    target=self._item_worker,
                    args=(item_id, slot, handle, fn),
                    name=f"mavie-thumb-{item_id[:16]}",
                    daemon=True,
                )
                self._worker_threads.add(worker)
                worker.start()
            # Case 4: Another bucket is running -> latest-wins pending slot.
            else:
                if slot.pending_handle is not None:
                    slot.pending_handle.resolve(
                        self._empty_response(
                            bucket_sec=slot.pending_bucket or 0.0,
                            exact_time=slot.pending_bucket or 0.0,
                            reason="coalesced",
                            chapter_title="",
                        ),
                        superseded=True,
                    )
                handle = _RequestHandle(bucket_time)
                slot.pending_bucket = bucket_time
                slot.pending_handle = handle
                slot.pending_fn = fn

        handle.event.wait(timeout=12.0)
        result = handle.result
        if result is None:
            return self._empty_response(
                bucket_sec=bucket_time,
                exact_time=bucket_time,
                reason="unavailable",
                chapter_title=chapter_title,
            )
        # Preserve each caller's own chapter title if shared across slightly different timestamps.
        if result.get("chapterTitle") != chapter_title and chapter_title:
            copied = dict(result)
            copied["chapterTitle"] = chapter_title
            return copied
        return result

    def _item_worker(
        self,
        item_id: str,
        slot: _ItemSlot,
        first_handle: _RequestHandle,
        first_fn: Callable[[], dict[str, Any]],
    ) -> None:
        handle = first_handle
        fn = first_fn
        try:
            while True:
                try:
                    payload = fn()
                except Exception:
                    payload = self._empty_response(
                        bucket_sec=handle.bucket_time,
                        exact_time=handle.bucket_time,
                        reason="unavailable",
                        chapter_title="",
                    )
                handle.resolve(payload)

                with self._exec_lock:
                    if self._closed or slot.pending_handle is None or slot.pending_fn is None:
                        slot.running_bucket = None
                        slot.running_handle = None
                        if slot.pending_handle is None:
                            self._slots.pop(item_id, None)
                        return
                    handle = slot.pending_handle
                    fn = slot.pending_fn
                    slot.running_bucket = slot.pending_bucket
                    slot.running_handle = handle
                    slot.pending_bucket = None
                    slot.pending_handle = None
                    slot.pending_fn = None
        finally:
            with self._exec_lock:
                self._worker_threads.discard(threading.current_thread())

    def _harvest_loop(self) -> None:
        while True:
            with self._harvest_cond:
                while not self._harvest_queue and not self._closed:
                    self._harvest_cond.wait(timeout=1.0)
                    if not self._harvest_queue:
                        self._harvest_thread = None
                        return
                if self._closed:
                    self._harvest_thread = None
                    return
                item_id, seg_path, seg_start, seg_end, kwargs = self._harvest_queue.popleft()
                self._harvest_busy = True

            try:
                self.harvest_segment(item_id, seg_path, seg_start, seg_end, **kwargs)
            except Exception:
                pass
            finally:
                with self._harvest_cond:
                    self._harvest_busy = False
                    self._harvest_cond.notify_all()

    # ------------------------------------------------------------------
    # Segment Window & File Resolution Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _normalize_packaging(packaging: str, seg_path: Path) -> str:
        pkg = str(packaging or "").strip().lower()
        if pkg in ("fmp4", "m4s", "mp4"):
            return "fmp4"
        if pkg in ("mpegts", "ts"):
            return "mpegts"
        suffix = seg_path.suffix.lower()
        if suffix in (".m4s", ".mp4"):
            return "fmp4"
        return "mpegts"

    @staticmethod
    def _resolve_init_path(
        packaging: str,
        seg_path: Path,
        directory: str | os.PathLike[str] | None,
        init_path: str | os.PathLike[str] | None,
    ) -> Path | None:
        if packaging != "fmp4":
            return None
        candidates: list[Path] = []
        if init_path:
            candidates.append(Path(init_path))
        if directory:
            candidates.append(Path(directory) / "init.mp4")
        candidates.append(seg_path.parent / "init.mp4")
        for cand in candidates:
            try:
                if cand.is_file():
                    return cand
            except OSError:
                continue
        return None

    @staticmethod
    def _resolve_local_path(local_path: str | os.PathLike[str] | None) -> Path | None:
        if not local_path:
            return None
        try:
            p = Path(local_path)
            if p.is_file():
                return p
        except OSError:
            return None
        return None

    def _find_covering_segment(
        self,
        session_window: dict[str, Any] | None,
        target_sec: float,
    ) -> tuple[Path, Path | None, str, float, float] | None:
        if not isinstance(session_window, dict):
            return None
        segments = session_window.get("segments")
        if not segments or not isinstance(segments, list):
            return None

        actual_offset = max(
            0.0,
            _safe_float(
                session_window.get("actualStartOffset")
                if "actualStartOffset" in session_window
                else session_window.get("actual_start_offset"),
                0.0,
            ),
        )
        raw_cache_start = (
            session_window.get("cacheStart")
            if "cacheStart" in session_window
            else session_window.get("cache_start")
        )
        cache_start = _safe_float(raw_cache_start, -1.0) if raw_cache_start is not None else -1.0
        directory = session_window.get("directory")
        packaging_hint = str(session_window.get("packaging") or "")

        # Detect whether segment start/end values are already on movie timeline or playlist-relative.
        segments_are_absolute = False
        if actual_offset > 0.5:
            first_seg = next((s for s in segments if isinstance(s, dict)), None)
            if first_seg is not None:
                first_start = _safe_float(first_seg.get("start"), 0.0)
                if cache_start >= 0.0 and abs(first_start - cache_start) <= 1.0 and first_start >= actual_offset - 1.0:
                    segments_are_absolute = True
                elif cache_start < 0.0 and first_start >= actual_offset - 1.0:
                    segments_are_absolute = True

        for seg in segments:
            if not isinstance(seg, dict):
                continue
            s_start = max(0.0, _safe_float(seg.get("start"), 0.0))
            s_end = max(s_start, _safe_float(seg.get("end"), s_start))
            abs_start = s_start if segments_are_absolute else (actual_offset + s_start)
            abs_end = s_end if segments_are_absolute else (actual_offset + s_end)

            if not (abs_start - 0.25 <= target_sec <= abs_end + 0.25):
                continue

            raw_path = seg.get("path")
            if not raw_path and directory and seg.get("name"):
                raw_path = os.path.join(str(directory), str(seg["name"]))
            if not raw_path:
                continue
            try:
                seg_path = Path(raw_path)
                if not seg_path.is_file():
                    continue
            except OSError:
                continue

            pkg = self._normalize_packaging(packaging_hint, seg_path)
            init_p = self._resolve_init_path(pkg, seg_path, directory, seg.get("initPath"))
            if pkg == "fmp4" and init_p is None:
                continue

            seg_dur = max(0.0, abs_end - abs_start)
            offset_in_seg = max(0.0, min(max(0.0, seg_dur - 0.05), target_sec - abs_start))
            exact_time = round(abs_start + offset_in_seg, 3)
            return seg_path, init_p, pkg, offset_in_seg, exact_time

        return None

    # ------------------------------------------------------------------
    # FFmpeg Extraction Helpers
    # ------------------------------------------------------------------

    def _extract_segment_frame(
        self,
        *,
        seg_path: Path,
        packaging: str,
        offset_in_seg: float,
        init_path: Path | None,
        timeout: float = 4.0,
    ) -> bytes | None:
        ffmpeg = self._get_ffmpeg()
        if not ffmpeg:
            return None

        tmp_path: str | None = None
        try:
            if packaging == "fmp4":
                if init_path is None:
                    return None
                try:
                    with init_path.open("rb") as f_init, seg_path.open("rb") as f_seg:
                        init_bytes = f_init.read()
                        seg_bytes = f_seg.read()
                except OSError:
                    return None
                if not init_bytes or not seg_bytes:
                    return None
                with tempfile.NamedTemporaryFile(
                    prefix="mavie_thumb_",
                    suffix=".mp4",
                    delete=False,
                ) as tmp_file:
                    tmp_file.write(init_bytes)
                    tmp_file.write(seg_bytes)
                    tmp_path = tmp_file.name
                input_path = tmp_path
            else:
                if not seg_path.is_file():
                    return None
                input_path = str(seg_path)

            # Try seeking to offset_in_seg when > 0.4s into the segment; fallback to first frame.
            if offset_in_seg >= 0.4:
                args = [
                    ffmpeg,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-nostdin",
                    "-i",
                    input_path,
                    "-ss",
                    f"{offset_in_seg:.3f}",
                    "-frames:v",
                    "1",
                    "-vf",
                    "scale=320:-2",
                    "-q:v",
                    "5",
                    "-f",
                    "image2",
                    "pipe:1",
                ]
                data = self._run_ffmpeg_jpeg(args, timeout=timeout)
                if data:
                    return data

            fallback_args = [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-i",
                input_path,
                "-frames:v",
                "1",
                "-vf",
                "scale=320:-2",
                "-q:v",
                "5",
                "-f",
                "image2",
                "pipe:1",
            ]
            return self._run_ffmpeg_jpeg(fallback_args, timeout=timeout)
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def _extract_local_frame(
        self,
        local_path: Path,
        target_sec: float,
        *,
        timeout: float = 4.0,
    ) -> bytes | None:
        ffmpeg = self._get_ffmpeg()
        if not ffmpeg:
            return None
        args = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-ss",
            f"{max(0.0, target_sec):.3f}",
            "-noaccurate_seek",
            "-i",
            str(local_path),
            "-frames:v",
            "1",
            "-vf",
            "scale=320:-2",
            "-q:v",
            "5",
            "-f",
            "image2",
            "pipe:1",
        ]
        data = self._run_ffmpeg_jpeg(args, timeout=timeout)
        if data:
            return data
        # If target_sec was past the last keyframe / near EOF, retry at 0.0? No, retry without -noaccurate_seek.
        if target_sec > 0.0:
            retry_args = [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-ss",
                f"{max(0.0, target_sec - 1.0):.3f}",
                "-i",
                str(local_path),
                "-frames:v",
                "1",
                "-vf",
                "scale=320:-2",
                "-q:v",
                "5",
                "-f",
                "image2",
                "pipe:1",
            ]
            return self._run_ffmpeg_jpeg(retry_args, timeout=timeout)
        return None

    def _extract_remote_frame(
        self,
        source_url: str,
        target_sec: float,
        *,
        timeout: float = 5.0,
    ) -> bytes | None:
        ffmpeg = self._get_ffmpeg()
        if not ffmpeg:
            return None
        args = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-rw_timeout",
            "5000000",
            "-analyzeduration",
            "1000000",
            "-probesize",
            "2000000",
            "-ss",
            f"{max(0.0, target_sec):.3f}",
            "-noaccurate_seek",
            "-i",
            source_url,
            "-frames:v",
            "1",
            "-vf",
            "scale=320:-2",
            "-q:v",
            "5",
            "-f",
            "image2",
            "pipe:1",
        ]
        return self._run_ffmpeg_jpeg(args, timeout=timeout)

    def _get_ffmpeg(self) -> str | None:
        try:
            exe = self._ffmpeg_getter()
            return str(exe) if exe else None
        except Exception:
            return None

    def _run_ffmpeg_jpeg(self, args: list[str], *, timeout: float) -> bytes | None:
        if self._closed:
            return None
        acquired = self._ffmpeg_sem.acquire(timeout=max(0.5, timeout))
        if not acquired:
            return None
        proc: subprocess.Popen[bytes] | None = None
        try:
            if self._closed:
                return None
            proc = subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            with self._proc_lock:
                self._active_procs.add(proc)
            try:
                stdout, _ = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.communicate(timeout=1.0)
                except Exception:
                    try:
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass
                return None
            if proc.returncode == 0 and stdout and stdout.startswith(JPEG_MAGIC):
                return stdout
            return None
        except OSError:
            return None
        finally:
            if proc is not None:
                with self._proc_lock:
                    self._active_procs.discard(proc)
                if proc.stdout is not None:
                    try:
                        proc.stdout.close()
                    except OSError:
                        pass
                if proc.poll() is None:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    try:
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass
            self._ffmpeg_sem.release()

    # ------------------------------------------------------------------
    # Response Builders
    # ------------------------------------------------------------------

    @staticmethod
    def _hit_response(
        entry: _CacheEntry,
        *,
        source: str,
        chapter_title: str,
    ) -> dict[str, Any]:
        return {
            "available": True,
            "data": entry.data,
            "contentType": CONTENT_TYPE_JPEG,
            "bucketSec": entry.bucket_time,
            "exactTime": entry.exact_time,
            "source": source,
            "reason": "",
            "chapterTitle": chapter_title,
        }

    @staticmethod
    def _empty_response(
        *,
        bucket_sec: float,
        exact_time: float,
        reason: str,
        chapter_title: str,
    ) -> dict[str, Any]:
        return {
            "available": False,
            "data": None,
            "contentType": CONTENT_TYPE_JPEG,
            "bucketSec": bucket_sec,
            "exactTime": exact_time,
            "source": "none",
            "reason": reason,
            "chapterTitle": chapter_title,
        }
