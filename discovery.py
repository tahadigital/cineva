"""Public catalog discovery (Cinemeta, Netflix Türkiye Top 10, optional TMDB) for Mavie.

Only public catalog/chart metadata is downloaded. Viewing history and media source
credentials never leave the device; matching and personalized ranking run 100% locally.
Recommendations never manufacture playable IDs: every item comes from the local library.
"""
from __future__ import annotations

import datetime as dt
import functools
import gzip
import http.client
import json
import math
import os
import queue
import re
import ssl
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zlib
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    ZONE = ZoneInfo('Europe/Istanbul')
except ZoneInfoNotFoundError:
    ZONE = dt.timezone(dt.timedelta(hours=3))

CINEMETA = 'https://v3-cinemeta.strem.io'
NETFLIX = 'https://www.netflix.com/tudum/top10/turkey'
TMDB_API = 'https://api.themoviedb.org/3'
TMDB_IMG = 'https://image.tmdb.org/t/p/w780'
TMDB_GENRES = {
    28: 'Action', 12: 'Adventure', 16: 'Animation', 35: 'Comedy', 80: 'Crime',
    99: 'Documentary', 18: 'Drama', 10751: 'Family', 14: 'Fantasy', 27: 'Horror',
    9648: 'Mystery', 10749: 'Romance', 878: 'Sci-Fi', 53: 'Thriller',
    10759: 'Action', 10765: 'Sci-Fi',
}
GENRES = {
    'Action': 'Aksiyon', 'Adventure': 'Macera', 'Animation': 'Animasyon',
    'Comedy': 'Komedi', 'Crime': 'Suç', 'Documentary': 'Belgesel',
    'Drama': 'Dram', 'Family': 'Aile', 'Fantasy': 'Fantastik',
    'Horror': 'Korku', 'Mystery': 'Gizem', 'Romance': 'Romantik',
    'Sci-Fi': 'Bilim Kurgu', 'Thriller': 'Gerilim',
}
_EXTRA_GENRE_ALIASES = {
    'dramalar': 'Drama',
    'drama': 'Drama',
    'komediler': 'Comedy',
    'gerilimler': 'Thriller',
    'korkular': 'Horror',
    'korkufilmleri': 'Horror',
    'belgeseller': 'Documentary',
    'aksiyonvemacera': 'Action',
    'bilimkurguvefantastik': 'Sci-Fi',
    'bilimkurgu': 'Sci-Fi',
    'scifi': 'Sci-Fi',
    'sciencefiction': 'Sci-Fi',
    'sucdizileri': 'Crime',
    'sucfilmleri': 'Crime',
    'romantikfilmler': 'Romance',
    'romantikdiziler': 'Romance',
    'ailevecocuk': 'Family',
    'cocukveaile': 'Family',
    'animasyonlar': 'Animation',
    'anime': 'Animation',
    'fantastikfilmler': 'Fantasy',
    'gizemli': 'Mystery',
}
_lock = threading.Lock()
_write_lock = threading.Lock()
_running = False
_attempt = 0
_consecutive_failures = 0
_next_retry_at = 0.0
_memory = {}
_running_dirs = set()
_dir_states = {}


def _dir_key(directory):
    return Path(directory).resolve()


def _read_mem(dir_key):
    if isinstance(_memory, dict):
        return _memory.get(dir_key)
    return None


def _write_mem(dir_key, value):
    global _memory
    if not isinstance(_memory, dict):
        _memory = {}
    _memory[dir_key] = value


def _get_dir_state(dir_key):
    return _dir_states.setdefault(dir_key, {'consecutive_failures': 0, 'next_retry_at': 0.0, 'attempt': 0.0})
TLS = ssl.create_default_context(cafile='/etc/ssl/cert.pem' if Path('/etc/ssl/cert.pem').exists() else None)
_PREFIX_RE = re.compile(r'^\s*(?:tr|en|us|uk|de|fr|es|vip)\s*[:|]\s*')
_TECH_RE = re.compile(r'\b(?:19|20)\d{2}\b|\b(?:tr|en|trsub|eng|turkce|altyazili|dublaj|uhd|fhd|hd|4k|1080p|720p)\b')
_SPLIT_RE = re.compile(r'\s+[|/]\s+|\s+\([^)]*\)\s*')
_NONALNUM_RE = re.compile(r'[^a-z0-9]')


