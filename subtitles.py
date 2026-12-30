"""Decoupled, zero-drop subtitle engine for Mavie.

Provides:
- Codec classification (text vs bitmap vs unsupported) and BCP-47 language normalization.
- Single-connection FFmpeg Matroska side-tap (`subs.mks`) + 1-frame exact start-PTS helpers.
- Pure-Python incremental Matroska EBML reader (`IncrementalMksReader`) supporting live
  streaming clusters, zlib-compressed tracks, and raw lossless packet bytes.
- Multi-encoding auto-detection (UTF-8 BOM, UTF-16, UTF-32, strict UTF-8, Windows-1254 /
  ISO-8859-9 / Windows-1252 / Cyrillic / Arabic / Greek / Central European).
- Clean SRT, WebVTT, and ASS/SSA parsers that strip vector drawings (`{\\p1}`), preserve
  safe inline formatting (`<i>`, `<b>`, `<u>`), and extract top/middle/bottom alignment.
- Thread-safe persistent LRU `SubtitleStore` keyed by `(item_id, track_id)` on the
  absolute movie timeline so cues survive seeks, FFmpeg restarts, and mode switches.
"""

from __future__ import annotations

import collections
import hashlib
import html
import os
from pathlib import Path
import queue
import re
import secrets
import struct
import subprocess
import sys
import threading
import time
from urllib.parse import quote as _url_quote
import zlib
from dataclasses import dataclass, field


# ---------------------------------------------------------------------------
# Codec classification & language normalization
# ---------------------------------------------------------------------------

TEXT_SUBTITLE_CODECS = frozenset({
    'subrip', 'srt', 'ass', 'ssa', 'webvtt', 'vtt',
    'mov_text', 'tx3g', 'text', 'utf8',
    'eia_608', 'eia_708', 'cea_608', 'cc_dec',
    'sami', 'microdvd', 'jacosub', 'mpl2', 'pjs',
    'realtext', 'stl', 'subviewer', 'subviewer1', 'vplayer', 'ttml',
})

PGS_BITMAP_CODECS = frozenset({
    'hdmv_pgs_subtitle', 'pgssub',
})

# Bitmap codecs decoded in pure Python as zero-blackout RGBA PNG overlays
OVERLAY_BITMAP_CODECS = PGS_BITMAP_CODECS

BITMAP_SUBTITLE_CODECS = frozenset({
    'hdmv_pgs_subtitle', 'pgssub',
    'dvd_subtitle', 'dvdsub',
    'dvb_subtitle', 'dvbsub',
    'xsub',
})

UNSUPPORTED_SUBTITLE_CODECS = frozenset({
    'dvb_teletext', 'teletext',
    'arib_caption', 'hdmv_text_subtitle', 'ivtv_vbi',
})

# Codecs Matroska can mux directly with `-c:s copy` (zero text decoding in FFmpeg,
# so raw non-UTF-8 CP1254/ISO-8859-9 bytes never trigger FFmpeg decode errors, and
# Blu-ray HDMV PGS packets flow losslessly as S_HDMV/PGS blocks).
MATROSKA_COPYABLE_CODECS = frozenset({
    'subrip', 'srt', 'ass', 'ssa', 'webvtt', 'vtt', 'text', 'utf8',
    'hdmv_pgs_subtitle', 'pgssub',
})


def classify_subtitle_codec(codec: str | None) -> str:
    """Return 'text', 'bitmap', or 'unsupported' for an FFmpeg subtitle codec name."""
    clean = str(codec or '').strip().lower()
    if not clean:
        return 'text'
    if clean in BITMAP_SUBTITLE_CODECS:
        return 'bitmap'
    if clean in UNSUPPORTED_SUBTITLE_CODECS:
        return 'unsupported'
    if clean in TEXT_SUBTITLE_CODECS:
        return 'text'
    return 'unsupported'


def is_overlay_bitmap_codec(codec: str | None) -> bool:
    """Return True if `codec` is a bitmap subtitle decoded as zero-blackout RGBA PNG overlays."""
    return str(codec or '').strip().lower() in OVERLAY_BITMAP_CODECS


def is_burnin_bitmap_codec(codec: str | None) -> bool:
    """Return True if `codec` is a legacy bitmap subtitle requiring FFmpeg burn-in."""
    clean = str(codec or '').strip().lower()
    return clean in BITMAP_SUBTITLE_CODECS and clean not in OVERLAY_BITMAP_CODECS


def is_sidetap_supported_codec(codec: str | None) -> bool:
    """Return True if `codec` can be tapped into `subs.mks` (all text codecs + HDMV PGS)."""
    clean = str(codec or '').strip().lower()
    return classify_subtitle_codec(clean) == 'text' or clean in OVERLAY_BITMAP_CODECS


def subtitle_codec_capabilities(codec: str | None) -> dict:
    """Return normalized capability flags for a subtitle codec."""
    clean = str(codec or '').strip().lower()
    kind = classify_subtitle_codec(clean)
    if kind == 'text':
        return {
            'kind': 'text',
            'bitmap': False,
            'supported': True,
            'overlaySupported': True,
            'burnInRequired': False,
        }
    if kind == 'bitmap':
        overlay = clean in OVERLAY_BITMAP_CODECS
        return {
            'kind': 'bitmap',
            'bitmap': True,
            'supported': True,
            'overlaySupported': overlay,
            'burnInRequired': not overlay,
        }
    return {
        'kind': 'unsupported',
        'bitmap': False,
        'supported': False,
        'overlaySupported': False,
        'burnInRequired': False,
    }


_ISO_TO_ISO3 = {
    # 2-letter ISO-639-1
    'tr': 'tur', 'en': 'eng', 'de': 'deu', 'fr': 'fra', 'es': 'spa',
    'it': 'ita', 'ru': 'rus', 'ar': 'ara', 'ja': 'jpn', 'ko': 'kor',
    'pt': 'por', 'nl': 'nld', 'pl': 'pol', 'zh': 'zho', 'az': 'aze',
    'ku': 'kur', 'el': 'ell', 'fa': 'fas', 'hi': 'hin', 'uk': 'ukr',
    'bg': 'bul', 'ca': 'cat', 'cs': 'ces', 'da': 'dan', 'fi': 'fin',
    'hr': 'hrv', 'hu': 'hun', 'id': 'ind', 'mk': 'mkd', 'no': 'nor',
    'nb': 'nor', 'nn': 'nor', 'ro': 'ron', 'sk': 'slk', 'sl': 'slv',
    'sr': 'srp', 'sv': 'swe', 'th': 'tha', 'vi': 'vie', 'he': 'heb',
    'iw': 'heb', 'sq': 'sqi', 'hy': 'hye', 'eu': 'eus', 'my': 'mya',
    'ka': 'kat', 'is': 'isl', 'ms': 'msa', 'bo': 'bod', 'cy': 'cym',
    'et': 'est', 'lv': 'lav', 'lt': 'lit', 'bs': 'bos', 'bn': 'ben',
    'ta': 'tam', 'te': 'tel', 'ur': 'urd', 'fil': 'fil', 'tl': 'tgl',
    # 3-letter ISO-639-2/B bibliographic aliases -> ISO-639-2/T
    'ger': 'deu', 'fre': 'fra', 'chi': 'zho', 'dut': 'nld', 'cze': 'ces',
    'gre': 'ell', 'per': 'fas', 'mac': 'mkd', 'rum': 'ron', 'slo': 'slk',
    'alb': 'sqi', 'arm': 'hye', 'baq': 'eus', 'bur': 'mya', 'geo': 'kat',
    'ice': 'isl', 'may': 'msa', 'tib': 'bod', 'wel': 'cym', 'scc': 'srp',
    'scr': 'hrv', 'pob': 'por', 'pb': 'por',
}

_UNKNOWN_LANGS = frozenset({'', 'und', 'unk', 'unknown', 'mul', 'zxx', 'none', 'qaa'})

_TITLE_LANG_PATTERNS = (
    (re.compile(r'(?:^|[\s._\-\[\]()])(t[uü]rk[cç]e|turkish|tr|tur|dublaj)(?:$|[\s._\-\[\]()])', re.I), 'tur'),
    (re.compile(r'(?:^|[\s._\-\[\]()])(ingilizce|english|eng?|original|orijinal)(?:$|[\s._\-\[\]()])', re.I), 'eng'),
    (re.compile(r'(?:^|[\s._\-\[\]()])(almanca|german|deutsch|deu|ger)(?:$|[\s._\-\[\]()])', re.I), 'deu'),
    (re.compile(r'(?:^|[\s._\-\[\]()])(frans[ıi]zca|french|fran[cç]ais|fra|fre)(?:$|[\s._\-\[\]()])', re.I), 'fra'),
    (re.compile(r'(?:^|[\s._\-\[\]()])(rus[cç]a|russian|rus)(?:$|[\s._\-\[\]()])', re.I), 'rus'),
    (re.compile(r'(?:^|[\s._\-\[\]()])(arap[cç]a|arabic|ara)(?:$|[\s._\-\[\]()])', re.I), 'ara'),
    (re.compile(r'(?:^|[\s._\-\[\]()])(ispanyolca|spanish|espa[nñ]ol|spa|esp)(?:$|[\s._\-\[\]()])', re.I), 'spa'),
    (re.compile(r'(?:^|[\s._\-\[\]()])(italyanca|italian|italiano|ita)(?:$|[\s._\-\[\]()])', re.I), 'ita'),
    (re.compile(r'(?:^|[\s._\-\[\]()])(japonca|japanese|jpn)(?:$|[\s._\-\[\]()])', re.I), 'jpn'),
    (re.compile(r'(?:^|[\s._\-\[\]()])(korece|korean|kor)(?:$|[\s._\-\[\]()])', re.I), 'kor'),
    (re.compile(r'(?:^|[\s._\-\[\]()])(portekizce|portuguese|portugu[eê]s|por|ptbr|pt-br)(?:$|[\s._\-\[\]()])', re.I), 'por'),
    (re.compile(r'(?:^|[\s._\-\[\]()])(azerice|azerbaijani|aze)(?:$|[\s._\-\[\]()])', re.I), 'aze'),
    (re.compile(r'(?:^|[\s._\-\[\]()])(k[uü]rt[cç]e|kurdish|kur)(?:$|[\s._\-\[\]()])', re.I), 'kur'),
    (re.compile(r'(?:^|[\s._\-\[\]()])(felemenk[cç]e|dutch|nederlands|nld|dut)(?:$|[\s._\-\[\]()])', re.I), 'nld'),
    (re.compile(r'(?:^|[\s._\-\[\]()])(leh[cç]e|polish|polski|pol)(?:$|[\s._\-\[\]()])', re.I), 'pol'),
    (re.compile(r'(?:^|[\s._\-\[\]()])(yunanca|greek|ell|gre)(?:$|[\s._\-\[\]()])', re.I), 'ell'),
    (re.compile(r'(?:^|[\s._\-\[\]()])(fars[cç]a|persian|farsi|fas|per)(?:$|[\s._\-\[\]()])', re.I), 'fas'),
    (re.compile(r'(?:^|[\s._\-\[\]()])(ukraynaca|ukrainian|ukr)(?:$|[\s._\-\[\]()])', re.I), 'ukr'),
    (re.compile(r'(?:^|[\s._\-\[\]()])([cç]ince|chinese|zho|chi|chs|cht)(?:$|[\s._\-\[\]()])', re.I), 'zho'),
)


def normalize_language(raw: str | None, title: str = '') -> str:
    """Normalize BCP-47 / ISO-639 language codes (e.g. 'tr-TR' -> 'tur') with title inference."""
    clean = str(raw or '').strip().lower()
    if clean:
        primary = re.split(r'[-_\s]', clean, maxsplit=1)[0]
        if primary in _ISO_TO_ISO3:
            return _ISO_TO_ISO3[primary]
        if primary not in _UNKNOWN_LANGS and re.fullmatch(r'[a-z]{2,3}', primary):
            return primary
    if title:
        raw_title = str(title)
        folded = raw_title.replace('İ', 'i').replace('I', 'ı').lower()
        for pattern, code in _TITLE_LANG_PATTERNS:
            if pattern.search(folded) or pattern.search(raw_title):
                return code
    return 'und'


# ---------------------------------------------------------------------------
# FFmpeg side-tap & start-PTS argument helpers
# ---------------------------------------------------------------------------

def select_sidetap_tracks(
    subtitles: list[dict] | None,
    preferred_idx: int | None = None,
    max_tracks: int = 32,
) -> list[dict]:
    """Select up to `max_tracks` supported subtitle streams (text + HDMV PGS).

    Prioritizes `preferred_idx` first (whether text or PGS), then text tracks
    (TR/EN/default/forced/other) ahead of PGS bitmap tracks (TR/EN/default/forced/other)
    so text tracks are never crowded out while PGS streams are included up to `max_tracks`.
    """
    if not subtitles or max_tracks <= 0:
        return []
    candidates: list[tuple[int, int, int, int, dict]] = []
    seen_indices: set[int] = set()
    for pos, raw in enumerate(subtitles):
        if not isinstance(raw, dict):
            continue
        idx = raw.get('index')
        if not isinstance(idx, int) or isinstance(idx, bool) or not 0 <= idx <= 10000:
            continue
        if idx in seen_indices:
            continue
        codec = str(raw.get('codec') or '').strip().lower()
        is_pgs = is_overlay_bitmap_codec(codec)
        if not is_pgs and (raw.get('bitmap') or classify_subtitle_codec(codec) != 'text'):
            continue
        seen_indices.add(idx)
        lang = normalize_language(raw.get('language'), raw.get('title', ''))
        is_preferred = 0 if (preferred_idx is not None and idx == preferred_idx) else 1
        codec_tier = 1 if is_pgs else 0
        lang_priority = (
            1 if lang == 'tur' else
            2 if lang == 'eng' else
            3 if raw.get('default') else
            4 if raw.get('forced') else
            5
        )
        caps = subtitle_codec_capabilities(codec)
        enriched = dict(
            raw,
            index=idx,
            codec=codec,
            language=lang,
            kind=caps['kind'],
            bitmap=caps['bitmap'],
            supported=caps['supported'],
            overlaySupported=caps['overlaySupported'],
            burnInRequired=caps['burnInRequired'],
        )
        candidates.append((is_preferred, codec_tier, lang_priority, pos, enriched))

    candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    return [item[4] for item in candidates[:max_tracks]]


def build_sidetap_ffmpeg_args(
    tracks: list[dict],
    out_path: str | Path,
) -> tuple[list[str], dict[int, int]]:
    """Build FFmpeg output args for the live `subs.mks` Matroska side-tap.

    Supports both text codecs (`copy` or `srt`) and Blu-ray HDMV PGS (`copy` as `S_HDMV/PGS`).
    Returns `(ffmpeg_args, track_map)` where `track_map` maps Matroska 1-based
    `TrackNumber` -> original FFmpeg input stream index.
    """
    if not tracks:
        return [], {}
    args: list[str] = []
    track_map: dict[int, int] = {}
    codec_args: list[str] = []
    for track in tracks:
        if not isinstance(track, dict):
            continue
        idx = track.get('index')
        if not isinstance(idx, int) or isinstance(idx, bool) or not 0 <= idx <= 10000:
            continue
        codec = str(track.get('codec') or '').strip().lower()
        if not is_sidetap_supported_codec(codec):
            continue
        out_index = len(track_map)
        args += ['-map', f'0:{idx}']
        if codec in MATROSKA_COPYABLE_CODECS or not codec:
            codec_args += [f'-c:s:{out_index}', 'copy']
        else:
            # mov_text / tx3g / eia_608 / sami / microdvd cannot be copied raw into Matroska
            codec_args += [f'-c:s:{out_index}', 'srt']
        track_map[out_index + 1] = idx
    if not track_map:
        return [], {}
    args += ['-vn', '-an', '-dn']
    args += codec_args
    args += [
        '-avoid_negative_ts', 'disabled',
        '-live', '1',
        '-cluster_size_limit', '1',
        '-flush_packets', '1',
        '-f', 'matroska',
        str(out_path),
    ]
    return args, track_map


def build_start_pts_ffmpeg_args(out_path: str | Path) -> list[str]:
    """Build FFmpeg output args to capture frame 0's exact movie PTS in 1 line."""
    return [
        '-map', '0:V:0?',
        '-frames:v', '1',
        '-an', '-sn', '-dn',
        '-c:v', 'copy',
        '-flush_packets', '1',
        '-f', 'framecrc',
        str(out_path),
    ]


_FRAMECRC_TB_RE = re.compile(r'^#tb\s+(\d+):\s*(\d+)\s*/\s*(\d+)\s*$')
_FRAMECRC_PKT_RE = re.compile(r'^\s*(\d+)\s*,\s*(-?\d+|NOPTS)\s*,\s*(-?\d+|NOPTS)\s*,')


def parse_start_pts_file(path: str | Path) -> float | None:
    """Parse frame 0's exact PTS in seconds from an FFmpeg `framecrc` output file."""
    try:
        text = Path(path).read_text(encoding='utf-8', errors='replace')
    except OSError:
        return None
    timebases: dict[int, tuple[int, int]] = {}
    for line in text.splitlines():
        tb_match = _FRAMECRC_TB_RE.match(line.strip())
        if tb_match:
            stream_id, num, den = int(tb_match[1]), int(tb_match[2]), int(tb_match[3])
            if den > 0:
                timebases[stream_id] = (num, den)
            continue
        if line.startswith('#') or not line.strip():
            continue
        pkt = _FRAMECRC_PKT_RE.match(line)
        if not pkt:
            continue
        stream_id = int(pkt[1])
        pts_raw = pkt[3]
        if pts_raw == 'NOPTS':
            pts_raw = pkt[2]
        if pts_raw == 'NOPTS':
            continue
        num, den = timebases.get(stream_id, (1, 1000))
        seconds = int(pts_raw) * (num / den)
        return max(0.0, round(seconds, 6))
    return None


# ---------------------------------------------------------------------------
# Multi-encoding auto-detection
# ---------------------------------------------------------------------------

