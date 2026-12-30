"""Bounded, private FFmpeg playback sessions for the local IPTV server.

Only opaque local source URLs should be passed to this module. FFmpeg receives
those URLs on its command line, but provider credentials never enter manifests,
segment names, or diagnostic output.
"""

from __future__ import annotations

import importlib
import importlib.util
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field


class SessionExpiredError(FileNotFoundError):
    """Raised when a playback session was stopped or reaped."""


_SESSION_ID = re.compile(r"[a-f0-9]{32}\Z")
_MEDIA_FILE = re.compile(
    r"(?:(?:master|index|index_vtt)\.m3u8|init\.mp4|index[0-9]+\.vtt|seg_[0-9]{9,}\.(?:ts|m4s))\Z"
)

QUALITY_PRESETS = ("max", "original", "1080p", "720p")
_QUALITY_MAX_DIMS: dict[str, tuple[int, int] | None] = {
    "max": None,
    "original": None,
    "1080p": (1920, 1080),
    "720p": (1280, 720),
}

_FALLBACK_TEXT_SUBTITLE_CODECS = frozenset({
    "subrip", "srt", "ass", "ssa", "webvtt", "vtt",
    "mov_text", "tx3g", "text", "utf8", "microdvd",
    "sami", "smi", "jacosub", "mpl2", "pjs", "realtext",
    "stl", "subviewer", "subviewer1", "vplayer", "eia_608",
    "cc_dec", "ttml",
})
_FALLBACK_OVERLAY_BITMAP_CODECS = frozenset({
    "hdmv_pgs_subtitle", "pgssub",
})
_FALLBACK_BITMAP_SUBTITLE_CODECS = frozenset({
    "hdmv_pgs_subtitle", "pgssub", "dvd_subtitle", "dvdsub",
    "dvb_subtitle", "dvbsub", "xsub", "hdmv_text_subtitle",
})
_FALLBACK_UNSUPPORTED_SUBTITLE_CODECS = frozenset({
    "dvb_teletext", "arib_caption", "bin_data", "none",
})
_MKS_TRANSCODE_TO_SRT_CODECS = frozenset({
    "mov_text", "tx3g", "eia_608", "cc_dec", "sami", "smi", "microdvd", "ttml", "stl",
})

# Keep legacy name exported for server.py and existing callers.
BITMAP_SUBTITLES = _FALLBACK_BITMAP_SUBTITLE_CODECS

_ISO639_1_TO_2 = {
    "tr": "tur", "en": "eng", "de": "deu", "fr": "fra", "ru": "rus",
    "ar": "ara", "es": "spa", "it": "ita", "ja": "jpn", "ko": "kor",
    "pt": "por", "az": "aze", "ku": "kur", "nl": "nld", "pl": "pol",
    "zh": "zho", "el": "ell", "fa": "fas", "hi": "hin", "uk": "ukr",
    "sv": "swe", "no": "nor", "da": "dan", "fi": "fin", "cs": "ces",
    "ro": "ron", "hu": "hun", "bg": "bul", "he": "heb", "id": "ind",
    "ms": "msa", "th": "tha", "vi": "vie",
}
_ISO639_2B_TO_T = {
    "ger": "deu", "fre": "fra", "dut": "nld", "chi": "zho",
    "gre": "ell", "per": "fas", "cze": "ces", "rum": "ron",
}

_TITLE_LANG_PATTERNS = (
    (re.compile(r"\b(t[uü]rk[cç]e|turkish|\btr\b|dublaj)\b", re.I), "tur"),
    (re.compile(r"\b(ingilizce|english|\beng?\b|original|orijinal)\b", re.I), "eng"),
    (re.compile(r"\b(almanca|german|deutsch|\bdeu\b|\bger\b)\b", re.I), "deu"),
    (re.compile(r"\b(frans[ıi]zca|french|fran[cç]ais|\bfra\b|\bfre\b)\b", re.I), "fra"),
    (re.compile(r"\b(rus[cç]a|russian|\brus\b)\b", re.I), "rus"),
    (re.compile(r"\b(arap[cç]a|arabic|\bara\b)\b", re.I), "ara"),
    (re.compile(r"\b(ispanyolca|spanish|espa[nñ]ol|\bspa\b)\b", re.I), "spa"),
    (re.compile(r"\b(italyanca|italian|italiano|\bita\b)\b", re.I), "ita"),
    (re.compile(r"\b(japonca|japanese|\bjpn\b)\b", re.I), "jpn"),
    (re.compile(r"\b(korece|korean|\bkor\b)\b", re.I), "kor"),
    (re.compile(r"\b(portekizce|portuguese|\bpor\b)\b", re.I), "por"),
    (re.compile(r"\b(azerice|azerbaijani|\baze\b)\b", re.I), "aze"),
    (re.compile(r"\b(k[uü]rt[cç]e|kurdish|\bkur\b)\b", re.I), "kur"),
)

_IMAGE_ONLY_CODECS = frozenset({"mjpeg", "png", "bmp", "gif", "webp", "tiff", "ppm"})
_H264_CODECS = frozenset({"h264", "avc", "avc1"})
_HEVC_CODECS = frozenset({"hevc", "h265", "hvc1", "hev1"})
_AV1_CODECS = frozenset({"av1", "av01"})
_VP9_CODECS = frozenset({"vp9", "vp09"})
_SAFE_8BIT_PIXELS = frozenset({"yuv420p", "yuvj420p", "nv12"})

_FFMPEG_CAPS_LOCK = threading.Lock()
_FFMPEG_CAPS_CACHE: dict[str, dict] = {}


def _load_subtitles_module():
    """Import the sibling subtitles module lazily if available."""
    try:
        return importlib.import_module("subtitles")
    except ImportError:
        return None


def _normalize_language(raw: str) -> str:
    sub_mod = _load_subtitles_module()
    if sub_mod is not None and hasattr(sub_mod, "normalize_language"):
        return sub_mod.normalize_language(raw)
    clean = str(raw or "").strip().lower().replace("_", "-")
    if not clean:
        return "und"
    primary = clean.split("-", 1)[0]
    if primary in ("", "und", "unk", "unknown", "mul", "zxx", "qaa"):
        return "und"
    if primary in _ISO639_1_TO_2:
        return _ISO639_1_TO_2[primary]
    if primary in _ISO639_2B_TO_T:
        return _ISO639_2B_TO_T[primary]
    if re.fullmatch(r"[a-z]{2,3}", primary):
        return primary
    return "und"


def _classify_subtitle_codec(codec: str) -> str:
    sub_mod = _load_subtitles_module()
    if sub_mod is not None and hasattr(sub_mod, "classify_subtitle_codec"):
        return sub_mod.classify_subtitle_codec(codec)
    c = str(codec or "").strip().lower()
    if c in _FALLBACK_BITMAP_SUBTITLE_CODECS:
        return "bitmap"
    if c in _FALLBACK_UNSUPPORTED_SUBTITLE_CODECS:
        return "unsupported"
    if c in _FALLBACK_TEXT_SUBTITLE_CODECS or not c:
        return "text"
    return "text"


def _is_overlay_bitmap_codec(codec: str) -> bool:
    sub_mod = _load_subtitles_module()
    if sub_mod is not None and hasattr(sub_mod, "is_overlay_bitmap_codec"):
        return bool(sub_mod.is_overlay_bitmap_codec(codec))
    return str(codec or "").strip().lower() in _FALLBACK_OVERLAY_BITMAP_CODECS


def _requires_burnin_subtitle(codec: str) -> bool:
    sub_mod = _load_subtitles_module()
    if sub_mod is not None and hasattr(sub_mod, "is_burnin_bitmap_codec"):
        return bool(sub_mod.is_burnin_bitmap_codec(codec))
    c = str(codec or "").strip().lower()
    return _classify_subtitle_codec(c) == "bitmap" and c not in _FALLBACK_OVERLAY_BITMAP_CODECS


def _subtitle_codec_capabilities(codec: str) -> dict:
    sub_mod = _load_subtitles_module()
    if sub_mod is not None and hasattr(sub_mod, "subtitle_codec_capabilities"):
        return dict(sub_mod.subtitle_codec_capabilities(codec))
    c = str(codec or "").strip().lower()
    kind = _classify_subtitle_codec(c)
    if kind == "text":
        return {
            "kind": "text",
            "bitmap": False,
            "supported": True,
            "overlaySupported": True,
            "burnInRequired": False,
        }
    if kind == "bitmap":
        overlay = c in _FALLBACK_OVERLAY_BITMAP_CODECS
        return {
            "kind": "bitmap",
            "bitmap": True,
            "supported": True,
            "overlaySupported": overlay,
            "burnInRequired": not overlay,
        }
    return {
        "kind": "unsupported",
        "bitmap": False,
        "supported": False,
        "overlaySupported": False,
        "burnInRequired": False,
    }


def _select_sidetap_tracks(
    subtitles: list[dict],
    preferred_idx: int | None = None,
    max_tracks: int = 32,
) -> list[dict]:
    sub_mod = _load_subtitles_module()
    if sub_mod is not None and hasattr(sub_mod, "select_sidetap_tracks"):
        return sub_mod.select_sidetap_tracks(subtitles, preferred_idx=preferred_idx, max_tracks=max_tracks)
    candidates: list[dict] = []
    seen: set[int] = set()
    for track in subtitles or ():
        if not isinstance(track, dict):
            continue
        idx = track.get("index")
        if not isinstance(idx, int) or isinstance(idx, bool) or idx < 0 or idx in seen:
            continue
        codec = str(track.get("codec") or "").strip().lower()
        kind = track.get("kind") or _classify_subtitle_codec(codec)
        is_pgs = _is_overlay_bitmap_codec(codec)
        if not is_pgs and (kind != "text" or track.get("bitmap")):
            continue
        seen.add(idx)
        candidates.append(track)
    if preferred_idx is not None:
        candidates.sort(key=lambda t: (0 if t.get("index") == preferred_idx else 1))
    return candidates[:max(0, int(max_tracks))]