@functools.lru_cache(maxsize=60000)
def key(text):
    raw = str(text or '')
    if raw.isascii():
        s = raw.lower()
    else:
        s = raw.replace('ı', 'i').replace('İ', 'i').lower()
        s = ''.join(c for c in unicodedata.normalize('NFKD', s) if not unicodedata.combining(c))
    s = _PREFIX_RE.sub('', s)
    s = _TECH_RE.sub(' ', s)
    return _NONALNUM_RE.sub('', s)


def _num(value, default=0.0):
    if isinstance(value, bool) or value is None:
        return default
    try:
        n = float(value)
        return n if math.isfinite(n) else default
    except (ValueError, TypeError, OverflowError):
        return default


def titles(name, primary_key=None):
    text = str(name or '')
    pk = key(text) if primary_key is None else primary_key
    if '|' not in text and '/' not in text and '(' not in text:
        return {pk} if len(pk) >= 2 else set()
    out = set()
    if len(pk) >= 2:
        out.add(pk)
    for part in _SPLIT_RE.split(text):
        if part != text:
            k = key(part)
            if len(k) >= 2:
                out.add(k)
    return out


def _tmdb_key(explicit=None):
    return (explicit or os.environ.get('MAVIE_TMDB_API_KEY') or os.environ.get('CINEVA_TMDB_API_KEY') or '').strip()


def _gunzip_limited(raw, max_bytes):
    dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
    chunks = []
    total = 0
    view = memoryview(raw)
    for offset in range(0, len(raw), 65536):
        part = dec.decompress(view[offset:offset + 65536], max_bytes - total + 1)
        total += len(part)
        if total > max_bytes:
            raise ValueError('Discovery response too large')
        chunks.append(part)
    tail = dec.flush(max_bytes - total + 1)
    total += len(tail)
    if total > max_bytes:
        raise ValueError('Discovery response too large')
    chunks.append(tail)
    return b''.join(chunks)


def get(url, timeout=18, retries=2):
    retryable_codes = (408, 429, 500, 502, 503, 504)
    last_error = None
    for attempt in range(retries + 1):
        request = urllib.request.Request(
            url,
            headers={'User-Agent': 'curl/8.7.1', 'Accept': '*/*', 'Accept-Encoding': 'gzip'},
        )
        try:
            with urllib.request.urlopen(request, context=TLS, timeout=timeout) as response:
                raw = response.read(5 * 1024 * 1024 + 1)
                if len(raw) > 5 * 1024 * 1024:
                    raise ValueError('Discovery response too large')
                headers = getattr(response, 'headers', None)
                enc = (headers.get('Content-Encoding', '') if headers else '').lower()
                if 'gzip' in enc or raw[:2] == b'\x1f\x8b':
                    raw = _gunzip_limited(raw, 10 * 1024 * 1024)
                return raw.decode('utf-8', errors='replace')
        except urllib.error.HTTPError as error:
            last_error = error
            code = error.code
            error.close()
            if code not in retryable_codes or attempt >= retries:
                raise
        except (urllib.error.URLError, TimeoutError, http.client.HTTPException, OSError, zlib.error, EOFError) as error:
            last_error = error
            if attempt >= retries:
                raise
        time.sleep(0.25 * (2 ** attempt))
    raise last_error


def get_json(url, timeout=12):
    return json.loads(get(url, timeout=timeout))


def netflix_entries(page):
    match = re.search(r"netflix\.reactContext\.models\.graphql\s*=\s*JSON\.parse\('(.*?)'\);", page, re.S)
    if not match:
        raise ValueError('Netflix chart format changed')
    data = json.loads(re.sub(r"\\([\\'])", r'\1', match[1]))['data']
    entries = {}
    for value in data.values():
        if not isinstance(value, dict) or not value.get('top10Video'):
            continue
        info, chart = value['top10Video'], value['top10']
        parent = info.get('parentShow') or {}
        title = parent.get('title') or info.get('title') or ''
        kind = 'series' if chart['category'] != 'MOVIES' else 'vod'
        entry = {
            'name': title,
            'kind': kind,
            'year': str(info.get('releaseYear') or ''),
            'rank': chart['weeklyRank'],
            'week': chart['weekEndDate'],
            'netflixId': parent.get('videoId') or info.get('videoId'),
            'source': 'netflix',
        }
        entries[kind, title, entry['week']] = entry
    return list(entries.values())