_TURKISH_CP1254_BYTES = frozenset({0xD0, 0xDD, 0xDE, 0xF0, 0xFD, 0xFE})  # Ğ İ Ş ğ ı ş
_LANG_FALLBACK_ENCODINGS = {
    'tur': 'cp1254',
    'aze': 'cp1254',
    'kur': 'cp1254',
    'rus': 'cp1251',
    'ukr': 'cp1251',
    'bul': 'cp1251',
    'mkd': 'cp1251',
    'srp': 'cp1251',
    'ara': 'cp1256',
    'fas': 'cp1256',
    'ell': 'cp1253',
    'heb': 'cp1255',
    'pol': 'cp1250',
    'ces': 'cp1250',
    'hun': 'cp1250',
    'hrv': 'cp1250',
    'ron': 'cp1250',
    'slk': 'cp1250',
    'slv': 'cp1250',
    'eng': 'cp1252',
    'deu': 'cp1252',
    'fra': 'cp1252',
    'spa': 'cp1252',
    'ita': 'cp1252',
    'por': 'cp1252',
    'nld': 'cp1252',
    'swe': 'cp1252',
    'dan': 'cp1252',
    'nor': 'cp1252',
    'fin': 'cp1252',
}


def decode_subtitle_bytes(raw: bytes, language: str = 'und') -> tuple[str, str]:
    """Decode raw subtitle bytes reliably, preserving Turkish characters (ğüşiöçĞÜŞİÖÇ).

    Returns `(text, encoding_name)`.
    """
    if not raw:
        return '', 'utf-8'
    # 1. Explicit BOM checks (order matters: UTF-32 BOMs start with UTF-16 BOM prefix)
    if raw.startswith((b'\xff\xfe\x00\x00', b'\x00\x00\xfe\xff')):
        return raw.decode('utf-32', errors='replace').lstrip('\ufeff'), 'utf-32'
    if raw.startswith(b'\xef\xbb\xbf'):
        try:
            return raw.decode('utf-8-sig'), 'utf-8'
        except UnicodeDecodeError:
            raw = raw[3:]
    if raw.startswith((b'\xff\xfe', b'\xfe\xff')):
        return raw.decode('utf-16', errors='replace').lstrip('\ufeff'), 'utf-16'

    # 2. Strict UTF-8 (fast path for ASCII & all valid UTF-8)
    try:
        return raw.decode('utf-8', errors='strict'), 'utf-8'
    except UnicodeDecodeError:
        pass

    # 3. Heuristic null-byte check for BOM-less UTF-16
    if b'\x00' in raw[:256]:
        even_nulls = raw[0:256:2].count(0)
        odd_nulls = raw[1:256:2].count(0)
        if odd_nulls > len(raw[:256]) // 4 and even_nulls < odd_nulls // 3:
            return raw.decode('utf-16-le', errors='replace').lstrip('\ufeff'), 'utf-16-le'
        if even_nulls > len(raw[:256]) // 4 and odd_nulls < even_nulls // 3:
            return raw.decode('utf-16-be', errors='replace').lstrip('\ufeff'), 'utf-16-be'

    # 4. Non-UTF-8 8-bit codepage detection (Turkish CP1254/ISO-8859-9 prioritized)
    norm_lang = normalize_language(language)
    has_turkish_markers = any(b in _TURKISH_CP1254_BYTES for b in raw)

    # Prefer explicit non-Latin language mapping when known (Cyrillic, Arabic, Greek, etc.)
    preferred = _LANG_FALLBACK_ENCODINGS.get(norm_lang)
    if preferred and preferred not in ('cp1252', 'cp1254'):
        return raw.decode(preferred, errors='replace'), preferred

    if norm_lang in ('tur', 'aze', 'kur') or has_turkish_markers:
        # Check if pure ISO-8859-9 vs CP1254 (CP1254 is a strict superset of ISO-8859-9
        # for printable characters 0xA0..0xFF and also decodes Windows smart punctuation 0x80..0x9F).
        return raw.decode('cp1254', errors='replace'), 'cp1254'

    if preferred == 'cp1252':
        return raw.decode('cp1252', errors='replace'), 'cp1252'

    # Default unknown 8-bit to cp1254 (matches cp1252 for common Western chars ç/ö/ü and safe for Turkish)
    return raw.decode('cp1254', errors='replace'), 'cp1254'


# ---------------------------------------------------------------------------
# Cue text cleaning, ASS/SRT/VTT formatting & XSS-safe HTML generation
# ---------------------------------------------------------------------------

_ASS_TAG_BLOCK_RE = re.compile(r'\{([^}]*)\}')
_HTML_TOKEN_RE = re.compile(r'(</?[a-zA-Z][^>]*>)')
_ALLOWED_TAG_RE = re.compile(r'^<(/?)(i|b|u)(?:\s[^>]*)?>$', re.I)
_SRT_AN_RE = re.compile(r'\{[^}]*\\an([1-9])(?![0-9])[^}]*\}', re.I)
_ASS_AN_RE = re.compile(r'\\an([1-9])(?![0-9])')
_ASS_LEGACY_A_RE = re.compile(r'\\a(\d{1,2})\b')
_ASS_POS_RE = re.compile(r'\\pos\(\s*([0-9.+-]+)\s*,\s*([0-9.+-]+)\s*\)')
_ASS_P_MODE_RE = re.compile(r'\\p(\d+)')
_ASS_STYLE_CMD_RE = re.compile(r'\\(?:(i|b|u)([0-9]*)(?![a-zA-Z0-9])|(r)(?:[^\\}]*))')


def _wrap_inline_html(segment: str, italic: bool, bold: bool, underline: bool) -> str:
    if not segment:
        return ''
    escaped = html.escape(segment, quote=False).replace('\n', '<br>')
    if underline:
        escaped = f'<u>{escaped}</u>'
    if bold:
        escaped = f'<b>{escaped}</b>'
    if italic:
        escaped = f'<i>{escaped}</i>'
    return escaped


def _clean_multiline(text: str) -> str:
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    lines = [line.strip() for line in text.split('\n')]
    # Preserve single internal newlines, drop leading/trailing empty lines
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    out: list[str] = []
    for line in lines:
        if line or (out and out[-1]):
            out.append(line)
    return '\n'.join(out).strip()


def format_ass_text(
    raw_text: str,
    style_meta: dict | None = None,
    play_res_y: float = 0.0,
) -> tuple[str, str, str] | None:
    """Parse an ASS/SSA Dialogue text field into `(plain_text, safe_html, align)`.

    Returns `None` if the cue is empty or consists solely of ASS vector drawing commands (`{\\p1}...`).
    """
    if not raw_text:
        return None
    raw_text = raw_text.replace('\r\n', '\n').replace('\r', '\n')
    style = style_meta or {}
    base_italic = bool(style.get('italic', False))
    base_bold = bool(style.get('bold', False))
    base_underline = bool(style.get('underline', False))
    base_align = style.get('align', 'bottom')

    italic = base_italic
    bold = base_bold
    underline = base_underline
    align = base_align
    drawing_mode = 0

    plain_parts: list[str] = []
    html_parts: list[str] = []

    pos = 0
    for match in _ASS_TAG_BLOCK_RE.finditer(raw_text):
        chunk = raw_text[pos:match.start()]
        if chunk and drawing_mode == 0:
            chunk = chunk.replace('\\N', '\n').replace('\\n', '\n').replace('\\h', ' ')
            plain_parts.append(chunk)
            html_parts.append(_wrap_inline_html(chunk, italic, bold, underline))

        tags = match.group(1)
        # Check vector drawing mode (\p1, \p2, ... vs \p0)
        for pm in _ASS_P_MODE_RE.finditer(tags):
            drawing_mode = int(pm.group(1))
        # Alignment tags (\an1..\an9)
        an = _ASS_AN_RE.search(tags)
        if an:
            num = int(an.group(1))
            align = 'top' if num >= 7 else ('middle' if num >= 4 else 'bottom')
        else:
            la = _ASS_LEGACY_A_RE.search(tags)
            if la:
                num = int(la.group(1))
                if num in (5, 6, 7):
                    align = 'top'
                elif num in (9, 10, 11):
                    align = 'middle'
                elif num in (1, 2, 3):
                    align = 'bottom'
        # Optional \pos(x, y) top-of-frame hint
        if align == 'bottom' and play_res_y > 0:
            pos_m = _ASS_POS_RE.search(tags)
            if pos_m:
                try:
                    y = float(pos_m.group(2))
                    if y < play_res_y * 0.28:
                        align = 'top'
                except ValueError:
                    pass
        # Inline style toggles (\i1/\i0, \b1/\b0, \u1/\u0, \r / \rStyle)
        for cmd_m in _ASS_STYLE_CMD_RE.finditer(tags):
            if cmd_m.group(3):
                italic, bold, underline = base_italic, base_bold, base_underline
                continue
            cmd, val = cmd_m.group(1), cmd_m.group(2)
            if cmd == 'i':
                italic = (val != '0') if val else base_italic
            elif cmd == 'b':
                if not val:
                    bold = base_bold
                elif val.isdigit() and int(val) in (0, 100, 200, 300, 400):
                    bold = False
                else:
                    bold = True
            elif cmd == 'u':
                underline = (val != '0') if val else base_underline
        pos = match.end()

    tail = raw_text[pos:]
    if tail and drawing_mode == 0:
        tail = tail.replace('\\N', '\n').replace('\\n', '\n').replace('\\h', ' ')
        plain_parts.append(tail)
        html_parts.append(_wrap_inline_html(tail, italic, bold, underline))

    plain = _clean_multiline(''.join(plain_parts))
    if not plain:
        return None
    safe_html = ''.join(html_parts)
    # Trim leading/trailing <br> and whitespace from html
    safe_html = re.sub(r'^(?:\s|<br>)+|(?:\s|<br>)+$', '', safe_html)
    safe_html = re.sub(r'(?:<br>\s*){3,}', '<br><br>', safe_html)
    # Collapse adjacent identical inline wrappers e.g. <i>foo</i><i>bar</i> -> <i>foobar</i>
    for tag in ('i', 'b', 'u'):
        safe_html = safe_html.replace(f'</{tag}><{tag}>', '')
    return plain, safe_html or html.escape(plain, quote=False).replace('\n', '<br>'), align


def format_markup_text(raw_text: str, default_align: str = 'bottom') -> tuple[str, str, str] | None:
    """Clean SRT/WebVTT/plain text into `(plain_text, safe_html, align)` with XSS sanitization."""
    if not raw_text:
        return None
    text = raw_text.replace('\r\n', '\n').replace('\r', '\n')
    align = default_align

    # Handle ASS-style alignment / override tags embedded inside SRT
    an_match = _SRT_AN_RE.search(text)
    if an_match:
        num = int(an_match.group(1))
        align = 'top' if num >= 7 else ('middle' if num >= 4 else 'bottom')
    # Strip ASS override tags `{...}` commonly found in SRT rips (e.g. `{\pos(...)}`, `{\an8}`)
    if '{\\' in text:
        # Check if SRT embeds ASS drawing tags
        if re.search(r'\{[^}]*\\p[1-9]', text):
            cleaned_ass = format_ass_text(text)
            if cleaned_ass is None:
                return None
            return cleaned_ass
        text = re.sub(r'\{\\[^}]*\}', '', text)

    # Tokenize HTML tags: allow ONLY <i>, <b>, <u>, drop scripts/styles/fonts safely
    plain_parts: list[str] = []
    html_parts: list[str] = []
    open_stack: list[str] = []

    for token in _HTML_TOKEN_RE.split(text):
        if not token:
            continue
        if token.startswith('<') and token.endswith('>'):
            allowed = _ALLOWED_TAG_RE.match(token)
            if not allowed:
                # Ignore <font>, <c>, <v>, <script>, <img ...>, etc.
                # Convert <br> / <br/> to newline
                if re.match(r'^<br\s*/?>$', token, re.I):
                    plain_parts.append('\n')
                    html_parts.append('<br>')
                continue
            is_close = bool(allowed.group(1))
            tag = allowed.group(2).lower()
            if not is_close:
                if tag not in open_stack:
                    open_stack.append(tag)
                    html_parts.append(f'<{tag}>')
            else:
                if tag in open_stack:
                    # Close inner tags properly to guarantee balanced HTML
                    reopen: list[str] = []
                    while open_stack:
                        top = open_stack.pop()
                        html_parts.append(f'</{top}>')
                        if top == tag:
                            break
                        reopen.append(top)
                    for rtag in reversed(reopen):
                        open_stack.append(rtag)
                        html_parts.append(f'<{rtag}>')
        else:
            unescaped = html.unescape(token)
            plain_parts.append(unescaped)
            html_parts.append(html.escape(unescaped, quote=False).replace('\n', '<br>'))

    while open_stack:
        html_parts.append(f'</{open_stack.pop()}>')

    plain = _clean_multiline(''.join(plain_parts))
    if not plain:
        return None
    safe_html = ''.join(html_parts)
    safe_html = re.sub(r'^(?:\s|<br>)+|(?:\s|<br>)+$', '', safe_html)
    safe_html = re.sub(r'(?:<br>\s*){3,}', '<br><br>', safe_html)
    # Remove empty tag pairs left after trimming
    for tag in ('i', 'b', 'u'):
        safe_html = re.sub(rf'<{tag}>\s*</{tag}>', '', safe_html)
    return plain, safe_html or html.escape(plain, quote=False).replace('\n', '<br>'), align


def _parse_ass_styles(header_text: str) -> tuple[dict[str, dict], float]:
    """Parse `[Script Info]` (`PlayResY`) and `[V4+ Styles]` / `[V4 Styles]` metadata."""
    styles: dict[str, dict] = {}
    play_res_y = 0.0
    section = ''
    fmt_fields: list[str] = []

    for raw_line in header_text.replace('\r\n', '\n').replace('\r', '\n').split('\n'):
        line = raw_line.strip()
        if not line or line.startswith(';'):
            continue
        if line.startswith('[') and line.endswith(']'):
            section = line.lower()
            fmt_fields = []
            continue
        if section == '[script info]':
            m = re.match(r'^playresy\s*:\s*([0-9.]+)', line, re.I)
            if m:
                try:
                    play_res_y = float(m.group(1))
                except ValueError:
                    pass
        elif section in ('[v4+ styles]', '[v4 styles]'):
            low = line.lower()
            if low.startswith('format:'):
                fmt_fields = [f.strip().lower() for f in line.split(':', 1)[1].split(',')]
            elif low.startswith('style:') and fmt_fields:
                vals = [v.strip() for v in line.split(':', 1)[1].split(',', len(fmt_fields) - 1)]
                if len(vals) < len(fmt_fields):
                    continue
                row = dict(zip(fmt_fields, vals))
                name = row.get('name', '').strip()
                if not name:
                    continue
                try:
                    align_num = int(row.get('alignment', '2'))
                except ValueError:
                    align_num = 2
                if section == '[v4 styles]':
                    align = 'top' if align_num in (5, 6, 7) else ('middle' if align_num in (9, 10, 11) else 'bottom')
                else:
                    align = 'top' if align_num >= 7 else ('middle' if align_num >= 4 else 'bottom')
                styles[name.lower()] = {
                    'bold': row.get('bold', '0') not in ('0', '', 'false'),
                    'italic': row.get('italic', '0') not in ('0', '', 'false'),
                    'underline': row.get('underline', '0') not in ('0', '', 'false'),
                    'align': align,
                }
    return styles, play_res_y


# ---------------------------------------------------------------------------
# Standalone SRT / WebVTT / ASS / SSA file parsers
# ---------------------------------------------------------------------------

_SRT_TS_RE = re.compile(
    r'^\s*(\d{1,3}):(\d{1,2}):(\d{1,2})[.,](\d{1,3})\s*-->\s*'
    r'(\d{1,3}):(\d{1,2}):(\d{1,2})[.,](\d{1,3})(.*)$'
)
_VTT_TS_RE = re.compile(
    r'^\s*(?:(\d{1,3}):)?(\d{1,2}):(\d{1,2})[.,](\d{1,3})\s*-->\s*'
    r'(?:(\d{1,3}):)?(\d{1,2}):(\d{1,2})[.,](\d{1,3})(.*)$'
)
_ASS_TS_RE = re.compile(r'^\s*(\d+):(\d{1,2}):(\d{1,2})[.,](\d{1,3})\s*$')


def _frac_to_sec(frac: str) -> float:
    if len(frac) == 1:
        return int(frac) / 10.0
    if len(frac) == 2:
        return int(frac) / 100.0
    return int(frac[:3]) / 1000.0


def _vtt_align_from_settings(settings: str) -> str:
    m = re.search(r'\bline:(-?\d+(?:\.\d+)?)(%?)', settings or '')
    if not m:
        return 'bottom'
    val = float(m.group(1))
    is_pct = bool(m.group(2))
    if is_pct:
        if 0 <= val <= 30:
            return 'top'
        if 30 < val < 65:
            return 'middle'
    else:
        if 0 <= val <= 3:
            return 'top'
    return 'bottom'


def _parse_ass_document(text: str) -> list[dict]:
    styles, play_res_y = _parse_ass_styles(text)
    norm = text.replace('\r\n', '\n').replace('\r', '\n')
    in_events = False
    start_idx, end_idx, style_idx, text_idx = 1, 2, 3, 9
    cues: list[dict] = []

    for raw_line in norm.split('\n'):
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith('[') and line.endswith(']'):
            in_events = line.lower() == '[events]'
            continue
        if not in_events:
            continue
        low = line.lower()
        if low.startswith('format:'):
            fields = [f.strip().lower() for f in line.split(':', 1)[1].split(',')]
            if 'start' in fields:
                start_idx = fields.index('start')
            if 'end' in fields:
                end_idx = fields.index('end')
            if 'style' in fields:
                style_idx = fields.index('style')
            if 'text' in fields:
                text_idx = fields.index('text')
            continue
        if not low.startswith('dialogue:'):
            continue
        max_idx = max(start_idx, end_idx, style_idx, text_idx)
        parts = line.split(':', 1)[1].lstrip().split(',', max_idx)
        if len(parts) <= max_idx:
            continue
        sm = _ASS_TS_RE.match(parts[start_idx])
        em = _ASS_TS_RE.match(parts[end_idx])
        if not sm or not em:
            continue
        start = int(sm[1]) * 3600 + int(sm[2]) * 60 + int(sm[3]) + _frac_to_sec(sm[4])
        end = int(em[1]) * 3600 + int(em[2]) * 60 + int(em[3]) + _frac_to_sec(em[4])
        if end <= start:
            end = start + 1.5
        style_name = parts[style_idx].strip().lower() if style_idx < len(parts) else ''
        formatted = format_ass_text(parts[text_idx], styles.get(style_name), play_res_y)
        if not formatted:
            continue
        plain, safe_html, align = formatted
        cues.append({
            'start': round(start, 3),
            'end': round(end, 3),
            'text': plain,
            'html': safe_html,
            'align': align,
        })
    cues.sort(key=lambda c: (c['start'], c['end']))
    return cues