def _build_sidetap_ffmpeg_args(
    tracks: list[dict],
    out_path: Path | str,
) -> tuple[list[str], dict[int, int]]:
    sub_mod = _load_subtitles_module()
    if sub_mod is not None and hasattr(sub_mod, "build_sidetap_ffmpeg_args"):
        return sub_mod.build_sidetap_ffmpeg_args(tracks, out_path)
    if not tracks:
        return [], {}
    args: list[str] = []
    track_map: dict[int, int] = {}
    for out_idx, track in enumerate(tracks):
        stream_idx = int(track["index"])
        codec = str(track.get("codec") or "").lower()
        args += ["-map", f"0:{stream_idx}"]
        target_codec = "srt" if codec in _MKS_TRANSCODE_TO_SRT_CODECS else "copy"
        args += [f"-c:s:{out_idx}", target_codec]
        track_map[out_idx + 1] = stream_idx
    args += [
        "-vn", "-an", "-dn",
        "-avoid_negative_ts", "disabled",
        "-live", "1",
        "-cluster_size_limit", "1",
        "-flush_packets", "1",
        "-f", "matroska",
        str(out_path),
    ]
    return args, track_map


def _build_start_pts_ffmpeg_args(out_path: Path | str) -> list[str]:
    sub_mod = _load_subtitles_module()
    if sub_mod is not None and hasattr(sub_mod, "build_start_pts_ffmpeg_args"):
        return sub_mod.build_start_pts_ffmpeg_args(out_path)
    return [
        "-map", "0:V:0?",
        "-frames:v", "1",
        "-an", "-sn", "-dn",
        "-c:v", "copy",
        "-flush_packets", "1",
        "-f", "framecrc",
        str(out_path),
    ]


def _parse_start_pts_file(path: Path | str) -> float | None:
    sub_mod = _load_subtitles_module()
    if sub_mod is not None and hasattr(sub_mod, "parse_start_pts_file"):
        return sub_mod.parse_start_pts_file(path)
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    tb_num, tb_den = 1, 1000
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        tb_match = re.match(r"^#tb\s+0:\s*(\d+)/(\d+)", line)
        if tb_match:
            tb_num, tb_den = int(tb_match[1]), int(tb_match[2])
            continue
        if line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 3:
            try:
                pts = int(parts[2])
                if tb_den > 0:
                    value = pts * (tb_num / tb_den)
                    if math.isfinite(value):
                        return max(0.0, value)
            except ValueError:
                pass
    return None


def _infer_language(lang: str, title: str) -> str:
    sub_mod = _load_subtitles_module()
    if sub_mod is not None and hasattr(sub_mod, "normalize_language"):
        return sub_mod.normalize_language(lang, title)
    clean = _normalize_language(lang)
    if clean != "und" or not title:
        return clean
    folded = title.replace("İ", "i").replace("I", "ı").lower()
    for pattern, code in _TITLE_LANG_PATTERNS:
        if pattern.search(folded) or pattern.search(title):
            return code
    return clean


infer_language = _infer_language


def _parse_channel_count(channels_text: str, extra: str) -> int:
    text = (channels_text or "").lower()
    if text.startswith("7.1"):
        return 8
    if text.startswith("6.1"):
        return 7
    if text.startswith("5.1"):
        return 6
    if text.startswith("5.0"):
        return 5
    if text.startswith("4.0") or text.startswith("quad"):
        return 4
    if text.startswith("2.1"):
        return 3
    if text.startswith("stereo") or text.startswith("2.0"):
        return 2
    if text.startswith("mono") or text.startswith("1.0"):
        return 1
    m = re.search(r"\b(\d+)\s+channels\b", extra, re.I)
    if m:
        try:
            return int(m[1])
        except ValueError:
            pass
    return 0


def _strip_parenthesized(text: str) -> str:
    """Remove parenthesized segments so resolution regex ignores codec/color details."""
    out: list[str] = []
    depth = 0
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            if depth > 0:
                depth -= 1
        elif depth == 0:
            out.append(ch)
    return "".join(out)


_PIX_16BIT_RE = re.compile(r"(?:p16|p016|p216|p416|16(?:le|be)|gray16)")
_PIX_12BIT_RE = re.compile(r"(?:p12|p012|p212|p412|12(?:le|be)|gray12)")
_PIX_10BIT_RE = re.compile(r"(?:p10|p010|p210|p410|10(?:le|be)|gray10)")


def _pixel_format_bit_depth(pix: str) -> int:
    clean = str(pix or "").strip().lower()
    if not clean or clean in _SAFE_8BIT_PIXELS:
        return 8
    if _PIX_16BIT_RE.search(clean):
        return 16
    if _PIX_12BIT_RE.search(clean):
        return 12
    if _PIX_10BIT_RE.search(clean):
        return 10
    return 8


def _parse_video_stream_info(idx: int, codec: str, extra: str) -> dict:
    info: dict = {
        "videoCodec": codec.lower(),
        "videoIndex": idx,
        "doviProfile": None,
        "doviCompatId": None,
        "doviHasEl": False,
    }
    pix_match = re.search(
        r"\b(yuv[a-z0-9]+|nv12|nv21|p010[a-z]*|p016[a-z]*|rgb[a-z0-9]*|bgr[a-z0-9]*|gbrp[a-z0-9]*|gray[a-z0-9]*)\b",
        extra,
    )
    pix = pix_match[1].lower() if pix_match else ""
    if pix:
        info["pixelFormat"] = pix
        # Check color metadata inside parentheses immediately after pixelFormat.
        after_pix = extra[pix_match.end():]
        if after_pix.startswith("("):
            close = after_pix.find(")")
            if close > 0:
                desc = after_pix[1:close].lower()
                triple = re.search(r"\b([a-z0-9_-]+)/([a-z0-9_-]+)/([a-z0-9_-]+)\b", desc)
                if triple:
                    c_space, c_prim, c_trc = triple.groups()
                    if c_space != "unknown":
                        info["colorSpace"] = c_space
                    if c_prim != "unknown":
                        info["colorPrimaries"] = c_prim
                    if c_trc != "unknown":
                        info["colorTransfer"] = c_trc
                else:
                    for token in (t.strip() for t in desc.split(",")):
                        if token in ("bt709", "bt2020nc", "bt2020c", "bt470bg", "smpte170m"):
                            info.setdefault("colorSpace", token)
                            if token == "bt709":
                                info.setdefault("colorPrimaries", "bt709")
                                info.setdefault("colorTransfer", "bt709")
                        elif token in ("smpte2084", "arib-std-b67"):
                            info["colorTransfer"] = token
    trc = info.get("colorTransfer", "")
    extra_lower = extra.lower()
    if trc == "smpte2084" or "smpte2084" in extra_lower:
        info["hdr"] = True
        info["hdrFormat"] = "hdr10"
        info.setdefault("colorTransfer", "smpte2084")
        info.setdefault("colorPrimaries", "bt2020")
        info.setdefault("colorSpace", "bt2020nc")
    elif trc == "arib-std-b67" or "arib-std-b67" in extra_lower:
        info["hdr"] = True
        info["hdrFormat"] = "hlg"
        info.setdefault("colorTransfer", "arib-std-b67")
        info.setdefault("colorPrimaries", "bt2020")
        info.setdefault("colorSpace", "bt2020nc")
    else:
        info["hdr"] = False
        info["hdrFormat"] = ""

    pix_depth = _pixel_format_bit_depth(pix)
    if pix_depth > 8:
        info["bitDepth"] = pix_depth
    elif "main 10" in extra_lower or "high 10" in extra_lower or info["hdr"]:
        info["bitDepth"] = 10
    else:
        info["bitDepth"] = 8

    stripped = _strip_parenthesized(extra)
    dim = re.search(r"(?:,\s*|\s+)([1-9]\d{2,4})x([1-9]\d{2,4})(?=[\s,\[]|$)", stripped)
    if dim:
        w, h = int(dim[1]), int(dim[2])
        if 16 <= w <= 16384 and 16 <= h <= 16384:
            info["width"] = w
            info["height"] = h
    fps = re.search(r"\b(\d+(?:\.\d+)?)\s+fps\b", stripped)
    if fps:
        try:
            info["fps"] = float(fps[1])
        except ValueError:
            pass
    return info


_CHAPTER_RE = re.compile(
    r"^\s*Chapter\s+#0:(\d+):\s*start\s+(-?\d+(?:\.\d+)?),\s*end\s+(-?\d+(?:\.\d+)?)",
    re.I,
)
_SECTION_BREAK_RE = re.compile(
    r"^\s*(?:Chapters:|Chapter\s+#|Program\s+\d+|Output\s+#|Input\s+#|Stream mapping:|At least one|Press \[q\]|Side data:)",
    re.I,
)


