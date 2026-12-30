"""Secure local folder media scanner, filename parser, and subtitle sidecar finder for Mavie."""
from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

VIDEO_EXTS = frozenset({'.mp4', '.mkv', '.avi', '.mov', '.m4v', '.webm', '.ts'})
SUBTITLE_EXTS = frozenset({'.srt', '.vtt', '.ass', '.ssa'})
SUBTITLE_SUBDIRS = frozenset({'subs', 'subtitles', 'subtitle', 'altyazi', 'altyazı', 'altyazilar', 'altyazılar'})
BLOCKED_ROOTS = frozenset({'/', '/bin', '/sbin', '/usr', '/etc', '/var', '/System', '/Library', 'C:\\', 'C:\\Windows'})

_YEAR_RE = re.compile(r'\b((?:19|20)\d{2})\b')
_EPISODE_RE = re.compile(r'\bS(\d{1,2})E(\d{1,2})\b', re.I)
_NOISE_RE = re.compile(
    r'\b(?:1080p|720p|2160p|4k|uhd|fhd|hd|bluray|bdrip|web-?dl|webrip|hdtv|x264|x265|hevc|aac|ac3|dts|dual|tr|eng|sub|dub)\b.*',
    re.I,
)


def validate_local_dir(raw_path):
    """Validate and resolve a user-chosen local media root folder."""
    text = str(raw_path or '').strip()
    if not text:
        raise ValueError('Klasör yolu boş olamaz.')
    path = Path(text).expanduser().resolve()
    if str(path) in BLOCKED_ROOTS or len(path.parts) <= 1:
        raise ValueError('Sistem kök dizinleri medya klasörü olarak seçilemez.')
    if not path.exists() or not path.is_dir():
        raise ValueError('Seçilen yerel klasör bulunamadı.')
    if not os.access(path, os.R_OK):
        raise ValueError('Seçilen klasörü okuma izni yok.')
    return path


def parse_media_filename(stem):
    """Extract clean display title, optional year, and optional (season, episode) from filename."""
    clean = stem.replace('.', ' ').replace('_', ' ').strip()
    ep_match = _EPISODE_RE.search(clean)
    season, episode = (int(ep_match.group(1)), int(ep_match.group(2))) if ep_match else (0, 0)
    year_match = _YEAR_RE.search(clean)
    year = year_match.group(1) if year_match else ''
    title = _NOISE_RE.sub('', clean)
    if ep_match:
        title = title[:ep_match.start()]
    elif year_match:
        title = title[:year_match.start()]
    title = re.sub(r'[\[\]()\-]+$', '', title).strip() or clean
    return title[:300], year, season, episode


_SUB_TR_RE = re.compile(r'(?:^|[\s._\-\[\]()])(t[uü]rk[cç]e|turkish|tr|tur)(?:$|[\s._\-\[\]()])', re.I)
_SUB_EN_RE = re.compile(r'(?:^|[\s._\-\[\]()])(ingilizce|english|eng?)(?:$|[\s._\-\[\]()])', re.I)


def _matches_video_stem(sub_stem: str, video_stem: str) -> bool:
    s = sub_stem.lower()
    v = video_stem.lower()
    return s == v or s.startswith((v + '.', v + '_'))


def _sidecar_lang_rank(path_str: str) -> int:
    name = os.path.splitext(os.path.basename(path_str))[0]
    folded = name.replace('İ', 'i').replace('I', 'ı').lower()
    if _SUB_TR_RE.search(folded) or _SUB_TR_RE.search(name):
        return 1
    if _SUB_EN_RE.search(folded) or _SUB_EN_RE.search(name):
        return 2
    return 3