def _parse_srt_or_vtt_document(text: str, is_vtt: bool = False) -> list[dict]:
    norm = text.replace('\r\n', '\n').replace('\r', '\n')
    blocks = re.split(r'\n{2,}', norm)
    cues: list[dict] = []
    for block in blocks:
        lines = [line for line in block.split('\n') if line.strip() != '']
        if not lines:
            continue
        first = lines[0].strip()
        if is_vtt and (first.startswith('WEBVTT') or first.startswith(('NOTE', 'STYLE', 'REGION'))):
            continue
        ts_idx = -1
        ts_match = None
        for idx, line in enumerate(lines[:3]):
            if '-->' in line:
                ts_match = _VTT_TS_RE.match(line) if is_vtt else (_SRT_TS_RE.match(line) or _VTT_TS_RE.match(line))
                if ts_match:
                    ts_idx = idx
                    break
        if ts_idx < 0 or ts_match is None:
            continue
        groups = ts_match.groups()
        sh = int(groups[0] or 0)
        smi = int(groups[1])
        ss = int(groups[2])
        sf = _frac_to_sec(groups[3])
        eh = int(groups[4] or 0)
        emi = int(groups[5])
        es = int(groups[6])
        ef = _frac_to_sec(groups[7])
        settings = groups[8] if len(groups) > 8 else ''
        start = sh * 3600 + smi * 60 + ss + sf
        end = eh * 3600 + emi * 60 + es + ef
        if end <= start:
            end = start + 1.5
        payload = '\n'.join(lines[ts_idx + 1:])
        default_align = _vtt_align_from_settings(settings) if is_vtt else 'bottom'
        formatted = format_markup_text(payload, default_align=default_align)
        if not formatted:
            continue
        plain, safe_html, align = formatted
        cues.append({
            'start': round(start, 3),
            'end': round(end, 3),
            'text': plain,
            'html': safe_html,
            'align': align,
        })
    cues.sort(key=lambda c: (c['start'], c['end']))
    return cues


def parse_subtitle_bytes(
    raw_bytes: bytes,
    fmt_hint: str = '',
    language: str = 'und',
) -> tuple[list[dict], str]:
    """Decode and parse raw `.srt` / `.vtt` / `.ass` / `.ssa` bytes.

    Returns `(cues, encoding_name)`. Each cue has `{start, end, text, html, align}`.
    """
    text, encoding = decode_subtitle_bytes(raw_bytes, language=language)
    hint = str(fmt_hint or '').strip().lower().lstrip('.')
    stripped = text.lstrip()
    if hint in ('ass', 'ssa') or ('[events]' in text.lower() and 'dialogue:' in text.lower()):
        return _parse_ass_document(text), encoding
    if hint in ('vtt', 'webvtt') or stripped.startswith('WEBVTT'):
        return _parse_srt_or_vtt_document(text, is_vtt=True), encoding
    return _parse_srt_or_vtt_document(text, is_vtt=False), encoding