def parse_tracks(diagnostic: str) -> dict:
    """Read input stream metadata from the bundled FFmpeg (no ffprobe needed)."""
    result: dict = {"audio": [], "subtitles": [], "chapters": [], "scanned": False}
    duration = re.search(r"^\s*Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?),", diagnostic, re.M)
    if duration:
        hours, minutes, seconds = map(float, duration.groups())
        result["duration"] = hours * 3600 + minutes * 60 + seconds
    start_match = re.search(r"^\s*Duration:[^\n]*?\bstart:\s*(-?\d+(?:\.\d+)?)", diagnostic, re.M)
    if start_match:
        try:
            result["containerStart"] = float(start_match[1])
        except ValueError:
            pass
    bitrate_match = re.search(r"^\s*Duration:[^\n]*?\bbitrate:\s*(\d+)\s*kb/s", diagnostic, re.M)
    if bitrate_match:
        try:
            result["bitrateKbps"] = int(bitrate_match[1])
        except ValueError:
            pass

    current: dict | None = None
    current_chapter: dict | None = None
    in_primary_video = False
    in_video_side_data = False
    primary_video: dict | None = None
    fallback_video: dict | None = None

    for line in diagnostic.splitlines():
        if re.match(r"\s*Stream #", line):
            current = None
            current_chapter = None
            in_primary_video = False
            in_video_side_data = False
            video_match = re.match(
                r"\s*Stream #0:(\d+)(?:\[[^\]]+\])?(?:\(([^)]+)\))?:\s*Video:\s*([\w]+)(.*)",
                line,
            )
            if video_match:
                v_idx_str, _v_lang, v_codec, v_extra = video_match.groups()
                v_codec_l = v_codec.lower()
                extra_l = v_extra.lower()
                # Skip attached cover art / thumbnails so they never mask the real video track.
                if "(attached pic)" in extra_l or "(timed thumbnails)" in extra_l:
                    continue
                is_still_art = v_codec_l in _IMAGE_ONLY_CODECS and " fps" not in extra_l and " tbr" not in extra_l
                parsed_v = _parse_video_stream_info(int(v_idx_str), v_codec_l, v_extra)
                if is_still_art:
                    if fallback_video is None:
                        fallback_video = parsed_v
                else:
                    if primary_video is None:
                        primary_video = parsed_v
                        in_primary_video = True
                    result["scanned"] = True
                continue

            match = re.match(
                r"\s*Stream #0:(\d+)(?:\[[^\]]+\])?(?:\(([^)]+)\))?:\s*(Audio|Subtitle):\s*([\w]+)(.*)",
                line,
            )
            if not match:
                continue
            idx, lang, kind, codec, extra = match.groups()
            codec_l = codec.lower()
            extra_l = extra.lower()
            current = {
                "id": f"stream:{idx}",
                "index": int(idx),
                "language": _normalize_language(lang or "und"),
                "codec": codec_l,
                "title": "",
                "default": "(default)" in extra_l,
                "forced": "(forced)" in extra_l,
                "hearingImpaired": "(hearing impaired)" in extra_l,
            }
            if kind == "Audio":
                channels = re.search(r"\b(mono|stereo|[2567]\.1(?:\([^)]+\))?|[245]\.0(?:\([^)]+\))?|quad)\b", extra)
                ch_str = channels.group(0) if channels else ""
                current["channels"] = ch_str
                current["channelCount"] = _parse_channel_count(ch_str, extra)
                result["audio"].append(current)
            else:
                sub_caps = _subtitle_codec_capabilities(codec_l)
                current["subtitleIndex"] = len(result["subtitles"])
                current["kind"] = sub_caps["kind"]
                current["bitmap"] = sub_caps["bitmap"]
                current["supported"] = sub_caps["supported"]
                current["overlaySupported"] = sub_caps["overlaySupported"]
                current["burnInRequired"] = sub_caps["burnInRequired"]
                current["source"] = "embedded"
                result["subtitles"].append(current)
            result["scanned"] = True
            continue

        ch_match = _CHAPTER_RE.match(line)
        if ch_match:
            current = None
            in_primary_video = False
            in_video_side_data = False
            try:
                ch_start = max(0.0, float(ch_match[2]))
                ch_end = max(ch_start, float(ch_match[3]))
            except ValueError:
                current_chapter = None
                continue
            current_chapter = {
                "index": len(result["chapters"]),
                "start": round(ch_start, 3),
                "end": round(ch_end, 3),
                "title": "",
            }
            result["chapters"].append(current_chapter)
            continue

        if _SECTION_BREAK_RE.match(line):
            current = None
            current_chapter = None
            if re.match(r"^\s*Side data:", line, re.I):
                in_video_side_data = in_primary_video
            else:
                in_primary_video = False
                in_video_side_data = False
            continue

        if in_video_side_data and primary_video is not None:
            if re.search(r"DOVI\s+configuration\s+record|Dolby\s+Vision", line, re.I):
                primary_video["hdr"] = True
                primary_video["hdrFormat"] = "dovi"
                primary_video["bitDepth"] = max(primary_video.get("bitDepth", 8), 10)
            if primary_video.get("hdrFormat") == "dovi":
                m_prof = re.search(r"\b(?:dv_)?profile\s*[:=]\s*(\d+)\b", line, re.I)
                if m_prof:
                    primary_video["doviProfile"] = int(m_prof[1])
                m_compat = re.search(
                    r"\b(?:(?:dv_)?bl_signal_)?compat(?:ibility)?[_\s]*id\s*[:=]\s*(\d+)\b",
                    line,
                    re.I,
                )
                if m_compat:
                    primary_video["doviCompatId"] = int(m_compat[1])
                m_el = re.search(r"\bel(?:_present)?[_\s]*flag\s*[:=]\s*(\d+|true|false)\b", line, re.I)
                if m_el:
                    val = m_el[1].lower()
                    primary_video["doviHasEl"] = val not in ("0", "false")
            continue

        if current_chapter is not None:
            title = re.match(r"\s*title\s*:\s*(.*)", line, re.I)
            if title:
                current_chapter["title"] = title[1].strip()[:180]
            continue

        if current is not None:
            title = re.match(r"\s*title\s*:\s*(.*)", line, re.I)
            if title:
                current["title"] = title[1].strip()[:180]
                current["language"] = _infer_language(current["language"], current["title"])
                continue
            lang_meta = re.match(r"\s*language\s*:\s*([A-Za-z]{2,3}(?:[-_][A-Za-z0-9]{2,8})?)\b", line, re.I)
            if lang_meta and current["language"] in ("und", "unk", ""):
                current["language"] = _normalize_language(lang_meta[1])

    chosen_video = primary_video or fallback_video
    if chosen_video is not None:
        result.update(chosen_video)
        result["scanned"] = True

    return result