def scan_local_folder(raw_dir, max_files=8000, max_depth=6):
    """Safely scan local folder respecting symlink containment inside root."""
    root = validate_local_dir(raw_dir)
    items = []
    categories = {}
    root_str = str(root)

    for dirpath, dirnames, filenames in os.walk(root_str, followlinks=False):
        rel = os.path.relpath(dirpath, root_str)
        depth = 0 if rel == '.' else len(Path(rel).parts)
        if depth >= max_depth:
            dirnames[:] = []
        # Skip hidden directories such as .git or .Trash.
        dirnames[:] = sorted(d for d in dirnames if not d.startswith('.'))

        dir_files = set(filenames)
        video_files = [
            fname for fname in sorted(filenames)
            if not fname.startswith('.') and os.path.splitext(fname)[1].lower() in VIDEO_EXTS
        ]
        sole_video = len(video_files) == 1
        sub_folders = [
            Path(dirpath) / d for d in dirnames
            if d.lower() in SUBTITLE_SUBDIRS
        ]
        for fname in video_files:
            ext = os.path.splitext(fname)[1].lower()
            full = Path(dirpath) / fname
            try:
                resolved = full.resolve()
                if not resolved.is_relative_to(root) or not resolved.is_file():
                    continue
                stat = resolved.stat()
            except OSError:
                continue

            stem = os.path.splitext(fname)[0]
            same_dir_subs = []
            folder_subs = []
            seen_subs = set()

            def _add_sub(candidate_path, bucket):
                try:
                    sub_path = candidate_path.resolve()
                    if sub_path.is_relative_to(root) and sub_path.is_file():
                        s_str = str(sub_path)
                        if s_str not in seen_subs:
                            seen_subs.add(s_str)
                            bucket.append(s_str)
                except OSError:
                    pass

            for sub_candidate in sorted(dir_files):
                if sub_candidate.startswith('.'):
                    continue
                sub_stem, sub_ext = os.path.splitext(sub_candidate)
                if sub_ext.lower() in SUBTITLE_EXTS and _matches_video_stem(sub_stem, stem):
                    _add_sub(Path(dirpath) / sub_candidate, same_dir_subs)

            # Discover sidecars inside Subs/ or Subtitles/ subfolders (and Subs/<stem>/).
            for sub_dir in sub_folders:
                try:
                    resolved_sub_dir = sub_dir.resolve()
                    if not resolved_sub_dir.is_relative_to(root) or not resolved_sub_dir.is_dir():
                        continue
                    entries = sorted(resolved_sub_dir.iterdir(), key=lambda p: (p.is_dir(), p.name.lower()))
                except OSError:
                    continue
                for entry in entries:
                    if entry.name.startswith('.'):
                        continue
                    if entry.is_file() and entry.suffix.lower() in SUBTITLE_EXTS:
                        if sole_video or _matches_video_stem(entry.stem, stem):
                            _add_sub(entry, folder_subs)
                    elif entry.is_dir() and entry.name.lower() == stem.lower():
                        try:
                            resolved_nested = entry.resolve()
                            if not resolved_nested.is_relative_to(root) or not resolved_nested.is_dir():
                                continue
                            nested = sorted(resolved_nested.iterdir(), key=lambda p: p.name.lower())
                        except OSError:
                            continue
                        for sub_entry in nested:
                            if not sub_entry.name.startswith('.') and sub_entry.is_file() and sub_entry.suffix.lower() in SUBTITLE_EXTS:
                                _add_sub(sub_entry, folder_subs)

            # Keep same-dir matches first, then prioritize TR/EN subfolder sidecars so large packs never truncate them.
            folder_subs.sort(key=lambda s: _sidecar_lang_rank(s))
            subtitles = (same_dir_subs + folder_subs)[:32]

            title, year, season, episode = parse_media_filename(stem)
            folder_name = root.name if rel == '.' else Path(rel).parts[0]
            cat_id = 'loc_' + hashlib.sha1(folder_name.encode()).hexdigest()[:10]
            categories[cat_id] = folder_name[:120]
            digest = hashlib.sha1(str(resolved).encode()).hexdigest()[:18]
            items.append({
                'id': f'vod:loc_{digest}',
                'provider_id': f'loc_{digest}',
                'kind': 'vod',
                'name': f'{title} (S{season:02d}E{episode:02d})' if season and episode else title,
                'category_id': cat_id,
                'category_name': folder_name[:120],
                'year': year,
                'extension': ext.lstrip('.'),
                'added': stat.st_mtime,
                'localPath': str(resolved),
                'subtitles': subtitles,
            })
            if len(items) >= max_files:
                return {'root': str(root), 'categories': categories, 'items': items}

    return {'root': str(root), 'categories': categories, 'items': items}