def _format_vtt_timestamp(seconds: float) -> str:
    total_ms = max(0, int(round(seconds * 1000)))
    ms = total_ms % 1000
    total_s = total_ms // 1000
    s = total_s % 60
    m = (total_s // 60) % 60
    h = total_s // 3600
    return f'{h:02d}:{m:02d}:{s:02d}.{ms:03d}'


def cues_to_vtt(cues: list[dict]) -> str:
    """Serialize structured cues into clean UTF-8 WebVTT."""
    parts = ['WEBVTT']
    for cue in sorted(cues, key=lambda c: (c.get('start', 0.0), c.get('end', 0.0), c.get('id', 0))):
        start = _format_vtt_timestamp(float(cue.get('start', 0.0)))
        end = _format_vtt_timestamp(float(cue.get('end', 0.0)))
        align = cue.get('align', 'bottom')
        settings = ' line:10%' if align == 'top' else (' line:50%' if align == 'middle' else '')
        body = str(cue.get('html') or '').replace('<br>', '\n')
        if not body:
            body = str(cue.get('text') or '')
        body = re.sub(r'\n{2,}', '\n', body).replace('--&gt;', '->').replace('-->', '->').strip()
        if not body:
            continue
        parts.append(f'{start} --> {end}{settings}\n{body}')
    return '\n\n'.join(parts) + '\n'


# ---------------------------------------------------------------------------
# Pure-Python Incremental Matroska EBML Parser (for live `subs.mks` & pipes)
# ---------------------------------------------------------------------------

_EBML_ID_EBML = 0x1A45DFA3
_EBML_ID_SEGMENT = 0x18538067
_EBML_ID_INFO = 0x1549A966
_EBML_ID_TIMESTAMP_SCALE = 0x2AD7B1
_EBML_ID_TRACKS = 0x1654AE6B
_EBML_ID_TRACK_ENTRY = 0xAE
_EBML_ID_TRACK_NUMBER = 0xD7
_EBML_ID_TRACK_TYPE = 0x83
_EBML_ID_CODEC_ID = 0x86
_EBML_ID_CODEC_PRIVATE = 0x63A2
_EBML_ID_DEFAULT_DURATION = 0x23E383
_EBML_ID_CONTENT_ENCODINGS = 0x6D80
_EBML_ID_CONTENT_ENCODING = 0x6240
_EBML_ID_CONTENT_COMPRESSION = 0x5034
_EBML_ID_CONTENT_COMP_ALGO = 0x4254
_EBML_ID_CONTENT_COMP_SETTINGS = 0x4255
_EBML_ID_CLUSTER = 0x1F43B675
_EBML_ID_CLUSTER_TIMESTAMP = 0xE7
_EBML_ID_SIMPLE_BLOCK = 0xA3
_EBML_ID_BLOCK_GROUP = 0xA0
_EBML_ID_BLOCK = 0xA1
_EBML_ID_BLOCK_DURATION = 0x9B
_EBML_ID_TRACK_LANGUAGE = 0x22B59C
_EBML_ID_TRACK_LANGUAGE_BCP47 = 0x22B59D
_EBML_ID_TRACK_NAME = 0x536E
_EBML_ID_SEEK_HEAD = 0x114D9B74
_EBML_ID_CUES = 0x1C53BB6B
_EBML_ID_TAGS = 0x1254C367
_EBML_ID_CHAPTERS = 0x1043A770
_EBML_ID_ATTACHMENTS = 0x1941A469
_EBML_ID_VOID = 0xEC
_EBML_ID_CRC32 = 0xBF
_EBML_ID_CLUSTER_SILENT_TRACKS = 0x5854
_EBML_ID_CLUSTER_POSITION = 0xA7
_EBML_ID_CLUSTER_PREV_SIZE = 0xAB

_EBML_MAGIC = b'\x1a\x45\xdf\xa3'
_CLUSTER_MAGIC = b'\x1f\x43\xb6\x75'

# Master container elements we descend into incrementally without buffering the whole container
_STREAM_CONTAINERS = frozenset({_EBML_ID_SEGMENT, _EBML_ID_CLUSTER})

# Top-level / metadata elements skipped in O(1) without buffering in RawMkvStreamTap
_RAW_SKIP_ELEMENTS = frozenset({
    _EBML_ID_EBML,
    _EBML_ID_SEEK_HEAD,
    _EBML_ID_CUES,
    _EBML_ID_TAGS,
    _EBML_ID_CHAPTERS,
    _EBML_ID_ATTACHMENTS,
    _EBML_ID_VOID,
    _EBML_ID_CRC32,
})

# Valid first child element IDs inside a Matroska Cluster (used to validate mid-stream resyncs)
_CLUSTER_CHILD_IDS = frozenset({
    _EBML_ID_CLUSTER_TIMESTAMP,
    _EBML_ID_CLUSTER_SILENT_TRACKS,
    _EBML_ID_CLUSTER_POSITION,
    _EBML_ID_CLUSTER_PREV_SIZE,
    _EBML_ID_SIMPLE_BLOCK,
    _EBML_ID_BLOCK_GROUP,
    _EBML_ID_CRC32,
    _EBML_ID_VOID,
})

_TOP_LEVEL_RESYNC_SKIP_IDS = frozenset({
    _EBML_ID_SEEK_HEAD,
    _EBML_ID_CUES,
    _EBML_ID_TAGS,
    _EBML_ID_CHAPTERS,
    _EBML_ID_ATTACHMENTS,
})


def _read_ebml_id(buf: memoryview | bytes | bytearray, pos: int) -> tuple[int, int] | None:
    """Read a 1..4 byte EBML element ID. Returns `(id, next_pos)` or `None` if truncated/invalid."""
    n = len(buf)
    if pos >= n:
        return None
    first = buf[pos]
    if first == 0:
        return None
    length = 1
    mask = 0x80
    while (first & mask) == 0:
        length += 1
        mask >>= 1
        if length > 4:
            return None
    if pos + length > n:
        return None
    val = 0
    for i in range(length):
        val = (val << 8) | buf[pos + i]
    return val, pos + length


def _read_ebml_vint(buf: memoryview | bytes | bytearray, pos: int) -> tuple[int, int, bool] | None:
    """Read an EBML VINT size/value. Returns `(value, next_pos, is_unknown_size)` or `None` if truncated/invalid."""
    n = len(buf)
    if pos >= n:
        return None
    first = buf[pos]
    if first == 0:
        return None
    length = 1
    mask = 0x80
    while (first & mask) == 0:
        length += 1
        mask >>= 1
        if length > 8:
            return None
    if pos + length > n:
        return None
    val = first & (mask - 1)
    for i in range(1, length):
        val = (val << 8) | buf[pos + i]
    unknown_sentinel = (1 << (7 * length)) - 1
    return val, pos + length, (val == unknown_sentinel)


def _read_ebml_signed_vint(buf: bytes | bytearray, pos: int) -> tuple[int, int] | None:
    """Read a Matroska signed VINT (used in EBML lacing deltas)."""
    res = _read_ebml_vint(buf, pos)
    if res is None:
        return None
    val, next_pos, _ = res
    length = next_pos - pos
    bias = (1 << (7 * length - 1)) - 1
    return val - bias, next_pos


def _unpack_laced_frames(body: bytes, lacing: int) -> list[bytes]:
    """Unpack Matroska laced block frames (0=none, 1=Xiph, 2=fixed, 3=EBML)."""
    if lacing == 0 or not body:
        return [body] if body else []
    num_frames = body[0] + 1
    pos = 1
    n = len(body)
    if num_frames <= 1:
        return [body[pos:]] if pos < n else []
    if lacing == 2:
        # Fixed-size lacing
        rem = n - pos
        if rem <= 0 or rem % num_frames != 0:
            return [body[pos:]] if pos < n else []
        frame_sz = rem // num_frames
        return [body[pos + i * frame_sz:pos + (i + 1) * frame_sz] for i in range(num_frames)]
    if lacing == 1:
        # Xiph lacing
        sizes: list[int] = []
        for _ in range(num_frames - 1):
            sz = 0
            while pos < n:
                b = body[pos]
                pos += 1
                sz += b
                if b < 255:
                    break
            sizes.append(sz)
        frames: list[bytes] = []
        for sz in sizes:
            if pos + sz > n:
                return frames or [body[1:]]
            frames.append(body[pos:pos + sz])
            pos += sz
        if pos <= n:
            frames.append(body[pos:])
        return frames
    if lacing == 3:
        # EBML lacing
        first = _read_ebml_vint(body, pos)
        if first is None:
            return [body[1:]]
        cur_sz, pos, _ = first
        sizes = [cur_sz]
        for _ in range(num_frames - 2):
            delta_res = _read_ebml_signed_vint(body, pos)
            if delta_res is None:
                return [body[1:]]
            delta, pos = delta_res
            cur_sz += delta
            if cur_sz < 0:
                return [body[1:]]
            sizes.append(cur_sz)
        frames = []
        for sz in sizes:
            if pos + sz > n:
                return frames or [body[1:]]
            frames.append(body[pos:pos + sz])
            pos += sz
        if pos <= n:
            frames.append(body[pos:])
        return frames
    return [body]


def _decode_uint(data: bytes) -> int:
    return int.from_bytes(data, 'big', signed=False) if data else 0


def _iter_children(buf: bytes) -> list[tuple[int, bytes]]:
    out: list[tuple[int, bytes]] = []
    pos = 0
    n = len(buf)
    while pos < n:
        id_res = _read_ebml_id(buf, pos)
        if id_res is None:
            break
        eid, p1 = id_res
        sz_res = _read_ebml_vint(buf, p1)
        if sz_res is None:
            break
        size, p2, unknown = sz_res
        if unknown or p2 + size > n:
            break
        out.append((eid, buf[p2:p2 + size]))
        pos = p2 + size
    return out


@dataclass
class _MksTrackInfo:
    track_number: int
    codec_id: str = 'S_TEXT/UTF8'
    default_duration_ns: int = 0
    zlib_compressed: bool = False
    header_strip_bytes: bytes = b''
    ass_styles: dict[str, dict] = field(default_factory=dict)
    play_res_y: float = 0.0


@dataclass
class MksPacket:
    track_number: int
    start: float
    end: float
    payload: bytes
    codec_id: str
    ass_styles: dict[str, dict]
    play_res_y: float
    has_duration: bool = True


class IncrementalMksReader:
    """Streaming, non-blocking Matroska EBML reader for live FFmpeg subtitle output.

    Feed arbitrary byte chunks (from a growing file on disk or a stdout pipe) via `feed(chunk)`.
    Incomplete trailing EBML elements are retained in an internal buffer until more bytes arrive.
    Handles 32+ subtitle tracks, zlib compression, header stripping, lacing, non-contiguous
    Cluster timestamps, TimecodeScale scaling, SimpleBlock, and BlockGroup framing.
    """

    def __init__(self) -> None:
        self._buf = bytearray()
        self.timestamp_scale_ns: int = 1_000_000  # 1 ms default
        self.tracks: dict[int, _MksTrackInfo] = {}
        self._cluster_ts: int = 0

    def feed(self, chunk: bytes) -> list[MksPacket]:
        if chunk:
            self._buf.extend(chunk)
        packets: list[MksPacket] = []
        buf = self._buf
        pos = 0
        n = len(buf)

        while pos < n:
            first = buf[pos]
            # Invalid EBML ID leading byte (0x00 or 5+ leading zeros): resync past stray padding/garbage
            if first == 0 or (first & 0xF0) == 0:
                pos += 1
                continue
            id_res = _read_ebml_id(buf, pos)
            if id_res is None:
                # Truncated multi-byte ID at end of chunk
                break
            eid, p1 = id_res
            if p1 < n and buf[p1] == 0:
                # Invalid zero VINT size byte: advance to resync
                pos += 1
                continue
            sz_res = _read_ebml_vint(buf, p1)
            if sz_res is None:
                # Truncated VINT size at end of chunk
                break
            size, p2, unknown = sz_res

            # Stream containers (Segment & Cluster): descend immediately without waiting for end
            if eid in _STREAM_CONTAINERS:
                if eid == _EBML_ID_CLUSTER:
                    self._cluster_ts = 0
                pos = p2
                continue

            # Unknown-size non-stream element: cannot determine end; stop safely
            if unknown:
                break

            # Wait for complete element payload if truncated at EOF
            if p2 + size > n:
                break

            payload = bytes(buf[p2:p2 + size])
            pos = p2 + size

            if eid == _EBML_ID_INFO:
                self._parse_info(payload)
            elif eid == _EBML_ID_TRACKS:
                self._parse_tracks(payload)
            elif eid == _EBML_ID_CLUSTER_TIMESTAMP:
                self._cluster_ts = _decode_uint(payload)
            elif eid == _EBML_ID_SIMPLE_BLOCK:
                packets.extend(self._parse_block(payload, block_duration=None))
            elif eid == _EBML_ID_BLOCK_GROUP:
                packets.extend(self._parse_block_group(payload))
            # All other elements (EBML header, SeekHead, Cues, Void, CRC-32, Tags, etc.) skipped

        if pos > 0:
            del self._buf[:pos]
        return packets

    def _parse_info(self, payload: bytes) -> None:
        for cid, cdata in _iter_children(payload):
            if cid == _EBML_ID_TIMESTAMP_SCALE:
                scale = _decode_uint(cdata)
                if scale > 0:
                    self.timestamp_scale_ns = scale

    def _parse_tracks(self, payload: bytes) -> None:
        for cid, cdata in _iter_children(payload):
            if cid != _EBML_ID_TRACK_ENTRY:
                continue
            track_num = 0
            codec_id = 'S_TEXT/UTF8'
            codec_private = b''
            default_dur = 0
            zlib_comp = False
            header_strip = b''
            for tid, tdata in _iter_children(cdata):
                if tid == _EBML_ID_TRACK_NUMBER:
                    track_num = _decode_uint(tdata)
                elif tid == _EBML_ID_CODEC_ID:
                    codec_id = tdata.decode('ascii', errors='replace').rstrip('\x00')
                elif tid == _EBML_ID_CODEC_PRIVATE:
                    codec_private = tdata
                elif tid == _EBML_ID_DEFAULT_DURATION:
                    default_dur = _decode_uint(tdata)
                elif tid == _EBML_ID_CONTENT_ENCODINGS:
                    for eid2, edata2 in _iter_children(tdata):
                        if eid2 == _EBML_ID_CONTENT_ENCODING:
                            for eid3, edata3 in _iter_children(edata2):
                                if eid3 == _EBML_ID_CONTENT_COMPRESSION:
                                    algo = 0  # Matroska default ContentCompAlgo = 0 (zlib)
                                    settings = b''
                                    for eid4, edata4 in _iter_children(edata3):
                                        if eid4 == _EBML_ID_CONTENT_COMP_ALGO:
                                            algo = _decode_uint(edata4)
                                        elif eid4 == _EBML_ID_CONTENT_COMP_SETTINGS:
                                            settings = edata4
                                    if algo == 0:
                                        zlib_comp = True
                                    elif algo == 3 and settings:
                                        header_strip = settings
            if track_num > 0:
                ass_styles: dict[str, dict] = {}
                play_res_y = 0.0
                if codec_private and ('ASS' in codec_id.upper() or 'SSA' in codec_id.upper()):
                    header_text, _ = decode_subtitle_bytes(codec_private)
                    ass_styles, play_res_y = _parse_ass_styles(header_text)
                self.tracks[track_num] = _MksTrackInfo(
                    track_number=track_num,
                    codec_id=codec_id,
                    default_duration_ns=default_dur,
                    zlib_compressed=zlib_comp,
                    header_strip_bytes=header_strip,
                    ass_styles=ass_styles,
                    play_res_y=play_res_y,
                )

    def _parse_block_group(self, payload: bytes) -> list[MksPacket]:
        block_data: bytes | None = None
        block_duration: int | None = None
        for cid, cdata in _iter_children(payload):
            if cid == _EBML_ID_BLOCK:
                block_data = cdata
            elif cid == _EBML_ID_BLOCK_DURATION:
                block_duration = _decode_uint(cdata)
        if block_data is None:
            return []
        return self._parse_block(block_data, block_duration=block_duration)

    def _parse_block(self, data: bytes, block_duration: int | None) -> list[MksPacket]:
        tr_res = _read_ebml_vint(data, 0)
        if tr_res is None:
            return []
        track_num, p, _ = tr_res
        if p + 3 > len(data):
            return []
        rel_ts = struct.unpack('>h', data[p:p + 2])[0]
        flags = data[p + 2]
        body = data[p + 3:]
        lacing = (flags >> 1) & 0x03
        frames = _unpack_laced_frames(body, lacing)
        if not frames:
            return []
        tinfo = self.tracks.get(track_num) or _MksTrackInfo(track_number=track_num)
        scale_sec = self.timestamp_scale_ns / 1_000_000_000.0
        start_sec = max(0.0, (self._cluster_ts + rel_ts) * scale_sec)
        has_duration = False
        if block_duration is not None and block_duration > 0:
            dur_sec = block_duration * scale_sec
            has_duration = True
        elif tinfo.default_duration_ns > 0:
            dur_sec = tinfo.default_duration_ns / 1_000_000_000.0
            has_duration = True
        else:
            dur_sec = 3.5
        end_sec = start_sec + max(0.15, min(dur_sec, 120.0))

        out: list[MksPacket] = []
        for frame in frames:
            if tinfo.header_strip_bytes:
                frame = tinfo.header_strip_bytes + frame
            if tinfo.zlib_compressed and frame:
                try:
                    frame = zlib.decompress(frame)
                except zlib.error:
                    pass
            out.append(MksPacket(
                track_number=track_num,
                start=round(start_sec, 3),
                end=round(end_sec, 3),
                payload=frame,
                codec_id=tinfo.codec_id,
                ass_styles=tinfo.ass_styles,
                play_res_y=tinfo.play_res_y,
                has_duration=has_duration,
            ))
        return out


def _is_pgs_codec_id(codec_id: str | None) -> bool:
    cid = str(codec_id or '').strip().upper()
    return cid == 'S_HDMV/PGS' or 'PGS' in cid


def _is_supported_mkv_subtitle_codec_id(codec_id: str | None) -> bool:
    """Return True if a Matroska `CodecID` is a supported text or HDMV PGS subtitle codec."""
    cid = str(codec_id or '').strip().upper()
    if not cid:
        return False
    if cid.startswith('S_TEXT/'):
        return True
    if _is_pgs_codec_id(cid):
        return True
    if cid in ('S_ASS', 'S_SSA', 'S_UTF8', 'S_WEBVTT'):
        return True
    return False


def _decode_mks_packet(pkt: MksPacket, language: str = 'und') -> tuple[dict, str] | None:
    """Convert a parsed text `MksPacket` into `(cue_dict, encoding)` or `None` if empty/drawing."""
    if not pkt.payload or _is_pgs_codec_id(pkt.codec_id):
        return None
    raw = pkt.payload.rstrip(b'\x00')
    if not raw:
        return None
    text, encoding = decode_subtitle_bytes(raw, language=language)
    codec_upper = (pkt.codec_id or '').upper()
    if 'ASS' in codec_upper or 'SSA' in codec_upper:
        # Matroska ASS block format: ReadOrder,Layer,Style,Name,MarginL,MarginR,MarginV,Effect,Text
        style_name = ''
        dialogue_text = text
        if text.lstrip().lower().startswith('dialogue:'):
            parts = text.split(':', 1)[1].lstrip().split(',', 9)
            if len(parts) >= 10:
                style_name = parts[3].strip().lower()
                dialogue_text = parts[9]
        else:
            parts = text.split(',', 8)
            if len(parts) >= 9:
                style_name = parts[2].strip().lower()
                dialogue_text = parts[8]
        formatted = format_ass_text(dialogue_text, pkt.ass_styles.get(style_name), pkt.play_res_y)
    else:
        formatted = format_markup_text(text)
    if formatted is None:
        return None
    plain, safe_html, align = formatted
    return {
        'start': pkt.start,
        'end': pkt.end,
        'text': plain,
        'html': safe_html,
        'align': align,
    }, encoding


# ---------------------------------------------------------------------------
# Zero-Copy Raw HTTP MKV Stream Tap (taps bytes flowing through proxy())
# ---------------------------------------------------------------------------

_TAP_OP_OPEN = 1
_TAP_OP_CHUNK = 2
_TAP_OP_END = 3
_TAP_OP_CLOSE = 4

_MAX_SUBTITLE_BLOCK_BYTES = 8 * 1024 * 1024
_MAX_METADATA_ELEMENT_BYTES = 16 * 1024 * 1024
_MAX_DEFERRED_RANGE_BYTES = 4 * 1024 * 1024


@dataclass
class _RawMkvConnState:
    conn_id: object
    byte_offset: int
    seeking_cluster: bool = False
    magic_checked: bool = False
    buf: bytearray = field(default_factory=bytearray)
    skip_remaining: int = 0
    bytes_consumed: int = 0
    cluster_ts: int = 0
    bg_active: bool = False
    bg_end_byte: int | None = None
    bg_block_data: bytes | None = None
    bg_block_duration: int | None = None
    covered_start: float | None = None
    covered_end: float | None = None
    max_buf_seen: int = 0


class RawMkvStreamTap:
    """Non-blocking, O(1)-skipping streaming Matroska parser tapping raw HTTP proxy bytes.

    Reads `EBML` -> `Segment` -> `Info` -> `Tracks` from `byte_offset == 0` connections,
    maps `TrackEntry` in exact 0-based order (`entry_idx = 0, 1, 2, ...`) to `stream:{idx}`,
    and extracts only supported subtitle tracks (`S_TEXT/*`, `S_ASS`, `S_SSA`, `S_HDMV/PGS`)
    while skipping video/audio frames and Cues/Tags/Attachments in O(1) without buffering.
    Handles HTTP `Range` seeks (`byte_offset > 0`) including mid-Cluster resync.
    """

    def __init__(
        self,
        store: SubtitleStore,
        item_id: str,
        subtitle_tracks: list[dict] | None = None,
        start_offset: float = 0.0,
    ) -> None:
        self._store = store
        self._item_id = str(item_id)
        self._start_offset = max(0.0, float(start_offset or 0.0))

        self._track_languages: dict[int, str] = {}
        self._pre_known_stream_ids: set[str] = set()
        for raw in subtitle_tracks or ():
            if not isinstance(raw, dict):
                continue
            idx = raw.get('index')
            if not isinstance(idx, int) or isinstance(idx, bool) or idx < 0:
                raw_id = str(raw.get('id') or '')
                if raw_id.startswith('stream:'):
                    try:
                        idx = int(raw_id.split(':', 1)[1])
                    except ValueError:
                        continue
                else:
                    continue
            lang = normalize_language(raw.get('language'), raw.get('title', ''))
            self._track_languages[idx] = lang
            codec = str(raw.get('codec') or '').strip().lower()
            if not codec or is_sidetap_supported_codec(codec):
                self._pre_known_stream_ids.add(f'stream:{idx}')

        self._state_lock = threading.Lock()
        self._active = True
        self._closed = False
        self._not_mkv = False
        self._zero_magic_bufs: dict[object, bytearray] = {}

        self._timestamp_scale_ns: int = 1_000_000
        self._tracks: dict[int, _MksTrackInfo] = {}
        self._track_map: dict[int, int] = {}
        self._tracked_stream_ids: set[str] = set()
        self._tracks_parsed: bool = False

        self._conns: dict[object, _RawMkvConnState] = {}
        self._deferred_range_events: list[tuple[int, object, object]] = []
        self._deferred_range_bytes: int = 0
        self._pgs_decoders: dict[int, PgsStreamDecoder] = {}
        self._max_buf_seen: int = 0

        self._queue: queue.SimpleQueue[tuple[int, object, object]] = queue.SimpleQueue()
        self._worker = threading.Thread(
            target=self._run_worker,
            name=f'mkv-tap-{self._item_id[:24]}',
            daemon=True,
        )
        self._worker.start()

    @property
    def is_not_mkv(self) -> bool:
        return self._not_mkv

    @property
    def active(self) -> bool:
        return self._active and not self._not_mkv

    def tracks_stream(self, track_id: str) -> bool:
        if self._not_mkv or not self._active:
            return False
        if self._tracks_parsed:
            return track_id in self._tracked_stream_ids
        return track_id in self._pre_known_stream_ids

    def open_stream(self, conn_id: object, byte_offset: int) -> None:
        if self._closed or self._not_mkv:
            return
        off = max(0, int(byte_offset or 0))
        if off == 0:
            with self._state_lock:
                if self._closed or self._not_mkv:
                    return
                self._zero_magic_bufs[conn_id] = bytearray()
        self._queue.put((_TAP_OP_OPEN, conn_id, off))

    def submit_chunk(self, conn_id: object, data: bytes) -> None:
        if self._closed or self._not_mkv or not data:
            return
        if not isinstance(data, bytes):
            data = bytes(data)
        if conn_id in self._zero_magic_bufs:
            with self._state_lock:
                if self._closed or self._not_mkv:
                    return
                mbuf = self._zero_magic_bufs.get(conn_id)
                if mbuf is not None:
                    need = 4 - len(mbuf)
                    if need > 0:
                        mbuf.extend(data[:need])
                    if len(mbuf) >= 4:
                        self._zero_magic_bufs.pop(conn_id, None)
                        if bytes(mbuf[:4]) != _EBML_MAGIC:
                            self._not_mkv = True
                            self._active = False
                            self._closed = True
                            self._queue.put((_TAP_OP_CLOSE, None, False))
                            return
        if self._closed or self._not_mkv:
            return
        self._queue.put((_TAP_OP_CHUNK, conn_id, data))

    def end_stream(self, conn_id: object) -> None:
        if self._closed:
            return
        if conn_id in self._zero_magic_bufs:
            with self._state_lock:
                self._zero_magic_bufs.pop(conn_id, None)
        if self._not_mkv:
            return
        self._queue.put((_TAP_OP_END, conn_id, None))

    def close(self, completed_eof: bool = False) -> None:
        with self._state_lock:
            already_closed = self._closed
            self._closed = True
            self._zero_magic_bufs.clear()
        if not already_closed:
            self._queue.put((_TAP_OP_CLOSE, None, bool(completed_eof)))
        if threading.current_thread() is not self._worker:
            self._worker.join(timeout=3.0)

    def _run_worker(self) -> None:
        try:
            while True:
                op, conn_id, arg = self._queue.get()
                if op == _TAP_OP_CLOSE:
                    self._handle_close(bool(arg))
                    break
                if self._not_mkv:
                    continue
                if op == _TAP_OP_OPEN:
                    self._handle_open(conn_id, int(arg))
                elif op == _TAP_OP_CHUNK:
                    self._handle_chunk(conn_id, arg)
                elif op == _TAP_OP_END:
                    self._handle_end(conn_id)
        except Exception:
            pass
        finally:
            self._active = False
            self._conns.clear()
            self._deferred_range_events.clear()
            self._deferred_range_bytes = 0

    def _handle_open(self, conn_id: object, byte_offset: int) -> None:
        if byte_offset > 0 and not self._tracks_parsed:
            self._deferred_range_events.append((_TAP_OP_OPEN, conn_id, byte_offset))
            return
        self._conns[conn_id] = _RawMkvConnState(
            conn_id=conn_id,
            byte_offset=byte_offset,
            seeking_cluster=(byte_offset > 0),
            magic_checked=(byte_offset > 0),
        )

    def _handle_chunk(self, conn_id: object, data: bytes) -> None:
        conn = self._conns.get(conn_id)
        if conn is None:
            if not self._tracks_parsed:
                if self._deferred_range_bytes + len(data) <= _MAX_DEFERRED_RANGE_BYTES:
                    self._deferred_range_events.append((_TAP_OP_CHUNK, conn_id, data))
                    self._deferred_range_bytes += len(data)
                return
            # Implicit open for chunks submitted without explicit open_stream
            conn = _RawMkvConnState(conn_id=conn_id, byte_offset=0)
            self._conns[conn_id] = conn

        packets: list[MksPacket] = []
        covered_span: tuple[float, float] | None = None
        newly_parsed_tracks = False
        if len(data) > 65536:
            mv = memoryview(data)
            for off in range(0, len(mv), 65536):
                p, cspan, npt = self._feed_conn(conn, mv[off:off + 65536])
                if p:
                    packets.extend(p)
                if cspan is not None:
                    covered_span = cspan
                if npt:
                    newly_parsed_tracks = True
                if self._not_mkv:
                    break
        else:
            packets, covered_span, newly_parsed_tracks = self._feed_conn(conn, data)
        if conn.max_buf_seen > self._max_buf_seen:
            self._max_buf_seen = conn.max_buf_seen

        if packets or (covered_span is not None and self._track_map):
            self._store.ingest_raw_mkv_packets(
                self._item_id,
                packets,
                self._track_map,
                self._track_languages,
                self._pgs_decoders,
                covered_span=covered_span,
            )

        if newly_parsed_tracks and self._deferred_range_events:
            pending = self._deferred_range_events
            self._deferred_range_events = []
            self._deferred_range_bytes = 0
            for d_op, d_cid, d_arg in pending:
                if self._not_mkv:
                    break
                if d_op == _TAP_OP_OPEN:
                    self._handle_open(d_cid, int(d_arg))
                elif d_op == _TAP_OP_CHUNK:
                    self._handle_chunk(d_cid, d_arg)
                elif d_op == _TAP_OP_END:
                    self._handle_end(d_cid)

    def _handle_end(self, conn_id: object) -> None:
        if conn_id not in self._conns:
            if not self._tracks_parsed:
                self._deferred_range_events.append((_TAP_OP_END, conn_id, None))
            return
        conn = self._conns.pop(conn_id)
        packets = self._flush_block_group(conn)
        covered_span = (
            (conn.covered_start, conn.covered_end)
            if conn.covered_start is not None and conn.covered_end is not None
            else None
        )
        if packets or (covered_span is not None and self._track_map):
            self._store.ingest_raw_mkv_packets(
                self._item_id,
                packets,
                self._track_map,
                self._track_languages,
                self._pgs_decoders,
                covered_span=covered_span,
            )

    def _handle_close(self, completed_eof: bool) -> None:
        for cid in list(self._conns.keys()):
            self._handle_end(cid)
        if completed_eof and self._start_offset <= 0.5 and self._track_map and not self._not_mkv:
            self._store._complete_raw_tap_tracks(self._item_id, set(self._track_map.values()))
        self._active = False

    def _flush_block_group(self, conn: _RawMkvConnState) -> list[MksPacket]:
        if not conn.bg_active:
            return []
        block_data = conn.bg_block_data
        block_dur = conn.bg_block_duration
        conn.bg_active = False
        conn.bg_end_byte = None
        conn.bg_block_data = None
        conn.bg_block_duration = None
        if block_data is None:
            return []
        return self._parse_block_for_conn(conn, block_data, block_dur)

    def _record_conn_ts(self, conn: _RawMkvConnState, ts_sec: float) -> tuple[float, float]:
        ts = max(0.0, float(ts_sec))
        if conn.covered_start is None:
            if conn.byte_offset == 0 and self._start_offset <= 0.5 and ts <= 2.0:
                conn.covered_start = 0.0
            else:
                conn.covered_start = ts
            conn.covered_end = ts
        else:
            if ts < conn.covered_start - 2.0:
                conn.covered_start = ts
                conn.covered_end = ts
            else:
                conn.covered_end = max(conn.covered_end if conn.covered_end is not None else ts, ts)
        return (conn.covered_start, conn.covered_end)

    def _feed_conn(
        self,
        conn: _RawMkvConnState,
        chunk: bytes,
    ) -> tuple[list[MksPacket], tuple[float, float] | None, bool]:
        packets: list[MksPacket] = []
        covered_span: tuple[float, float] | None = None
        newly_parsed_tracks = False

        mv = memoryview(chunk)
        chunk_len = len(mv)
        offset = 0

        # O(1) discard of skipped video/audio frames or Cues/Tags/Attachments without copying
        if conn.skip_remaining > 0:
            to_skip = min(conn.skip_remaining, chunk_len)
            conn.skip_remaining -= to_skip
            conn.bytes_consumed += to_skip
            offset += to_skip
            if conn.bg_active and conn.bg_end_byte is not None and conn.bytes_consumed >= conn.bg_end_byte:
                packets.extend(self._flush_block_group(conn))
            if offset >= chunk_len:
                return packets, covered_span, newly_parsed_tracks

        buf = conn.buf
        if offset == 0:
            buf.extend(chunk)
        else:
            buf.extend(mv[offset:])

        if len(buf) > conn.max_buf_seen:
            conn.max_buf_seen = len(buf)

        # Magic check for byte_offset == 0 stream
        if not conn.magic_checked:
            if len(buf) < 4:
                return packets, covered_span, newly_parsed_tracks
            conn.magic_checked = True
            if bytes(buf[:4]) != _EBML_MAGIC:
                self._not_mkv = True
                self._active = False
                buf.clear()
                return packets, covered_span, newly_parsed_tracks

        pos = 0
        n = len(buf)

        while pos < n:
            # Flush completed known-size BlockGroup before reading next element
            if conn.bg_active and conn.bg_end_byte is not None and (conn.bytes_consumed + pos) >= conn.bg_end_byte:
                packets.extend(self._flush_block_group(conn))

            # Resync mode for byte_offset > 0 HTTP Range seeks
            if conn.seeking_cluster:
                # Fast-skip clean top-level non-Cluster elements (Tags, Cues, SeekHead, Chapters, Attachments)
                if n - pos >= 4:
                    id_res = _read_ebml_id(buf, pos)
                    if id_res is not None and id_res[0] in _TOP_LEVEL_RESYNC_SKIP_IDS:
                        p1 = id_res[1]
                        if p1 >= n:
                            break
                        sz_res = _read_ebml_vint(buf, p1)
                        if sz_res is None:
                            if buf[p1] != 0:
                                break
                        else:
                            size, p2, unknown = sz_res
                            if not unknown:
                                avail = n - p2
                                if avail >= size:
                                    pos = p2 + size
                                else:
                                    pos = n
                                    conn.skip_remaining = size - avail
                                continue

                # Scan for next Cluster magic (0x1F43B675) at C-speed
                idx = buf.find(_CLUSTER_MAGIC, pos)
                if idx < 0:
                    # Retain only last 3 bytes in case 4-byte Cluster ID spans chunk boundary
                    pos = max(pos, n - 3)
                    break
                # Validate Cluster VINT size + first child ID
                p1 = idx + 4
                if p1 >= n:
                    pos = idx
                    break
                if buf[p1] == 0:
                    pos = idx + 1
                    continue
                sz_res = _read_ebml_vint(buf, p1)
                if sz_res is None:
                    pos = idx
                    break
                c_size, p2, c_unknown = sz_res
                if not c_unknown and c_size < 2:
                    pos = idx + 1
                    continue
                if p2 >= n:
                    pos = idx
                    break
                first_child_byte = buf[p2]
                if first_child_byte == 0 or (first_child_byte & 0xF0) == 0:
                    pos = idx + 1
                    continue
                cid_res = _read_ebml_id(buf, p2)
                if cid_res is None:
                    pos = idx
                    break
                child_id, _ = cid_res
                if child_id in _CLUSTER_CHILD_IDS:
                    conn.seeking_cluster = False
                    conn.cluster_ts = 0
                    pos = p2
                    continue
                pos = idx + 1
                continue

            first = buf[pos]
            if first == 0 or (first & 0xF0) == 0:
                pos += 1
                continue
            id_res = _read_ebml_id(buf, pos)
            if id_res is None:
                break
            eid, p1 = id_res
            if p1 >= n:
                break
            if buf[p1] == 0:
                pos += 1
                continue
            sz_res = _read_ebml_vint(buf, p1)
            if sz_res is None:
                break
            size, p2, unknown = sz_res

            # Streaming containers: descend without buffering
            if eid == _EBML_ID_SEGMENT:
                if conn.bg_active:
                    packets.extend(self._flush_block_group(conn))
                pos = p2
                continue
            if eid == _EBML_ID_CLUSTER:
                if conn.bg_active:
                    packets.extend(self._flush_block_group(conn))
                conn.cluster_ts = 0
                pos = p2
                continue
            if eid == _EBML_ID_BLOCK_GROUP:
                if conn.bg_active:
                    packets.extend(self._flush_block_group(conn))
                conn.bg_active = True
                conn.bg_end_byte = None if unknown else (conn.bytes_consumed + p2 + size)
                conn.bg_block_data = None
                conn.bg_block_duration = None
                pos = p2
                continue

            # Unknown-size non-container element: stop safely
            if unknown:
                break

            # O(1) skip for known non-subtitle top-level/metadata elements
            if eid in _RAW_SKIP_ELEMENTS:
                if conn.bg_active and eid not in (_EBML_ID_VOID, _EBML_ID_CRC32):
                    packets.extend(self._flush_block_group(conn))
                avail = n - p2
                if avail >= size:
                    pos = p2 + size
                else:
                    pos = n
                    conn.skip_remaining = size - avail
                continue

            # SimpleBlock (0xA3) and Block (0xA1): inspect 1-2 byte track_vint FIRST, skip video/audio in O(1)
            if eid == _EBML_ID_SIMPLE_BLOCK or eid == _EBML_ID_BLOCK:
                if eid == _EBML_ID_SIMPLE_BLOCK and conn.bg_active:
                    packets.extend(self._flush_block_group(conn))
                if size == 0:
                    pos = p2
                    continue
                if p2 >= n:
                    break
                if buf[p2] == 0:
                    # Corrupt track VINT: skip block in O(1)
                    avail = n - p2
                    if avail >= size:
                        pos = p2 + size
                    else:
                        pos = n
                        conn.skip_remaining = size - avail
                    continue
                tr_res = _read_ebml_vint(buf, p2)
                if tr_res is None:
                    # Wait for remaining 1-2 bytes of track_vint
                    break
                track_num, _, _ = tr_res
                if track_num not in self._tracks or size > _MAX_SUBTITLE_BLOCK_BYTES:
                    # Video / audio / untracked stream: O(1) skip with ZERO payload buffering!
                    avail = n - p2
                    if avail >= size:
                        pos = p2 + size
                    else:
                        pos = n
                        conn.skip_remaining = size - avail
                    continue
                # Tracked subtitle block: wait for complete subtitle payload
                if p2 + size > n:
                    break
                payload = bytes(buf[p2:p2 + size])
                pos = p2 + size
                if eid == _EBML_ID_SIMPLE_BLOCK:
                    pkts = self._parse_block_for_conn(conn, payload, block_duration=None)
                    if pkts:
                        packets.extend(pkts)
                        for pkt in pkts:
                            covered_span = self._record_conn_ts(conn, pkt.end)
                else:
                    conn.bg_block_data = payload
                continue

            # Small metadata / cluster elements we actually parse
            if eid == _EBML_ID_INFO:
                if size > _MAX_METADATA_ELEMENT_BYTES:
                    avail = n - p2
                    if avail >= size:
                        pos = p2 + size
                    else:
                        pos = n
                        conn.skip_remaining = size - avail
                    continue
                if p2 + size > n:
                    break
                self._parse_info(bytes(buf[p2:p2 + size]))
                pos = p2 + size
                continue

            if eid == _EBML_ID_TRACKS:
                if size > _MAX_METADATA_ELEMENT_BYTES:
                    avail = n - p2
                    if avail >= size:
                        pos = p2 + size
                    else:
                        pos = n
                        conn.skip_remaining = size - avail
                    continue
                if p2 + size > n:
                    break
                self._parse_tracks(bytes(buf[p2:p2 + size]))
                newly_parsed_tracks = True
                pos = p2 + size
                continue

            if eid == _EBML_ID_CLUSTER_TIMESTAMP:
                if conn.bg_active:
                    packets.extend(self._flush_block_group(conn))
                if p2 + size > n:
                    break
                conn.cluster_ts = _decode_uint(bytes(buf[p2:p2 + size]))
                pos = p2 + size
                ts_sec = conn.cluster_ts * (self._timestamp_scale_ns / 1_000_000_000.0)
                covered_span = self._record_conn_ts(conn, ts_sec)
                continue

            if eid == _EBML_ID_BLOCK_DURATION:
                if p2 + size > n:
                    break
                conn.bg_block_duration = _decode_uint(bytes(buf[p2:p2 + size]))
                pos = p2 + size
                continue

            # Any other unneeded element (ReferenceBlock, DiscardPadding, Position, PrevSize, etc.): O(1) skip
            avail = n - p2
            if avail >= size:
                pos = p2 + size
            else:
                pos = n
                conn.skip_remaining = size - avail

        if pos > 0:
            del buf[:pos]
            conn.bytes_consumed += pos

        # Flush BlockGroup immediately if its last byte coincided with end of chunk
        if conn.bg_active and conn.bg_end_byte is not None and conn.bytes_consumed >= conn.bg_end_byte:
            flushed = self._flush_block_group(conn)
            if flushed:
                packets.extend(flushed)
                for pkt in flushed:
                    covered_span = self._record_conn_ts(conn, pkt.end)

        return packets, covered_span, newly_parsed_tracks

    def _parse_info(self, payload: bytes) -> None:
        for cid, cdata in _iter_children(payload):
            if cid == _EBML_ID_TIMESTAMP_SCALE:
                scale = _decode_uint(cdata)
                if scale > 0:
                    self._timestamp_scale_ns = scale

    def _parse_tracks(self, payload: bytes) -> None:
        entry_idx = 0
        new_tracks: dict[int, _MksTrackInfo] = {}
        new_track_map: dict[int, int] = {}

        for cid, cdata in _iter_children(payload):
            if cid != _EBML_ID_TRACK_ENTRY:
                continue
            stream_idx = entry_idx
            entry_idx += 1

            track_num = 0
            codec_id = ''
            codec_private = b''
            default_dur = 0
            zlib_comp = False
            header_strip = b''
            lang_iso = ''
            lang_bcp47 = ''
            track_name = ''

            for tid, tdata in _iter_children(cdata):
                if tid == _EBML_ID_TRACK_NUMBER:
                    track_num = _decode_uint(tdata)
                elif tid == _EBML_ID_CODEC_ID:
                    codec_id = tdata.decode('ascii', errors='replace').rstrip('\x00')
                elif tid == _EBML_ID_CODEC_PRIVATE:
                    codec_private = tdata
                elif tid == _EBML_ID_DEFAULT_DURATION:
                    default_dur = _decode_uint(tdata)
                elif tid == _EBML_ID_TRACK_LANGUAGE:
                    lang_iso = tdata.decode('ascii', errors='replace').rstrip('\x00')
                elif tid == _EBML_ID_TRACK_LANGUAGE_BCP47:
                    lang_bcp47 = tdata.decode('ascii', errors='replace').rstrip('\x00')
                elif tid == _EBML_ID_TRACK_NAME:
                    track_name = tdata.decode('utf-8', errors='replace').rstrip('\x00')
                elif tid == _EBML_ID_CONTENT_ENCODINGS:
                    for eid2, edata2 in _iter_children(tdata):
                        if eid2 == _EBML_ID_CONTENT_ENCODING:
                            for eid3, edata3 in _iter_children(edata2):
                                if eid3 == _EBML_ID_CONTENT_COMPRESSION:
                                    algo = 0  # Matroska default ContentCompAlgo = 0 (zlib)
                                    settings = b''
                                    for eid4, edata4 in _iter_children(edata3):
                                        if eid4 == _EBML_ID_CONTENT_COMP_ALGO:
                                            algo = _decode_uint(edata4)
                                        elif eid4 == _EBML_ID_CONTENT_COMP_SETTINGS:
                                            settings = edata4
                                    if algo == 0:
                                        zlib_comp = True
                                    elif algo == 3 and settings:
                                        header_strip = settings

            if track_num <= 0 or not _is_supported_mkv_subtitle_codec_id(codec_id):
                continue

            ass_styles: dict[str, dict] = {}
            play_res_y = 0.0
            if codec_private and ('ASS' in codec_id.upper() or 'SSA' in codec_id.upper()):
                header_text, _ = decode_subtitle_bytes(codec_private)
                ass_styles, play_res_y = _parse_ass_styles(header_text)

            new_tracks[track_num] = _MksTrackInfo(
                track_number=track_num,
                codec_id=codec_id,
                default_duration_ns=default_dur,
                zlib_compressed=zlib_comp,
                header_strip_bytes=header_strip,
                ass_styles=ass_styles,
                play_res_y=play_res_y,
            )
            new_track_map[track_num] = stream_idx
            existing_lang = self._track_languages.get(stream_idx, 'und')
            if not existing_lang or existing_lang == 'und':
                inferred = normalize_language(lang_bcp47 or lang_iso, track_name)
                if inferred != 'und':
                    self._track_languages[stream_idx] = inferred
                else:
                    self._track_languages.setdefault(stream_idx, 'und')

        self._tracks = new_tracks
        self._track_map = new_track_map
        self._tracked_stream_ids = {f'stream:{idx}' for idx in new_track_map.values()}
        self._tracks_parsed = True
        if new_track_map:
            self._store._mark_raw_tap_tracks_streaming(self._item_id, set(new_track_map.values()))

    def _parse_block_for_conn(
        self,
        conn: _RawMkvConnState,
        data: bytes,
        block_duration: int | None,
    ) -> list[MksPacket]:
        tr_res = _read_ebml_vint(data, 0)
        if tr_res is None:
            return []
        track_num, p, _ = tr_res
        tinfo = self._tracks.get(track_num)
        if tinfo is None or p + 3 > len(data):
            return []
        rel_ts = struct.unpack('>h', data[p:p + 2])[0]
        flags = data[p + 2]
        body = data[p + 3:]
        lacing = (flags >> 1) & 0x03
        frames = _unpack_laced_frames(body, lacing)
        if not frames:
            return []
        scale_sec = self._timestamp_scale_ns / 1_000_000_000.0
        start_sec = max(0.0, (conn.cluster_ts + rel_ts) * scale_sec)
        has_duration = False
        if block_duration is not None and block_duration > 0:
            dur_sec = block_duration * scale_sec
            has_duration = True
        elif tinfo.default_duration_ns > 0:
            dur_sec = tinfo.default_duration_ns / 1_000_000_000.0
            has_duration = True
        else:
            dur_sec = 3.5
        end_sec = start_sec + max(0.15, min(dur_sec, 120.0))

        out: list[MksPacket] = []
        for frame in frames:
            if tinfo.header_strip_bytes:
                frame = tinfo.header_strip_bytes + frame
            if tinfo.zlib_compressed and frame:
                try:
                    frame = zlib.decompress(frame)
                except zlib.error:
                    pass
            out.append(MksPacket(
                track_number=track_num,
                start=round(start_sec, 3),
                end=round(end_sec, 3),
                payload=frame,
                codec_id=tinfo.codec_id,
                ass_styles=tinfo.ass_styles,
                play_res_y=tinfo.play_res_y,
                has_duration=has_duration,
            ))
        return out


# ---------------------------------------------------------------------------
# Pure-Python Blu-ray HDMV PGS Decoder & Minimal RGBA PNG Encoder
# ---------------------------------------------------------------------------

_PGS_SEG_PDS = 0x14  # Palette Definition Segment
_PGS_SEG_ODS = 0x15  # Object Definition Segment
_PGS_SEG_PCS = 0x16  # Presentation Composition Segment
_PGS_SEG_WDS = 0x17  # Window Definition Segment
_PGS_SEG_END = 0x80  # End of Display Set Segment
_PGS_KNOWN_TYPES = frozenset({_PGS_SEG_PDS, _PGS_SEG_ODS, _PGS_SEG_PCS, _PGS_SEG_WDS, _PGS_SEG_END})

PGS_FALLBACK_DURATION = 6.0  # Safe fallback cue duration while streaming until clear PCS arrives
_PNG_SIG = b'\x89PNG\r\n\x1a\n'
_TRANSPARENT_PIXEL = b'\x00\x00\x00\x00'


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack('>I', len(data)) + chunk_type + data + struct.pack('>I', crc)


def encode_rgba_png(width: int, height: int, rgba: bytes | bytearray | memoryview) -> bytes:
    """Encode an 8-bit RGBA pixel buffer (`width * height * 4` bytes) into a minimal valid PNG."""
    if width <= 0 or height <= 0:
        raise ValueError('PNG dimensions must be positive.')
    row_stride = width * 4
    expected = row_stride * height
    if len(rgba) != expected:
        raise ValueError(f'RGBA buffer size mismatch: expected {expected}, got {len(rgba)}.')
    mv = memoryview(rgba)
    raw_scanlines = bytearray((row_stride + 1) * height)
    dst_stride = row_stride + 1
    for row in range(height):
        src_off = row * row_stride
        dst_off = row * dst_stride
        raw_scanlines[dst_off] = 0  # Filter type 0 (None)
        raw_scanlines[dst_off + 1:dst_off + dst_stride] = mv[src_off:src_off + row_stride]
    ihdr = struct.pack('>IIBBBBB', width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(raw_scanlines, level=6)
    return _PNG_SIG + _png_chunk(b'IHDR', ihdr) + _png_chunk(b'IDAT', idat) + _png_chunk(b'IEND', b'')


def _pgs_ycrcb_to_rgba(y: int, cr: int, cb: int, alpha: int, bt709: bool = True) -> bytes:
    """Convert Blu-ray PGS limited-range YCrCb + Alpha to 4-byte RGBA."""
    if alpha == 0:
        return _TRANSPARENT_PIXEL
    yf = (y - 16) * (255.0 / 219.0)
    crf = cr - 128.0
    cbf = cb - 128.0
    if bt709:
        r = yf + 1.79274107 * crf
        g = yf - 0.21324861 * cbf - 0.53290933 * crf
        b = yf + 2.11240179 * cbf
    else:
        # BT.601 for SD (<= 576p)
        r = yf + 1.59602678 * crf
        g = yf - 0.39176229 * cbf - 0.81296765 * crf
        b = yf + 2.01723214 * cbf
    ri = 0 if r < 0.0 else (255 if r > 255.0 else int(r + 0.5))
    gi = 0 if g < 0.0 else (255 if g > 255.0 else int(g + 0.5))
    bi = 0 if b < 0.0 else (255 if b > 255.0 else int(b + 0.5))
    return bytes((ri, gi, bi, alpha))


def _decode_pgs_rle_rgba(
    rle: bytes | bytearray,
    width: int,
    height: int,
    palette: list[bytes],
) -> bytearray:
    """Decode Blu-ray PGS RLE bitmap bytes directly into a `width * height * 4` RGBA bytearray."""
    total_bytes = width * height * 4
    out = bytearray(total_bytes)
    if width <= 0 or height <= 0 or not rle:
        return out
    n = len(rle)
    pos = 0
    y = 0
    x = 0
    row_stride = width * 4
    pal0 = palette[0]
    pal0_transparent = (pal0 == _TRANSPARENT_PIXEL)

    while pos < n and y < height:
        b = rle[pos]
        pos += 1
        if b != 0:
            if x < width:
                off = y * row_stride + x * 4
                out[off:off + 4] = palette[b]
                x += 1
            continue
        if pos >= n:
            break
        b2 = rle[pos]
        pos += 1
        if b2 == 0:
            # End of line
            if not pal0_transparent and x < width:
                rem = width - x
                off = y * row_stride + x * 4
                out[off:off + rem * 4] = pal0 * rem
            y += 1
            x = 0
            continue
        flag = b2 & 0xC0
        if flag == 0x00:
            run_len = b2 & 0x3F
            color = 0
        elif flag == 0x40:
            if pos >= n:
                break
            run_len = ((b2 & 0x3F) << 8) | rle[pos]
            pos += 1
            color = 0
        elif flag == 0x80:
            if pos >= n:
                break
            run_len = b2 & 0x3F
            color = rle[pos]
            pos += 1
        else:  # 0xC0
            if pos + 1 >= n:
                break
            run_len = ((b2 & 0x3F) << 8) | rle[pos]
            color = rle[pos + 1]
            pos += 2

        if run_len <= 0 or x >= width:
            continue
        draw = min(run_len, width - x)
        if color != 0 or not pal0_transparent:
            off = y * row_stride + x * 4
            out[off:off + draw * 4] = palette[color] * draw
        x += draw

    if not pal0_transparent:
        if y < height and x < width:
            rem = width - x
            off = y * row_stride + x * 4
            out[off:off + rem * 4] = pal0 * rem
            y += 1
        if y < height:
            full_row = pal0 * width
            while y < height:
                off = y * row_stride
                out[off:off + row_stride] = full_row
                y += 1
    return out


def iter_pgs_segments(
    data: bytes | bytearray,
    default_pts: float | None = None,
) -> list[tuple[float | None, int, bytes]]:
    """Parse PGS segments from either raw `.sup` bytes (`PG` 10-byte prefix) or Matroska `S_HDMV/PGS` blocks.

    Returns a list of `(pts_seconds_or_none, segment_type, segment_payload)`.
    """
    if not data:
        return []
    raw = bytes(data)
    n = len(raw)
    segments: list[tuple[float | None, int, bytes]] = []

    # Detect raw Blu-ray .sup framing: b'PG' + PTS(4B) + DTS(4B) + type(1B) + size(2B)
    is_sup = False
    if n >= 13 and raw[0:2] == b'PG' and raw[10] in _PGS_KNOWN_TYPES:
        first_len = struct.unpack('>H', raw[11:13])[0]
        if 13 + first_len == n or (13 + first_len + 2 <= n and raw[13 + first_len:13 + first_len + 2] == b'PG'):
            is_sup = True

    pos = 0
    if is_sup:
        while pos + 13 <= n and raw[pos:pos + 2] == b'PG':
            pts90, _dts90, seg_type, seg_len = struct.unpack('>IIBH', raw[pos + 2:pos + 13])
            end = pos + 13 + seg_len
            if end > n:
                break
            segments.append((round(pts90 / 90000.0, 3), seg_type, raw[pos + 13:end]))
            pos = end
    else:
        while pos + 3 <= n:
            seg_type = raw[pos]
            seg_len = struct.unpack('>H', raw[pos + 1:pos + 3])[0]
            end = pos + 3 + seg_len
            if end > n:
                break
            segments.append((default_pts, seg_type, raw[pos + 3:end]))
            pos = end
    return segments


@dataclass
class _PgsCompObj:
    object_id: int
    window_id: int
    x: int
    y: int
    crop: tuple[int, int, int, int] | None = None


@dataclass
class _PgsComposition:
    pts: float
    screen_width: int
    screen_height: int
    composition_number: int
    composition_state: int
    palette_update: bool
    palette_id: int
    objects: list[_PgsCompObj] = field(default_factory=list)


@dataclass
class _PgsObject:
    width: int
    height: int
    expected_rle_len: int
    rle: bytearray = field(default_factory=bytearray)
    complete: bool = False


@dataclass
class PgsDecodedCue:
    pts: float
    x: int
    y: int
    width: int
    height: int
    screen_width: int
    screen_height: int
    align: str
    png_bytes: bytes
    digest: str


@dataclass
class PgsClearEvent:
    pts: float


class PgsStreamDecoder:
    """Stateful pure-Python Blu-ray PGS display-set decoder.

    Supports both raw `.sup` byte streams and Matroska `S_HDMV/PGS` packet blocks
    (concatenated segments in one block OR split across consecutive blocks until `END 0x80`),
    multi-fragment ODS assembly, cropping, window clipping, BT.709/BT.601 YCrCb->RGBA
    palette conversion, transparent-margin trimming, and minimal RGBA PNG encoding.
    """

    def __init__(self) -> None:
        self._palettes: dict[int, list[bytes]] = {}
        self._objects: dict[int, _PgsObject] = {}
        self._windows: dict[int, tuple[int, int, int, int]] = {}
        self._pending_pcs: _PgsComposition | None = None
        self._pds_seen_in_ds: set[int] = set()
        self._screen_width: int = 1920
        self._screen_height: int = 1080

    def reset(self) -> None:
        self._palettes.clear()
        self._objects.clear()
        self._windows.clear()
        self._pending_pcs = None
        self._pds_seen_in_ds.clear()

    def feed_packet(
        self,
        payload: bytes | bytearray,
        pts: float | None = None,
    ) -> list[PgsDecodedCue | PgsClearEvent]:
        """Feed one Matroska `S_HDMV/PGS` block or raw `.sup` chunk and return decoded events."""
        events: list[PgsDecodedCue | PgsClearEvent] = []
        for seg_pts, seg_type, seg_data in iter_pgs_segments(payload, default_pts=pts):
            eff_pts = seg_pts if seg_pts is not None else (pts if pts is not None else 0.0)
            ev = self._handle_segment(eff_pts, seg_type, seg_data)
            if ev is not None:
                events.append(ev)
        return events

    def feed_sup(self, raw_sup: bytes | bytearray) -> list[PgsDecodedCue | PgsClearEvent]:
        """Decode a complete raw `.sup` file buffer into PGS cues and clear events."""
        return self.feed_packet(raw_sup, pts=None)

    def _handle_segment(
        self,
        pts: float,
        seg_type: int,
        data: bytes,
    ) -> PgsDecodedCue | PgsClearEvent | None:
        if seg_type == _PGS_SEG_PCS:
            flushed = self._finalize_pending() if self._pending_pcs is not None else None
            self._parse_pcs(pts, data)
            return flushed
        if seg_type == _PGS_SEG_WDS:
            self._parse_wds(data)
            return None
        if seg_type == _PGS_SEG_PDS:
            self._parse_pds(data)
            return None
        if seg_type == _PGS_SEG_ODS:
            self._parse_ods(data)
            return None
        if seg_type == _PGS_SEG_END:
            return self._finalize_pending()
        return None

    def _parse_pcs(self, pts: float, data: bytes) -> None:
        if len(data) < 11:
            return
        vid_w, vid_h, _fps, comp_num, comp_state, pal_upd, pal_id, num_objs = struct.unpack(
            '>HHBHBBBB', data[:11]
        )
        if vid_w > 0 and vid_h > 0:
            self._screen_width = vid_w
            self._screen_height = vid_h
        # Epoch start (0x80) resets epoch state cleanly per Blu-ray spec
        if comp_state == 0x80:
            self._palettes.clear()
            self._objects.clear()
            self._windows.clear()
        self._pds_seen_in_ds.clear()

        objs: list[_PgsCompObj] = []
        p = 11
        n = len(data)
        for _ in range(num_objs):
            if p + 8 > n:
                break
            obj_id, win_id, cropped_flag, obj_x, obj_y = struct.unpack('>HBBHH', data[p:p + 8])
            p += 8
            crop: tuple[int, int, int, int] | None = None
            if cropped_flag & 0x40:
                if p + 8 > n:
                    break
                crop = struct.unpack('>HHHH', data[p:p + 8])
                p += 8
            objs.append(_PgsCompObj(
                object_id=obj_id,
                window_id=win_id,
                x=obj_x,
                y=obj_y,
                crop=crop,
            ))

        self._pending_pcs = _PgsComposition(
            pts=round(max(0.0, float(pts)), 3),
            screen_width=max(1, self._screen_width),
            screen_height=max(1, self._screen_height),
            composition_number=comp_num,
            composition_state=comp_state,
            palette_update=bool(pal_upd & 0x80),
            palette_id=pal_id,
            objects=objs,
        )

    def _parse_wds(self, data: bytes) -> None:
        if not data:
            return
        num_windows = data[0]
        p = 1
        n = len(data)
        for _ in range(num_windows):
            if p + 9 > n:
                break
            win_id, wx, wy, ww, wh = struct.unpack('>BHHHH', data[p:p + 9])
            p += 9
            self._windows[win_id] = (wx, wy, ww, wh)

    def _parse_pds(self, data: bytes) -> None:
        if len(data) < 2:
            return
        pal_id = data[0]
        is_pal_update = bool(self._pending_pcs and self._pending_pcs.palette_update)
        if pal_id not in self._palettes or (not is_pal_update and pal_id not in self._pds_seen_in_ds):
            self._palettes[pal_id] = [_TRANSPARENT_PIXEL] * 256
        self._pds_seen_in_ds.add(pal_id)
        pal = self._palettes[pal_id]
        bt709 = self._screen_height > 576
        p = 2
        n = len(data)
        while p + 5 <= n:
            entry_id = data[p]
            y_val = data[p + 1]
            cr_val = data[p + 2]
            cb_val = data[p + 3]
            alpha = data[p + 4]
            pal[entry_id] = _pgs_ycrcb_to_rgba(y_val, cr_val, cb_val, alpha, bt709=bt709)
            p += 5

    def _parse_ods(self, data: bytes) -> None:
        if len(data) < 4:
            return
        obj_id, _obj_ver, seq_flag = struct.unpack('>HBB', data[:4])
        is_first = bool(seq_flag & 0x80)
        is_last = bool(seq_flag & 0x40)
        if is_first:
            if len(data) < 11:
                return
            data_len = int.from_bytes(data[4:7], 'big')
            width, height = struct.unpack('>HH', data[7:11])
            if width == 0 or height == 0 or width > 4096 or height > 4096:
                return
            rle = bytearray(data[11:])
            self._objects[obj_id] = _PgsObject(
                width=width,
                height=height,
                expected_rle_len=max(0, data_len - 4),
                rle=rle,
                complete=is_last,
            )
        else:
            existing = self._objects.get(obj_id)
            if existing is None:
                return
            # Cap RLE accumulation to avoid runaway memory on malformed streams
            if len(existing.rle) < 8 * 1024 * 1024:
                existing.rle.extend(data[4:])
            if is_last:
                existing.complete = True

    def _finalize_pending(self) -> PgsDecodedCue | PgsClearEvent | None:
        pcs = self._pending_pcs
        self._pending_pcs = None
        self._pds_seen_in_ds.clear()
        if pcs is None:
            return None
        if not pcs.objects:
            return PgsClearEvent(pts=pcs.pts)

        palette = self._palettes.get(pcs.palette_id)
        if palette is None:
            return None

        screen_w = pcs.screen_width
        screen_h = pcs.screen_height

        # Decode and clip each composition object
        placed: list[tuple[int, int, int, int, bytearray]] = []
        for comp in pcs.objects:
            obj = self._objects.get(comp.object_id)
            if obj is None or obj.width <= 0 or obj.height <= 0:
                continue
            rgba = _decode_pgs_rle_rgba(obj.rle, obj.width, obj.height, palette)
            src_x, src_y, src_w, src_h = 0, 0, obj.width, obj.height
            if comp.crop is not None:
                cx, cy, cw, ch = comp.crop
                src_x = min(cx, obj.width)
                src_y = min(cy, obj.height)
                src_w = min(cw, obj.width - src_x)
                src_h = min(ch, obj.height - src_y)
            dst_x, dst_y = comp.x, comp.y

            # Clip to assigned window bounds if defined
            win = self._windows.get(comp.window_id)
            if win is not None:
                wx, wy, ww, wh = win
                if ww > 0 and wh > 0:
                    clip_l = max(dst_x, wx)
                    clip_t = max(dst_y, wy)
                    clip_r = min(dst_x + src_w, wx + ww)
                    clip_b = min(dst_y + src_h, wy + wh)
                    if clip_r <= clip_l or clip_b <= clip_t:
                        continue
                    src_x += clip_l - dst_x
                    src_y += clip_t - dst_y
                    dst_x, dst_y = clip_l, clip_t
                    src_w, src_h = clip_r - clip_l, clip_b - clip_t

            # Clip to screen bounds
            clip_l = max(dst_x, 0)
            clip_t = max(dst_y, 0)
            clip_r = min(dst_x + src_w, screen_w)
            clip_b = min(dst_y + src_h, screen_h)
            if clip_r <= clip_l or clip_b <= clip_t:
                continue
            src_x += clip_l - dst_x
            src_y += clip_t - dst_y
            dst_x, dst_y = clip_l, clip_t
            src_w, src_h = clip_r - clip_l, clip_b - clip_t

            if src_x == 0 and src_y == 0 and src_w == obj.width and src_h == obj.height:
                cropped_rgba = rgba
            else:
                cropped_rgba = bytearray(src_w * src_h * 4)
                old_stride = obj.width * 4
                new_stride = src_w * 4
                for row in range(src_h):
                    so = (src_y + row) * old_stride + src_x * 4
                    do = row * new_stride
                    cropped_rgba[do:do + new_stride] = rgba[so:so + new_stride]
            placed.append((dst_x, dst_y, src_w, src_h, cropped_rgba))

        if not placed:
            return PgsClearEvent(pts=pcs.pts)

        # Compute union canvas
        if len(placed) == 1:
            union_x, union_y, union_w, union_h, canvas = placed[0]
        else:
            min_x = min(p[0] for p in placed)
            min_y = min(p[1] for p in placed)
            max_x = max(p[0] + p[2] for p in placed)
            max_y = max(p[1] + p[3] for p in placed)
            union_x, union_y = min_x, min_y
            union_w, union_h = max_x - min_x, max_y - min_y
            canvas = bytearray(union_w * union_h * 4)
            dst_stride = union_w * 4
            for idx_p, (px, py, pw, ph, pbuf) in enumerate(placed):
                src_stride = pw * 4
                ox = (px - union_x) * 4
                if idx_p == 0:
                    for row in range(ph):
                        do = (py - union_y + row) * dst_stride + ox
                        so = row * src_stride
                        canvas[do:do + src_stride] = pbuf[so:so + src_stride]
                else:
                    # Only overwrite transparent canvas pixels if objects overlap; otherwise fast row blit
                    for row in range(ph):
                        do = (py - union_y + row) * dst_stride + ox
                        so = row * src_stride
                        dst_slice = canvas[do:do + src_stride]
                        if not any(dst_slice[3::4]):
                            canvas[do:do + src_stride] = pbuf[so:so + src_stride]
                        else:
                            for col in range(0, src_stride, 4):
                                if pbuf[so + col + 3] > 0:
                                    canvas[do + col:do + col + 4] = pbuf[so + col:so + col + 4]

        # Trim fully transparent outer borders (C-speed slice + lstrip/rstrip)
        row_stride = union_w * 4
        top = -1
        bottom = 0
        min_left = union_w
        max_right = 0
        for row in range(union_h):
            ro = row * row_stride
            row_alpha = bytes(canvas[ro + 3:ro + row_stride:4])
            stripped_l = row_alpha.lstrip(b'\x00')
            if not stripped_l:
                continue
            if top < 0:
                top = row
            bottom = row + 1
            left = union_w - len(stripped_l)
            right = len(row_alpha.rstrip(b'\x00'))
            if left < min_left:
                min_left = left
            if right > max_right:
                max_right = right

        if top < 0 or max_right <= min_left:
            # All pixels are transparent (e.g., fade-out clear frame)
            return PgsClearEvent(pts=pcs.pts)

        out_x = union_x + min_left
        out_y = union_y + top
        out_w = max_right - min_left
        out_h = bottom - top

        if min_left == 0 and top == 0 and out_w == union_w and out_h == union_h:
            trimmed = canvas
        else:
            trimmed = bytearray(out_w * out_h * 4)
            new_stride = out_w * 4
            left_off = min_left * 4
            for row in range(out_h):
                so = (top + row) * row_stride + left_off
                do = row * new_stride
                trimmed[do:do + new_stride] = canvas[so:so + new_stride]

        png_bytes = encode_rgba_png(out_w, out_h, trimmed)
        digest = hashlib.sha1(png_bytes).hexdigest()[:16]
        center_y = out_y + (out_h / 2.0)
        if center_y < screen_h * 0.35:
            align = 'top'
        elif center_y < screen_h * 0.65:
            align = 'middle'
        else:
            align = 'bottom'

        return PgsDecodedCue(
            pts=pcs.pts,
            x=out_x,
            y=out_y,
            width=out_w,
            height=out_h,
            screen_width=screen_w,
            screen_height=screen_h,
            align=align,
            png_bytes=png_bytes,
            digest=digest,
        )


# ---------------------------------------------------------------------------
# Persistent Thread-Safe LRU SubtitleStore
# ---------------------------------------------------------------------------

def _merge_ranges(ranges: list[list[float]], new_start: float, new_end: float) -> list[list[float]]:
    if new_end < new_start:
        new_start, new_end = new_end, new_start
    all_r = sorted([list(r) for r in ranges] + [[round(new_start, 3), round(new_end, 3)]], key=lambda x: x[0])
    merged: list[list[float]] = []
    for s, e in all_r:
        if merged and s <= merged[-1][1] + 2.0:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return merged


@dataclass
class _TrackCache:
    cues: list[dict] = field(default_factory=list)
    seen_keys: set[tuple[int, int, str]] = field(default_factory=set)
    pgs_cue_by_key: dict[tuple[int, str], dict] = field(default_factory=dict)
    open_pgs_cue_id: int | None = None
    is_bitmap: bool = False
    version: int = 0
    next_id: int = 1
    encoding: str = 'utf-8'
    complete: bool = False
    status: str = 'empty'
    error: str = ''
    covered_ranges: list[list[float]] = field(default_factory=list)
    source_sig: tuple[int, int] | None = None
    extracting: bool = False


@dataclass
class _SessionTap:
    session_id: str
    item_id: str
    mks_path: Path
    track_map: dict[int, int]
    track_languages: dict[int, str]
    start_offset: float
    reader: IncrementalMksReader = field(default_factory=IncrementalMksReader)
    pgs_decoders: dict[int, PgsStreamDecoder] = field(default_factory=dict)
    io_lock: threading.Lock = field(default_factory=threading.Lock)
    file_offset: int = 0
    active: bool = True
    max_seen_ts: float = 0.0


@dataclass
class _ItemSubtitles:
    item_id: str
    tracks: dict[str, _TrackCache] = field(default_factory=dict)
    externals: dict[str, dict] = field(default_factory=dict)
    sessions: dict[str, _SessionTap] = field(default_factory=dict)
    raw_taps: dict[str, RawMkvStreamTap] = field(default_factory=dict)


def _serialize_cue_out(cue: dict) -> dict:
    if cue.get('bitmap'):
        return {
            'id': cue['id'],
            'start': cue['start'],
            'end': cue['end'],
            'text': '',
            'html': '',
            'align': cue.get('align', 'bottom'),
            'bitmap': True,
            'width': cue['width'],
            'height': cue['height'],
            'x': cue['x'],
            'y': cue['y'],
            'screenWidth': cue['screenWidth'],
            'screenHeight': cue['screenHeight'],
            'imageUrl': cue['imageUrl'],
        }
    return {
        'id': cue['id'],
        'start': cue['start'],
        'end': cue['end'],
        'text': cue['text'],
        'html': cue['html'],
        'align': cue['align'],
    }


class SubtitleStore:
    """Thread-safe persistent LRU cue + PGS PNG store surviving seeks, restarts, and mode switches."""

    def __init__(
        self,
        max_items: int = 16,
        max_cues_per_track: int = 25000,
        max_upload_bytes: int = 4 * 1024 * 1024,
        max_bitmaps: int = 240,
    ) -> None:
        self._max_items = max(1, int(max_items))
        self._max_cues = max(100, int(max_cues_per_track))
        self._max_upload_bytes = max(4096, int(max_upload_bytes))
        self._max_bitmaps = max(1, int(max_bitmaps))
        self._lock = threading.RLock()
        self._items: collections.OrderedDict[str, _ItemSubtitles] = collections.OrderedDict()
        self._session_to_item: dict[str, str] = {}
        self._bitmaps: collections.OrderedDict[tuple[str, str, int], bytes] = collections.OrderedDict()

    def _put_bitmap_locked(self, item_id: str, track_id: str, cue_id: int, png_bytes: bytes) -> None:
        # Caller holds self._lock
        key = (str(item_id), str(track_id), int(cue_id))
        self._bitmaps[key] = png_bytes
        self._bitmaps.move_to_end(key)
        while len(self._bitmaps) > self._max_bitmaps:
            self._bitmaps.popitem(last=False)

    def _prune_item_bitmaps_locked(self, item_id: str) -> None:
        # Caller holds self._lock
        if not self._bitmaps:
            return
        for k in [k for k in self._bitmaps.keys() if k[0] == item_id]:
            self._bitmaps.pop(k, None)

    def get_bitmap(self, item_id: str, track_id: str, cue_id: int | str) -> bytes | None:
        """Retrieve cached RGBA PNG bytes for a PGS bitmap cue (thread-safe, LRU-refreshed)."""
        raw_cid = str(cue_id or '').strip()
        if raw_cid.lower().endswith('.png'):
            raw_cid = raw_cid[:-4]
        try:
            cid = int(raw_cid)
        except (TypeError, ValueError):
            return None
        key = (str(item_id), str(track_id), cid)
        with self._lock:
            data = self._bitmaps.get(key)
            if data is not None:
                self._bitmaps.move_to_end(key)
            return data

    def _get_or_create_item(self, item_id: str) -> _ItemSubtitles:
        # Caller holds self._lock
        item = self._items.get(item_id)
        if item is not None:
            self._items.move_to_end(item_id)
            return item
        item = _ItemSubtitles(item_id=item_id)
        self._items[item_id] = item
        self._evict_if_needed()
        return item

    def _evict_if_needed(self) -> None:
        # Caller holds self._lock; never evict an item with an active playback session or raw tap
        while len(self._items) > self._max_items:
            evicted = False
            for candidate_id in list(self._items.keys()):
                candidate = self._items[candidate_id]
                if (
                    not any(s.active for s in candidate.sessions.values())
                    and not any(t.active for t in candidate.raw_taps.values())
                ):
                    self._items.pop(candidate_id, None)
                    self._prune_item_bitmaps_locked(candidate_id)
                    for sid in list(candidate.sessions.keys()):
                        self._session_to_item.pop(sid, None)
                    for rtap in candidate.raw_taps.values():
                        with rtap._state_lock:
                            if not rtap._closed:
                                rtap._closed = True
                                rtap._queue.put((_TAP_OP_CLOSE, None, False))
                    candidate.raw_taps.clear()
                    evicted = True
                    break
            if not evicted:
                break

    def _get_or_create_track(self, item: _ItemSubtitles, track_id: str) -> _TrackCache:
        # Caller holds self._lock
        tc = item.tracks.get(track_id)
        if tc is None:
            tc = _TrackCache()
            item.tracks[track_id] = tc
        return tc

    def _append_cues_locked(
        self,
        tc: _TrackCache,
        cues: list[dict],
        encoding: str | None = None,
    ) -> int:
        # Caller holds self._lock
        added = 0
        if encoding and encoding != 'utf-8':
            tc.encoding = encoding
        elif encoding and not tc.cues:
            tc.encoding = encoding

        for raw in cues:
            if len(tc.cues) >= self._max_cues:
                break
            start = round(max(0.0, float(raw['start'])), 3)
            end = round(max(start + 0.1, float(raw['end'])), 3)
            text = str(raw.get('text') or '').strip()
            if not text:
                continue
            key = (int(round(start * 1000)), int(round(end * 1000)), text)
            if key in tc.seen_keys:
                continue
            tc.seen_keys.add(key)
            tc.version += 1
            cue_obj = {
                'id': tc.next_id,
                'start': start,
                'end': end,
                'text': text,
                'html': str(raw.get('html') or html.escape(text, quote=False).replace('\n', '<br>')),
                'align': str(raw.get('align') or 'bottom'),
                '_ver': tc.version,
            }
            tc.next_id += 1
            tc.cues.append(cue_obj)
            added += 1

        if added:
            tc.cues.sort(key=lambda c: (c['start'], c['end'], c['id']))
            if tc.status in ('empty', 'extracting'):
                tc.status = 'ready' if tc.complete else 'streaming'
        return added

    def _find_open_pgs_cue_locked(self, tc: _TrackCache, before_pts: float) -> dict | None:
        # Caller holds self._lock
        if tc.open_pgs_cue_id is not None:
            for c in reversed(tc.cues):
                if c['id'] == tc.open_pgs_cue_id:
                    if not c.get('_finalized') and c['start'] < before_pts:
                        return c
                    break
        for c in reversed(tc.cues):
            if c.get('bitmap') and not c.get('_finalized') and c['start'] < before_pts:
                if before_pts - c['start'] <= 60.0:
                    return c
                break
        return None

    def _append_pgs_events_locked(
        self,
        item_id: str,
        track_id: str,
        tc: _TrackCache,
        events: list[PgsDecodedCue | PgsClearEvent],
    ) -> int:
        # Caller holds self._lock
        changed = 0
        tc.is_bitmap = True
        tc.encoding = 'pgs'

        for ev in events:
            if isinstance(ev, PgsClearEvent):
                clear_pts = round(max(0.0, float(ev.pts)), 3)
                open_cue = self._find_open_pgs_cue_locked(tc, clear_pts)
                if open_cue is not None:
                    new_end = round(max(open_cue['start'] + 0.1, clear_pts), 3)
                    if new_end != open_cue['end'] or not open_cue.get('_finalized'):
                        open_cue['end'] = new_end
                        open_cue['_finalized'] = True
                        tc.version += 1
                        open_cue['_ver'] = tc.version
                        changed += 1
                tc.open_pgs_cue_id = None
                continue

            # Visible PgsDecodedCue
            start = round(max(0.0, float(ev.pts)), 3)
            # Any previous open provisional cue ends when the replacement cue arrives
            prev_open = self._find_open_pgs_cue_locked(tc, start)
            if prev_open is not None:
                clamped_end = round(max(prev_open['start'] + 0.1, start), 3)
                if clamped_end < prev_open['end'] or not prev_open.get('_finalized'):
                    prev_open['end'] = min(prev_open['end'], clamped_end)
                    prev_open['_finalized'] = True
                    tc.version += 1
                    prev_open['_ver'] = tc.version
                    changed += 1
                tc.open_pgs_cue_id = None

            dedup_key = (
                int(round(start * 1000)),
                f'{ev.x},{ev.y},{ev.width}x{ev.height}:{ev.digest}',
            )
            existing = tc.pgs_cue_by_key.get(dedup_key)
            if existing is not None:
                # Keep PNG bytes warm in LRU on seek-back replays without duplicating cues
                self._put_bitmap_locked(item_id, track_id, existing['id'], ev.png_bytes)
                if not existing.get('_finalized'):
                    tc.open_pgs_cue_id = existing['id']
                continue

            if len(tc.cues) >= self._max_cues:
                continue

            cue_id = tc.next_id
            tc.next_id += 1
            tc.version += 1
            self._put_bitmap_locked(item_id, track_id, cue_id, ev.png_bytes)
            image_url = (
                f"/api/subtitles/{_url_quote(str(item_id), safe='')}"
                f"/bitmap/{_url_quote(str(track_id), safe='')}/{cue_id}.png"
            )
            cue_obj = {
                'id': cue_id,
                'start': start,
                'end': round(start + PGS_FALLBACK_DURATION, 3),
                'text': '',
                'html': '',
                'align': ev.align,
                'bitmap': True,
                'width': ev.width,
                'height': ev.height,
                'x': ev.x,
                'y': ev.y,
                'screenWidth': ev.screen_width,
                'screenHeight': ev.screen_height,
                'imageUrl': image_url,
                '_ver': tc.version,
                '_finalized': False,
            }
            tc.cues.append(cue_obj)
            tc.pgs_cue_by_key[dedup_key] = cue_obj
            tc.open_pgs_cue_id = cue_id
            changed += 1

        if changed:
            tc.cues.sort(key=lambda c: (c['start'], c['end'], c['id']))
            if tc.status in ('empty', 'extracting'):
                tc.status = 'ready' if tc.complete else 'streaming'
        return changed

    def register_session(
        self,
        session_id: str,
        item_id: str,
        mks_path: str | Path,
        track_map: dict[int, int],
        start_offset: float = 0.0,
        track_languages: dict[int, str] | None = None,
    ) -> None:
        """Attach an active FFmpeg `subs.mks` side-tap to `item_id`."""
        if not session_id or not item_id or not track_map:
            return
        langs = {int(k): str(v) for k, v in (track_languages or {}).items()}
        tap = _SessionTap(
            session_id=session_id,
            item_id=item_id,
            mks_path=Path(mks_path),
            track_map={int(k): int(v) for k, v in track_map.items()},
            track_languages=langs,
            start_offset=max(0.0, float(start_offset or 0.0)),
            max_seen_ts=max(0.0, float(start_offset or 0.0)),
        )
        with self._lock:
            item = self._get_or_create_item(item_id)
            item.sessions[session_id] = tap
            self._session_to_item[session_id] = item_id
            for stream_idx in tap.track_map.values():
                tc = self._get_or_create_track(item, f'stream:{stream_idx}')
                if not tc.complete and tc.status in ('empty', 'error'):
                    tc.status = 'streaming'
                    tc.error = ''

    def finish_session(self, session_id: str, completed_eof: bool = False) -> None:
        """Final-tail `subs.mks` before session cleanup; NEVER evicts cached cues."""
        if not session_id:
            return
        with self._lock:
            item_id = self._session_to_item.get(session_id)
            if not item_id:
                return
            item = self._items.get(item_id)
            if not item:
                self._session_to_item.pop(session_id, None)
                return
            tap = item.sessions.get(session_id)
            if tap is None:
                self._session_to_item.pop(session_id, None)
                return

        # Lock hierarchy: tap.io_lock (L1) -> self._lock (L2)
        with tap.io_lock:
            self._tail_tap_io_held(item, tap)
            with self._lock:
                tap.active = False
                if completed_eof and tap.start_offset <= 0.5:
                    for stream_idx in tap.track_map.values():
                        tc = item.tracks.get(f'stream:{stream_idx}')
                        if tc is not None:
                            tc.complete = True
                            tc.status = 'ready' if tc.cues else 'empty'
                item.sessions.pop(session_id, None)
                self._session_to_item.pop(session_id, None)

    def _tail_tap(self, item: _ItemSubtitles, tap: _SessionTap) -> int:
        """Read and decode newly flushed bytes from `tap.mks_path` without holding `self._lock` during I/O."""
        with tap.io_lock:
            return self._tail_tap_io_held(item, tap)

    def _tail_tap_io_held(self, item: _ItemSubtitles, tap: _SessionTap) -> int:
        # Caller holds tap.io_lock; MUST NOT hold self._lock on entry
        try:
            if not tap.mks_path.is_file():
                return 0
            size = tap.mks_path.stat().st_size
            if size <= tap.file_offset:
                return 0
            with tap.mks_path.open('rb') as handle:
                handle.seek(tap.file_offset)
                chunk = handle.read(size - tap.file_offset)
            tap.file_offset += len(chunk)
        except OSError:
            return 0

        if not chunk:
            return 0
        packets = tap.reader.feed(chunk)
        if not packets:
            return 0

        text_grouped: dict[int, list[tuple[dict, str]]] = collections.defaultdict(list)
        pgs_grouped: dict[int, list[PgsDecodedCue | PgsClearEvent]] = collections.defaultdict(list)
        max_ts = tap.max_seen_ts

        for pkt in packets:
            stream_idx = tap.track_map.get(pkt.track_number)
            if stream_idx is None:
                continue
            if _is_pgs_codec_id(pkt.codec_id):
                dec = tap.pgs_decoders.get(pkt.track_number)
                if dec is None:
                    dec = PgsStreamDecoder()
                    tap.pgs_decoders[pkt.track_number] = dec
                events = dec.feed_packet(pkt.payload, pts=pkt.start)
                if events:
                    pgs_grouped[stream_idx].extend(events)
                    for ev in events:
                        ev_end = ev.pts + PGS_FALLBACK_DURATION if isinstance(ev, PgsDecodedCue) else ev.pts
                        if ev_end > max_ts:
                            max_ts = ev_end
                if pkt.start > max_ts:
                    max_ts = pkt.start
                continue

            lang = tap.track_languages.get(stream_idx, 'und')
            decoded = _decode_mks_packet(pkt, language=lang)
            if decoded is None:
                if pkt.end > max_ts:
                    max_ts = pkt.end
                continue
            cue, enc = decoded
            text_grouped[stream_idx].append((cue, enc))
            if cue['end'] > max_ts:
                max_ts = cue['end']

        tap.max_seen_ts = max_ts
        total_added = 0
        with self._lock:
            for stream_idx, pairs in text_grouped.items():
                tc = self._get_or_create_track(item, f'stream:{stream_idx}')
                enc = next((e for _, e in pairs if e != 'utf-8'), pairs[0][1])
                cues = [c for c, _ in pairs]
                total_added += self._append_cues_locked(tc, cues, encoding=enc)
                if cues:
                    max_end = max(c['end'] for c in cues)
                    min_start = min(tap.start_offset, min(c['start'] for c in cues))
                    tc.covered_ranges = _merge_ranges(tc.covered_ranges, min_start, max(max_end, tap.max_seen_ts))
                    if not tc.complete:
                        tc.status = 'streaming'

            for stream_idx, events in pgs_grouped.items():
                track_id = f'stream:{stream_idx}'
                tc = self._get_or_create_track(item, track_id)
                total_added += self._append_pgs_events_locked(item.item_id, track_id, tc, events)
                if events:
                    ev_pts = [ev.pts for ev in events]
                    min_start = min(tap.start_offset, min(ev_pts))
                    tc.covered_ranges = _merge_ranges(tc.covered_ranges, min_start, max(max(ev_pts), tap.max_seen_ts))
                    if not tc.complete:
                        tc.status = 'streaming'

            # Advance covered_ranges for silent tracks in this sidetap too so sparse gaps are accurate
            if tap.max_seen_ts > tap.start_offset:
                for stream_idx in tap.track_map.values():
                    if stream_idx in text_grouped or stream_idx in pgs_grouped:
                        continue
                    tc = item.tracks.get(f'stream:{stream_idx}')
                    if tc is not None:
                        tc.covered_ranges = _merge_ranges(tc.covered_ranges, tap.start_offset, tap.max_seen_ts)
        return total_added

    def create_raw_mkv_tap(
        self,
        item_id: str,
        tap_id: str,
        subtitle_tracks: list[dict] | None = None,
        start_offset: float = 0.0,
    ) -> RawMkvStreamTap:
        """Create and attach a non-blocking `RawMkvStreamTap` for raw HTTP proxy MKV tapping."""
        tap = RawMkvStreamTap(
            self,
            item_id,
            subtitle_tracks=subtitle_tracks,
            start_offset=start_offset,
        )
        old_tap: RawMkvStreamTap | None = None
        with self._lock:
            item = self._get_or_create_item(item_id)
            old_tap = item.raw_taps.pop(tap_id, None)
            item.raw_taps[tap_id] = tap
        if old_tap is not None:
            old_tap.close(completed_eof=False)
        return tap

    def close_raw_mkv_tap(
        self,
        item_id: str,
        tap_id: str,
        completed_eof: bool = False,
    ) -> None:
        """Detach and cleanly close a `RawMkvStreamTap` without holding `self._lock` during join."""
        with self._lock:
            item = self._items.get(item_id)
            tap = item.raw_taps.pop(tap_id, None) if item is not None else None
        if tap is not None:
            tap.close(completed_eof=completed_eof)

    def _mark_raw_tap_tracks_streaming(self, item_id: str, stream_indices: set[int]) -> None:
        if not stream_indices:
            return
        with self._lock:
            item = self._get_or_create_item(item_id)
            for stream_idx in stream_indices:
                tc = self._get_or_create_track(item, f'stream:{stream_idx}')
                if not tc.complete and tc.status in ('empty', 'error'):
                    tc.status = 'streaming'
                    tc.error = ''

    def _complete_raw_tap_tracks(self, item_id: str, stream_indices: set[int]) -> None:
        if not stream_indices:
            return
        with self._lock:
            item = self._items.get(item_id)
            if item is None:
                return
            for stream_idx in stream_indices:
                tc = item.tracks.get(f'stream:{stream_idx}')
                if tc is not None:
                    tc.complete = True
                    tc.status = 'ready' if tc.cues else 'empty'

    def ingest_raw_mkv_packets(
        self,
        item_id: str,
        packets: list[MksPacket],
        track_map: dict[int, int],
        track_languages: dict[int, str],
        pgs_decoders: dict[int, PgsStreamDecoder],
        covered_span: tuple[float, float] | None = None,
    ) -> int:
        """Decode and store subtitle packets (and silent covered ranges) from a `RawMkvStreamTap`."""
        text_grouped: dict[int, list[tuple[dict, str]]] = collections.defaultdict(list)
        pgs_grouped: dict[int, list[PgsDecodedCue | PgsClearEvent]] = collections.defaultdict(list)

        cov_start: float | None = covered_span[0] if covered_span is not None else None
        cov_end: float | None = covered_span[1] if covered_span is not None else None

        for pkt in packets:
            stream_idx = track_map.get(pkt.track_number)
            if stream_idx is None:
                continue
            if _is_pgs_codec_id(pkt.codec_id):
                dec = pgs_decoders.get(pkt.track_number)
                if dec is None:
                    dec = PgsStreamDecoder()
                    pgs_decoders[pkt.track_number] = dec
                events = dec.feed_packet(pkt.payload, pts=pkt.start)
                if events:
                    pgs_grouped[stream_idx].extend(events)
                    for ev in events:
                        ev_end = ev.pts + PGS_FALLBACK_DURATION if isinstance(ev, PgsDecodedCue) else ev.pts
                        if cov_start is None:
                            cov_start = ev.pts
                        if cov_end is None or ev_end > cov_end:
                            cov_end = ev_end
                if cov_start is None:
                    cov_start = pkt.start
                if cov_end is None or pkt.start > cov_end:
                    cov_end = pkt.start
                continue

            lang = track_languages.get(stream_idx, 'und')
            decoded = _decode_mks_packet(pkt, language=lang)
            if decoded is None:
                if cov_start is None:
                    cov_start = pkt.start
                if cov_end is None or pkt.end > cov_end:
                    cov_end = pkt.end
                continue
            cue, enc = decoded
            text_grouped[stream_idx].append((cue, enc))
            if cov_start is None:
                cov_start = cue['start']
            if cov_end is None or cue['end'] > cov_end:
                cov_end = cue['end']

        total_added = 0
        with self._lock:
            item = self._get_or_create_item(item_id)
            for stream_idx, pairs in text_grouped.items():
                tc = self._get_or_create_track(item, f'stream:{stream_idx}')
                enc = next((e for _, e in pairs if e != 'utf-8'), pairs[0][1])
                cues = [c for c, _ in pairs]
                total_added += self._append_cues_locked(tc, cues, encoding=enc)
                if cues:
                    max_end = max(c['end'] for c in cues)
                    min_start = min(c['start'] for c in cues)
                    r_start = min(min_start, cov_start) if cov_start is not None else min_start
                    r_end = max(max_end, cov_end) if cov_end is not None else max_end
                    tc.covered_ranges = _merge_ranges(tc.covered_ranges, r_start, r_end)
                    if not tc.complete:
                        tc.status = 'streaming'

            for stream_idx, events in pgs_grouped.items():
                track_id = f'stream:{stream_idx}'
                tc = self._get_or_create_track(item, track_id)
                total_added += self._append_pgs_events_locked(item.item_id, track_id, tc, events)
                if events:
                    ev_pts = [ev.pts for ev in events]
                    min_start = min(ev_pts)
                    max_end = max(ev_pts)
                    r_start = min(min_start, cov_start) if cov_start is not None else min_start
                    r_end = max(max_end, cov_end) if cov_end is not None else max_end
                    tc.covered_ranges = _merge_ranges(tc.covered_ranges, r_start, r_end)
                    if not tc.complete:
                        tc.status = 'streaming'

            # Advance covered_ranges across ALL tracked subtitle streams even during silent dialogue intros
            if cov_start is not None and cov_end is not None:
                for stream_idx in track_map.values():
                    if stream_idx in text_grouped or stream_idx in pgs_grouped:
                        continue
                    tc = self._get_or_create_track(item, f'stream:{stream_idx}')
                    tc.covered_ranges = _merge_ranges(tc.covered_ranges, cov_start, cov_end)
                    if not tc.complete and tc.status in ('empty', 'error'):
                        tc.status = 'streaming'
        return total_added

    def extract_local_track(
        self,
        ffmpeg_path: str | None,
        source_path: str | Path,
        item_id: str,
        track_id: str,
        stream_index: int,
        codec: str = '',
        language: str = 'und',
        timeout: float = 30.0,
    ) -> dict:
        """Extract a complete subtitle track (text or HDMV PGS) fast from a local/seekable source."""
        if not ffmpeg_path:
            raise RuntimeError('Altyazı ayrıştırma için FFmpeg bulunamadı.')
        codec_clean = str(codec or '').strip().lower()
        kind = classify_subtitle_codec(codec_clean)
        is_pgs = is_overlay_bitmap_codec(codec_clean)
        if kind == 'bitmap' and not is_pgs:
            return self.get_cues(item_id, track_id, track_meta={'codec': codec_clean, 'kind': 'bitmap', 'bitmap': True})
        if kind == 'unsupported':
            return self.get_cues(item_id, track_id, track_meta={'codec': codec_clean, 'kind': 'unsupported', 'supported': False})

        with self._lock:
            item = self._get_or_create_item(item_id)
            tc = self._get_or_create_track(item, track_id)
            if tc.complete:
                return self.get_cues(item_id, track_id)
            if tc.extracting:
                return self.get_cues(item_id, track_id)
            tc.extracting = True
            tc.status = 'extracting'
            tc.error = ''

        sub_codec = 'copy' if (codec_clean in MATROSKA_COPYABLE_CODECS or not codec_clean) else 'srt'
        cmd = [
            str(ffmpeg_path),
            '-hide_banner', '-loglevel', 'error', '-nostdin',
            '-copyts', '-start_at_zero',
            '-i', str(source_path),
            '-map', f'0:{int(stream_index)}',
            '-vn', '-an', '-dn',
            '-c:s', sub_codec,
            '-avoid_negative_ts', 'disabled',
            '-live', '1',
            '-cluster_size_limit', '1',
            '-flush_packets', '1',
            '-f', 'matroska',
            'pipe:1',
        ]
        popen_kwargs = (
            {'creationflags': getattr(subprocess, 'CREATE_NO_WINDOW', 0)}
            if sys.platform.startswith('win')
            else {}
        )
        reader = IncrementalMksReader()
        pgs_decoder = PgsStreamDecoder()
        proc = None
        timed_out = threading.Event()
        watchdog = None
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **popen_kwargs,
            )

            def _kill_on_timeout():
                timed_out.set()
                try:
                    if proc is not None and proc.poll() is None:
                        proc.kill()
                except OSError:
                    pass

            watchdog = threading.Timer(max(2.0, float(timeout)), _kill_on_timeout)
            watchdog.daemon = True
            watchdog.start()

            assert proc.stdout is not None
            while True:
                if timed_out.is_set():
                    raise TimeoutError('Altyazı çıkarma zaman aşımına uğradı.')
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                packets = reader.feed(chunk)
                if packets:
                    text_batch: list[dict] = []
                    pgs_batch: list[PgsDecodedCue | PgsClearEvent] = []
                    detected_enc = 'utf-8'
                    for pkt in packets:
                        if _is_pgs_codec_id(pkt.codec_id) or is_pgs:
                            events = pgs_decoder.feed_packet(pkt.payload, pts=pkt.start)
                            if events:
                                pgs_batch.extend(events)
                            continue
                        decoded = _decode_mks_packet(pkt, language=language)
                        if decoded is not None:
                            cue, enc = decoded
                            text_batch.append(cue)
                            if enc != 'utf-8':
                                detected_enc = enc
                    if text_batch or pgs_batch:
                        with self._lock:
                            if text_batch:
                                self._append_cues_locked(tc, text_batch, encoding=detected_enc)
                                tc.covered_ranges = _merge_ranges(
                                    tc.covered_ranges,
                                    0.0,
                                    max(c['end'] for c in text_batch),
                                )
                            if pgs_batch:
                                self._append_pgs_events_locked(item_id, track_id, tc, pgs_batch)
                                tc.covered_ranges = _merge_ranges(
                                    tc.covered_ranges,
                                    0.0,
                                    max(ev.pts for ev in pgs_batch),
                                )
            if timed_out.is_set():
                raise TimeoutError('Altyazı çıkarma zaman aşımına uğradı.')
            stderr_bytes = proc.stderr.read() if proc.stderr else b''
            rc = proc.wait(timeout=3.0)
            with self._lock:
                tc.extracting = False
                if rc != 0 and not tc.cues:
                    err_msg = stderr_bytes.decode('utf-8', errors='replace').strip()
                    tc.status = 'error'
                    tc.error = err_msg[:240] or 'Altyazı akışı okunamadı.'
                else:
                    tc.complete = True
                    tc.status = 'ready' if tc.cues else 'empty'
                    if tc.cues:
                        tc.covered_ranges = _merge_ranges(tc.covered_ranges, 0.0, tc.cues[-1]['end'])
        except Exception as exc:
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            with self._lock:
                tc.extracting = False
                if tc.cues:
                    tc.status = 'ready'
                else:
                    tc.status = 'error'
                    tc.error = str(exc)[:240]
        finally:
            if watchdog is not None:
                watchdog.cancel()
            if proc is not None:
                for pipe in (proc.stdout, proc.stderr):
                    if pipe is not None:
                        try:
                            pipe.close()
                        except OSError:
                            pass
        return self.get_cues(item_id, track_id)

    def load_sidecar_file(
        self,
        item_id: str,
        track_id: str,
        file_path: str | Path,
        language: str = 'und',
    ) -> dict:
        """Read, auto-decode, parse, and cache a local sidecar `.srt`/`.vtt`/`.ass`/`.ssa` file."""
        path = Path(file_path)
        stat = path.stat()
        sig = (stat.st_mtime_ns, stat.st_size)

        with self._lock:
            item = self._get_or_create_item(item_id)
            tc = self._get_or_create_track(item, track_id)
            if tc.complete and tc.source_sig == sig:
                return self.get_cues(item_id, track_id)

        with path.open('rb') as handle:
            raw = handle.read(self._max_upload_bytes + 1)
        if len(raw) > self._max_upload_bytes:
            raw = raw[:self._max_upload_bytes]
            # Avoid splitting a multi-byte UTF-8 sequence
            while raw and 0x80 <= raw[-1] <= 0xBF:
                raw = raw[:-1]
            if raw and raw[-1] >= 0xC0:
                raw = raw[:-1]

        cues, encoding = parse_subtitle_bytes(raw, fmt_hint=path.suffix, language=language)
        with self._lock:
            item = self._get_or_create_item(item_id)
            tc = _TrackCache(
                encoding=encoding,
                complete=True,
                status='ready' if cues else 'empty',
                source_sig=sig,
            )
            item.tracks[track_id] = tc
            self._append_cues_locked(tc, cues, encoding=encoding)
            if tc.cues:
                tc.covered_ranges = [[0.0, tc.cues[-1]['end']]]
            tc.status = 'ready' if tc.cues else 'empty'
        return self.get_cues(item_id, track_id)

    def upload_external(
        self,
        item_id: str,
        filename: str,
        raw_bytes: bytes,
        language: str = '',
    ) -> dict:
        """Parse and register an uploaded external subtitle file for ANY provider mode."""
        if not isinstance(raw_bytes, (bytes, bytearray)) or len(raw_bytes) == 0:
            raise ValueError('Altyazı dosyası boş.')
        if len(raw_bytes) > self._max_upload_bytes:
            raise ValueError('Altyazı dosyası çok büyük (en fazla 4 MB).')

        safe_name = Path(str(filename or 'harici.srt')).name[:180]
        ext = Path(safe_name).suffix.lower()
        if ext and ext not in ('.srt', '.vtt', '.ass', '.ssa', '.txt'):
            raise ValueError('Desteklenmeyen altyazı biçimi. SRT, VTT veya ASS/SSA yükleyin.')

        inferred_lang = normalize_language(language, Path(safe_name).stem)
        cues, encoding = parse_subtitle_bytes(bytes(raw_bytes), fmt_hint=ext, language=inferred_lang)
        if not cues:
            raise ValueError('Altyazı dosyasında geçerli satır bulunamadı.')

        ext_id = secrets.token_hex(6)
        track_id = f'external:{ext_id}'
        meta = {
            'id': track_id,
            'index': -1,
            'subtitleIndex': -1,
            'language': inferred_lang,
            'title': safe_name,
            'codec': ext.lstrip('.') or 'srt',
            'kind': 'text',
            'bitmap': False,
            'supported': True,
            'overlaySupported': True,
            'burnInRequired': False,
            'default': False,
            'forced': False,
            'hearingImpaired': False,
            'source': 'external',
            'encoding': encoding,
            'cueCount': len(cues),
        }
        with self._lock:
            item = self._get_or_create_item(item_id)
            # Cap uploaded tracks per item to prevent unbounded memory abuse
            if len(item.externals) >= 16:
                oldest_key = next(iter(item.externals))
                item.externals.pop(oldest_key, None)
                item.tracks.pop(oldest_key, None)
            item.externals[track_id] = meta
            tc = _TrackCache(encoding=encoding, complete=True, status='ready')
            item.tracks[track_id] = tc
            self._append_cues_locked(tc, cues, encoding=encoding)
            if tc.cues:
                tc.covered_ranges = [[0.0, tc.cues[-1]['end']]]
        return dict(meta)

    def list_external(self, item_id: str) -> list[dict]:
        """Return uploaded external subtitle track descriptors for `item_id`."""
        with self._lock:
            item = self._items.get(item_id)
            if item is None:
                return []
            self._items.move_to_end(item_id)
            return [dict(meta) for meta in item.externals.values()]

    def has_track_cache(self, item_id: str, track_id: str) -> bool:
        with self._lock:
            item = self._items.get(item_id)
            return item is not None and track_id in item.tracks

    def get_cues(
        self,
        item_id: str,
        track_id: str,
        since_version: int = 0,
        session_id: str | None = None,
        track_meta: dict | None = None,
    ) -> dict:
        """Return structured JSON cues (text or PGS bitmap overlays; full or incremental delta)."""
        if track_meta:
            codec = str(track_meta.get('codec') or '').strip().lower()
            kind = track_meta.get('kind') or classify_subtitle_codec(codec)
            overlay_ok = bool(track_meta.get('overlaySupported')) or is_overlay_bitmap_codec(codec)
            if (track_meta.get('bitmap') or kind == 'bitmap') and not overlay_ok:
                return {
                    'itemId': item_id,
                    'trackId': track_id,
                    'status': 'bitmap',
                    'complete': True,
                    'encoding': 'bitmap',
                    'version': 0,
                    'totalCount': 0,
                    'coveredRanges': [],
                    'cues': [],
                }
            if track_meta.get('supported') is False or kind == 'unsupported':
                return {
                    'itemId': item_id,
                    'trackId': track_id,
                    'status': 'unsupported',
                    'complete': True,
                    'encoding': '',
                    'version': 0,
                    'totalCount': 0,
                    'coveredRanges': [],
                    'cues': [],
                }

        # Step 1: Collect active taps under short lock (microseconds)
        taps_to_tail: list[tuple[_ItemSubtitles, _SessionTap]] = []
        with self._lock:
            item = self._items.get(item_id)
            if item is not None:
                self._items.move_to_end(item_id)
                if session_id and session_id in item.sessions:
                    tap = item.sessions[session_id]
                    if tap.active:
                        taps_to_tail.append((item, tap))
                else:
                    for tap in list(item.sessions.values()):
                        if tap.active:
                            taps_to_tail.append((item, tap))

        # Step 2: Tail subs.mks + decode text/PGS PNGs outside self._lock (zero contention for dual-sub & get_bitmap)
        for tap_item, tap in taps_to_tail:
            self._tail_tap(tap_item, tap)

        # Step 3: Build atomic consistent snapshot under self._lock
        with self._lock:
            item = self._items.get(item_id)
            if item is not None:
                self._items.move_to_end(item_id)
                tc = item.tracks.get(track_id)
                has_active_tap = any(
                    tap.active and any(f'stream:{idx}' == track_id for idx in tap.track_map.values())
                    for tap in item.sessions.values()
                ) or any(
                    rtap.active and rtap.tracks_stream(track_id)
                    for rtap in item.raw_taps.values()
                )
            else:
                tc = None
                has_active_tap = False

            if tc is None:
                return {
                    'itemId': item_id,
                    'trackId': track_id,
                    'status': 'streaming' if has_active_tap else 'empty',
                    'complete': False,
                    'encoding': 'utf-8',
                    'version': 0,
                    'totalCount': 0,
                    'coveredRanges': [],
                    'cues': [],
                }

            since = max(0, int(since_version or 0))
            if since == 0 or since > tc.version:
                selected = tc.cues
            else:
                selected = [c for c in tc.cues if c['_ver'] > since]

            out_cues = [_serialize_cue_out(c) for c in selected]

            status = tc.status
            if tc.extracting:
                status = 'extracting'
            elif tc.complete:
                status = 'ready' if tc.cues else 'empty'
            elif has_active_tap:
                status = 'streaming'
            elif tc.cues:
                status = 'ready'

            payload = {
                'itemId': item_id,
                'trackId': track_id,
                'status': status,
                'complete': tc.complete,
                'encoding': tc.encoding,
                'version': tc.version,
                'totalCount': len(tc.cues),
                'coveredRanges': [list(r) for r in tc.covered_ranges],
                'cues': out_cues,
            }
            if tc.error:
                payload['error'] = tc.error
            return payload

    def export_vtt(
        self,
        item_id: str,
        track_id: str,
        session_id: str | None = None,
    ) -> str:
        """Export all currently cached cues for `(item_id, track_id)` as clean UTF-8 WebVTT."""
        data = self.get_cues(item_id, track_id, since_version=0, session_id=session_id)
        return cues_to_vtt(data['cues'])

    def clear_item(self, item_id: str) -> None:
        taps_to_close: list[RawMkvStreamTap] = []
        with self._lock:
            item = self._items.pop(item_id, None)
            self._prune_item_bitmaps_locked(item_id)
            if item:
                for sid in list(item.sessions.keys()):
                    self._session_to_item.pop(sid, None)
                taps_to_close = list(item.raw_taps.values())
                item.raw_taps.clear()
        for rtap in taps_to_close:
            rtap.close(completed_eof=False)

    def clear_all(self) -> None:
        taps_to_close: list[RawMkvStreamTap] = []
        with self._lock:
            for item in self._items.values():
                taps_to_close.extend(item.raw_taps.values())
                item.raw_taps.clear()
            self._items.clear()
            self._session_to_item.clear()
            self._bitmaps.clear()
        for rtap in taps_to_close:
            rtap.close(completed_eof=False)