def localize_chart(entry):
    try:
        page = get('https://www.netflix.com/tr/title/' + str(entry['netflixId']))
        blocks = re.findall(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', page, re.S)
        for block in blocks:
            info = json.loads(block)
            if isinstance(info, dict) and info.get('name'):
                entry['aliases'] = [info['name']]
                entry['genre'] = info.get('genre', '')
                break
    except Exception:
        pass
    return entry


def parse_tmdb_results(rows, media_type, page_offset=0):
    entries = []
    for idx, row in enumerate(rows or []):
        if not isinstance(row, dict) or not row.get('id'):
            continue
        kind = 'series' if (row.get('media_type') or media_type) == 'tv' else 'vod'
        title = row.get('title') or row.get('name') or ''
        original = row.get('original_title') or row.get('original_name') or ''
        if not title and not original:
            continue
        released = row.get('release_date') or row.get('first_air_date') or ''
        genre_names = [TMDB_GENRES[g] for g in (row.get('genre_ids') or []) if g in TMDB_GENRES]
        entry = {
            'id': f'tmdb:{kind}:{row["id"]}',
            'moviedb_id': str(row['id']),
            'kind': kind,
            'name': original or title,
            'aliases': [t for t in (title, original) if t],
            'genres': genre_names,
            'year': released[:4],
            'released': released[:10],
            'globalRank': page_offset + idx + 1,
            'popularity': float(row.get('popularity') or 0),
        }
        if row.get('poster_path'):
            entry['poster'] = TMDB_IMG + row['poster_path']
        if row.get('backdrop_path'):
            entry['background'] = TMDB_IMG + row['backdrop_path']
        entries.append(entry)
    return entries


def _daemon_map(fn, items, max_workers=4):
    """Run fn(item) across bounded daemon threads so interpreter exit never hangs."""
    seq = list(items)
    if not seq:
        return []
    work = queue.Queue()
    for idx, item in enumerate(seq):
        work.put((idx, item))
    results = [(False, None)] * len(seq)

    def worker():
        while True:
            try:
                idx, item = work.get_nowait()
            except queue.Empty:
                return
            try:
                results[idx] = (True, fn(item))
            except Exception as exc:
                results[idx] = (False, exc)
            finally:
                work.task_done()

    threads = [
        threading.Thread(target=worker, daemon=True, name=f'discovery-worker-{i}')
        for i in range(min(max_workers, len(seq)))
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def refresh(directory, api_key=None, language='tr-TR'):
    global _running, _memory, _consecutive_failures, _next_retry_at
    dir_key = _dir_key(directory)
    path = dir_key / 'discovery-public.json'
    key_value = _tmdb_key(api_key)
    succeeded = False
    try:
        now = dt.datetime.now(ZONE).date()
        requests = [
            (kind, catalog, extra)
            for kind in ('movie', 'series')
            for catalog, extra in [('top', ''), ('year', f'/genre={now.year}'), ('year', f'/genre={now.year - 1}')]
        ]
        requests += [
            (kind, 'top', f'/genre={genre}')
            for kind in ('movie', 'series')
            for genre in ('Comedy', 'Drama', 'Action', 'Crime', 'Sci-Fi', 'Horror', 'Romance', 'Animation')
        ]

        def fetch_cinemeta(spec):
            kind, catalog, extra = spec
            data = json.loads(get(f'{CINEMETA}/catalog/{kind}/{catalog}{extra}.json'))
            return kind, catalog, extra, data.get('metas') or []

        with _lock:
            existing = _read_mem(dir_key)
            old = dict(existing) if isinstance(existing, dict) else {}
        metas = {m['id']: m for m in (old.get('metas') or []) if isinstance(m, dict) and m.get('id')}
        successes = 0
        has_cinemeta = False
        has_tmdb = False

        for ok, outcome in _daemon_map(fetch_cinemeta, requests, max_workers=4):
            if not ok:
                continue
            kind, catalog, extra, rows = outcome
            for index, m in enumerate(rows or []):
                if not isinstance(m, dict) or not m.get('id') or not m.get('name'):
                    continue
                item = dict(m)
                item['kind'] = 'vod' if kind == 'movie' else 'series'
                item['globalRank'] = (
                    index + 1 if catalog == 'top' and not extra
                    else (metas.get(item['id']) or {}).get('globalRank') or 999
                )
                metas[item['id']] = item
            successes += 1
            has_cinemeta = True

        charts = []
        for url in (NETFLIX, NETFLIX + '/tv'):
            try:
                charts.extend(netflix_entries(get(url)))
            except Exception:
                pass
        if charts:
            charts = [
                outcome if ok else orig
                for orig, (ok, outcome) in zip(charts, _daemon_map(localize_chart, charts, max_workers=4))
            ]

        if key_value:
            week_date = now.isoformat()
            specs = [
                ('movie', 'trending/movie/week'),
                ('tv', 'trending/tv/week'),
                ('movie', 'movie/popular'),
                ('tv', 'tv/popular'),
            ]

            def fetch_tmdb(spec):
                mtype, endpoint = spec
                qs = urllib.parse.urlencode({'api_key': key_value, 'language': language})
                data = get_json(f'{TMDB_API}/{endpoint}?{qs}')
                return mtype, endpoint, data.get('results') or []

            tmdb_charts = []
            for ok, outcome in _daemon_map(fetch_tmdb, specs, max_workers=4):
                if not ok:
                    continue
                mtype, endpoint, rows = outcome
                parsed = parse_tmdb_results(rows, mtype)
                for item in parsed:
                    metas[item['id']] = item
                    if endpoint.startswith('trending/'):
                        tmdb_charts.append({**item, 'rank': item['globalRank'], 'week': week_date, 'source': 'tmdb'})
                successes += 1
                has_tmdb = True
            if not charts and tmdb_charts:
                charts = tmdb_charts

        if not successes and not charts:
            return
        chart_source = (
            'netflix' if any(c.get('source') == 'netflix' or c.get('netflixId') for c in charts)
            else ('tmdb' if charts else old.get('chartSource', 'netflix'))
        )
        result = {
            'version': 3,
            'updatedAt': time.time(),
            'metas': list(metas.values()),
            'charts': charts or (old.get('charts') or []),
            'chartSource': chart_source,
            'hasCinemeta': has_cinemeta or bool(old.get('hasCinemeta')),
            'hasTmdb': has_tmdb or bool(old.get('hasTmdb')),
        }
        with _write_lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode='w',
                    encoding='utf-8',
                    dir=path.parent,
                    prefix='discovery-public.',
                    suffix='.tmp',
                    delete=False,
                ) as tf:
                    tmp_path = Path(tf.name)
                    tf.write(json.dumps(result, ensure_ascii=False))
                    tf.flush()
                os.replace(tmp_path, path)
                tmp_path = None
            finally:
                if tmp_path is not None and tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
        with _lock:
            _write_mem(dir_key, result)
            state = _get_dir_state(dir_key)
            state['consecutive_failures'] = 0
            state['next_retry_at'] = 0.0
            _consecutive_failures = 0
            _next_retry_at = 0.0
            succeeded = True
    finally:
        with _lock:
            state = _get_dir_state(dir_key)
            if not succeeded:
                state['consecutive_failures'] += 1
                backoff = min(900.0, 15.0 * (2 ** (state['consecutive_failures'] - 1)))
                state['next_retry_at'] = time.time() + backoff
                _consecutive_failures = state['consecutive_failures']
                _next_retry_at = state['next_retry_at']
            _running_dirs.discard(dir_key)
            _running = bool(_running_dirs)


def feed_stamp(directory):
    """Fast O(1) stamp for discovery-public.json without parsing multi-MB JSON."""
    dir_key = _dir_key(directory)
    path = dir_key / 'discovery-public.json'
    try:
        st = path.stat()
        return ('file', st.st_mtime_ns, st.st_size)
    except OSError:
        pass
    with _lock:
        mem = _read_mem(dir_key)
        if mem is not None:
            return (
                'mem',
                _num(mem.get('updatedAt'), 0.0),
                len(mem.get('metas') or ()),
                len(mem.get('charts') or ()),
            )
    return ('missing', 0, 0)


def trigger_refresh_if_needed(directory, enabled=True):
    """Kick off background discovery refresh without blocking startup JSON load."""
    if not enabled:
        return
    dir_key = _dir_key(directory)
    with _lock:
        mem = _read_mem(dir_key)
        if mem is not None:
            updated = _num(mem.get('updatedAt'), 0.0)
        else:
            path = dir_key / 'discovery-public.json'
            try:
                updated = path.stat().st_mtime
            except OSError:
                updated = 0.0
        state = _get_dir_state(dir_key)
        now = time.time()
        if (
            now - updated > 21600
            and dir_key not in _running_dirs
            and now >= state['next_retry_at']
        ):
            _running_dirs.add(dir_key)
            state['attempt'] = now
            try:
                threading.Thread(target=refresh, args=(directory,), daemon=True, name='discovery-refresh').start()
            except BaseException:
                _running_dirs.discard(dir_key)
                raise


def snapshot(directory, enabled=True):
    global _memory, _running, _attempt
    dir_key = _dir_key(directory)
    with _lock:
        mem = _read_mem(dir_key)
        if mem is None:
            try:
                mem = json.loads((dir_key / 'discovery-public.json').read_text(encoding='utf-8', errors='replace'))
            except (OSError, ValueError):
                mem = {}
            _write_mem(dir_key, mem)
        state = _get_dir_state(dir_key)
        now = time.time()
        if (
            enabled
            and now - _num(mem.get('updatedAt'), 0.0) > 21600
            and dir_key not in _running_dirs
            and now >= state['next_retry_at']
        ):
            _running_dirs.add(dir_key)
            _running = True
            state['attempt'] = now
            _attempt = now
            try:
                threading.Thread(target=refresh, args=(directory,), daemon=True, name='discovery-refresh').start()
            except BaseException:
                _running_dirs.discard(dir_key)
                _running = bool(_running_dirs)
                raise
        return dict(mem)


_genre_names = (
    {key(k): k for k in GENRES}
    | {key(v): k for k, v in GENRES.items()}
    | _EXTRA_GENRE_ALIASES
)


@functools.lru_cache(maxsize=2000)
def _genre_set(raw):
    out = []
    seen = set()
    for v in re.split(r'[,/|&]', raw):
        part = v.strip()
        if not part:
            continue
        canonical = _genre_names.get(key(part))
        if canonical and canonical not in seen:
            seen.add(canonical)
            out.append(canonical)
    return tuple(out)


def genres(item):
    raw = item.get('genres') or item.get('genre') or ''
    if isinstance(raw, str):
        return _genre_set(raw)
    if isinstance(raw, (list, tuple, set)):
        return _genre_set(','.join(str(g) for g in raw if g is not None))
    return ()


def build(catalog, history, feed, today=None):
    today = today or dt.datetime.now(ZONE).date()
    catalog = catalog or []
    history = history or []
    feed = feed if isinstance(feed, dict) else {}
    candidates = [dict(i) for i in catalog if isinstance(i, dict) and i.get('kind') in ('vod', 'series')]
    index = {}
    primary_keys = []
    for item in candidates:
        name = item.get('name') or ''
        pk = key(name)
        primary_keys.append(pk)
        kind = item['kind']
        for title in titles(name, pk):
            index.setdefault((kind, title), []).append(item)
    identities = {}
    for item in candidates:
        for field in ('imdbId', 'tmdbId'):
            if item.get(field):
                identities[(item['kind'], str(item[field]))] = item

    def match(meta):
        if not isinstance(meta, dict) or not meta.get('kind'):
            return None
        aliases = meta.get('aliases')
        alias_list = aliases if isinstance(aliases, (list, tuple)) else ()
        options = {
            i['id']: i
            for title in set().union(*(titles(n) for n in [meta.get('name') or '', *alias_list]))
            for i in index.get((meta['kind'], title), [])
        }
        for field in ('imdb_id', 'moviedb_id'):
            val = meta.get(field)
            if not val:
                continue
            item = identities.get((meta['kind'], str(val)))
            if item:
                options[item['id']] = item
        year = str(meta.get('year') or meta.get('releaseInfo') or '')[:4]
        valid = [
            i for i in options.values()
            if not year.isdigit() or not str(i.get('year') or '').isdigit() or i['year'] == year or meta['kind'] == 'series'
        ]
        return max(valid, key=lambda i: (bool(i.get('poster')), _num(i.get('rating'), 0.0)), default=None)

    feed_metas = feed.get('metas') if isinstance(feed.get('metas'), list) else ()
    feed_charts = feed.get('charts') if isinstance(feed.get('charts'), list) else ()
    for meta in [*feed_metas, *feed_charts]:
        item = match(meta)
        if item is None:
            continue
        if genres(meta):
            item['genres'] = sorted(genres(meta))
        released = meta.get('released')
        if isinstance(released, str) and released:
            item['releaseDate'] = released[:10]
        if meta.get('globalRank'):
            item['globalRank'] = meta['globalRank']
        if not item.get('backdrop'):
            item['backdrop'] = meta.get('background') or ''
        if not item.get('poster'):
            item['poster'] = meta.get('poster') or ''
        if not item.get('year'):
            item['year'] = str(meta.get('year') or meta.get('releaseInfo') or '')[:4]

    item_genres = {}

    def cached_genres(item):
        iid = item.get('id')
        if iid is not None and iid in item_genres:
            return item_genres[iid]
        gs = genres(item)
        if iid is not None:
            item_genres[iid] = gs
        return gs

    unique = {}
    for item, pk in zip(candidates, primary_keys):
        token = (item['kind'], pk, item.get('year') or '')
        prev = unique.get(token)
        if prev is None or len(cached_genres(item)) > len(cached_genres(prev)):
            unique[token] = item
    candidates = list(unique.values())
    needed_ids = {h.get('parentId') or h.get('id') for h in history if isinstance(h, dict)}
    needed_ids.discard(None)
    by_id = {}
    if needed_ids:
        for i in catalog:
            if isinstance(i, dict) and i.get('id') in needed_ids:
                by_id[i['id']] = i
        for i in candidates:
            if i.get('id') in needed_ids:
                by_id[i['id']] = i

    watched, weights, seeds = set(), {}, []
    for h in history:
        if not isinstance(h, dict):
            continue
        p = h.get('progress')
        p = p if isinstance(p, dict) else {}
        target = h.get('parentId') or h.get('id')
        item = by_id.get(target)
        if not item:
            continue
        pos = _num(p.get('position'), 0.0)
        dur = _num(p.get('duration'), 0.0)
        if pos > 0 or p.get('completed'):
            watched.add(target)
        if pos < 60 and not p.get('completed') and not h.get('favorite'):
            continue
        affinity = 1 + min(1, pos / max(1, dur)) + 2 * bool(h.get('favorite'))
        try:
            days = max(0, (today - dt.date.fromisoformat(str(p.get('updatedAt') or '')[:10])).days)
        except ValueError:
            days = 30
        affinity *= math.pow(.5, days / 90)
        gs_h = cached_genres(item)
        for genre in gs_h:
            weights[genre] = weights.get(genre, 0) + affinity
        if gs_h:
            seeds.append(item)

    def score(i):
        return (
            sum(weights.get(g, 0) for g in cached_genres(i))
            + min(10, _num(i.get('rating'), 0.0)) * .08
            + 1 / (1 + _num(i.get('globalRank'), 999.0))
        )

    shelves = []

    def shelf(i, title, rows, subtitle=''):
        rows = list(rows)[:20]
        if rows:
            shelves.append({'id': i, 'title': title, 'subtitle': subtitle, 'items': rows})

    fresh = [
        i for i in candidates
        if str(i.get('year') or '').isdigit() and today.year - 1 <= int(i['year']) <= today.year
        and ((today - dt.timedelta(days=365)).isoformat() <= i['releaseDate'] <= today.isoformat() if i.get('releaseDate') else int(i['year']) == today.year)
    ]
    fresh.sort(key=lambda i: (str(i.get('releaseDate') or i.get('year') or ''), -_num(i.get('globalRank'), 999.0)), reverse=True)

    charts = [e for e in (feed.get('charts') or []) if isinstance(e, dict)]
    parsed_weeks = []
    for entry in charts:
        raw_week = str(entry.get('week') or '').strip()[:10]
        try:
            parsed_weeks.append((dt.date.fromisoformat(raw_week), raw_week))
        except ValueError:
            continue
    week_date, week = max(parsed_weeks, default=(None, ''))
    chart_fresh = bool(week_date is not None and 0 <= (today - week_date).days <= 21)
    is_tmdb_chart = feed.get('chartSource') == 'tmdb' or (
        bool(charts) and all(c.get('source') == 'tmdb' for c in charts)
    )

    ranked = sorted(candidates, key=score, reverse=True)
    personal_by_kind = {'vod': [], 'series': []}
    by_genre = {}
    for i in ranked:
        gs = cached_genres(i)
        if not gs:
            continue
        k = i['kind']
        if i['id'] not in watched and len(personal_by_kind.get(k, ())) < 20:
            personal_by_kind[k].append(i)
        for g in gs:
            bucket = by_genre.setdefault((k, g), [])
            if len(bucket) < 20:
                bucket.append(i)

    top_genre_keys = sorted(weights, key=lambda g: weights[g], reverse=True)
    top_genre_labels = [GENRES[g] for g in top_genre_keys if g in GENRES][:3]

    for kind, label in [('vod', 'Filmler'), ('series', 'Diziler')]:
        if chart_fresh:
            rows, used = [], set()
            for meta in sorted(charts, key=lambda m: _num(m.get('rank'), 99)):
                if meta.get('kind') != kind or str(meta.get('week') or '').strip()[:10] != week:
                    continue
                item = match(meta)
                if item and item['id'] not in used:
                    rows.append(item)
                    used.add(item['id'])
            chart_subtitle = (
                'Haftalık trend listesi · ' + week
                if is_tmdb_chart
                else 'Netflix Türkiye Top 10 · ' + week + ' haftası'
            )
            shelf('turkey-' + kind, 'Türkiye’de Popüler ' + label, rows, chart_subtitle)
        shelf('new-' + kind, 'Yeni Çıkan ' + label, [i for i in fresh if i['kind'] == kind], 'Yayın yılı ve çıkış tarihine göre')
        if seeds:
            genre_hint = (' · ' + ', '.join(top_genre_labels[:2])) if top_genre_labels else ''
            personal_sub = seeds[0]['name'] + ' ve izleme geçmişine göre' + genre_hint
        else:
            personal_sub = 'Türler ve güncel keşif listeleriyle'
        shelf(
            'for-you-' + kind,
            'Sana Özel ' + label if weights else 'Keşfet: ' + label,
            personal_by_kind[kind],
            personal_sub,
        )

    # Order genre shelves dynamically by the user's watched genre affinity,
    # keeping canonical GENRES order as tie-breaker for unwatched genres.
    ordered_genres = sorted(
        GENRES.items(),
        key=lambda pair: (-weights.get(pair[0], 0.0), list(GENRES).index(pair[0])),
    )
    for genre, label in ordered_genres:
        promoted_sub = 'İzleme geçmişine göre öne çıkarıldı' if weights.get(genre, 0.0) > 0 else ''
        for kind, name in [('vod', 'Filmleri'), ('series', 'Dizileri')]:
            shelf('genre-' + kind + '-' + genre, label + ' ' + name, by_genre.get((kind, genre), []), promoted_sub)

    films = [i for i in fresh if i['kind'] == 'vod' and i['id'] not in watched and i.get('poster')][:4]
    shows = [i for i in fresh if i['kind'] == 'series' and i['id'] not in watched and i.get('poster')][:4]
    showcase = [i for pair in __import__('itertools').zip_longest(films, shows) for i in pair if i]
    if not showcase:
        fallback_vod = [i for i in ranked if i['kind'] == 'vod' and i.get('poster')][:4]
        fallback_series = [i for i in ranked if i['kind'] == 'series' and i.get('poster')][:4]
        showcase = [i for pair in __import__('itertools').zip_longest(fallback_vod, fallback_series) for i in pair if i]

    sources = [
        {'name': 'Cinemeta', 'url': CINEMETA + '/manifest.json'},
        {'name': 'Netflix Türkiye Top 10', 'url': NETFLIX},
    ]
    if feed.get('hasTmdb') or is_tmdb_chart:
        sources.append({'name': 'TMDB', 'url': 'https://www.themoviedb.org'})
    return {
        'shelves': shelves,
        'showcase': showcase,
        'updatedAt': feed.get('updatedAt'),
        'sources': sources,
        'personalized': bool(weights),
        'topGenres': top_genre_labels,
    }