def _probe_encoder_runtime(ffmpeg_path: str, encoder: str) -> bool:
    """Verify hardware encoder actually opens on this machine (VMs/CI may lack GPU)."""
    run_kwargs = (
        {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
        if sys.platform.startswith("win")
        else {}
    )
    cmd = [
        ffmpeg_path, "-hide_banner", "-loglevel", "error", "-nostdin",
        "-f", "lavfi", "-i", "color=black:s=64x64:r=24:d=0.05",
        "-frames:v", "1", "-c:v", encoder, "-f", "null", "-",
    ]
    try:
        res = subprocess.run(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=5, **run_kwargs,
        )
        return res.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def detect_ffmpeg_capabilities(ffmpeg_path: str | None) -> dict:
    """Detect available hardware encoders and filters once per resolved FFmpeg path."""
    default = {
        "hevc_videotoolbox": False,
        "h264_videotoolbox": False,
        "aac_at": False,
        "libx264": False,
        "libx265": False,
        "zscale": False,
        "tonemap": False,
        "dovi_rpu": False,
        "noise": False,
    }
    if not ffmpeg_path:
        return dict(default)
    resolved = str(Path(ffmpeg_path).resolve()) if Path(ffmpeg_path).exists() else str(ffmpeg_path)
    with _FFMPEG_CAPS_LOCK:
        cached = _FFMPEG_CAPS_CACHE.get(resolved)
        if cached is not None:
            return dict(cached)

    caps = dict(default)
    run_kwargs = (
        {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
        if sys.platform.startswith("win")
        else {}
    )
    try:
        enc_out = subprocess.run(
            [resolved, "-hide_banner", "-encoders"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=8, **run_kwargs,
        ).stdout.decode("utf-8", errors="replace")
        caps["libx264"] = bool(re.search(r"\blibx264\b", enc_out))
        caps["libx265"] = bool(re.search(r"\blibx265\b", enc_out))
        if sys.platform == "darwin":
            if re.search(r"\bh264_videotoolbox\b", enc_out):
                caps["h264_videotoolbox"] = _probe_encoder_runtime(resolved, "h264_videotoolbox")
            if re.search(r"\bhevc_videotoolbox\b", enc_out):
                caps["hevc_videotoolbox"] = _probe_encoder_runtime(resolved, "hevc_videotoolbox")
            caps["aac_at"] = bool(re.search(r"\baac_at\b", enc_out))
    except (OSError, subprocess.TimeoutExpired):
        pass

    try:
        flt_out = subprocess.run(
            [resolved, "-hide_banner", "-filters"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=8, **run_kwargs,
        ).stdout.decode("utf-8", errors="replace")
        caps["zscale"] = bool(re.search(r"\bzscale\b", flt_out))
        caps["tonemap"] = bool(re.search(r"\btonemap\b", flt_out))
    except (OSError, subprocess.TimeoutExpired):
        pass

    try:
        bsf_out = subprocess.run(
            [resolved, "-hide_banner", "-bsfs"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=8, **run_kwargs,
        ).stdout.decode("utf-8", errors="replace")
        caps["dovi_rpu"] = bool(re.search(r"\bdovi_rpu\b", bsf_out))
        caps["noise"] = bool(re.search(r"\bnoise\b", bsf_out))
    except (OSError, subprocess.TimeoutExpired):
        pass

    with _FFMPEG_CAPS_LOCK:
        _FFMPEG_CAPS_CACHE[resolved] = dict(caps)
    return caps


def _compute_target_dims(src_w: int, src_h: int, max_dims: tuple[int, int] | None) -> tuple[int, int]:
    if not src_w or not src_h:
        return (0, 0) if max_dims is None else max_dims
    if max_dims is None:
        return (src_w, src_h)
    max_w, max_h = max_dims
    if src_w <= max_w and src_h <= max_h:
        return (src_w, src_h)
    scale = min(max_w / src_w, max_h / src_h)
    tw = max(2, int(src_w * scale) // 2 * 2)
    th = max(2, int(src_h * scale) // 2 * 2)
    return (tw, th)


def _quality_tier(eff_w: int, eff_h: int, quality: str) -> str:
    """Classify target bitrate tier (4k / 1080p / 720p), CinemaScope-aware."""
    if quality == "720p":
        return "720p"
    if quality == "1080p":
        return "1080p"
    if eff_w >= 2560 or eff_h >= 1440:
        return "4k"
    if eff_w >= 1600 or eff_h >= 900:
        return "1080p"
    if eff_w == 0 and eff_h == 0:
        # Unknown source dimensions with original quality: stay generous for 4K.
        return "4k"
    return "720p"


def plan_playback(
    requested_mode: str,
    quality: str = "original",
    video_info: dict | None = None,
    client_caps: dict | None = None,
    ffmpeg_caps: dict | None = None,
    bitmap_subtitle: bool = False,
    live: bool = False,
) -> dict:
    """Decide effective mode, container packaging, video encoder, scaling, and HDR handling."""
    if requested_mode not in ("remux", "transcode"):
        raise ValueError("Geçersiz oynatma modu.")
    clean_quality = str(quality or "original").strip().lower()
    if clean_quality not in _QUALITY_MAX_DIMS:
        raise ValueError("Geçersiz video kalitesi.")

    vinfo = video_info if isinstance(video_info, dict) else {}
    caps = client_caps if isinstance(client_caps, dict) else {}
    fcaps = ffmpeg_caps if isinstance(ffmpeg_caps, dict) else {}

    src_codec = str(vinfo.get("videoCodec") or "").strip().lower()
    src_pixels = str(vinfo.get("pixelFormat") or "").strip().lower()
    src_w = int(vinfo.get("width") or 0)
    src_h = int(vinfo.get("height") or 0)
    src_hdr = bool(vinfo.get("hdr"))
    src_hdr_format = str(vinfo.get("hdrFormat") or "").lower()
    src_transfer = str(vinfo.get("colorTransfer") or "").lower()
    raw_dovi_profile = vinfo.get("doviProfile")
    dovi_profile = (
        int(raw_dovi_profile)
        if isinstance(raw_dovi_profile, int) and not isinstance(raw_dovi_profile, bool)
        else None
    )
    raw_dovi_compat = vinfo.get("doviCompatId")
    dovi_compat_id = (
        int(raw_dovi_compat)
        if isinstance(raw_dovi_compat, int) and not isinstance(raw_dovi_compat, bool)
        else None
    )
    dovi_has_el = bool(vinfo.get("doviHasEl"))
    is_dovi = src_hdr_format == "dovi" or dovi_profile is not None
    if is_dovi:
        src_hdr = True
        if not src_hdr_format:
            src_hdr_format = "dovi"
    fast_probe = bool(vinfo.get("scanned"))
    pix_depth = _pixel_format_bit_depth(src_pixels)
    bit_depth = int(vinfo.get("bitDepth") or 0)
    if not bit_depth:
        bit_depth = max(pix_depth, 10 if src_hdr else 8)
    is_high_bit = bit_depth > 8 or pix_depth > 8
    is_safe_8bit = (not src_pixels) or (src_pixels in _SAFE_8BIT_PIXELS)

    max_dims = _QUALITY_MAX_DIMS[clean_quality]
    needs_downscale = False
    if max_dims is not None:
        if src_w > 0 and src_h > 0:
            needs_downscale = src_w > max_dims[0] or src_h > max_dims[1]
        else:
            needs_downscale = True

    client_fmp4 = bool(caps.get("fmp4"))
    client_hevc8 = bool(caps.get("hevc") or caps.get("hevc10"))
    client_hevc10 = bool(caps.get("hevc10"))
    client_av1 = bool(caps.get("av1"))
    client_vp9 = bool(caps.get("vp9"))

    effective_mode = requested_mode
    if bitmap_subtitle or needs_downscale:
        effective_mode = "transcode"

    # Evaluate zero-reencode remux eligibility when effective_mode == 'remux'.
    remux_packaging = "mpegts"
    remux_tag = ""
    remux_bsf = ""
    remux_codec = src_codec or "h264"

    if effective_mode == "remux":
        if (not src_codec or src_codec in _H264_CODECS) and is_safe_8bit and not is_high_bit:
            remux_codec = "h264"
            remux_packaging = "fmp4" if (client_fmp4 and not live) else "mpegts"
        elif src_codec in _HEVC_CODECS:
            hevc_ok = client_fmp4 and (client_hevc10 if is_high_bit else client_hevc8)
            if hevc_ok:
                remux_codec = "hevc"
                remux_packaging = "fmp4"
                if is_dovi and dovi_profile == 7:
                    # Dual-layer Blu-ray Dolby Vision Profile 7: strip RPU in zero-reencode remux
                    # so WebKit MSE receives clean 4K HDR10 (smpte2084) base layer with hvc1 tag.
                    remux_tag = "hvc1"
                    if fcaps.get("dovi_rpu", True):
                        remux_bsf = "dovi_rpu=strip=1"
                elif is_dovi and dovi_profile == 5:
                    # Single-layer Dolby Vision Profile 5: verified in real macOS WKWebView that
                    # fMP4 with -tag:v dvh1 plays cleanly in hls.js MSE when hevc10 is supported.
                    if client_hevc10:
                        remux_tag = "dvh1"
                    else:
                        effective_mode = "transcode"
                else:
                    # Standard HEVC, HDR10, HLG, or Dolby Vision Profile 8 / HDR10-compatible base layer.
                    remux_tag = "hvc1"
            else:
                effective_mode = "transcode"
        elif src_codec in _AV1_CODECS:
            if client_fmp4 and client_av1:
                remux_codec = "av1"
                remux_packaging = "fmp4"
            else:
                effective_mode = "transcode"
        elif src_codec in _VP9_CODECS:
            if client_fmp4 and client_vp9:
                remux_codec = "vp9"
                remux_packaging = "fmp4"
            else:
                effective_mode = "transcode"
        else:
            effective_mode = "transcode"

    if effective_mode == "remux":
        return {
            "mode": "remux",
            "quality": clean_quality,
            "packaging": remux_packaging,
            "video_encoder": "copy",
            "video_tag": remux_tag,
            "video_bsf": remux_bsf,
            "source_codec": src_codec or remux_codec,
            "output_codec": remux_codec,
            "source_hdr": src_hdr,
            "output_hdr": src_hdr,
            "hdr_format": src_hdr_format,
            "color_transfer": src_transfer,
            "dovi_profile": dovi_profile,
            "dovi_compat_id": dovi_compat_id,
            "dovi_has_el": dovi_has_el,
            "fast_probe": fast_probe,
            "preserve_10bit": is_high_bit,
            "tonemap": False,
            "scale_filter": None,
            "needs_even_scale": False,
            "target_width": src_w,
            "target_height": src_h,
            "tier": _quality_tier(src_w, src_h, clean_quality),
            "bitmap_subtitle": False,
        }

    # Transcode planning: preserve full native 4K on 'max'/'original', scale only on explicit 1080p/720p.
    target_w, target_h = _compute_target_dims(src_w, src_h, max_dims)
    scale_filter: str | None = None
    if max_dims is not None and needs_downscale:
        scale_filter = (
            f"scale=w='min({max_dims[0]},iw)':h='min({max_dims[1]},ih)'"
            ":force_original_aspect_ratio=decrease:force_divisible_by=2"
        )
    needs_even_scale = (scale_filter is None) and (
        (src_w > 0 and src_w % 2 != 0) or (src_h > 0 and src_h % 2 != 0)
    )
    tier = _quality_tier(target_w or src_w, target_h or src_h, clean_quality)

    # Prefer hardware hevc_videotoolbox when client natively plays HEVC fMP4 (keeps 4K & 10-bit HDR at ~5x RT).
    want_10bit_hevc = is_high_bit or src_hdr
    can_hevc_vt = (
        bool(fcaps.get("hevc_videotoolbox"))
        and client_fmp4
        and (client_hevc10 if want_10bit_hevc else client_hevc8)
    )
    if can_hevc_vt and (want_10bit_hevc or tier == "4k"):
        video_encoder = "hevc_videotoolbox"
        output_codec = "hevc"
        video_tag = "hvc1"
        packaging = "fmp4"
        preserve_10bit = want_10bit_hevc
        output_hdr = src_hdr
        tonemap = False
    else:
        video_encoder = "h264_videotoolbox" if fcaps.get("h264_videotoolbox") else "libx264"
        output_codec = "h264"
        video_tag = ""
        packaging = "fmp4" if (client_fmp4 and not live) else "mpegts"
        preserve_10bit = False
        output_hdr = False
        # Safe HDR->SDR tone-mapping for PQ (HDR10), HLG, and Dolby Vision when zscale+tonemap are available.
        tonemap = (
            src_hdr
            and src_hdr_format in ("hdr10", "hlg", "dovi")
            and src_transfer in ("smpte2084", "arib-std-b67", "")
            and bool(fcaps.get("zscale"))
            and bool(fcaps.get("tonemap"))
        )

    return {
        "mode": "transcode",
        "quality": clean_quality,
        "packaging": packaging,
        "video_encoder": video_encoder,
        "video_tag": video_tag,
        "video_bsf": "",
        "source_codec": src_codec,
        "output_codec": output_codec,
        "source_hdr": src_hdr,
        "output_hdr": output_hdr,
        "hdr_format": src_hdr_format,
        "color_transfer": src_transfer,
        "dovi_profile": dovi_profile,
        "dovi_compat_id": dovi_compat_id,
        "dovi_has_el": dovi_has_el,
        "fast_probe": fast_probe,
        "preserve_10bit": preserve_10bit,
        "tonemap": tonemap,
        "scale_filter": scale_filter,
        "needs_even_scale": needs_even_scale,
        "target_width": target_w,
        "target_height": target_h,
        "tier": tier,
        "bitmap_subtitle": bitmap_subtitle,
    }


@dataclass
class _Session:
    session_id: str
    directory: Path
    process: subprocess.Popen
    last_used: float
    paused: bool = False
    live: bool = False
    ready: bool = True
    flow_paused: bool = False
    process_paused: bool = False
    position: float = 0.0
    cache_start: float = 0.0
    cache_end: float = 0.0
    last_sequence: int = -1
    packaging: str = "mpegts"
    actual_start_offset: float = 0.0
    video_info: dict = field(default_factory=dict)
    sidetap_path: Path | None = None
    sidetap_track_map: dict[int, int] = field(default_factory=dict)
    sidetap_tracks: list[dict] = field(default_factory=list)
    segment_starts: dict[int, float] = field(default_factory=dict)
    segment_ends: dict[int, float] = field(default_factory=dict)
    segment_names: dict[int, str] = field(default_factory=dict)
    hooked_segments: set[int] = field(default_factory=set)
    flow_event: threading.Event = field(default_factory=threading.Event)

    def __post_init__(self) -> None:
        self.flow_event.set()


def _executable(candidate: str | Path | None) -> str | None:
    if not candidate:
        return None
    value = os.fspath(candidate)
    found = shutil.which(value)
    if found and Path(found).is_file():
        return str(Path(found).resolve())
    path = Path(value)
    if path.is_file():
        return str(path.resolve())
    return None


def find_ffmpeg(explicit: str | None = None) -> str | None:
    """Find an installed FFmpeg, including an optional imageio wheel binary."""
    candidates: list[str | Path | None] = [
        explicit,
        os.environ.get("FFMPEG_PATH"),
        os.environ.get("IMAGEIO_FFMPEG_EXE"),
    ]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        mp = Path(meipass)
        candidates.extend([mp / "ffmpeg.exe", mp / "ffmpeg"])
        candidates.extend(sorted((mp / "imageio_ffmpeg" / "binaries").glob("ffmpeg-*")))
    try:
        spec = importlib.util.find_spec("imageio_ffmpeg")
        if spec and spec.submodule_search_locations:
            for location in spec.submodule_search_locations:
                candidates.extend(sorted((Path(location) / "binaries").glob("ffmpeg-*")))
    except (ImportError, ValueError, OSError):
        pass
    project = Path(__file__).resolve().parent
    candidates.extend(sorted(project.glob(".venv/lib/python*/site-packages/imageio_ffmpeg/binaries/ffmpeg-*")))
    candidates.extend([
        "ffmpeg",
        "/opt/homebrew/bin/ffmpeg",
        "/usr/local/bin/ffmpeg",
    ])
    for candidate in candidates:
        resolved = _executable(candidate)
        if resolved:
            return resolved
    return None


class PlaybackManager:
    """Manage one upstream playback connection with a small rolling HLS cache.

    Starting a new title ends the previous session, including across devices.
    Seek by starting another session with the desired absolute start offset.
    ``duration`` describes the complete title; it does not limit playback.
    """

    IDLE_TIMEOUT = 65.0
    START_TIMEOUT = 25.0
    REAPER_INTERVAL = 5.0
    PREFETCH_SECONDS = 60.0
    PREFETCH_RESUME_SECONDS = 35.0
    BUFFER_INTERVAL = 0.1

    def __init__(
        self,
        data_dir: Path,
        ffmpeg_path: str | None = None,
        on_session_cleanup=None,
        on_segment_ready=None,
    ):
        self._ffmpeg_hint = ffmpeg_path
        self._ffmpeg = find_ffmpeg(ffmpeg_path)
        self._ffmpeg_caps: dict | None = None
        self._cleanup_hook = on_session_cleanup
        self._segment_hook = on_segment_ready
        self._hook_cond = threading.Condition()
        self._hook_queue: deque[tuple] = deque(maxlen=64)
        self._hook_thread: threading.Thread | None = None
        self._directory = Path(data_dir) / "playback"
        self._directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._directory.chmod(0o700)
        self._lock = threading.RLock()
        self._start_lock = threading.Lock()
        self._sessions: dict[str, _Session] = {}
        self._closed = False
        self._shutdown = threading.Event()
        self._active = threading.Event()
        # Only remove our generated runtime directories, never arbitrary files.
        for child in self._directory.iterdir():
            if _SESSION_ID.fullmatch(child.name):
                self._remove_directory(child)
        self._reaper = threading.Thread(target=self._reap, name="iptv-playback-reaper", daemon=True)
        self._reaper.start()
        self._buffer = threading.Thread(target=self._buffer_loop, name="iptv-playback-buffer", daemon=True)
        self._buffer.start()
        self._caps_thread: threading.Thread | None = None
        if self._ffmpeg:
            self._caps_thread = threading.Thread(
                target=self._prewarm_capabilities,
                args=(self._ffmpeg,),
                name="iptv-playback-caps",
                daemon=True,
            )
            self._caps_thread.start()

    def _prewarm_capabilities(self, ffmpeg_bin: str) -> None:
        try:
            caps = detect_ffmpeg_capabilities(ffmpeg_bin)
        except Exception:
            return
        with self._lock:
            if not self._closed and self._ffmpeg_caps is None and self._ffmpeg == ffmpeg_bin:
                self._ffmpeg_caps = caps

    @property
    def available(self) -> bool:
        # A first-run installer may finish after the server has been created.
        if not self._ffmpeg:
            self._ffmpeg = find_ffmpeg(self._ffmpeg_hint)
        return self._ffmpeg is not None

    @property
    def ffmpeg_path(self) -> str | None:
        if not self._ffmpeg:
            self._ffmpeg = find_ffmpeg(self._ffmpeg_hint)
        return self._ffmpeg

    @property
    def capabilities(self) -> dict:
        with self._lock:
            caps = self._ffmpeg_caps
            ffmpeg_bin = self._ffmpeg
        if caps is None:
            if not ffmpeg_bin:
                ffmpeg_bin = find_ffmpeg(self._ffmpeg_hint)
            detected = detect_ffmpeg_capabilities(ffmpeg_bin)
            with self._lock:
                if not self._ffmpeg and ffmpeg_bin:
                    self._ffmpeg = ffmpeg_bin
                if self._ffmpeg_caps is None:
                    self._ffmpeg_caps = detected
                caps = self._ffmpeg_caps
        return dict(caps)

    def start(
        self,
        source_url: str,
        mode: str = "remux",
        start: float = 0,
        duration: float | None = None,
        live: bool = False,
        audio_index: int | None = None,
        subtitle_index: int | None = None,
        subtitle_codec: str = "",
        subtitle_name: str = "Altyazı",
        subtitle_language: str = "und",
        *,
        quality: str = "original",
        capabilities: dict | None = None,
        video_info: dict | None = None,
        subtitle_tracks: list[dict] | None = None,
        audio_info: dict | None = None,
        burn_in_subtitle: bool = False,
        enable_sidetap: bool = True,
    ) -> dict:
        if mode not in {"remux", "transcode"}:
            raise ValueError("Geçersiz oynatma modu.")
        try:
            offset = float(start)
            total = float(duration) if duration is not None else None
        except (TypeError, ValueError, OverflowError):
            raise ValueError("Geçersiz oynatma zamanı.") from None
        if not math.isfinite(offset) or offset < 0:
            raise ValueError("Geçersiz oynatma zamanı.")
        if total is not None and (not math.isfinite(total) or total <= 0):
            total = None
        if live:
            offset = 0.0
        if not isinstance(source_url, str) or not source_url:
            raise ValueError("Oynatma kaynağı bulunamadı.")
        if not self.available:
            raise RuntimeError("Oynatma bileşeni bulunamadı. Kurulum dosyasını yeniden çalıştırın.")
        for value in (audio_index, subtitle_index):
            if value is not None and (not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 10000):
                raise ValueError("Geçersiz ses veya altyazı parçası.")

        # HDMV PGS bitmaps are extracted via subs.mks as zero-blackout RGBA PNG overlays;
        # only non-PGS bitmap codecs (dvd_subtitle/dvb_subtitle/xsub) or explicit burn-in
        # force a video transcode.
        bitmap = subtitle_index is not None and (
            _requires_burnin_subtitle(subtitle_codec)
            or (burn_in_subtitle and _classify_subtitle_codec(subtitle_codec) == "bitmap")
        )
        fcaps = self.capabilities
        plan = plan_playback(
            requested_mode=mode,
            quality=quality,
            video_info=video_info,
            client_caps=capabilities,
            ffmpeg_caps=fcaps,
            bitmap_subtitle=bitmap,
            live=live,
        )
        effective_mode = plan["mode"]
        already_probed = bool((video_info or {}).get("scanned")) or bool(plan.get("fast_probe"))

        # Select text + HDMV PGS subtitle tracks for decoupled Matroska side-tap (zero extra connections).
        sidetap_tracks: list[dict] = []
        if not live and enable_sidetap:
            if subtitle_tracks:
                sidetap_tracks = _select_sidetap_tracks(
                    subtitle_tracks,
                    preferred_idx=None if bitmap else subtitle_index,
                )
            elif subtitle_index is not None and not bitmap:
                sub_caps = _subtitle_codec_capabilities(subtitle_codec or "subrip")
                sidetap_tracks = _select_sidetap_tracks(
                    [{
                        "index": subtitle_index,
                        "codec": subtitle_codec or "subrip",
                        "kind": sub_caps["kind"],
                        "bitmap": sub_caps["bitmap"],
                        "overlaySupported": sub_caps["overlaySupported"],
                        "burnInRequired": sub_caps["burnInRequired"],
                        "language": _normalize_language(subtitle_language),
                        "title": subtitle_name,
                    }],
                    preferred_idx=subtitle_index,
                )

        with self._start_lock:
            with self._lock:
                if self._closed:
                    raise RuntimeError("Oynatıcı kapatıldı.")
                old_ids = list(self._sessions)
            # The provider permits one connection. Release it before opening another.
            for session_id in old_ids:
                self.stop(session_id)

            session_id = uuid.uuid4().hex
            directory = self._directory / session_id
            directory.mkdir(mode=0o700)

            sidetap_track_map: dict[int, int] = {}
            subs_mks_path = directory / "subs.mks"
            start_pts_path = directory / "start_pts.txt"
            command = self._command(
                source_url,
                directory,
                effective_mode,
                offset,
                live,
                audio_index=audio_index,
                subtitle_index=subtitle_index if bitmap else None,
                subtitle_codec=subtitle_codec if bitmap else "",
                plan=plan,
                sidetap_tracks=sidetap_tracks,
                sidetap_track_map=sidetap_track_map,
                audio_info=audio_info,
                already_probed=already_probed,
                enable_sidetap=enable_sidetap,
            )

            try:
                # Only opaque localhost URLs enter FFmpeg. Keep a private
                # per-session diagnostic so premature input endings can be
                # distinguished from a completed title.
                popen_kwargs = (
                    {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
                    if sys.platform.startswith("win")
                    else {"start_new_session": True}
                )
                with (directory / "ffmpeg.log").open("ab") as diagnostic:
                    process = subprocess.Popen(
                        command,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=diagnostic,
                        cwd=directory,
                        **popen_kwargs,
                    )
            except (OSError, ValueError):
                self._remove_directory(directory)
                raise RuntimeError("Oynatma bileşeni başlatılamadı. Kurulumu kontrol edin.") from None

            vinfo_summary = {
                "width": int((video_info or {}).get("width") or 0),
                "height": int((video_info or {}).get("height") or 0),
                "codec": plan["output_codec"],
                "sourceCodec": plan["source_codec"],
                "hdr": plan["output_hdr"],
                "sourceHdr": plan["source_hdr"],
                "hdrFormat": plan.get("hdr_format", ""),
                "doviProfile": plan.get("dovi_profile"),
                "packaging": plan["packaging"],
                "encoder": plan["video_encoder"],
                "quality": plan["quality"],
                "targetWidth": plan["target_width"],
                "targetHeight": plan["target_height"],
            }
            session = _Session(
                session_id,
                directory,
                process,
                time.monotonic(),
                live=live,
                ready=False,
                packaging=plan["packaging"],
                actual_start_offset=offset,
                video_info=vinfo_summary,
                sidetap_path=subs_mks_path if sidetap_tracks else None,
                sidetap_track_map=dict(sidetap_track_map),
                sidetap_tracks=list(sidetap_tracks),
            )
            with self._lock:
                if self._closed:
                    self._terminate(process)
                    self._remove_directory(directory)
                    raise RuntimeError("Oynatıcı kapatıldı.")
                self._sessions[session_id] = session
                self._active.set()

            deadline = time.monotonic() + self.START_TIMEOUT
            try:
                while time.monotonic() < deadline:
                    with self._lock:
                        if self._sessions.get(session_id) is not session:
                            raise RuntimeError("Oynatma durduruldu.")
                    playlist = directory / "index.m3u8"
                    if self._ready(playlist, directory, minimum_segments=1, minimum_duration=None):
                        actual_offset = self._resolve_actual_start_offset(
                            start_pts_path, effective_mode, offset, live
                        )
                        with self._lock:
                            session.actual_start_offset = actual_offset
                            session.ready = True
                            session.last_used = time.monotonic()
                            new_segs = self._update_buffer(session)
                            buffer_state = self._buffer_state(session)
                        if new_segs:
                            self._enqueue_segment_hooks(new_segs)
                        response = {
                            "sessionId": session_id,
                            "url": f"/media/{session_id}/index.m3u8",
                            "type": "hls",
                            "startOffset": offset,
                            "actualStartOffset": actual_offset,
                            "duration": total,
                            "mode": effective_mode,
                            "videoInfo": dict(vinfo_summary),
                            **buffer_state,
                        }
                        if sidetap_tracks:
                            response["sidetap"] = {
                                "path": str(subs_mks_path),
                                "trackMap": dict(sidetap_track_map),
                                "tracks": list(sidetap_tracks),
                            }
                        return response
                    if process.poll() is not None:
                        raise RuntimeError("Yayın başlatılamadı. Başka bir içerik veya uyumluluk modunu deneyin.")
                    self._shutdown.wait(0.05)
                raise RuntimeError("Yayın zamanında yanıt vermedi. Yeniden deneyin veya başka bir içerik açın.")
            except Exception:
                self.stop(session_id)
                raise

    @staticmethod
    def _resolve_actual_start_offset(
        start_pts_path: Path,
        effective_mode: str,
        requested_offset: float,
        live: bool,
    ) -> float:
        """Compute exact movie-timeline start seconds matching Output 1 frame 0."""
        if live:
            return 0.0
        # In transcode mode FFmpeg accurately trims decoded frames to requested_offset.
        if effective_mode == "transcode":
            return round(requested_offset, 3)
        # In remux mode (-c:v copy with -copyts -start_at_zero -noaccurate_seek),
        # start_pts.txt holds the exact keyframe-snapped movie PTS of frame 0.
        parsed = _parse_start_pts_file(start_pts_path)
        if parsed is None:
            # Give FFmpeg a brief beat to flush the 1-frame file if not yet visible.
            for _ in range(5):
                time.sleep(0.02)
                parsed = _parse_start_pts_file(start_pts_path)
                if parsed is not None:
                    break
        if parsed is not None and math.isfinite(parsed) and parsed >= 0:
            return round(parsed, 3)
        return round(requested_offset, 3)

    def probe(self, source_url: str) -> dict:
        if not self.available:
            return {"audio": [], "subtitles": [], "chapters": [], "scanned": False}
        command = [
            self._ffmpeg, "-hide_banner", "-nostdin", "-rw_timeout", "10000000",
            "-analyzeduration", "4000000", "-probesize", "10000000",
            "-i", source_url,
        ]
        try:
            run_kwargs = (
                {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
                if sys.platform.startswith("win")
                else {}
            )
            result = subprocess.run(
                command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE, timeout=20, **run_kwargs,
            )
            return parse_tracks(result.stderr.decode("utf-8", errors="replace")[:512000])
        except (OSError, subprocess.TimeoutExpired):
            return {"audio": [], "subtitles": [], "chapters": [], "scanned": False}

    def _video_encode_args(self, plan: dict) -> tuple[list[str], list[str]]:
        """Return (pre_encoder_video_filters, encoder_args) for transcode mode."""
        encoder = plan["video_encoder"]
        tier = plan["tier"]
        scale_filter = plan.get("scale_filter")
        needs_even = bool(plan.get("needs_even_scale"))
        tonemap = bool(plan.get("tonemap"))
        preserve_10bit = bool(plan.get("preserve_10bit"))
        output_hdr = bool(plan.get("output_hdr"))
        hdr_format = plan.get("hdr_format") or ""
        color_transfer = plan.get("color_transfer") or ("arib-std-b67" if hdr_format == "hlg" else "smpte2084")

        filters: list[str] = []
        if scale_filter:
            filters.append(scale_filter)
        elif needs_even:
            filters.append("scale=trunc(iw/2)*2:trunc(ih/2)*2")

        if tonemap:
            tin = "arib-std-b67" if color_transfer == "arib-std-b67" else "smpte2084"
            filters.append(
                f"setparams=color_primaries=bt2020:color_trc={tin}:colorspace=bt2020nc:range=tv,"
                "zscale=t=linear:npl=100,"
                "format=gbrpf32le,"
                "zscale=p=bt709,"
                "tonemap=tonemap=hable:desat=0,"
                "zscale=t=bt709:m=bt709:r=tv,"
                "format=yuv420p"
            )

        if encoder == "hevc_videotoolbox":
            bitrates = {
                "4k": ("20M", "28M", "40M"),
                "1080p": ("10M", "14M", "20M"),
                "720p": ("5M", "7M", "10M"),
            }[tier]
            args = [
                "-c:v", "hevc_videotoolbox",
                "-profile:v", "main10" if preserve_10bit else "main",
                "-pix_fmt", "p010le" if preserve_10bit else "nv12",
                "-tag:v", "hvc1",
                "-b:v", bitrates[0], "-maxrate", bitrates[1], "-bufsize", bitrates[2],
                "-realtime", "1", "-prio_speed", "1",
                "-g", "48",
            ]
            if output_hdr:
                trc = "arib-std-b67" if hdr_format == "hlg" else "smpte2084"
                filters.append(f"setparams=color_primaries=bt2020:color_trc={trc}:colorspace=bt2020nc:range=tv")
                args += ["-color_primaries", "bt2020", "-color_trc", trc, "-colorspace", "bt2020nc"]
            return filters, args

        if encoder == "h264_videotoolbox":
            bitrates = {
                "4k": ("24M", "32M", "48M"),
                "1080p": ("12M", "16M", "24M"),
                "720p": ("6M", "8M", "12M"),
            }[tier]
            args = [
                "-c:v", "h264_videotoolbox",
                "-profile:v", "high",
                "-pix_fmt", "yuv420p",
                "-b:v", bitrates[0], "-maxrate", bitrates[1], "-bufsize", bitrates[2],
                "-realtime", "1", "-prio_speed", "1",
                "-g", "48",
            ]
            if tonemap:
                args += ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"]
            return filters, args

        # Software libx264 fallback (non-macOS or VideoToolbox unavailable):
        # never use -tune zerolatency or -threads 2 which severely degrade quality.
        sw_spec = {
            "4k": ("19", "28M", "48M"),
            "1080p": ("19", "16M", "24M"),
            "720p": ("20", "8M", "12M"),
        }[tier]
        args = [
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", sw_spec[0],
            "-maxrate", sw_spec[1],
            "-bufsize", sw_spec[2],
            "-threads", "0",
            "-pix_fmt", "yuv420p",
            "-g", "48", "-keyint_min", "48", "-sc_threshold", "0",
        ]
        if tonemap:
            args += ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"]
        return filters, args

    def _command(
        self,
        source: str,
        directory: Path,
        mode: str,
        offset: float,
        live: bool,
        audio_index: int | None = None,
        subtitle_index: int | None = None,
        subtitle_codec: str = "",
        *,
        plan: dict | None = None,
        sidetap_tracks: list[dict] | None = None,
        sidetap_track_map: dict[int, int] | None = None,
        audio_info: dict | None = None,
        already_probed: bool | None = None,
        enable_sidetap: bool = True,
    ) -> list[str]:
        if plan is not None:
            bitmap = (
                subtitle_index is not None
                and bool(plan.get("bitmap_subtitle"))
                and _classify_subtitle_codec(subtitle_codec) == "bitmap"
            )
        else:
            bitmap = subtitle_index is not None and _requires_burnin_subtitle(subtitle_codec)
            plan = plan_playback(
                requested_mode=mode,
                quality="original",
                video_info=None,
                client_caps=None,
                ffmpeg_caps=self.capabilities,
                bitmap_subtitle=bitmap,
                live=live,
            )
        effective_mode = plan["mode"]
        packaging = plan["packaging"]
        fcaps = self.capabilities
        is_fast_probe = (
            bool(already_probed)
            if already_probed is not None
            else bool(plan.get("fast_probe"))
        )
        if live:
            analyze_duration, probe_size = "3000000", "3000000"
        elif is_fast_probe:
            analyze_duration, probe_size = "2000000", "5000000"
        else:
            analyze_duration, probe_size = "10000000", "20000000"

        command = [
            self._ffmpeg,
            "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-rw_timeout", "30000000",
            "-fflags", "+genpts+discardcorrupt",
            "-analyzeduration", analyze_duration,
            "-probesize", probe_size,
        ]
        # The provider can close a VOD HTTP response before Content-Length.
        # Resume seekable files with a byte Range instead of treating the
        # truncated response as the end of the movie. Never reconnect at EOF.
        if source.startswith(("http://", "https://")):
            command += ["-reconnect", "1", "-reconnect_on_network_error", "1", "-reconnect_delay_max", "2"]
            if live:
                command += ["-reconnect_streamed", "1"]

        if not live:
            # Keep true movie PTS across outputs so subs.mks has exact absolute cues
            # and start_pts.txt reports frame-0 movie time; HLS muxer starts at t=0.
            command += ["-copyts", "-start_at_zero"]
            if offset and effective_mode == "remux":
                # Keep remuxed video and transcoded audio aligned on the same keyframe.
                command += ["-noaccurate_seek"]

        if offset:
            command += ["-ss", f"{offset:.3f}"]
        # Films can refill their buffer faster than playback after a network
        # stall. The controller below stops production at a bounded lead.
        if live:
            command += ["-re"]
        command += ["-i", source]

        # ---------------- Output 1: HLS video + audio ----------------
        if effective_mode == "transcode":
            vf_filters, enc_args = self._video_encode_args(plan)
            if bitmap:
                # Scale bitmap PGS/VobSub to match target video frame size cleanly (never top-left).
                pre_chain = ",".join(vf_filters)
                if plan.get("preserve_10bit"):
                    base_fmt = f"{pre_chain},format=yuv420p10le" if pre_chain else "format=yuv420p10le"
                    overlay_tail = "overlay=eof_action=pass:shortest=0:format=yuv420p10"
                else:
                    base_fmt = f"{pre_chain},format=yuv420p" if pre_chain else "format=yuv420p"
                    overlay_tail = "overlay=eof_action=pass:shortest=0,format=yuv420p"
                fc = (
                    f"[0:V:0]{base_fmt}[base];"
                    f"[0:{subtitle_index}][base]scale2ref[sub][vid];"
                    f"[vid][sub]{overlay_tail}[captioned]"
                )
                command += ["-filter_complex", fc, "-map", "[captioned]"]
            else:
                command += ["-map", "0:V:0?"]
                if vf_filters:
                    command += ["-vf", ",".join(vf_filters)]
            command += enc_args
        else:
            command += ["-map", "0:V:0?", "-c:v", "copy"]
            bsfs: list[str] = []
            if plan.get("video_bsf"):
                bsfs.append(plan["video_bsf"])
            if (
                not live
                and offset > 0
                and packaging == "fmp4"
                and fcaps.get("noise", True)
            ):
                # Drop undecodable leading open-GOP RASL frames (pts < first keyframe pts)
                # immediately after a seek so WebKit MSE never hits bufferAppendNoProgress
                # on seg_0 while keeping all subsequent mid-stream GOP frames untouched.
                bsfs.append("noise=drop='lt(pts,startpts)'")
            if bsfs:
                command += ["-bsf:v", ",".join(bsfs)]
            if plan.get("video_tag"):
                command += ["-tag:v", plan["video_tag"]]
                if plan["video_tag"] == "dvh1":
                    command += ["-strict", "unofficial"]

        command += [
            "-map", f"0:{audio_index}" if audio_index is not None else "0:a:0?",
            "-dn", "-sn",
            "-map_metadata", "-1", "-map_chapters", "-1",
        ]

        # Audio: high-quality Apple AudioToolbox AAC on macOS or 256k stereo AAC universally.
        # -max_interleave_delta 0 prevents sparse subtitle side-tap streams from stalling
        # Output 1 audio packets across seg_1+.
        audio_enc = "aac_at" if fcaps.get("aac_at") else "aac"
        command += [
            "-c:a", audio_enc, "-b:a", "256k", "-ac", "2", "-ar", "48000",
            "-max_muxing_queue_size", "2048",
            "-avoid_negative_ts", "make_zero",
            "-max_interleave_delta", "0",
        ]

        if packaging == "fmp4":
            command += [
                "-f", "hls",
                "-hls_time", "2",
                "-hls_list_size", "8" if live else "64",
                "-hls_delete_threshold", "2",
                "-hls_segment_type", "fmp4",
                "-hls_fmp4_init_filename", "init.mp4",
                "-hls_flags", "delete_segments+temp_file+independent_segments",
                "-hls_segment_options", "movflags=+negative_cts_offsets:use_editlist=0",
                "-hls_segment_filename", str(directory / "seg_%09d.m4s"),
                str(directory / "index.m3u8"),
            ]
        else:
            if not live:
                command += ["-muxdelay", "0"]
            command += [
                "-f", "hls",
                "-hls_time", "2",
                "-hls_list_size", "8" if live else "64",
                "-hls_delete_threshold", "2",
                "-hls_flags", "delete_segments+temp_file",
                "-hls_segment_filename", str(directory / "seg_%09d.ts"),
                str(directory / "index.m3u8"),
            ]

        # ---------------- Output 2: Decoupled Matroska subtitle side-tap ----------------
        if not live and enable_sidetap and sidetap_tracks:
            st_args, st_map = _build_sidetap_ffmpeg_args(sidetap_tracks, directory / "subs.mks")
            if st_args:
                command += st_args
                if sidetap_track_map is not None:
                    sidetap_track_map.clear()
                    sidetap_track_map.update(st_map)

        # ---------------- Output 3: Exact frame-0 movie PTS probe ----------------
        if not live:
            command += _build_start_pts_ffmpeg_args(directory / "start_pts.txt")

        return command

    @staticmethod
    def _ready(
        playlist: Path,
        directory: Path,
        minimum_segments: int = 1,
        minimum_duration: float | None = None,
    ) -> bool:
        try:
            if not playlist.is_file():
                return False
            lines = playlist.read_text(encoding="utf-8").splitlines()
            segments = [line.strip() for line in lines if line.strip() and not line.startswith("#")]
            complete = "#EXT-X-ENDLIST" in lines
            if minimum_duration is None:
                enough = len(segments) >= minimum_segments or (complete and bool(segments))
            else:
                ready_duration = sum(
                    float(line.split(":", 1)[1].split(",", 1)[0])
                    for line in lines
                    if line.startswith("#EXTINF:")
                )
                enough = ready_duration >= minimum_duration or (complete and bool(segments))
            if not enough:
                return False
            # For fMP4 HLS playlists, ensure the initialization segment is written and non-empty.
            for line in lines:
                if line.startswith("#EXT-X-MAP:"):
                    m = re.search(r'URI="([^"]+)"', line)
                    if m:
                        init_name = m[1]
                        if not _MEDIA_FILE.fullmatch(init_name):
                            return False
                        init_file = directory / init_name
                        if not init_file.is_file() or init_file.stat().st_size <= 0:
                            return False
            return all(
                _MEDIA_FILE.fullmatch(name)
                and name.endswith((".ts", ".m4s"))
                and (directory / name).is_file()
                and (directory / name).stat().st_size > 0
                for name in segments
            )
        except (OSError, UnicodeError, ValueError):
            return False

    def get_session_info(self, session_id: str) -> dict | None:
        """Return safe runtime metadata for an active playback session."""
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                return None
            return {
                "sessionId": session.session_id,
                "directory": session.directory,
                "packaging": session.packaging,
                "actualStartOffset": session.actual_start_offset,
                "videoInfo": dict(session.video_info),
                "sidetapPath": session.sidetap_path,
                "sidetapTrackMap": dict(session.sidetap_track_map),
                "sidetapTracks": list(session.sidetap_tracks),
            }

    def get_session_media_window(self, session_id: str) -> dict | None:
        """Return active HLS disk segment window mapped onto the movie timeline."""
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                return None
            new_segs = self._update_buffer(session) if (not session.live and session.ready) else []
            directory = session.directory
            packaging = session.packaging
            actual_offset = float(session.actual_start_offset)
            live = session.live
            cache_start_rel = float(session.cache_start)
            cache_end_rel = float(session.cache_end)
            seg_starts = dict(session.segment_starts)
            seg_ends = dict(session.segment_ends)
        if new_segs:
            self._enqueue_segment_hooks(new_segs)

        playlist = directory / "index.m3u8"
        segments: list[dict] = []
        try:
            lines = playlist.read_text(encoding="utf-8").splitlines()
            sequence = next(
                (int(line.split(":", 1)[1]) for line in lines if line.startswith("#EXT-X-MEDIA-SEQUENCE:")),
                0,
            )
            parsed: list[tuple[float, str]] = []
            pending_dur: float | None = None
            for raw_line in lines:
                line = raw_line.strip()
                if not line:
                    continue
                if line.startswith("#EXTINF:"):
                    pending_dur = float(line.split(":", 1)[1].split(",", 1)[0])
                elif not line.startswith("#"):
                    if pending_dur is not None:
                        parsed.append((pending_dur, line))
                        pending_dur = None

            running_rel = cache_start_rel
            for idx, (dur, name) in enumerate(parsed, sequence):
                if idx in seg_starts and idx in seg_ends:
                    rel_start = seg_starts[idx]
                    rel_end = seg_ends[idx]
                else:
                    rel_start = running_rel
                    rel_end = running_rel + dur
                running_rel = rel_end
                if not _MEDIA_FILE.fullmatch(name) or not name.endswith((".ts", ".m4s")):
                    continue
                seg_path = directory / name
                if seg_path.is_symlink() or not seg_path.is_file():
                    continue
                segments.append({
                    "index": idx,
                    "name": name,
                    "path": str(seg_path),
                    "start": round(actual_offset + rel_start, 3),
                    "end": round(actual_offset + rel_end, 3),
                })
        except (OSError, UnicodeError, ValueError):
            pass

        return {
            "sessionId": session_id,
            "directory": str(directory),
            "packaging": packaging,
            "actualStartOffset": round(actual_offset, 3),
            "cacheStart": round(actual_offset + cache_start_rel, 3),
            "cacheEnd": round(actual_offset + cache_end_rel, 3),
            "live": live,
            "segments": segments,
        }

    def ping(self, session_id: str, position: float | None = None) -> dict:
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                raise SessionExpiredError("Oynatma oturumu sona erdi.")
            if position is not None:
                if isinstance(position, bool):
                    raise ValueError("Geçersiz oynatma zamanı.")
                try:
                    value = float(position)
                except (TypeError, ValueError, OverflowError):
                    raise ValueError("Geçersiz oynatma zamanı.") from None
                if not math.isfinite(value) or value < 0:
                    raise ValueError("Geçersiz oynatma zamanı.")
                session.position = value
            session.last_used = time.monotonic()
            new_segs = self._update_buffer(session)
            state = self._buffer_state(session)
        if new_segs:
            self._enqueue_segment_hooks(new_segs)
        return state

    def pause(self, session_id: str, paused: bool) -> dict:
        """Keep a user's pause independent from the prefetch controller's stop."""
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                raise SessionExpiredError("Oynatma oturumu sona erdi.")
            desired = bool(paused)
            session.paused = desired
            soft_pause = getattr(signal, "SIGSTOP" if desired else "SIGCONT", None) is None
            self._sync_process_pause(session, strict=True)
            self._update_flow_event(session)
            session.last_used = time.monotonic()
            return {
                "paused": session.paused,
                "processPaused": session.process_paused,
                "softPause": soft_pause,
            }

    @staticmethod
    def _update_flow_event(session: _Session) -> None:
        if session.paused or session.flow_paused:
            session.flow_event.clear()
        else:
            session.flow_event.set()

    def wait_unpaused(self, session_id: str, timeout: float = 0.5) -> bool:
        with self._lock:
            if self._closed or self._shutdown.is_set():
                return True
            session = self._sessions.get(session_id)
            if not session or not (session.paused or session.flow_paused):
                return True
            event = session.flow_event
        return event.wait(timeout)

    @staticmethod
    def _buffer_state(session: _Session) -> dict:
        return {
            "cacheStart": round(session.cache_start, 3),
            "cacheEnd": round(session.cache_end, 3),
            "bufferAhead": round(max(0.0, session.cache_end - session.position), 3),
        }

    def _sync_process_pause(self, session: _Session, strict: bool = False) -> None:
        desired = session.paused or session.flow_paused
        pause_signal = getattr(signal, "SIGSTOP" if desired else "SIGCONT", None)
        if pause_signal is None:
            session.process_paused = False
            self._update_flow_event(session)
            return
        if desired == session.process_paused or session.process.poll() is not None:
            self._update_flow_event(session)
            return
        try:
            session.process.send_signal(pause_signal)
            session.process_paused = desired
            self._update_flow_event(session)
        except OSError:
            self._update_flow_event(session)
            if strict and session.process.poll() is None:
                raise RuntimeError("Yayın duraklatılamadı. Yeniden oynatmayı deneyin.") from None

    def _update_buffer(self, session: _Session) -> list[tuple]:
        """Track cumulative media time and exact per-segment bounds across rolling HLS manifests.

        Call with _lock held. FFmpeg writes manifests atomically, so a reader
        always sees a complete duration/sequence snapshot. Returns newly observed
        complete segments for non-blocking out-of-lock hook dispatch.
        """
        if session.live:
            return []
        try:
            lines = (session.directory / "index.m3u8").read_text(encoding="utf-8").splitlines()
            sequence = next(
                (int(line.split(":", 1)[1]) for line in lines if line.startswith("#EXT-X-MEDIA-SEQUENCE:")),
                0,
            )
            entries: list[tuple[float, str]] = []
            pending_dur: float | None = None
            for raw_line in lines:
                line = raw_line.strip()
                if not line:
                    continue
                if line.startswith("#EXTINF:"):
                    pending_dur = float(line.split(":", 1)[1].split(",", 1)[0])
                elif not line.startswith("#"):
                    if pending_dur is not None:
                        entries.append((pending_dur, line))
                        pending_dur = None
            if not entries:
                return []
            durations = [dur for dur, _ in entries]
            # Normally every segment is observed. Account for a skipped early
            # snapshot too, e.g. a tiny fixture processed within one poll.
            if sequence > session.last_sequence + 1:
                session.cache_end += (sequence - session.last_sequence - 1) * (sum(durations) / len(durations))
                session.last_sequence = sequence - 1
            newly_completed: list[tuple] = []
            for index, (duration, name) in enumerate(entries, sequence):
                if index > session.last_sequence:
                    seg_start = session.cache_end
                    seg_end = seg_start + duration
                    session.cache_end = seg_end
                    session.last_sequence = index
                    session.segment_starts[index] = seg_start
                    session.segment_ends[index] = seg_end
                    session.segment_names[index] = name
                    if (
                        index not in session.hooked_segments
                        and _MEDIA_FILE.fullmatch(name)
                        and name.endswith((".ts", ".m4s"))
                    ):
                        seg_path = session.directory / name
                        if not seg_path.is_symlink() and seg_path.is_file():
                            session.hooked_segments.add(index)
                            newly_completed.append((
                                session.session_id,
                                session.directory,
                                session.packaging,
                                seg_path,
                                round(seg_start, 3),
                                round(seg_end, 3),
                                round(float(session.actual_start_offset), 3),
                            ))
            # Keep per-segment maps bounded as older segments roll out of the playlist.
            min_keep = sequence - 8
            if len(session.segment_starts) > 128:
                for old_idx in [k for k in session.segment_starts if k < min_keep]:
                    session.segment_starts.pop(old_idx, None)
                    session.segment_ends.pop(old_idx, None)
                    session.segment_names.pop(old_idx, None)
            if len(session.hooked_segments) > 256:
                min_hook_keep = sequence - 128
                session.hooked_segments = {k for k in session.hooked_segments if k >= min_hook_keep}
            session.cache_start = max(0.0, session.cache_end - sum(durations))
            ahead = session.cache_end - session.position
            if session.flow_paused:
                if ahead <= self.PREFETCH_RESUME_SECONDS:
                    session.flow_paused = False
            elif ahead >= self.PREFETCH_SECONDS:
                session.flow_paused = True
            self._sync_process_pause(session)
            return newly_completed
        except (OSError, UnicodeError, ValueError):
            return []

    def _buffer_loop(self) -> None:
        while not self._shutdown.is_set():
            if not self._active.wait(1.0):
                continue
            if self._shutdown.wait(self.BUFFER_INTERVAL):
                break
            pending_hooks: list[tuple] = []
            with self._lock:
                if not self._sessions:
                    self._active.clear()
                    continue
                for session in self._sessions.values():
                    if session.ready:
                        pending_hooks.extend(self._update_buffer(session))
            if pending_hooks:
                self._enqueue_segment_hooks(pending_hooks)

    def get_file(self, session_id: str, filename: str) -> Path:
        if not _SESSION_ID.fullmatch(session_id) or not _MEDIA_FILE.fullmatch(filename):
            raise FileNotFoundError("Oynatma dosyası bulunamadı.")
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                raise SessionExpiredError("Oynatma oturumu sona erdi.")
            path = session.directory / filename
            if path.is_symlink() or not path.is_file():
                raise FileNotFoundError("Oynatma dosyası bulunamadı.")
            session.last_used = time.monotonic()
            return path

    def set_segment_hook(self, hook) -> None:
        """Register an optional callback(session_id, directory, packaging, seg_path, seg_start, seg_end, actual_start_offset)."""
        with self._lock:
            self._segment_hook = hook

    def _enqueue_segment_hooks(self, events: list[tuple]) -> None:
        if not events:
            return
        with self._lock:
            hook = self._segment_hook
            if self._closed or not callable(hook):
                return
        with self._hook_cond:
            if self._shutdown.is_set():
                return
            for ev in events:
                self._hook_queue.append(ev)
            if self._hook_thread is None or not self._hook_thread.is_alive():
                t = threading.Thread(
                    target=self._segment_hook_loop,
                    name="iptv-playback-segment-hook",
                    daemon=True,
                )
                self._hook_thread = t
                t.start()
            self._hook_cond.notify()

    def _segment_hook_loop(self) -> None:
        while True:
            with self._hook_cond:
                while not self._hook_queue and not self._shutdown.is_set():
                    self._hook_cond.wait(timeout=1.0)
                    if not self._hook_queue:
                        self._hook_thread = None
                        return
                if self._shutdown.is_set():
                    self._hook_queue.clear()
                    self._hook_thread = None
                    return
                event = self._hook_queue.popleft()
            with self._lock:
                hook = self._segment_hook
            if callable(hook):
                try:
                    hook(*event)
                except Exception:
                    pass

    def set_cleanup_hook(self, hook) -> None:
        """Register an optional callback(session_id, completed_eof) called before dir removal."""
        with self._lock:
            self._cleanup_hook = hook

    def _run_cleanup_hook(self, session: _Session, completed_eof: bool) -> None:
        with self._lock:
            hook = self._cleanup_hook
        if callable(hook):
            try:
                hook(session.session_id, completed_eof)
            except Exception:
                pass

    def stop(self, session_id: str) -> None:
        with self._lock:
            session = self._sessions.pop(session_id, None)
            if session:
                session.flow_event.set()
            if not self._sessions:
                self._active.clear()
        if session:
            completed_eof = session.process.poll() == 0
            self._terminate(session.process)
            self._run_cleanup_hook(session, completed_eof)
            self._remove_directory(session.directory)

    @staticmethod
    def _terminate(process: subprocess.Popen) -> None:
        if process.poll() is not None:
            return
        try:
            # A stopped process cannot handle SIGTERM until it is continued.
            if resume_signal := getattr(signal, "SIGCONT", None):
                process.send_signal(resume_signal)
            process.terminate()
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
                process.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                pass
        except (OSError, ProcessLookupError):
            pass

    @staticmethod
    def _remove_directory(directory: Path) -> None:
        try:
            if directory.is_symlink():
                directory.unlink()
            else:
                shutil.rmtree(directory, ignore_errors=True)
        except OSError:
            pass

    def _reap(self) -> None:
        while not self._shutdown.wait(self.REAPER_INTERVAL):
            cutoff = time.monotonic() - self.IDLE_TIMEOUT
            with self._lock:
                idle = [session for session in self._sessions.values() if session.last_used < cutoff]
                for session in idle:
                    self._sessions.pop(session.session_id, None)
                    session.flow_event.set()
                if not self._sessions:
                    self._active.clear()
            for session in idle:
                completed_eof = session.process.poll() == 0
                self._terminate(session.process)
                self._run_cleanup_hook(session, completed_eof)
                self._remove_directory(session.directory)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            session_ids = list(self._sessions)
        self._shutdown.set()
        self._active.set()
        with self._hook_cond:
            self._hook_queue.clear()
            self._hook_cond.notify_all()
            hook_thread = self._hook_thread
        for session_id in session_ids:
            self.stop(session_id)
        if threading.current_thread() is not self._reaper:
            self._reaper.join(timeout=3)
        if threading.current_thread() is not self._buffer:
            self._buffer.join(timeout=3)
        if hook_thread is not None and threading.current_thread() is not hook_thread:
            hook_thread.join(timeout=3)
        if self._caps_thread is not None and threading.current_thread() is not self._caps_thread:
            self._caps_thread.join(timeout=3)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()
