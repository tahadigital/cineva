#!/usr/bin/env python3
"""Mavie: local personal media, M3U/Xtream/XMLTV EPG catalog, state and playback service."""
from __future__ import annotations
import argparse, base64, collections, contextlib, datetime as dt, hashlib, html, http.client, http.cookies
import inspect, ipaddress, json, math, mimetypes, os, re, secrets, signal, socket, sqlite3, subprocess, sys
import threading, time, unicodedata, ssl, urllib.error, urllib.parse, urllib.request, zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from playback import (
    PlaybackManager,
    BITMAP_SUBTITLES,
    QUALITY_PRESETS as _PLAYBACK_QUALITY_PRESETS,
    SessionExpiredError,
    plan_playback,
    _infer_language as infer_subtitle_language,
)
import discovery
import local_media
import m3u
import sports
import subtitles as subtitles_mod
import thumbnails as thumbnails_mod

QUALITY_PRESETS = frozenset(_PLAYBACK_QUALITY_PRESETS) | frozenset({'original', 'max', '1080p', '720p'})


def configure_utf8_stdio():
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, 'reconfigure'):
            with contextlib.suppress(Exception):
                stream.reconfigure(encoding='utf-8', errors='replace')


configure_utf8_stdio()

ROOT = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent))
DATA = Path(os.environ.get('MAVIE_DATA_DIR') or os.environ.get('CINEVA_DATA_DIR') or os.environ.get('AKIS_DATA_DIR') or str(ROOT / 'data')).resolve()
DATA.mkdir(parents=True, exist_ok=True)
with contextlib.suppress(OSError):
    os.chmod(DATA, 0o700)
with contextlib.suppress(OSError):
    os.umask(0o077)
DB = DATA / 'state.sqlite3'
CONFIG_FILE = DATA / 'config.json'
PUBLIC = ROOT / 'public'
TV_DIR = ROOT / 'tv' / 'src'
MAX_JSON = 12 * 1024 * 1024
UA = 'VLC/3.0.21 LibVLC/3.0.21'
KINDS = ('live', 'vod', 'series')
ID_RE = re.compile(r'^(live|vod|series|episode):[A-Za-z0-9_-]{1,100}$')


class PlaybackError(RuntimeError):
    def __init__(self, message, mode=None, code=None):
        super().__init__(message)
        self.mode = mode
        self.code = code


def stamp(): return dt.datetime.now(dt.timezone.utc).isoformat()
def number(v, default=0):
    try:
        n = float(v)
        return n if math.isfinite(n) else default
    except (ValueError, TypeError, OverflowError): return default

def fold(s):
    s = str(s or '').translate(str.maketrans({'ı': 'i', 'İ': 'i'})).casefold()
    return ''.join(c for c in unicodedata.normalize('NFKD', s) if not unicodedata.combining(c))

def string(s, length=500): return html.unescape(str(s or ''))[:length]

def duration_seconds(value):
    if isinstance(value, str) and ':' in value:
        parts = value.split(':')
        if len(parts) <= 3:
            total = 0
            for part in parts: total = total * 60 + number(part)
            return total
    return number(value)


def codec_metadata(info):
    video = info.get('video') if isinstance(info.get('video'), dict) else {}
    audio = info.get('audio') if isinstance(info.get('audio'), dict) else {}
    return {'videoCodec': string(video.get('codec_name'), 40).lower(),
            'audioCodec': string(audio.get('codec_name'), 40).lower(),
            'pixelFormat': string(video.get('pix_fmt'), 40).lower()}


class DatabaseConnection(sqlite3.Connection):
    def __exit__(self, *args):
        try: return super().__exit__(*args)
        finally: self.close()


def connect():
    c = sqlite3.connect(DB, timeout=20, factory=DatabaseConnection)
    try:
        c.row_factory = sqlite3.Row
        c.execute('PRAGMA foreign_keys=ON')
        return c
    except BaseException:
        c.close()
        raise


def initialize():
    with connect() as c:
        c.executescript('''
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS items(id TEXT PRIMARY KEY, kind TEXT NOT NULL, provider_id TEXT NOT NULL,
          name TEXT NOT NULL, search TEXT NOT NULL, poster TEXT DEFAULT '', category_id TEXT DEFAULT '',
          category_name TEXT DEFAULT '', year TEXT DEFAULT '', rating REAL DEFAULT 0, extension TEXT DEFAULT '',
          added REAL DEFAULT 0, extra TEXT DEFAULT '{}');
        CREATE INDEX IF NOT EXISTS items_kind_category ON items(kind,category_id);
        CREATE INDEX IF NOT EXISTS items_added ON items(kind,added DESC);
        CREATE INDEX IF NOT EXISTS items_name ON items(kind,name);
        CREATE INDEX IF NOT EXISTS items_parent ON items(kind,json_extract(extra,'$.parentId'));
        CREATE TABLE IF NOT EXISTS categories(id TEXT NOT NULL,kind TEXT NOT NULL,name TEXT NOT NULL,PRIMARY KEY(id,kind));
        CREATE TABLE IF NOT EXISTS favorites(item_id TEXT PRIMARY KEY,created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS progress(item_id TEXT PRIMARY KEY,position REAL NOT NULL,duration REAL NOT NULL,completed INTEGER DEFAULT 0,updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS playlists(id TEXT PRIMARY KEY,name TEXT NOT NULL,created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS playlist_items(playlist_id TEXT NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,item_id TEXT NOT NULL,position INTEGER NOT NULL,PRIMARY KEY(playlist_id,item_id));
        CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT);
        CREATE TABLE IF NOT EXISTS media_tracks(item_id TEXT PRIMARY KEY,data TEXT NOT NULL,updated REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS track_preferences(item_id TEXT PRIMARY KEY,data TEXT NOT NULL,updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS devices(token_hash TEXT PRIMARY KEY,created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS profiles(id TEXT PRIMARY KEY,name TEXT NOT NULL,avatar_color TEXT NOT NULL,is_kids INTEGER DEFAULT 0,pin_hash TEXT DEFAULT '',created_at TEXT NOT NULL,age_limit INTEGER DEFAULT 18);
        CREATE TABLE IF NOT EXISTS profile_snapshots(profile_id TEXT PRIMARY KEY,data TEXT NOT NULL);
        ''')
        cols = {r[1] for r in c.execute('PRAGMA table_info(profiles)')}
        if 'age_limit' not in cols:
            c.execute('ALTER TABLE profiles ADD COLUMN age_limit INTEGER DEFAULT 18')
        c.execute('UPDATE profiles SET age_limit=7 WHERE is_kids=1 AND (age_limit IS NULL OR age_limit>=18)')
        c.execute("INSERT OR IGNORE INTO profiles(id,name,avatar_color,is_kids,pin_hash,created_at,age_limit) VALUES('default','Ana Profil','#7C3AED',0,'',datetime('now'),18)")
    os.chmod(DB, 0o600)


def meta_get(key, default=None):
    with connect() as c: r = c.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
    if not r: return default
    try: return json.loads(r[0])
    except (ValueError, TypeError): return default


def meta_set(key, value):
    with connect() as c: c.execute('INSERT OR REPLACE INTO meta VALUES(?,?)', (key, json.dumps(value)))


def load_config():
    try: return json.loads(CONFIG_FILE.read_text(encoding='utf-8', errors='replace'))
    except (OSError, ValueError): return {}


def save_config(c):
    tmp = CONFIG_FILE.with_suffix('.tmp')
    tmp.write_text(json.dumps(c, ensure_ascii=False), encoding='utf-8')
    os.chmod(tmp, 0o600)
    tmp.replace(CONFIG_FILE)


def validate_host(value):
    u = urllib.parse.urlsplit(str(value).strip())
    if u.scheme not in ('http', 'https') or not u.hostname or u.username or u.password or u.query or u.fragment:
        raise ValueError('Sunucu adresini http:// veya https:// ile girin.')
    try: _ = u.port
    except ValueError: raise ValueError('Sunucu portu geçersiz.') from None
    return urllib.parse.urlunsplit((u.scheme, u.netloc, u.path.rstrip('/'), '', ''))


def validate_source_url(value):
    u = urllib.parse.urlsplit(str(value).strip())
    if u.scheme not in ('http', 'https') or not u.hostname or u.username or u.password or u.fragment:
        raise ValueError('Kaynak adresini http:// veya https:// ile girin.')
    try: _ = u.port
    except ValueError: raise ValueError('Kaynak portu geçersiz.') from None
    return urllib.parse.urlunsplit((u.scheme, u.netloc, u.path, u.query, ''))


_SENSITIVE_QUERY_KEYS = frozenset({'username', 'password', 'token', 'pass', 'pwd', 'auth', 'key', 'apikey', 'api_key'})


def redact_url_credentials(url):
    raw = str(url or '').strip()
    if not raw:
        return ''
    try:
        u = urllib.parse.urlsplit(raw)
    except ValueError:
        return ''
    netloc = u.hostname or ''
    if ':' in netloc:
        netloc = f'[{netloc}]'
    try:
        if u.port is not None:
            netloc = f'{netloc}:{u.port}'
    except ValueError:
        pass
    q = [
        (k, 'REDACTED' if k.lower() in _SENSITIVE_QUERY_KEYS else v)
        for k, v in urllib.parse.parse_qsl(u.query, keep_blank_values=True)
    ]
    return urllib.parse.urlunsplit((u.scheme, netloc, u.path, urllib.parse.urlencode(q), u.fragment))


_RFC1918_NETWORKS = (
    ipaddress.IPv4Network('10.0.0.0/8'),
    ipaddress.IPv4Network('172.16.0.0/12'),
    ipaddress.IPv4Network('192.168.0.0/16'),
)
_lan_override_tls = threading.local()


def _allow_lan_sources():
    override = getattr(_lan_override_tls, 'allow_lan', None)
    if override is not None:
        return bool(override)
    env_val = os.environ.get('MAVIE_ALLOW_LAN_SOURCES', '').strip().lower()
    if env_val in ('1', 'true', 'yes', 'on'):
        return True
    prov = globals().get('provider')
    if prov is not None and isinstance(getattr(prov, 'config', None), dict):
        return bool(prov.config.get('allowLanSources'))
    return False


@contextlib.contextmanager
def _lan_override(enabled):
    prev = getattr(_lan_override_tls, 'allow_lan', None)
    _lan_override_tls.allow_lan = enabled
    try:
        yield
    finally:
        _lan_override_tls.allow_lan = prev


def safe_public_url(url):
    u = urllib.parse.urlsplit(url)
    if u.scheme not in ('http', 'https') or not u.hostname or u.username or u.password:
        raise ValueError('Geçersiz kaynak adresi.')
    try:
        port = u.port
    except ValueError:
        raise ValueError('Geçersiz kaynak portu.') from None
    allow_lan = _allow_lan_sources()
    try:
        addresses = socket.getaddrinfo(u.hostname, port or (443 if u.scheme == 'https' else 80), type=socket.SOCK_STREAM)
        for a in addresses:
            raw_ip = str(a[4][0]).split('%', 1)[0]
            try:
                ip = ipaddress.ip_address(raw_ip)
            except ValueError:
                raise ValueError('Geçersiz kaynak adresi.') from None
            target_ip = getattr(ip, 'ipv4_mapped', None) or ip
            if target_ip.is_loopback or target_ip.is_link_local or target_ip.is_multicast or target_ip.is_unspecified:
                raise ValueError('Yerel ağ adresi kaynak olarak kullanılamaz.')
            if target_ip.is_global:
                continue
            if allow_lan and isinstance(target_ip, ipaddress.IPv4Address) and any(target_ip in net for net in _RFC1918_NETWORKS):
                continue
            raise ValueError('Yerel ağ adresi kaynak olarak kullanılamaz.')
    except socket.gaierror: raise ValueError('Kaynak sunucusu bulunamadı.') from None
    return url


class SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        safe_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


TLS_CONTEXT = ssl.create_default_context(cafile='/etc/ssl/cert.pem' if Path('/etc/ssl/cert.pem').exists() else None)
OPENER = urllib.request.build_opener(SafeRedirect(), urllib.request.HTTPSHandler(context=TLS_CONTEXT))


def _http_error_message(code):
    if code == 401:
        return 'Kaynak sunucu kimlik doğrulamasını reddetti (HTTP 401). Bilgilerinizi kontrol edin.'
    if code == 403:
        return 'Kaynak sunucu erişimi reddetti (HTTP 403).'
    if code == 404:
        return 'İstenen katalog veya M3U adresi sunucuda bulunamadı (HTTP 404).'
    if code == 429:
        return 'Kaynak sunucu çok fazla istek nedeniyle geçici sınırlama uyguladı (HTTP 429). Kısa süre sonra yeniden deneyin.'
    if 500 <= code < 600 or code == 408:
        return f'Kaynak sunucu geçici bir hata döndürdü (HTTP {code}). Biraz sonra yeniden deneyin.'
    return f'Kaynak sunucu isteği reddetti (HTTP {code}).'


def _gunzip_limited(raw_bytes, max_bytes, content_encoding=''):
    enc = str(content_encoding or '').lower()
    if 'gzip' not in enc and raw_bytes[:2] != b'\x1f\x8b':
        return raw_bytes
    dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
    chunks = []
    total = 0
    view = memoryview(raw_bytes)
    for offset in range(0, len(raw_bytes), 65536):
        part = dec.decompress(view[offset:offset + 65536], max_bytes - total + 1)
        total += len(part)
        if total > max_bytes:
            raise ValueError('Sunucu yanıtı açıldığında çok büyük.')
        chunks.append(part)
    tail = dec.flush(max_bytes - total + 1)
    total += len(tail)
    if total > max_bytes:
        raise ValueError('Sunucu yanıtı açıldığında çok büyük.')
    chunks.append(tail)
    return b''.join(chunks)


def remote(url, timeout=35, headers=None):
    safe_public_url(url)
    return OPENER.open(urllib.request.Request(url, headers={'User-Agent': UA, **(headers or {})}), timeout=timeout)


def remote_read(url, timeout=35, headers=None, max_bytes=30 * 1024 * 1024, retries=2):
    req_headers = {'Accept-Encoding': 'gzip', **(headers or {})}
    retryable_codes = (408, 429, 500, 502, 503, 504)
    started = time.monotonic()
    for attempt in range(retries + 1):
        remaining = timeout if attempt == 0 else max(1.0, timeout - (time.monotonic() - started))
        try:
            with remote(url, timeout=remaining, headers=req_headers) as r:
                resp_headers = getattr(r, 'headers', None)
                cl = resp_headers.get('Content-Length') if resp_headers else None
                if cl is not None:
                    try:
                        if int(cl) > max_bytes:
                            raise ValueError('Sunucu yanıtı çok büyük.')
                    except ValueError as ve:
                        if 'çok büyük' in str(ve):
                            raise
                raw = r.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    raise ValueError('Sunucu yanıtı çok büyük.')
                enc = resp_headers.get('Content-Encoding', '') if resp_headers else ''
                return _gunzip_limited(raw, max_bytes, enc)
        except urllib.error.HTTPError as err:
            code = err.code
            err.close()
            if code not in retryable_codes or attempt >= retries or (time.monotonic() - started) >= timeout:
                raise RuntimeError(_http_error_message(code)) from None
        except TimeoutError:
            if attempt >= retries or (time.monotonic() - started) >= timeout:
                raise RuntimeError('Kaynak sunucu zaman aşımına uğradı. Ağ bağlantısını kontrol edip yeniden deneyin.') from None
        except (urllib.error.URLError, http.client.HTTPException, OSError) as err:
            is_timeout = isinstance(getattr(err, 'reason', None), TimeoutError)
            if attempt >= retries or (is_timeout and (time.monotonic() - started) >= timeout):
                if is_timeout:
                    raise RuntimeError('Kaynak sunucu zaman aşımına uğradı. Ağ bağlantısını kontrol edip yeniden deneyin.') from None
                raise RuntimeError('Sunucuya ulaşılamadı. Ağ bağlantısını kontrol edip yeniden deneyin.') from None
        except (zlib.error, EOFError):
            if attempt >= retries or (time.monotonic() - started) >= timeout:
                raise RuntimeError('Sunucu geçerli sıkıştırılmış veri göndermedi.') from None
        time.sleep(0.3 if attempt == 0 else 0.8)


class Provider:
    def __init__(self, config): self.config = config
    @property
    def mode(self):
        if self.config.get('type') == 'demo': return 'demo'
        if self.config.get('type') == 'local' and self.config.get('localDir'): return 'local'
        if self.config.get('type') == 'm3u' and self.config.get('m3uUrl'): return 'm3u'
        if all(self.config.get(k) for k in ('host', 'username', 'password')): return 'xtream'
        return 'none'
    @property
    def configured(self): return self.mode != 'none'
    def api(self, action=None, **kwargs):
        if self.mode != 'xtream': raise ValueError('Bu işlem yalnızca Xtream sunucu bağlantısında kullanılabilir.')
        q = {'username': self.config['username'], 'password': self.config['password']}
        if action: q['action'] = action
        q.update(kwargs)
        try:
            payload = remote_read(
                self.config['host'] + '/player_api.php?' + urllib.parse.urlencode(q),
                timeout=60,
                max_bytes=200 * 1024 * 1024,
            )
            return json.loads(payload.decode('utf-8-sig', errors='replace'))
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise RuntimeError('Sunucu geçerli katalog verisi göndermedi.') from None
    def account(self):
        if self.mode == 'demo':
            return {'status': 'Demo', 'expires': None, 'maxConnections': 1, 'activeConnections': 0}
        if self.mode in ('m3u', 'local'):
            return {'status': 'Active', 'expires': None, 'maxConnections': 1, 'activeConnections': 0}
        d = self.api()
        u = d.get('user_info', {}) if isinstance(d, dict) else {}
        if str(u.get('auth')) != '1': raise ValueError('Kullanıcı adı veya şifresi doğrulanamadı.')
        exp = number(u.get('exp_date'))
        return {'status': string(u.get('status')), 'expires': dt.datetime.fromtimestamp(exp, dt.timezone.utc).isoformat() if exp else None,
                'maxConnections': int(number(u.get('max_connections'), 1)), 'activeConnections': int(number(u.get('active_cons')))}
    def source(self, row, hls=False):
        try: extra = json.loads(row['extra'])
        except (ValueError, TypeError): extra = {}
        local_path = extra.get('localPath')
        if isinstance(local_path, str) and local_path:
            return 'local://' + local_path
        direct_url = extra.get('sourceUrl')
        if isinstance(direct_url, str) and direct_url.startswith(('http://', 'https://')):
            return direct_url
        if self.mode != 'xtream': raise ValueError('Bu içerik için doğrudan yayın adresi bulunamadı.')
        kind = row['kind']
        folder = {'live': 'live', 'vod': 'movie', 'episode': 'series'}.get(kind)
        if not folder: raise ValueError('Dizi sayfasından bir bölüm seçin.')
        ext = 'm3u8' if kind == 'live' and hls else ('ts' if kind == 'live' else (row['extension'] or 'mp4'))
        ext = ext if re.fullmatch(r'[A-Za-z0-9]{1,8}', ext) else 'mp4'
        return '/'.join([self.config['host'], folder, urllib.parse.quote(self.config['username'], safe=''), urllib.parse.quote(self.config['password'], safe=''), urllib.parse.quote(row['provider_id'], safe='') + '.' + ext])


provider = Provider(load_config())
sync_lock = threading.Lock()
sync_state_lock = threading.Lock()
sync_state = {'syncing': False, 'error': None}
profile_lock = threading.RLock()
play_lock = threading.Lock()
resource_lock = threading.RLock()


def get_sync_state():
    with sync_state_lock:
        return dict(sync_state)
media_sessions = {}
internal_sources = {}
_pending_segment_hooks = {}
play_clients = {}
latest_play_request = 0
multiview_slot_requests = {}
playback = None
subtitle_store = subtitles_mod.SubtitleStore()


def _get_ffmpeg_path():
    pb = playback
    if pb is None:
        return None
    for attr in ('ffmpeg_path', '_ffmpeg'):
        val = getattr(pb, attr, None)
        if isinstance(val, (str, Path)) and val:
            return str(val)
    return None


def _create_thumbnail_store():
    return thumbnails_mod.ThumbnailStore(_get_ffmpeg_path)


thumbnail_store = _create_thumbnail_store()


def _reset_thumbnail_store():
    global thumbnail_store
    old = thumbnail_store
    thumbnail_store = _create_thumbnail_store()
    if old is not None:
        with contextlib.suppress(Exception):
            old.close()


def _account_max_connections():
    """Return configured account maxConnections (conservative default: 1)."""
    acct = meta_get('account', {})
    if isinstance(acct, dict):
        try:
            val = int(number(acct.get('maxConnections'), 1))
            if val >= 1:
                return val
        except (ValueError, TypeError):
            pass
    return 1


def _on_playback_segment_ready(sid, directory, packaging, seg_path, seg_start, seg_end, actual_start_offset):
    with resource_lock:
        s = media_sessions.get(sid)
        item_id = s.get('item') if s else None
        if not item_id:
            if len(_pending_segment_hooks) >= 16 and sid not in _pending_segment_hooks:
                _pending_segment_hooks.pop(next(iter(_pending_segment_hooks)), None)
            bucket = _pending_segment_hooks.setdefault(sid, [])
            if len(bucket) < 8:
                bucket.append((directory, packaging, seg_path, seg_start, seg_end, actual_start_offset))
            return
    store = thumbnail_store
    if store is not None:
        store.harvest_segment_async(
            item_id,
            seg_path,
            seg_start,
            seg_end,
            actual_start_offset=actual_start_offset,
            packaging=packaging,
            directory=directory,
        )
HTTP_PORT = 8844
PAIR_CODE = f'{secrets.randbelow(1000000):06d}'
pair_attempts = collections.defaultdict(list)
image_locks = [threading.Lock() for _ in range(16)]


def normalize_item(d, kind, cats, parent=None):
    pid = string(d.get('series_id') if kind == 'series' else d.get('stream_id', d.get('id')), 100)
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', pid): return None
    name = string(d.get('name') or d.get('title') or f'İsimsiz {pid}')
    cat = string(d.get('category_id'), 100)
    if parent: cat = parent['category_id']
    inf = d.get('info') if isinstance(d.get('info'), dict) else {}
    poster = string(d.get('stream_icon') or d.get('cover') or inf.get('movie_image') or (parent['poster'] if parent else ''), 3000)
    year = string(d.get('year') or (d.get('releaseDate') or d.get('release_date') or '')[:4], 10)
    if not re.fullmatch(r'\d{4}', year):
        match = re.search(r'\b((?:19|20)\d{2})\b', name)
        year = match[1] if match else ''
    extra = {'duration': duration_seconds(inf.get('duration_secs') or inf.get('duration') or d.get('duration')),
             'plot': string(d.get('plot') or inf.get('plot'), 12000), 'genre': string(d.get('genre') or inf.get('genre')),
             'cast': string(d.get('cast') or inf.get('cast'), 2000), 'director': string(d.get('director') or inf.get('director'))}
    tmdb = string(d.get('tmdb') or d.get('tmdb_id') or inf.get('tmdb_id') or inf.get('tmdb'), 40)
    imdb = string(d.get('imdb_id') or d.get('imdb') or inf.get('imdb_id') or inf.get('imdb'), 40)
    if tmdb: extra['tmdbId'] = tmdb
    if imdb: extra['imdbId'] = imdb
    extra.update(codec_metadata(inf))
    if parent: extra.update({'parentId': parent['id'], 'season': int(number(d.get('season'))), 'episode': int(number(d.get('episode_num'))), 'seriesName': parent['name']})
    return (f'{kind}:{pid}', kind, pid, name, fold(name), poster, cat, cats.get(cat, parent['category_name'] if parent else 'Diğer'),
            year, max(0, min(10, number(d.get('rating') or inf.get('rating')))), string(d.get('container_extension') or ('m3u8' if kind == 'live' else 'mp4'), 12),
            number(d.get('added') or d.get('last_modified')), json.dumps(extra, ensure_ascii=False))


UPSERT_ITEM = '''INSERT INTO items VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET kind=excluded.kind,provider_id=excluded.provider_id,name=excluded.name,search=excluded.search,poster=excluded.poster,category_id=excluded.category_id,category_name=excluded.category_name,year=excluded.year,rating=excluded.rating,extension=excluded.extension,added=excluded.added,extra=excluded.extra'''


_prefetch_lock = threading.Lock()
_prefetched_m3u = None


def _set_prefetched_m3u(url, parsed):
    global _prefetched_m3u
    with _prefetch_lock:
        _prefetched_m3u = {'url': url, 'parsed': parsed, 'ts': time.monotonic()}


def _pop_prefetched_m3u(url):
    global _prefetched_m3u
    with _prefetch_lock:
        entry = _prefetched_m3u
        _prefetched_m3u = None
    if entry and entry['url'] == url and time.monotonic() - entry['ts'] < 60.0:
        return entry['parsed']
    return None


def sync_catalog(_acquired=False):
    global _library_version
    if not _acquired and not sync_lock.acquire(blocking=False): return
    with sync_state_lock:
        sync_state.update(syncing=True, error=None)
    try:
        allrows, catrows = [], []
        if provider.mode == 'demo':
            account = provider.account()
            seen_cats = {}
            for item in m3u.DEMO_CATALOG:
                cid, cname, kind = item['category_id'], item['category_name'], item['kind']
                seen_cats[(cid, kind)] = cname
                extra = {**item['extra'], 'sourceUrl': item['url']}
                allrows.append((item['id'], kind, item['provider_id'], item['name'], fold(item['name']),
                                item['poster'], cid, cname, item['year'], item['rating'], item['extension'],
                                time.time(), json.dumps(extra, ensure_ascii=False)))
            catrows = [(cid, kind, cname) for (cid, kind), cname in seen_cats.items()]
        elif provider.mode == 'local':
            account = provider.account()
            scanned = local_media.scan_local_folder(provider.config['localDir'])
            catrows = [(cid, 'vod', cname) for cid, cname in scanned['categories'].items()]
            for item in scanned['items']:
                extra = {'localPath': item['localPath'], 'subtitles': item['subtitles']}
                allrows.append((item['id'], 'vod', item['provider_id'], item['name'], fold(item['name']),
                                '', item['category_id'], item['category_name'], item['year'], 0.0,
                                item['extension'], item['added'], json.dumps(extra, ensure_ascii=False)))
        elif provider.mode == 'm3u':
            account = provider.account()
            parsed = _pop_prefetched_m3u(provider.config['m3uUrl'])
            if parsed is None:
                raw = remote_read(provider.config['m3uUrl'], timeout=60, max_bytes=200 * 1024 * 1024)
                parsed = m3u.parse_m3u(raw.decode('utf-8-sig', errors='replace'))
            if parsed.get('epgUrl') and not provider.config.get('epgUrl'):
                try:
                    valid_epg = validate_source_url(parsed['epgUrl'])
                except ValueError:
                    valid_epg = ''
                if valid_epg:
                    provider.config['discoveredEpgUrl'] = valid_epg
                    save_config(provider.config)
            seen_cats = {}
            now_ts = time.time()
            for item in parsed['items']:
                cid, cname, kind = item['category_id'], item['category_name'], item['kind']
                seen_cats[(cid, kind)] = cname
                extra = {'sourceUrl': item['url'], 'tvgId': item.get('tvg_id', '')}
                allrows.append((item['id'], kind, item['provider_id'], item['name'], fold(item['name']),
                                item['poster'], cid, cname, '', 0.0, item['extension'],
                                now_ts, json.dumps(extra, ensure_ascii=False)))
            catrows = [(cid, kind, cname) for (cid, kind), cname in seen_cats.items()]
        else:
            account = provider.account()
            if fold(account['status']) != 'active': raise ValueError('Hesap aktif görünmüyor. Sağlayıcınızla kontrol edin.')
            for kind in KINDS:
                prefix = {'live': 'live', 'vod': 'vod', 'series': 'series'}[kind]
                cs = provider.api('get_' + prefix + '_categories')
                if not isinstance(cs, list): raise ValueError('Sunucu kategorileri alınamadı. Mevcut katalog korundu.')
                cats = {string(x.get('category_id'), 100): string(x.get('category_name')) for x in cs if isinstance(x, dict)}
                catrows.extend((cid, kind, name) for cid, name in cats.items())
                action = {'live': 'get_live_streams', 'vod': 'get_vod_streams', 'series': 'get_series'}[kind]
                rows = provider.api(action)
                if not isinstance(rows, list): raise ValueError('Sunucu kataloğu alınamadı. Mevcut katalog korundu.')
                for d in rows:
                    if isinstance(d, dict):
                        row = normalize_item(d, kind, cats)
                        if row: allrows.append(row)
        if provider.mode in ('m3u', 'xtream') and not allrows:
            raise ValueError('Kaynakta oynatılabilir içerik bulunamadı. Mevcut katalog korundu.')
        with connect() as c:
            # Atomic replacement; favorites/progress/list references survive refreshes.
            c.execute("DELETE FROM items WHERE kind != 'episode'")
            c.execute('DELETE FROM categories')
            c.executemany('INSERT OR REPLACE INTO categories VALUES(?,?,?)', catrows)
            c.executemany(UPSERT_ITEM, allrows)
            c.execute('INSERT OR REPLACE INTO meta VALUES(?,?)', ('catalog_updated', json.dumps(stamp())))
            c.execute('INSERT OR REPLACE INTO meta VALUES(?,?)', ('account', json.dumps(account)))
        with _home_lock:
            _library_version += 1
    except Exception as e:
        with sync_state_lock:
            if isinstance(e, (ValueError, RuntimeError)):
                sync_state['error'] = str(e)
            elif isinstance(e, urllib.error.HTTPError):
                sync_state['error'] = _http_error_message(e.code)
            elif isinstance(e, (urllib.error.URLError, TimeoutError, http.client.HTTPException, OSError)):
                sync_state['error'] = 'Kaynağa ulaşılamadı. Ağ bağlantısını kontrol edip mevcut içeriklerle devam edin.'
            else:
                sync_state['error'] = 'Katalog güncellenemedi. Mevcut içerikler korundu.'
    finally:
        with sync_state_lock:
            sync_state['syncing'] = False
        sync_lock.release()


def launch_sync():
    if not sync_lock.acquire(blocking=False):
        return False
    with sync_state_lock:
        sync_state.update(syncing=True, error=None)
    try:
        threading.Thread(target=sync_catalog, args=(True,), daemon=True, name='catalog-sync').start()
        return True
    except BaseException:
        with sync_state_lock:
            sync_state['syncing'] = False
        sync_lock.release()
        raise


ITEM_SELECT = '''SELECT i.*,f.item_id IS NOT NULL AS favorite,p.position AS p_position,p.duration AS p_duration,p.completed AS p_completed,p.updated_at AS p_updated FROM items i LEFT JOIN favorites f ON f.item_id=i.id LEFT JOIN progress p ON p.item_id=i.id'''


def item_json(r, extra=None):
    if extra is None: extra = json.loads(r['extra'])
    p = None if r['p_updated'] is None else {'position': r['p_position'], 'duration': r['p_duration'], 'completed': bool(r['p_completed']), 'updatedAt': r['p_updated']}
    return {'id': r['id'], 'kind': r['kind'], 'providerId': r['provider_id'], 'name': r['name'], 'poster': r['poster'],
            'categoryId': r['category_id'], 'categoryName': r['category_name'], 'year': r['year'], 'rating': r['rating'],
            'extension': r['extension'], 'added': r['added'], 'favorite': bool(r['favorite']), 'progress': p,
            **{k: v for k, v in extra.items() if k in ('episode', 'season', 'parentId', 'seriesName', 'duration', 'videoCodec', 'audioCodec', 'pixelFormat')}}


def get_row(iid):
    if not ID_RE.fullmatch(iid): raise ValueError('İçerik kimliği geçersiz.')
    with connect() as c: r = c.execute(ITEM_SELECT + ' WHERE i.id=?', (iid,)).fetchone()
    if not r: raise ValueError('İçerik katalogda bulunamadı. Kataloğu yenileyin.')
    return r


def counts():
    with connect() as c: rows = c.execute('SELECT kind,count(*) n FROM items GROUP BY kind').fetchall()
    result = {k: 0 for k in KINDS}
    result.update({r['kind']: r['n'] for r in rows if r['kind'] in KINDS})
    return result


_ADULT_RE = re.compile(r'(?:^|\W)(?:\+18|18\+)(?=$|\W)|\b(?:adult|yetişkin|yetiskin|erotic|erotik|xxx|porn|korku|horror)\b', re.I)
_EXPLICIT_ADULT_RE = re.compile(r'(?:^|\W)(?:\+18|18\+)(?=$|\W)|\b(?:adult|yetişkin|yetiskin|erotic|erotik|xxx|porn|nsfw)\b', re.I)
_MATURE_16_RE = re.compile(r'(?:^|\W)(?:\+16|16\+)(?=$|\W)|\b(?:korku|horror|slasher|gore|vahşet|vahset|kanlı|kanli)\b', re.I)
_TEEN_13_RE = re.compile(r'(?:^|\W)(?:\+13|13\+)(?=$|\W)|\b(?:gerilim|thriller|suç|suc|crime|savaş|savas|şiddet|siddet|violence)\b', re.I)


def normalize_age_limit(raw_age=None, is_kids=False):
    if raw_age is not None and raw_age != '':
        try:
            n = int(raw_age)
            if n <= 7: return 7
            if n <= 13: return 13
            if n <= 16: return 16
            return 18
        except (ValueError, TypeError):
            pass
    return 7 if is_kids else 18


def content_allowed_for_age(name='', category_name='', genres='', age_limit=18, is_kids=False):
    limit = 7 if (is_kids and age_limit > 7) else normalize_age_limit(age_limit, is_kids)
    if limit >= 18:
        return True
    if isinstance(genres, (list, tuple, set)):
        genres_text = ', '.join(str(g) for g in genres)
    else:
        genres_text = str(genres or '')
    parts = (str(name or ''), str(category_name or ''), genres_text)
    for part in parts:
        if not part:
            continue
        if _EXPLICIT_ADULT_RE.search(part):
            return False
        if limit <= 13 and _MATURE_16_RE.search(part):
            return False
        if limit <= 7 and (_ADULT_RE.search(part) or _TEEN_13_RE.search(part)):
            return False
    return True


def item_allowed_for_profile(item, prof=None):
    prof = prof or active_profile()
    return content_allowed_for_age(
        item.get('name', ''),
        item.get('categoryName', ''),
        item.get('genres') or item.get('genre') or '',
        age_limit=prof.get('ageLimit', 18),
        is_kids=bool(prof.get('isKids', False)),
    )


def category_allowed_for_profile(cat_name, prof=None):
    prof = prof or active_profile()
    return content_allowed_for_age(
        cat_name,
        cat_name,
        '',
        age_limit=prof.get('ageLimit', 18),
        is_kids=bool(prof.get('isKids', False)),
    )


def _hash_pin(pin):
    pin_str = str(pin or '').strip()
    if not pin_str:
        return ''
    if not re.fullmatch(r'\d{4,8}', pin_str):
        raise ValueError('Profil PIN kodu 4-8 rakamdan oluşmalıdır.')
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac('sha256', pin_str.encode('utf-8'), salt, 100000)
    return salt.hex() + ':' + digest.hex()


def _verify_pin(pin, stored):
    if not stored:
        return True
    try:
        salt_hex, digest_hex = stored.split(':', 1)
        check = hashlib.pbkdf2_hmac('sha256', str(pin or '').strip().encode('utf-8'), bytes.fromhex(salt_hex), 100000)
        return secrets.compare_digest(check.hex(), digest_hex)
    except (ValueError, TypeError):
        return False


def active_profile_id():
    return meta_get('active_profile', 'default') or 'default'


def active_profile():
    pid = active_profile_id()
    with connect() as c:
        row = c.execute('SELECT id,name,avatar_color,is_kids,pin_hash,age_limit FROM profiles WHERE id=?', (pid,)).fetchone()
    if not row:
        return {'id': 'default', 'name': 'Ana Profil', 'avatarColor': '#7C3AED', 'isKids': False, 'ageLimit': 18, 'hasPin': False}
    is_kids = bool(row['is_kids'])
    age_limit = normalize_age_limit(row['age_limit'], is_kids)
    return {'id': row['id'], 'name': row['name'], 'avatarColor': row['avatar_color'], 'isKids': is_kids or age_limit <= 7, 'ageLimit': age_limit, 'hasPin': bool(row['pin_hash'])}


def list_profiles():
    with connect() as c:
        rows = c.execute('SELECT id,name,avatar_color,is_kids,pin_hash,age_limit,created_at FROM profiles ORDER BY CASE WHEN id="default" THEN 0 ELSE 1 END, created_at').fetchall()
    cur = active_profile_id()
    out = []
    for r in rows:
        is_kids = bool(r['is_kids'])
        age_limit = normalize_age_limit(r['age_limit'], is_kids)
        out.append({'id': r['id'], 'name': r['name'], 'avatarColor': r['avatar_color'], 'isKids': is_kids or age_limit <= 7, 'ageLimit': age_limit, 'hasPin': bool(r['pin_hash']), 'active': r['id'] == cur})
    return out


def _dump_profile_tables(c):
    return {
        'favorites': [dict(r) for r in c.execute('SELECT * FROM favorites')],
        'progress': [dict(r) for r in c.execute('SELECT * FROM progress')],
        'playlists': [dict(r) for r in c.execute('SELECT * FROM playlists')],
        'playlistItems': [dict(r) for r in c.execute('SELECT * FROM playlist_items')],
        'trackPreferences': [dict(r) for r in c.execute('SELECT * FROM track_preferences')],
    }


def _restore_profile_tables(c, snap):
    for table in ('playlist_items', 'playlists', 'favorites', 'progress', 'track_preferences'):
        c.execute('DELETE FROM ' + table)
    for r in snap.get('favorites', []):
        c.execute('INSERT OR IGNORE INTO favorites VALUES(?,?)', (r['item_id'], r['created_at']))
    for r in snap.get('progress', []):
        c.execute('INSERT OR REPLACE INTO progress VALUES(?,?,?,?,?)', (r['item_id'], r['position'], r['duration'], r['completed'], r['updated_at']))
    for r in snap.get('playlists', []):
        c.execute('INSERT OR IGNORE INTO playlists VALUES(?,?,?)', (r['id'], r['name'], r['created_at']))
    for r in snap.get('playlistItems', []):
        c.execute('INSERT OR IGNORE INTO playlist_items VALUES(?,?,?)', (r['playlist_id'], r['item_id'], r['position']))
    for r in snap.get('trackPreferences', []):
        c.execute('INSERT OR REPLACE INTO track_preferences VALUES(?,?,?)', (r['item_id'], r['data'], r['updated_at']))


def switch_profile(target_id, pin=''):
    with connect() as c:
        row = c.execute('SELECT id,pin_hash FROM profiles WHERE id=?', (target_id,)).fetchone()
    if not row:
        raise ValueError('Profil bulunamadı.')
    pre_pin_hash = row['pin_hash']
    if pre_pin_hash and not _verify_pin(pin, pre_pin_hash):
        raise ValueError('Profil PIN kodu hatalı.')
    with profile_lock:
        current_id = active_profile_id()
        with connect() as c:
            row = c.execute('SELECT id,pin_hash FROM profiles WHERE id=?', (target_id,)).fetchone()
            if not row:
                raise ValueError('Profil bulunamadı.')
            if row['pin_hash'] != pre_pin_hash and row['pin_hash'] and not _verify_pin(pin, row['pin_hash']):
                raise ValueError('Profil PIN kodu hatalı.')
            if target_id == current_id:
                return active_profile()
            c.execute('INSERT OR REPLACE INTO profile_snapshots VALUES(?,?)', (current_id, json.dumps(_dump_profile_tables(c), ensure_ascii=False)))
            snap_row = c.execute('SELECT data FROM profile_snapshots WHERE profile_id=?', (target_id,)).fetchone()
            snap = json.loads(snap_row['data']) if snap_row else {}
            _restore_profile_tables(c, snap)
            c.execute('INSERT OR REPLACE INTO meta VALUES(?,?)', ('active_profile', json.dumps(target_id)))
        return active_profile()


def surprise_pick():
    data = home()
    watched_ids = {i['id'] for i in data.get('continueWatching', [])}
    candidates = []
    for shelf in data.get('discovery', {}).get('shelves', []):
        if shelf['id'].startswith(('for-you-', 'trending-', 'new-')):
            for item in shelf.get('items', []):
                if item['id'] not in watched_ids and item['kind'] in ('vod', 'series'):
                    candidates.append(item)
    if not candidates:
        candidates = [i for i in data.get('recent', []) if i['kind'] in ('vod', 'series')]
    if not candidates:
        raise ValueError('Önerilecek içerik bulunamadı. Kütüphaneyi yenileyin.')
    # Weight higher-rated top picks and pick deterministically or randomly among top 12.
    pool = sorted({c['id']: c for c in candidates}.values(), key=lambda i: (bool(i.get('poster')), i.get('rating', 0)), reverse=True)[:12]
    return {'item': pool[secrets.randbelow(len(pool))]}


def catalog(q):
    kind = q.get('kind', ['vod'])[0]
    if kind not in KINDS: raise ValueError('İçerik türü geçersiz.')
    limit = max(1, min(100, int(number(q.get('limit', [48])[0], 48))))
    page = max(1, int(number(q.get('page', [1])[0], 1)))
    where, args = ['i.kind=?'], [kind]
    search = fold(q.get('q', [''])[0])[:200]
    if search:
        where.append("i.search LIKE ? ESCAPE '\\'")
        args.append('%' + search.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%')
    category = q.get('category', [''])[0]
    if category: where.append('i.category_id=?'); args.append(category)
    sort = {'recent': 'i.added DESC,i.id', 'name': 'i.search,i.id', 'rating': 'i.rating DESC,i.search'}.get(q.get('sort', ['recent'])[0], 'i.added DESC,i.id')
    with connect() as c:
        total = c.execute('SELECT count(*) FROM items i WHERE ' + ' AND '.join(where), args).fetchone()[0]
        pages = max(1, math.ceil(total / limit))
        page = min(page, pages)
        rows = c.execute(ITEM_SELECT + ' WHERE ' + ' AND '.join(where) + ' ORDER BY ' + sort + ' LIMIT ? OFFSET ?', args + [limit, (page - 1) * limit]).fetchall()
        cats = c.execute('SELECT category_id AS id,category_name AS name,count(*) AS count FROM items WHERE kind=? GROUP BY category_id ORDER BY category_name', (kind,)).fetchall()
    items_out = [item_json(r) for r in rows]
    cats_out = [dict(r) for r in cats]
    prof = active_profile()
    if prof['ageLimit'] < 18 or prof['isKids']:
        items_out = [i for i in items_out if item_allowed_for_profile(i, prof)]
        cats_out = [cat for cat in cats_out if category_allowed_for_profile(cat.get('name', ''), prof)]
    return {'items': items_out, 'total': total, 'page': page, 'pages': pages, 'categories': cats_out}


_home_cache = {'lib_key': None, 'library': [], 'rec_key': None, 'recommendations': None}
_home_lock = threading.Lock()
_library_version = 0


def home():
    def home_item(row):
        info = json.loads(row['extra'])
        item = item_json(row, info)
        for key in ('backdrop', 'plot', 'genre', 'imdbId', 'tmdbId'):
            if info.get(key): item[key] = info[key]
        return item

    with connect() as c:
        # Choose the latest activity for each series before filtering completed
        # episodes or applying the rail limit. Older unfinished episodes must
        # never replace the viewer's latest episode.
        watched = c.execute(ITEM_SELECT + " WHERE (p.position>0 OR p.completed=1) AND i.kind IN ('vod','episode') ORDER BY p.updated_at DESC,i.id").fetchall()
        continuing, seen_series = [], set()
        for row in watched:
            item = home_item(row)
            if item['kind'] == 'episode':
                parent = item.get('parentId')
                key = parent or item.get('seriesName') or item['id']
                if key in seen_series: continue
                seen_series.add(key)
                if item['progress']['completed']:
                    episodes = series_episode_rows(c, parent) if parent else []
                    following = next((b for a, b in zip(episodes, episodes[1:]) if a['id'] == item['id']), None)
                    if following is None: continue
                    item = home_item(following)
                    item['continueReason'] = 'nextEpisode'
            elif item['progress']['completed'] or item['progress']['position'] <= 10:
                continue
            continuing.append(item)
            if len(continuing) == 20: break
        fav = c.execute(ITEM_SELECT + ' WHERE f.item_id IS NOT NULL ORDER BY f.created_at DESC LIMIT 16').fetchall()
        rows_by_kind = {
            kind: c.execute(ITEM_SELECT + ' WHERE i.kind=? ORDER BY i.added DESC,i.id LIMIT 120', (kind,)).fetchall()
            for kind in ('vod', 'series')
        }
    prof = active_profile()
    is_kids = prof['isKids']
    age_limit = prof['ageLimit']
    is_restricted = age_limit < 18 or is_kids
    def kid_safe(item):
        return (not is_restricted) or item_allowed_for_profile(item, prof)
    continuing = [i for i in continuing if kid_safe(i)]
    fav_items = [i for i in (home_item(r) for r in fav) if kid_safe(i)]
    recent = []
    for rows in rows_by_kind.values():
        seen = set()
        for row in rows:
            poster = urllib.parse.urlsplit(row['poster']).path.rsplit('/', 1)[-1]
            key = poster if len(poster) > 10 else fold(row['name'])
            if key in seen: continue
            item = home_item(row)
            if not kid_safe(item): continue
            seen.add(key)
            recent.append(item)
            if len(seen) == 12: break
    discovery_enabled = provider.mode in ('xtream', 'm3u', 'local')
    profile_id = active_profile_id()
    today_iso = dt.datetime.now(discovery.ZONE).date().isoformat()
    snapshot_is_default = getattr(discovery.snapshot, '__module__', '') == 'discovery'
    with connect() as c:
        with _home_lock:
            lib_ver = _library_version
        cat_updated = c.execute("SELECT value FROM meta WHERE key='catalog_updated'").fetchone()
        lib_stats = tuple(c.execute("SELECT count(*), coalesce(max(added),0), coalesce(max(rowid),0) FROM items WHERE kind IN ('vod','series')").fetchone())
        lib_key = (str(DB), lib_ver, cat_updated[0] if cat_updated else '', lib_stats)
        prog_rows = c.execute("SELECT item_id, completed FROM progress ORDER BY item_id").fetchall()
        fav_rows = c.execute("SELECT item_id FROM favorites ORDER BY item_id").fetchall()
        hist_hasher = hashlib.sha256()
        for pr in prog_rows:
            hist_hasher.update(f"p:{pr[0]}:{int(bool(pr[1]))}\n".encode('utf-8'))
        for fr in fav_rows:
            hist_hasher.update(f"f:{fr[0]}\n".encode('utf-8'))
        hist_key = (lib_ver, hist_hasher.hexdigest())

        def hydrate_persisted(expected_sig):
            row = c.execute('SELECT value FROM meta WHERE key=?', (f'home_discovery_v1:{profile_id}',)).fetchone()
            if not row:
                return None
            try:
                saved = json.loads(row[0])
                if not isinstance(saved, dict) or saved.get('sig') != expected_sig:
                    return None
                showcase_ids = saved.get('showcaseIds') or []
                shelf_specs = saved.get('shelves') or []
                all_ids = []
                seen_ids = set()
                for iid in showcase_ids:
                    if iid and iid not in seen_ids:
                        seen_ids.add(iid); all_ids.append(iid)
                for spec in shelf_specs:
                    for iid in spec.get('itemIds') or ():
                        if iid and iid not in seen_ids:
                            seen_ids.add(iid); all_ids.append(iid)
                items_by_id = {}
                for offset in range(0, len(all_ids), 400):
                    chunk = all_ids[offset:offset + 400]
                    placeholders = ','.join('?' * len(chunk))
                    for item_row in c.execute(ITEM_SELECT + f' WHERE i.id IN ({placeholders})', chunk):
                        hydrated = home_item(item_row)
                        items_by_id[hydrated['id']] = hydrated
                if all_ids and not items_by_id:
                    return None
                showcase = [items_by_id[iid] for iid in showcase_ids if iid in items_by_id]
                shelves = []
                for spec in shelf_specs:
                    rows_out = [items_by_id[iid] for iid in (spec.get('itemIds') or ()) if iid in items_by_id]
                    if rows_out:
                        shelves.append({'id': spec['id'], 'title': spec['title'], 'subtitle': spec.get('subtitle', ''), 'items': rows_out})
                return {
                    'shelves': shelves,
                    'showcase': showcase,
                    'updatedAt': saved.get('updatedAt'),
                    'sources': saved.get('sources') or [],
                    'personalized': bool(saved.get('personalized')),
                    'topGenres': saved.get('topGenres') or [],
                }
            except (ValueError, TypeError, KeyError):
                return None

        def persist_discovery(sig, rec):
            try:
                payload = {
                    'sig': sig,
                    'updatedAt': rec.get('updatedAt'),
                    'sources': rec.get('sources') or [],
                    'personalized': bool(rec.get('personalized')),
                    'topGenres': rec.get('topGenres') or [],
                    'showcaseIds': [i['id'] for i in (rec.get('showcase') or ()) if i.get('id')],
                    'shelves': [
                        {
                            'id': s['id'],
                            'title': s['title'],
                            'subtitle': s.get('subtitle', ''),
                            'itemIds': [i['id'] for i in (s.get('items') or ()) if i.get('id')],
                        }
                        for s in (rec.get('shelves') or ())
                    ],
                }
                c.execute('INSERT OR REPLACE INTO meta VALUES(?,?)', (f'home_discovery_v1:{profile_id}', json.dumps(payload, ensure_ascii=False)))
            except Exception:
                pass

        feed_stamp = discovery.feed_stamp(DATA) if snapshot_is_default else None
        fast_sig = json.dumps([lib_stats, cat_updated[0] if cat_updated else '', hist_hasher.hexdigest(), profile_id, is_kids, age_limit, today_iso, list(feed_stamp)], ensure_ascii=False) if feed_stamp is not None else None
        rec_key_fast = (lib_key, hist_key, profile_id, is_kids, age_limit, today_iso, feed_stamp)
        with _home_lock:
            cached_rec = _home_cache['recommendations'] if (_home_cache['rec_key'] == rec_key_fast and snapshot_is_default) else None
            cached_lib = _home_cache['library'] if _home_cache['lib_key'] == lib_key else None
        if cached_rec is not None:
            recommendations = cached_rec
            discovery.trigger_refresh_if_needed(DATA, enabled=discovery_enabled)
        elif fast_sig is not None and lib_stats[0] > 0 and (restored_rec := hydrate_persisted(fast_sig)) is not None:
            recommendations = restored_rec
            with _home_lock:
                _home_cache.update(rec_key=rec_key_fast, recommendations=recommendations)
            discovery.trigger_refresh_if_needed(DATA, enabled=discovery_enabled)
        else:
            feed = discovery.snapshot(DATA, enabled=discovery_enabled)
            rec_key = rec_key_fast if snapshot_is_default else (lib_key, hist_key, profile_id, is_kids, age_limit, today_iso, feed.get('updatedAt'), len(feed.get('metas', ())), len(feed.get('charts', ())))
            with _home_lock:
                cached_rec2 = _home_cache['recommendations'] if _home_cache['rec_key'] == rec_key else None
            if cached_rec2 is not None:
                recommendations = cached_rec2
            else:
                library = cached_lib if cached_lib is not None else [home_item(r) for r in c.execute(ITEM_SELECT + " WHERE i.kind IN ('vod','series')")]
                filtered_lib = [i for i in library if kid_safe(i)] if is_restricted else library
                history = [home_item(r) for r in c.execute(ITEM_SELECT + " WHERE p.item_id IS NOT NULL OR f.item_id IS NOT NULL")]
                recommendations = discovery.build(filtered_lib, history, feed)
                if snapshot_is_default and lib_stats[0] > 0:
                    post_stamp = discovery.feed_stamp(DATA)
                    post_sig = json.dumps([lib_stats, cat_updated[0] if cat_updated else '', hist_hasher.hexdigest(), profile_id, is_kids, age_limit, today_iso, list(post_stamp)], ensure_ascii=False)
                    persist_discovery(post_sig, recommendations)
                    rec_key = (lib_key, hist_key, profile_id, is_kids, age_limit, today_iso, post_stamp)
                with _home_lock:
                    _home_cache.update(lib_key=lib_key, library=library, rec_key=rec_key, recommendations=recommendations)
    return {'continueWatching': continuing, 'favorites': fav_items, 'recent': recent, 'counts': counts(), 'discovery': recommendations}


def series_episode_rows(c, parent_id):
    return c.execute(ITEM_SELECT + """ WHERE i.kind='episode' AND json_extract(i.extra,'$.parentId')=?
        ORDER BY CAST(json_extract(i.extra,'$.season') AS INTEGER),CAST(json_extract(i.extra,'$.episode') AS INTEGER),i.id""",
        (parent_id,)).fetchall()


def following_episode(iid, parent_id):
    with connect() as c:
        rows = series_episode_rows(c, parent_id)
    return next((item_json(following) for current, following in zip(rows, rows[1:]) if current['id'] == iid), None)


def _build_media_summary(iid, info, row=None):
    tracks = cached_tracks(iid, fresh=False)
    extra = info if isinstance(info, dict) else {}
    ext_subs = all_external_subtitles(iid, row) if row is not None else []

    width = int((tracks or {}).get('width') or extra.get('width') or 0)
    height = int((tracks or {}).get('height') or extra.get('height') or 0)
    hdr = bool((tracks or {}).get('hdr') or extra.get('hdr'))
    hdr_format = str((tracks or {}).get('hdrFormat') or extra.get('hdrFormat') or '').strip().lower()
    dovi_profile = (tracks or {}).get('doviProfile')
    if dovi_profile is None and 'doviProfile' in extra:
        dovi_profile = extra.get('doviProfile')
    video_codec = str((tracks or {}).get('videoCodec') or extra.get('videoCodec') or '').strip().lower()

    audio_list = []
    for a in (tracks or {}).get('audio') or []:
        if not isinstance(a, dict):
            continue
        audio_list.append({
            'language': str(a.get('language') or 'und'),
            'codec': str(a.get('codec') or '').lower(),
            'channels': str(a.get('channels') or ''),
            'channelCount': int(a.get('channelCount') or 0),
            'title': str(a.get('title') or ''),
            'default': bool(a.get('default')),
        })
    if not audio_list and extra.get('audioCodec'):
        audio_list.append({
            'language': 'und',
            'codec': str(extra.get('audioCodec') or '').lower(),
            'channels': str(extra.get('audioChannels') or ''),
            'channelCount': 0,
            'title': '',
            'default': True,
        })

    first_audio = next((a for a in audio_list if a.get('default')), audio_list[0] if audio_list else None)
    audio_codec = first_audio['codec'] if first_audio else ''
    audio_channels = first_audio['channels'] if first_audio else ''

    all_subs = list((tracks or {}).get('subtitles') or []) + list(ext_subs)
    sub_langs = []
    seen_langs = set()
    for s in all_subs:
        if not isinstance(s, dict):
            continue
        lang = str(s.get('language') or 'und').lower()
        if lang and lang != 'und' and lang not in seen_langs:
            seen_langs.add(lang)
            sub_langs.append(lang)
    subtitles_count = len(all_subs)
    has_turkish_sub = 'tur' in seen_langs

    chapters = list((tracks or {}).get('chapters') or [])
    chapters_count = len(chapters)

    return {
        'width': width,
        'height': height,
        'hdr': hdr,
        'hdrFormat': hdr_format,
        'doviProfile': dovi_profile,
        'videoCodec': video_codec,
        'audio': audio_list,
        'audioCodec': audio_codec,
        'audioChannels': audio_channels,
        'audioCount': len(audio_list),
        'subtitlesCount': subtitles_count,
        'subtitleCount': subtitles_count,
        'subtitlesLanguages': sub_langs,
        'hasTurkishSub': has_turkish_sub,
        'chaptersCount': chapters_count,
        'chapterCount': chapters_count,
    }


def detail(iid):
    r = get_row(iid)
    info = json.loads(r['extra'])
    seasons = []
    if r['kind'] == 'vod':
        if provider.mode == 'xtream':
            try: d = provider.api('get_vod_info', vod_id=r['provider_id'])
            except (RuntimeError, ValueError):
                if not info.get('plot') and not info.get('duration'): raise
                d = None
        else:
            d = None
        if isinstance(d, dict) and isinstance(d.get('info'), dict):
            p = d['info']
            info.update(codec_metadata(p))
            for k in ('plot', 'genre', 'cast', 'director', 'rating'):
                if p.get(k): info[k] = string(p[k], 12000 if k == 'plot' else 2000)
            info['duration'] = duration_seconds(p.get('duration_secs') or p.get('duration'))
            backdrop = p.get('backdrop_path')
            if backdrop: info['backdrop'] = string(backdrop[0] if isinstance(backdrop, list) else backdrop, 3000)
            info['year'] = string(p.get('releasedate') or r['year'], 10)[:4]
    elif r['kind'] == 'series':
        try:
            d = provider.api('get_series_info', series_id=r['provider_id'])
            if not isinstance(d, dict): raise RuntimeError('Dizi bölümleri alınamadı.')
        except (RuntimeError, ValueError):
            with connect() as c: saved = series_episode_rows(c, iid)
            if not saved: raise
            d = None
        if d is not None:
            p = d.get('info', {})
            if isinstance(p, dict):
                for k in ('plot', 'genre', 'cast', 'director', 'rating'):
                    if p.get(k): info[k] = string(p[k], 12000 if k == 'plot' else 2000)
                b = p.get('backdrop_path')
                if b: info['backdrop'] = string(b[0] if isinstance(b, list) else b, 3000)
            eps = d.get('episodes', {})
            if isinstance(eps, list): eps = {str(i + 1): x for i, x in enumerate(eps)}
            rows = []
            if isinstance(eps, dict):
                for season, entries in eps.items():
                    if not isinstance(entries, list): continue
                    for e in entries:
                        if not isinstance(e, dict): continue
                        e = dict(e)
                        e['season'] = number(e.get('season'), number(season))
                        nr = normalize_item(e, 'episode', {}, parent=r)
                        if nr: rows.append(nr)
            with connect() as c:
                if rows:
                    c.execute("DELETE FROM items WHERE kind='episode' AND json_extract(extra,'$.parentId')=?", (iid,))
                    c.executemany(UPSERT_ITEM, rows)
                saved = series_episode_rows(c, iid)
        grouped = collections.defaultdict(list)
        for row in saved:
            e = item_json(row)
            grouped[e.get('season', 1)].append(e)
        seasons = [{'season': n, 'name': f'{n}. Sezon', 'episodes': es} for n, es in sorted(grouped.items())]
    if r['kind'] in ('vod', 'series'):
        with connect() as c: c.execute('UPDATE items SET extra=? WHERE id=?', (json.dumps(info, ensure_ascii=False), iid))
        with _home_lock:
            global _library_version
            _library_version += 1
        r = get_row(iid)
    return {'item': item_json(r), 'info': info, 'seasons': seasons, 'mediaSummary': _build_media_summary(iid, info, r)}


def playlists():
    with connect() as c:
        lists = c.execute('SELECT * FROM playlists ORDER BY created_at').fetchall()
        output = []
        for p in lists:
            rows = c.execute(ITEM_SELECT + ' JOIN playlist_items pi ON pi.item_id=i.id WHERE pi.playlist_id=? ORDER BY pi.position', (p['id'],)).fetchall()
            output.append({'id': p['id'], 'name': p['name'], 'count': len(rows), 'items': [item_json(r) for r in rows]})
    return {'playlists': output}


_lan_cache = (0.0, [])


def lan_ips():
    global _lan_cache
    now = time.monotonic()
    if now - _lan_cache[0] < 30.0:
        return _lan_cache[1]
    out = set()
    for target in (('8.8.8.8', 80), ('192.168.1.1', 80), ('192.168.0.1', 80), ('10.0.0.1', 80), ('172.16.0.1', 80)):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(target)
                out.add(s.getsockname()[0])
        except OSError:
            pass
    try:
        for a in socket.getaddrinfo(socket.gethostname(), None, family=socket.AF_INET): out.add(a[4][0])
    except OSError: pass
    def _is_lan_ipv4(val):
        try:
            ip = ipaddress.ip_address(val)
            return ip.version == 4 and ip.is_private and not ip.is_loopback and not ip.is_link_local
        except ValueError:
            return False
    result = sorted(x for x in out if _is_lan_ipv4(x))
    if not result and sys.platform != 'win32':
        cmd = ['ifconfig'] if (sys.platform == 'darwin' or 'bsd' in sys.platform) else ['ip', '-4', '-o', 'addr', 'show']
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1, check=False)
            for addr in re.findall(r'\binet\s+(\d+\.\d+\.\d+\.\d+)\b', proc.stdout or ''):
                if _is_lan_ipv4(addr):
                    out.add(addr)
            result = sorted(x for x in out if _is_lan_ipv4(x))
        except (OSError, subprocess.SubprocessError):
            pass
    _lan_cache = (now, result)
    return result


def resource_for(sid, url):
    with resource_lock:
        s = media_sessions.get(sid)
        if not s: raise ValueError('Oynatma oturumu kapandı. Yeniden oynatın.')
        if url in s['reverse']: token = s['reverse'][url]
        else:
            if len(s['resources']) > 2000:
                old = next(iter(s['resources']))
                s['reverse'].pop(s['resources'].pop(old), None)
            token = secrets.token_urlsafe(18)
            s['resources'][token] = url
            s['reverse'][url] = token
        s['touched'] = time.monotonic()
    return f'/media/{sid}/proxy/{token}'


def abort_connections(connections):
    for response in connections:
        try:
            response.fp.raw._sock.shutdown(socket.SHUT_RDWR)
        except (AttributeError, OSError): pass
        with contextlib.suppress(OSError, ValueError, RuntimeError): response.close()


def _notify_source_cond(source):
    """Wake any Handler.proxy() waiters for an internal source (caller must hold resource_lock)."""
    cond = source.get('proxyCond') if isinstance(source, dict) else None
    if cond is not None:
        cond.notify_all()


def _close_source_tap(source_obj, completed_eof=False):
    if not isinstance(source_obj, dict):
        return
    tap = source_obj.pop('mkvTap', None)
    item_id = source_obj.get('itemId')
    tap_id = source_obj.get('tapId')
    if tap is None and not (item_id and tap_id):
        return
    if subtitle_store is not None and item_id and tap_id:
        with contextlib.suppress(Exception):
            subtitle_store.close_raw_mkv_tap(item_id, tap_id, completed_eof=completed_eof)
        if tap is not None:
            with contextlib.suppress(Exception):
                tap.close(completed_eof=completed_eof)
    elif tap is not None:
        with contextlib.suppress(Exception):
            tap.close(completed_eof=completed_eof)


def _on_playback_session_cleanup(sid, completed_eof=False):
    tap_snapshot = None
    with resource_lock:
        s = media_sessions.get(sid)
        tok = s.get('sourceToken') if isinstance(s, dict) else None
        source = internal_sources.get(tok) if tok else None
        if source is None:
            for cand in internal_sources.values():
                if isinstance(cand, dict) and cand.get('sessionId') == sid:
                    source = cand
                    break
        if isinstance(source, dict) and source.get('mkvTap') is not None:
            tap_snapshot = {
                'mkvTap': source.pop('mkvTap', None),
                'itemId': source.get('itemId'),
                'tapId': source.get('tapId'),
            }
    if tap_snapshot is not None:
        _close_source_tap(tap_snapshot, completed_eof=completed_eof)
    subtitle_store.finish_session(sid, completed_eof=completed_eof)


def _playback_start_accepts_kwarg(fn, name):
    target = getattr(fn, 'side_effect', None)
    if not callable(target) or isinstance(target, type):
        target = fn
    try:
        params = inspect.signature(target).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        p.kind == inspect.Parameter.VAR_KEYWORD or p.name == name
        for p in params
    )


def stop_session(sid):
    with resource_lock:
        s = media_sessions.pop(sid, None)
        _pending_segment_hooks.pop(sid, None)
        source = internal_sources.pop(s.get('sourceToken'), None) if s else None
        connections = list(s.get('connections', ())) if s else []
        if source:
            connections.extend(source.get('connections', ()))
            _notify_source_cond(source)
    abort_connections(connections)
    if playback is not None:
        playback.stop(sid)
    _close_source_tap(source, completed_eof=False)
    subtitle_store.finish_session(sid)


def stop_all():
    with resource_lock:
        sessions = list(media_sessions)
        orphan_sources = list(internal_sources.values())
        _pending_segment_hooks.clear()
    for sid in sessions: stop_session(sid)
    with resource_lock:
        orphan_sources.extend(internal_sources.values())
        internal_sources.clear()
        for source in orphan_sources:
            _notify_source_cond(source)
    seen = set()
    for source in orphan_sources:
        if id(source) in seen:
            continue
        seen.add(id(source))
        abort_connections(list(source.get('connections', ())))
        _close_source_tap(source, completed_eof=False)



def backup_items(c):
    """Portable metadata for saved titles, including episodes not in catalogs."""
    rows = c.execute("SELECT i.* FROM items i WHERE EXISTS(SELECT 1 FROM progress p WHERE p.item_id=i.id) OR EXISTS(SELECT 1 FROM favorites f WHERE f.item_id=i.id) OR EXISTS(SELECT 1 FROM playlist_items pi WHERE pi.item_id=i.id) ORDER BY i.id").fetchall()
    output = []
    for r in rows:
        extra = json.loads(r['extra'])
        parent_id = extra.get('parentId')
        parent = c.execute('SELECT poster,extra FROM items WHERE id=?', (parent_id,)).fetchone() if parent_id else None
        output.append({'id': r['id'], 'providerId': r['provider_id'], 'name': r['name'], 'kind': r['kind'],
            'categoryId': r['category_id'], 'categoryName': r['category_name'], 'poster': r['poster'] or (parent['poster'] if parent else ''),
            'backdrop': extra.get('backdrop', ''), 'year': r['year'], 'rating': r['rating'], 'extension': r['extension'] or 'mp4',
            'durationSeconds': number(extra.get('duration')), 'plot': extra.get('plot', ''), 'season': int(number(extra.get('season'))),
            'episode': int(number(extra.get('episode'))), 'parentId': parent_id, 'addedAt': int(number(r['added'])),
            'videoCodec': extra.get('videoCodec', ''), 'audioCodec': extra.get('audioCodec', '')})
    return output



def portable_item_row(r):
    if not isinstance(r, dict): raise ValueError('Yedekteki içerik bilgisi geçersiz.')
    iid, kind, pid = str(r.get('id', '')), str(r.get('kind', '')), str(r.get('providerId', ''))
    if not ID_RE.fullmatch(iid) or iid != f'{kind}:{pid}': raise ValueError('Yedekteki içerik kimliği geçersiz.')
    name = string(r.get('name'), 2000).strip()
    if not name: raise ValueError('Yedekteki içerik adı eksik.')
    parent = r.get('parentId')
    if parent is not None and (not isinstance(parent, str) or not re.fullmatch(r'series:[A-Za-z0-9_-]{1,100}', parent)):
        raise ValueError('Yedekteki dizi kimliği geçersiz.')
    extra = {'duration': max(0, number(r.get('durationSeconds'))), 'plot': string(r.get('plot'), 20000),
        'backdrop': string(r.get('backdrop'), 5000), 'season': int(number(r.get('season'))), 'episode': int(number(r.get('episode'))),
        'parentId': parent, 'videoCodec': string(r.get('videoCodec'), 40), 'audioCodec': string(r.get('audioCodec'), 40)}
    extension = str(r.get('extension', 'mp4')).lower()
    if not re.fullmatch(r'[a-z0-9]{1,10}', extension): raise ValueError('Yedekteki içerik biçimi geçersiz.')
    return (iid, kind, pid, name, fold(name), string(r.get('poster'), 5000), string(r.get('categoryId'), 100),
        string(r.get('categoryName'), 500), string(r.get('year'), 4), number(r.get('rating')), extension,
        number(r.get('addedAt')), json.dumps(extra, ensure_ascii=False))


_AUDIO_PREF_RE = re.compile(r'(?:auto|stream:[0-9]{1,5})')
_SUBTITLE_PREF_RE = re.compile(r'(?:off|stream:[0-9]{1,5}|sidecar:[0-9]{1,5}|external:[A-Za-z0-9_-]{1,40})')
_CLIENT_AUDIO_PREF_RE = re.compile(r'(?:auto|hls:[0-9]{1,5}|native:[0-9]{1,5})')
_CLIENT_SUBTITLE_PREF_RE = re.compile(r'(?:off|hls:[0-9]{1,5}|native:[0-9]{1,5})')


def _normalize_track_pref_value(key, value):
    if value is None or not isinstance(value, str):
        return value
    raw = value.strip()
    if key in ('audio', 'subtitle') and re.fullmatch(r'[0-9]{1,5}', raw):
        return f'stream:{raw}'
    return raw


def _enrich_tracks(tracks):
    """Ensure every cached or freshly probed track carries normalized 4K, DoVi, chapter & subtitle metadata."""
    if not isinstance(tracks, dict):
        return {'audio': [], 'subtitles': [], 'chapters': [], 'scanned': False}
    out = dict(tracks)
    audio_out = []
    for a in out.get('audio') or []:
        if not isinstance(a, dict):
            continue
        entry = dict(a)
        entry['language'] = subtitles_mod.normalize_language(entry.get('language'), entry.get('title', ''))
        audio_out.append(entry)
    subs_out = []
    for pos, s in enumerate(out.get('subtitles') or []):
        if not isinstance(s, dict):
            continue
        entry = dict(s)
        codec = str(entry.get('codec') or '').strip().lower()
        caps = subtitles_mod.subtitle_codec_capabilities(codec)
        if not codec and entry.get('bitmap'):
            caps = {
                'kind': 'bitmap',
                'bitmap': True,
                'supported': True,
                'overlaySupported': False,
                'burnInRequired': True,
            }
        entry['codec'] = codec
        entry['language'] = subtitles_mod.normalize_language(entry.get('language'), entry.get('title', ''))
        entry['subtitleIndex'] = entry.get('subtitleIndex', pos)
        entry['kind'] = caps['kind']
        entry['bitmap'] = caps['bitmap']
        entry['supported'] = caps['supported']
        entry['overlaySupported'] = caps['overlaySupported']
        entry['burnInRequired'] = caps['burnInRequired']
        entry.setdefault('source', 'embedded')
        subs_out.append(entry)
    chapters_out = []
    for idx, ch in enumerate(out.get('chapters') or []):
        if not isinstance(ch, dict):
            continue
        ch_start = max(0.0, number(ch.get('start'), 0.0))
        ch_end = max(ch_start, number(ch.get('end'), ch_start))
        raw_idx = ch.get('index', idx)
        ch_idx = raw_idx if isinstance(raw_idx, int) and not isinstance(raw_idx, bool) else idx
        chapters_out.append({
            'index': ch_idx,
            'start': round(ch_start, 3),
            'end': round(ch_end, 3),
            'title': string(ch.get('title') or '', 180).strip(),
        })
    out['audio'] = audio_out
    out['subtitles'] = subs_out
    out['chapters'] = chapters_out
    out.setdefault('scanned', False)
    return out


def track_preferences(iid):
    with connect() as c: row = c.execute('SELECT data FROM track_preferences WHERE item_id=?', (iid,)).fetchone()
    defaults = {'audio': 'auto', 'subtitle': 'off', 'clientAudio': None, 'clientSubtitle': None}
    if row:
        try: defaults.update(json.loads(row[0]))
        except (ValueError, TypeError): pass
    return defaults


def save_track_preferences(iid, changes):
    with profile_lock:
        pref = track_preferences(iid)
        patterns = {
            'audio': _AUDIO_PREF_RE,
            'subtitle': _SUBTITLE_PREF_RE,
            'clientAudio': _CLIENT_AUDIO_PREF_RE,
            'clientSubtitle': _CLIENT_SUBTITLE_PREF_RE,
        }
        for key, pattern in patterns.items():
            if key in changes:
                value = _normalize_track_pref_value(key, changes[key])
                if value is not None and (not isinstance(value, str) or not pattern.fullmatch(value)):
                    raise ValueError('Ses veya altyazı seçimi geçersiz.')
                if value is None and key in ('audio', 'subtitle'): raise ValueError('Parça seçimi boş olamaz.')
                pref[key] = value
        with connect() as c: c.execute('INSERT OR REPLACE INTO track_preferences VALUES(?,?,?)', (iid, json.dumps(pref), stamp()))
        return pref


def cached_tracks(iid, fresh=False):
    with connect() as c: row = c.execute('SELECT data,updated FROM media_tracks WHERE item_id=?', (iid,)).fetchone()
    if row and (not fresh or time.time() - row['updated'] < (300 if iid.startswith('live:') else 86400)):
        try:
            data = json.loads(row['data'])
            if isinstance(data, dict):
                # Re-probe legacy pre-4K/pre-DoVi/pre-chapter cached entries on fresh VOD/episode requests.
                if fresh and not iid.startswith('live:'):
                    if (data.get('videoCodec') and 'width' not in data) or 'chapters' not in data:
                        return None
                return _enrich_tracks(data)
        except (ValueError, TypeError): pass
    return None


def sidecar_subtitles(iid, r=None):
    row = r or get_row(iid)
    try:
        extra = json.loads(row['extra'])
    except (ValueError, TypeError):
        extra = {}
    subs = extra.get('subtitles')
    if not isinstance(subs, list) or not subs:
        return []
    out = []
    for idx, sub_path in enumerate(subs[:16]):
        if not isinstance(sub_path, str) or not sub_path.strip():
            continue
        p = Path(sub_path)
        lang = subtitles_mod.normalize_language('und', p.stem)
        out.append({
            'id': f'sidecar:{idx}',
            'index': idx,
            'subtitleIndex': idx,
            'language': lang,
            'title': p.name,
            'codec': p.suffix.lstrip('.').lower() or 'srt',
            'kind': 'text',
            'bitmap': False,
            'supported': True,
            'overlaySupported': True,
            'burnInRequired': False,
            'source': 'sidecar',
            'url': f'/api/subtitles/{urllib.parse.quote(iid, safe="")}/{idx}.vtt',
        })
    return out


def all_external_subtitles(iid, r=None):
    out = sidecar_subtitles(iid, r)
    for ext in subtitle_store.list_external(iid):
        entry = dict(ext)
        entry.setdefault('url', f'/api/subtitles/{urllib.parse.quote(iid, safe="")}/track/{urllib.parse.quote(entry["id"], safe="")}.vtt')
        out.append(entry)
    return out


def tracks_response(iid, probe=False, force=False):
    r = get_row(iid)
    tracks = None if force else cached_tracks(iid, fresh=probe)
    if (probe or force) and (not isinstance(tracks, dict) or not tracks.get('scanned')) and playback.available and r['kind'] != 'series':
        token = secrets.token_urlsafe(32)
        with resource_lock:
            internal_sources[token] = {'url': provider.source(r, hls=False), 'touched': time.monotonic()}
        try:
            probed = playback.probe(f'http://127.0.0.1:{HTTP_PORT}/internal/source/{token}')
            if isinstance(probed, dict) and probed.get('scanned'):
                probed = _enrich_tracks(probed)
                probed.setdefault('duration', None)
                with connect() as c:
                    c.execute('INSERT OR REPLACE INTO media_tracks VALUES(?,?,?)', (iid, json.dumps(probed, ensure_ascii=False), time.time()))
                tracks = probed
        except (RuntimeError, OSError):
            pass
        finally:
            with resource_lock:
                source = internal_sources.pop(token, None)
                _notify_source_cond(source)
            if source:
                abort_connections(list(source.get('connections', ())))
    enriched = _enrich_tracks(tracks) if isinstance(tracks, dict) else {'audio': [], 'subtitles': [], 'chapters': [], 'scanned': False}
    return {
        'tracks': enriched,
        'chapters': enriched.get('chapters', []),
        'selection': track_preferences(iid),
        'externalSubtitles': all_external_subtitles(iid, r),
    }


def register_play_request(options):
    """Reject late slider requests before they can replace newer playback."""
    global latest_play_request
    if options.get('multiview'):
        slot = options.get('multiviewSlot')
        if slot is not None:
            if isinstance(slot, bool) or not isinstance(slot, int) or not 0 <= slot <= 3:
                raise ValueError('Çoklu ekran yuvası geçersiz.')
            with resource_lock:
                seq = multiview_slot_requests.get(slot, 0) + 1
                multiview_slot_requests[slot] = seq
                return ('multiview', slot, seq)
        return ('multiview', None, None)
    client, generation = options.get('clientId'), options.get('generation')
    if client is not None or generation is not None:
        if (not isinstance(client, str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,80}', client)
                or not isinstance(generation, int) or isinstance(generation, bool) or not 0 < generation < 2**53):
            raise ValueError('Oynatma isteği geçersiz.')
    with resource_lock:
        now = time.monotonic()
        for key in [key for key, (_, touched) in play_clients.items() if now - touched > 3600]: play_clients.pop(key, None)
        if client is not None:
            if generation <= play_clients.get(client, (0, 0))[0]:
                raise PlaybackError('Daha yeni bir izleme konumu seçildi.', code='superseded')
            if client not in play_clients and len(play_clients) >= 64: play_clients.pop(next(iter(play_clients)))
            play_clients[client] = (generation, now)
        latest_play_request += 1
        return ('single', latest_play_request)


def ensure_current_play_request(request):
    with resource_lock:
        if isinstance(request, tuple) and request[0] == 'multiview':
            _, slot, seq = request
            if slot is not None and seq != multiview_slot_requests.get(slot):
                raise PlaybackError('Daha yeni bir oynatma isteği alındı.', code='superseded')
            return
        expected = request[1] if isinstance(request, tuple) else request
        if expected != latest_play_request:
            raise PlaybackError('Daha yeni bir oynatma isteği alındı.', code='superseded')


def _sanitize_capabilities(raw_caps):
    if not isinstance(raw_caps, dict):
        return None
    return {
        'hevc': bool(raw_caps.get('hevc')),
        'hevc10': bool(raw_caps.get('hevc10')),
        'fmp4': bool(raw_caps.get('fmp4')),
        'av1': bool(raw_caps.get('av1')),
        'vp9': bool(raw_caps.get('vp9')),
        'dpr': max(1.0, min(4.0, number(raw_caps.get('dpr'), 1.0))),
    }


def _ensure_playback_hooks():
    if isinstance(playback, PlaybackManager):
        if getattr(playback, '_cleanup_hook', None) is None:
            playback.set_cleanup_hook(_on_playback_session_cleanup)
        if getattr(playback, '_segment_hook', None) is None:
            playback.set_segment_hook(_on_playback_segment_ready)


_ensure_playback_cleanup_hook = _ensure_playback_hooks


def play_item(iid, mode, start, options=None):
    options = options or {}
    r = get_row(iid)
    if r['kind'] == 'series': raise ValueError('Oynatmak için bir dizi bölümü seçin.')
    prof = active_profile()
    if prof['ageLimit'] < 18 or prof['isKids']:
        row_extra = json.loads(r['extra'])
        if not content_allowed_for_age(r['name'], r['category_name'], row_extra.get('genre', ''), prof['ageLimit'], prof['isKids']):
            raise PermissionError(f"Bu içerik {prof['name']} profilinin yaş sınırlaması ({prof['ageLimit']}+) nedeniyle engellendi.")
    if mode not in ('direct', 'remux', 'transcode'): raise ValueError('Oynatma modu geçersiz.')
    quality = str(options.get('quality') or 'original').strip().lower()
    if quality not in QUALITY_PRESETS:
        raise ValueError('Geçersiz video kalitesi.')
    client_caps = _sanitize_capabilities(options.get('capabilities'))
    is_multiview = bool(options.get('multiview'))
    request = register_play_request(options)
    mv_slot = request[1] if isinstance(request, tuple) and request[0] == 'multiview' else None
    start = max(0, number(start))
    if r['kind'] == 'vod' and not number(json.loads(r['extra']).get('duration')):
        try:
            detail(iid)
            r = get_row(iid)
        except (RuntimeError, ValueError): pass
    extra = json.loads(r['extra'])
    if r['kind'] == 'episode' and not extra.get('videoCodec') and extra.get('parentId'):
        try:
            detail(extra['parentId'])
            r = get_row(iid)
            extra = json.loads(r['extra'])
        except (RuntimeError, ValueError): pass
    next_episode = following_episode(iid, extra['parentId']) if r['kind'] == 'episode' and extra.get('parentId') else None
    codec, pixels = extra.get('videoCodec', ''), extra.get('pixelFormat', '')
    selection = track_preferences(iid)
    explicit_fields = set()
    for key, field, pattern in (
        ('audio', 'audioTrack', _AUDIO_PREF_RE),
        ('subtitle', 'subtitleTrack', _SUBTITLE_PREF_RE),
    ):
        if field in options:
            value = _normalize_track_pref_value(key, options[field])
            if not isinstance(value, str) or not pattern.fullmatch(value):
                raise ValueError('Ses veya altyazı parçası geçersiz.')
            selection[key] = value
            selection['clientAudio' if key == 'audio' else 'clientSubtitle'] = None
            explicit_fields.add(key)
    with play_lock:
        ensure_current_play_request(request)
        if is_multiview:
            with resource_lock:
                to_stop = [
                    s_id for s_id, s_data in media_sessions.items()
                    if not s_data.get('multiview')
                    or (mv_slot is not None and s_data.get('multiviewSlot') == mv_slot)
                ]
                if mv_slot is None:
                    remaining_mv = [
                        (s_data.get('touched', 0), s_id)
                        for s_id, s_data in media_sessions.items()
                        if s_id not in to_stop and s_data.get('multiview')
                    ]
                    if len(remaining_mv) >= 4:
                        remaining_mv.sort()
                        to_stop.extend(s_id for _, s_id in remaining_mv[:len(remaining_mv) - 3])
            for s_id in to_stop:
                stop_session(s_id)
        else:
            stop_all()
        live = r['kind'] == 'live'
        duration = max(0, number(extra.get('duration'))) or (r['p_duration'] or None)
        skip_probe = is_multiview and mode == 'direct'
        token = None if skip_probe else secrets.token_urlsafe(32)
        resolved_src = provider.source(r, hls=False) if token is not None else ''
        if token is not None:
            with resource_lock: internal_sources[token] = {'url': resolved_src, 'touched': time.monotonic()}
        local_source = f'http://127.0.0.1:{HTTP_PORT}/internal/source/{token}' if token is not None else ''
        tracks = None if options.get('refreshTracks') else cached_tracks(iid, fresh=True)
        try:
            if not skip_probe and (not isinstance(tracks, dict) or (not live and not duration and 'duration' not in tracks)) and playback.available:
                try: tracks = playback.probe(local_source)
                except (RuntimeError, OSError): tracks = None
                # The input probe exits before playback starts: release its TCP
                # connection explicitly to respect single-connection accounts.
                with resource_lock:
                    source = internal_sources.get(token, {})
                    connections = list(source.pop('connections', ()))
                    failure = source.get('source_error')
                abort_connections(connections)
                if failure: raise PlaybackError(failure['error'], mode=mode, code=failure['code'])
                if isinstance(tracks, dict) and tracks.get('scanned'):
                    tracks = _enrich_tracks(tracks)
                    tracks.setdefault('duration', None)
                    with connect() as c: c.execute('INSERT OR REPLACE INTO media_tracks VALUES(?,?,?)', (iid, json.dumps(tracks, ensure_ascii=False), time.time()))
            tracks = _enrich_tracks(tracks) if isinstance(tracks, dict) else {'audio': [], 'subtitles': [], 'scanned': False}
            if not live:
                duration = max(0, number(tracks.get('duration'))) or duration
                if duration:
                    start = min(start, max(0, duration - .1))
            audio = next((x for x in tracks.get('audio', []) if x['id'] == selection['audio']), None)
            subtitle = next((x for x in tracks.get('subtitles', []) if x['id'] == selection['subtitle']), None)
            ext_subs = all_external_subtitles(iid, r)
            ext_sub_ids = {s['id'] for s in ext_subs}

            # Validate stream selections ONLY when tracks were actually scanned;
            # never wipe saved track_preferences on a transient probe timeout.
            if tracks.get('scanned'):
                if selection['audio'] != 'auto' and not any(x['id'] == selection['audio'] for x in tracks.get('audio', [])):
                    if 'audio' in explicit_fields:
                        raise ValueError('Seçilen parça bu içerikte bulunamadı. Parçaları yeniden tarayın.')
                    selection['audio'] = 'auto'
                if selection['subtitle'] != 'off':
                    sub_val = selection['subtitle']
                    if sub_val.startswith('stream:'):
                        if not any(x['id'] == sub_val for x in tracks.get('subtitles', [])):
                            if 'subtitle' in explicit_fields:
                                raise ValueError('Seçilen parça bu içerikte bulunamadı. Parçaları yeniden tarayın.')
                            selection['subtitle'] = 'off'
                            subtitle = None
                    elif sub_val not in ext_sub_ids:
                        if 'subtitle' in explicit_fields:
                            raise ValueError('Seçilen altyazı parçası bulunamadı.')
                        selection['subtitle'] = 'off'
            elif 'audio' in explicit_fields or 'subtitle' in explicit_fields:
                if 'audio' in explicit_fields and selection['audio'] != 'auto' and audio is None:
                    raise ValueError('Seçilen parça bu içerikte bulunamadı. Parçaları yeniden tarayın.')
                if 'subtitle' in explicit_fields and selection['subtitle'].startswith('stream:') and subtitle is None:
                    raise ValueError('Seçilen parça bu içerikte bulunamadı. Parçaları yeniden tarayın.')

            is_bitmap_sub = bool(
                subtitle and (
                    subtitle.get('burnInRequired') is True
                    or subtitles_mod.is_burnin_bitmap_codec(subtitle.get('codec', ''))
                )
            )
            # Only alternate audio selection, burn-in bitmap subtitles (dvd/dvb/xsub), or explicit
            # downscale quality requires FFmpeg. Text, sidecar, external & HDMV PGS overlay subtitles
            # stay decoupled with zero blackout!
            if selection['audio'] != 'auto':
                if not playback.available: raise RuntimeError('Ses seçimi için yerel oynatma bileşeni gerekiyor.')
                if mode == 'direct': mode = 'remux'
            if is_bitmap_sub:
                if not playback.available: raise RuntimeError('Görüntü altyazısı için yerel oynatma bileşeni gerekiyor.')
                mode = 'transcode'
            if mode == 'direct' and quality not in ('original', 'max') and not live and playback.available:
                mode = 'transcode'

            video_info = {
                'scanned': bool(tracks.get('scanned')),
                'videoCodec': tracks.get('videoCodec') or codec or '',
                'pixelFormat': tracks.get('pixelFormat') or pixels or '',
                'width': int(tracks.get('width') or 0),
                'height': int(tracks.get('height') or 0),
                'bitDepth': int(tracks.get('bitDepth') or 0),
                'hdr': bool(tracks.get('hdr')),
                'hdrFormat': tracks.get('hdrFormat', ''),
                'colorTransfer': tracks.get('colorTransfer', ''),
                'colorPrimaries': tracks.get('colorPrimaries', ''),
                'colorSpace': tracks.get('colorSpace', ''),
                'doviProfile': tracks.get('doviProfile'),
                'doviCompatId': tracks.get('doviCompatId'),
                'doviHasEl': bool(tracks.get('doviHasEl')),
            }

            plan = None
            if mode != 'direct':
                fcaps = playback.capabilities if isinstance(playback, PlaybackManager) else {}
                plan = plan_playback(
                    requested_mode=mode,
                    quality=quality,
                    video_info=video_info,
                    client_caps=client_caps,
                    ffmpeg_caps=fcaps,
                    bitmap_subtitle=is_bitmap_sub,
                    live=live,
                )
                mode = plan['mode']

            ensure_current_play_request(request)
            if mode == 'direct':
                direct_source = None
                if token is not None:
                    with resource_lock:
                        direct_source = internal_sources.pop(token, None)
                        _notify_source_cond(direct_source)
                if direct_source:
                    abort_connections(list(direct_source.get('connections', ())))
                    _close_source_tap(direct_source, completed_eof=False)
                sid = secrets.token_urlsafe(18)
                source = provider.source(r, hls=live)
                with resource_lock: media_sessions[sid] = {'resources': {}, 'reverse': {}, 'touched': time.monotonic(), 'owner': None, 'item': iid, 'multiview': is_multiview, 'multiviewSlot': mv_slot}
                direct_vinfo = {
                    'width': video_info['width'],
                    'height': video_info['height'],
                    'codec': video_info['videoCodec'],
                    'sourceCodec': video_info['videoCodec'],
                    'hdr': video_info['hdr'],
                    'sourceHdr': video_info['hdr'],
                    'hdrFormat': video_info['hdrFormat'],
                    'doviProfile': video_info['doviProfile'],
                    'packaging': 'direct',
                    'encoder': 'direct',
                    'quality': quality,
                    'targetWidth': video_info['width'],
                    'targetHeight': video_info['height'],
                }
                result = {
                    'sessionId': sid,
                    'url': resource_for(sid, source),
                    'type': 'hls' if live else 'file',
                    'startOffset': 0,
                    'actualStartOffset': 0,
                    'duration': duration,
                    'mode': mode,
                    'videoInfo': direct_vinfo,
                }
            else:
                _ensure_playback_hooks()
                if audio is None and selection['audio'] == 'auto':
                    audio = next((x for x in tracks.get('audio', []) if x.get('default')), next(iter(tracks.get('audio', [])), None))
                enable_sidetap = False
                if not live:
                    is_local_src = (
                        (isinstance(local_source, str) and local_source.startswith('local://'))
                        or (isinstance(resolved_src, str) and resolved_src.startswith('local://'))
                    )
                    if is_local_src:
                        enable_sidetap = False
                    else:
                        ext = str(r['extension'] or '').strip().lower().lstrip('.')
                        container = str((video_info or {}).get('container') or tracks.get('container') or '').lower()
                        url_path = urllib.parse.urlparse(resolved_src).path.lower() if isinstance(resolved_src, str) else ''
                        is_explicit_mkv = (
                            ext in ('mkv', 'webm', 'mka', 'mks')
                            or 'matroska' in container
                            or 'webm' in container
                            or url_path.endswith(('.mkv', '.webm', '.mka', '.mks'))
                        )
                        is_mp4_mov_ts = (
                            not is_explicit_mkv
                            and (
                                ext in ('mp4', 'm4v', 'mov', 'ts', 'm2ts')
                                or any(tok in container for tok in ('mp4', 'mov', 'mpegts'))
                                or url_path.endswith(('.mp4', '.m4v', '.mov', '.ts', '.m2ts'))
                            )
                        )
                        if is_mp4_mov_ts:
                            enable_sidetap = (start <= 0.5)
                        else:
                            enable_sidetap = False
                            if token is not None:
                                tap = subtitle_store.create_raw_mkv_tap(
                                    iid,
                                    token,
                                    subtitle_tracks=tracks.get('subtitles', []),
                                    start_offset=start,
                                )
                                with resource_lock:
                                    src_entry = internal_sources.get(token)
                                    if src_entry is not None:
                                        src_entry['mkvTap'] = tap
                                        src_entry['itemId'] = iid
                                        src_entry['tapId'] = token
                                if src_entry is None:
                                    subtitle_store.close_raw_mkv_tap(iid, token, completed_eof=False)
                kwargs = {}
                if audio: kwargs['audio_index'] = audio['index']
                if subtitle:
                    kwargs.update(subtitle_index=subtitle['index'], subtitle_codec=subtitle.get('codec', ''),
                                  subtitle_name=subtitle.get('title') or subtitle.get('language') or 'Altyazı',
                                  subtitle_language=subtitle.get('language') or 'und')
                if isinstance(playback, PlaybackManager):
                    kwargs.update(
                        quality=quality,
                        capabilities=client_caps,
                        video_info=video_info,
                        subtitle_tracks=tracks.get('subtitles', []),
                        audio_info=audio,
                        enable_sidetap=enable_sidetap,
                    )
                elif _playback_start_accepts_kwarg(playback.start, 'enable_sidetap'):
                    kwargs['enable_sidetap'] = enable_sidetap
                result = playback.start(local_source, mode=mode, start=0 if live else start, duration=duration, live=live, **kwargs)
                sid = result['sessionId']
                try: ensure_current_play_request(request)
                except PlaybackError:
                    playback.stop(sid)
                    raise
                sidetap = result.pop('sidetap', None)
                if isinstance(sidetap, dict) and sidetap.get('path') and sidetap.get('trackMap'):
                    track_langs = {
                        int(t['index']): str(t.get('language') or 'und')
                        for t in (sidetap.get('tracks') or ())
                        if isinstance(t, dict) and isinstance(t.get('index'), int)
                    }
                    subtitle_store.register_session(
                        sid,
                        iid,
                        sidetap['path'],
                        sidetap['trackMap'],
                        start_offset=result.get('actualStartOffset', result.get('startOffset', 0)),
                        track_languages=track_langs,
                    )
                with resource_lock:
                    media_sessions[sid] = {'resources': {}, 'reverse': {}, 'touched': time.monotonic(), 'sourceToken': token, 'owner': None, 'item': iid, 'multiview': is_multiview, 'multiviewSlot': mv_slot}
                    if token is not None and token in internal_sources:
                        internal_sources[token]['sessionId'] = sid
                    pending_segs = _pending_segment_hooks.pop(sid, ())
                if pending_segs and thumbnail_store is not None:
                    for seg_dir, seg_pkg, seg_path, seg_start, seg_end, seg_off in pending_segs:
                        thumbnail_store.harvest_segment_async(
                            iid,
                            seg_path,
                            seg_start,
                            seg_end,
                            actual_start_offset=seg_off,
                            packaging=seg_pkg,
                            directory=seg_dir,
                        )
                result['mode'] = result.get('mode') or mode
                result.setdefault('actualStartOffset', result.get('startOffset', 0))
                if 'videoInfo' not in result and plan is not None:
                    result['videoInfo'] = {
                        'width': video_info['width'],
                        'height': video_info['height'],
                        'codec': plan['output_codec'],
                        'sourceCodec': plan['source_codec'],
                        'hdr': plan['output_hdr'],
                        'sourceHdr': plan['source_hdr'],
                        'hdrFormat': plan.get('hdr_format', video_info.get('hdrFormat', '')),
                        'doviProfile': plan.get('dovi_profile', video_info.get('doviProfile')),
                        'packaging': plan['packaging'],
                        'encoder': plan['video_encoder'],
                        'quality': plan['quality'],
                        'targetWidth': plan['target_width'],
                        'targetHeight': plan['target_height'],
                    }
            if tracks.get('scanned') or explicit_fields:
                save_track_preferences(iid, selection)
            result.update(
                tracks=tracks,
                chapters=tracks.get('chapters', []),
                selection=selection,
                externalSubtitles=ext_subs,
                subtitleCapabilities={
                    'mode': 'cues',
                    'decoupled': True,
                    'bitmapOverlay': True,
                    'dualSubtitles': True,
                    'uploadSupported': True,
                },
                maxConnections=_account_max_connections(),
            )
            if next_episode:
                result['nextEpisode'] = next_episode
            return result
        except Exception as exc:
            source = None
            if token is not None:
                with resource_lock:
                    source = internal_sources.pop(token, None)
                    _notify_source_cond(source)
            if source:
                abort_connections(list(source.get('connections', ())))
                _close_source_tap(source, completed_eof=False)
                failure = source.get('source_error')
                if failure: raise PlaybackError(failure['error'], mode=mode, code=failure['code']) from None
            if isinstance(exc, PlaybackError): raise
            if isinstance(exc, RuntimeError): raise PlaybackError(str(exc), mode=mode, code='playback_failed') from None
            raise


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'Mavie/3.0'
    def setup(self):
        super().setup()
        self.connection.settimeout(35)
    def handle(self):
        try: super().handle()
        except (ConnectionResetError, BrokenPipeError, TimeoutError): pass
    def log_message(self, fmt, *args):
        # Never log query strings, media source addresses, credentials or request bodies.
        if self.path == '/api/play' and self.command == 'POST':
            print(f'[{stamp()}] Oynatıcı isteği', flush=True)
    @property
    def is_local(self):
        try: return ipaddress.ip_address(self.client_address[0]).is_loopback
        except ValueError: return False
    def _matches_local_socket_ip(self, host):
        try:
            host_ip = ipaddress.ip_address(host)
            sock_raw = self.connection.getsockname()[0].split('%', 1)[0]
            sock_ip = ipaddress.ip_address(sock_raw)
        except (ValueError, OSError, IndexError):
            return False
        host_ip = getattr(host_ip, 'ipv4_mapped', None) or host_ip
        sock_ip = getattr(sock_ip, 'ipv4_mapped', None) or sock_ip
        return host_ip == sock_ip and host_ip.is_private and not host_ip.is_loopback and not host_ip.is_link_local

    def host_allowed(self):
        raw_host = self.headers.get('Host', '')
        if not raw_host or any(ch.isspace() for ch in raw_host) or any(ch in raw_host for ch in ('@', '/', '\\', '?', '#')):
            return False
        try:
            u = urllib.parse.urlsplit('http://' + raw_host)
            _ = u.port
        except ValueError:
            return False
        if u.username is not None or u.password is not None or not u.hostname:
            return False
        host = u.hostname.lower()
        if host in ('localhost', '127.0.0.1', '::1') or host in lan_ips():
            return True
        return self._matches_local_socket_ip(host)
    def authorized(self):
        try:
            c = http.cookies.SimpleCookie(self.headers.get('Cookie', ''))
            token = c.get('mavie_device') or c.get('cineva_device') or c.get('akis_device')
            if not token: return False
            digest = hashlib.sha256(token.value.encode()).hexdigest()
            with connect() as db: return db.execute('SELECT 1 FROM devices WHERE token_hash=?', (digest,)).fetchone() is not None
        except (http.cookies.CookieError, ValueError): return False
    def device_cookie(self):
        token = secrets.token_urlsafe(32)
        with connect() as c: c.execute('INSERT INTO devices VALUES(?,?)', (hashlib.sha256(token.encode()).hexdigest(), stamp()))
        return f'mavie_device={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age=31536000'
    def headers_out(self, code, content_type, length=None, extra=None):
        self.send_response(code)
        self.send_header('Content-Type', content_type)
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Frame-Options', 'DENY')
        if not extra or 'Content-Security-Policy' not in extra:
            self.send_header('Content-Security-Policy', "default-src 'none'; sandbox")
        if not extra or 'Cache-Control' not in extra:
            self.send_header('Cache-Control', 'no-store')
        if length is not None: self.send_header('Content-Length', str(length))
        else:
            self.send_header('Connection', 'close'); self.close_connection = True
        for k, v in (extra or {}).items(): self.send_header(k, str(v))
        self.end_headers()
    def send_json(self, data, code=200, extra=None):
        b = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
        self.headers_out(code, 'application/json; charset=utf-8', len(b), extra)
        if self.command != 'HEAD': self.wfile.write(b)
    def body(self):
        if 'application/json' not in self.headers.get('Content-Type', ''):
            raise ValueError('İstek JSON biçiminde olmalı.')
        n = int(self.headers.get('Content-Length', '0'))
        if n < 1 or n > MAX_JSON: raise ValueError('İstek boyutu geçersiz.')
        try: d = json.loads(self.rfile.read(n))
        except (ValueError, UnicodeError): raise ValueError('JSON okunamadı.') from None
        if not isinstance(d, dict): raise ValueError('İstek nesne olmalı.')
        return d
    def guard(self, mutation=False):
        if not self.host_allowed(): self.send_json({'error': 'Sunucu adresine izin verilmiyor.', 'error_code': 'host_not_allowed'}, 403); return False
        if mutation:
            origin = self.headers.get('Origin')
            if origin and origin not in ('http://' + self.headers.get('Host', ''), 'https://' + self.headers.get('Host', '')):
                self.send_json({'error': 'Bu kaynaktan değişiklik yapılamaz.', 'error_code': 'origin_not_allowed'}, 403); return False
        return True
    def require_auth(self):
        if not self.authorized(): self.send_json({'error': 'Bu cihazı ana cihazdaki eşleştirme koduyla bağlayın.', 'error_code': 'unauthorized'}, 401); return False
        return True
    def handle_error(self, e):
        if isinstance(e, (BrokenPipeError, ConnectionResetError)): return
        if isinstance(e, SessionExpiredError):
            code = 410
            message = str(e) or 'Oynatma oturumu sona erdi.'
            payload = {'error': message, 'error_code': 'session_expired', 'code': 'session_expired'}
            try: self.send_json(payload, code)
            except (BrokenPipeError, ConnectionResetError): pass
            return
        if isinstance(e, PermissionError):
            try: self.send_json({'error': str(e) or 'Bu işlem için yetkiniz yok.', 'error_code': 'age_restricted'}, 403)
            except (BrokenPipeError, ConnectionResetError): pass
            return
        code = 400 if isinstance(e, ValueError) else (502 if isinstance(e, (RuntimeError, urllib.error.URLError, TimeoutError, http.client.HTTPException)) else 500)
        if isinstance(e, (ValueError, RuntimeError)):
            message = str(e)
        elif isinstance(e, urllib.error.HTTPError):
            message = _http_error_message(e.code)
        else:
            message = 'İşlem tamamlanamadı. Yeniden deneyin.'
        error_code = (
            e.code if isinstance(e, PlaybackError) and e.code else
            'invalid_request' if code == 400 else
            'upstream_error' if code == 502 else
            'internal_error'
        )
        payload = {'error': message, 'error_code': error_code}
        if isinstance(e, PlaybackError):
            if e.code == 'superseded': code = 409
            if e.mode: payload['mode'] = e.mode
            if e.code: payload['code'] = e.code
        try: self.send_json(payload, code)
        except (BrokenPipeError, ConnectionResetError): pass
    def do_HEAD(self): self.do_GET()
    def do_GET(self):
        try:
            if not self.guard(): return
            u = urllib.parse.urlsplit(self.path); p = urllib.parse.unquote(u.path); q = urllib.parse.parse_qs(u.query)
            if p == '/api/health': return self.send_json({'app': 'mavie', 'ok': True})
            if p == '/api/tv-info':
                ips = lan_ips()
                port = int(getattr(self.server, 'server_port', 0) or HTTP_PORT or 8844)
                primary_ip = ips[0] if ips else '127.0.0.1'
                return self.send_json({
                    'ok': True,
                    'app': 'mavie',
                    'lan_ip': primary_ip,
                    'port': port,
                    'web_url': f'http://{primary_ip}:{port}/',
                    'tv_url': f'http://{primary_ip}:{port}/tv/',
                    'lan_urls': [f'http://{ip}:{port}/' for ip in ips],
                    'tv_urls': [f'http://{ip}:{port}/tv/' for ip in ips],
                    'lan_sync_available': True,
                })
            if p == '/api/legal':
                return self.send_json({
                    'app': 'Mavie',
                    'disclaimer': 'Mavie kişisel bir medya oynatıcı ve kütüphane düzenleyicidir. Telifli içerik barındırmaz veya sağlamaz.',
                    'licenses': ['LibVLC (LGPL-2.1+)', 'hls.js (Apache-2.0)', 'TMDB Discovery (opsiyonel resmi API)'],
                })
            if p.startswith('/internal/source/'):
                if not self.is_local: return self.send_json({'error': 'Erişim yok.', 'error_code': 'forbidden'}, 403)
                token = p.split('/')[-1]
                with resource_lock: source = internal_sources.get(token)
                if not source: return self.send_json({'error': 'Kaynak süresi doldu.', 'error_code': 'not_found'}, 404)
                # FFmpeg intentionally stops reading while its prefetch buffer
                # is full or the user pauses. That must not time out a local
                # proxy write. Upstream reads retain their network timeout.
                self.connection.settimeout(None)
                return self.proxy(source['url'], source_token=token)
            if p == '/api/status':
                if not self.authorized(): return self.send_json({'authorized': False, 'pairingRequired': True})
                sync_info = get_sync_state()
                result = {
                    'authorized': True,
                    'configured': provider.configured,
                    'connection': {
                        'name': provider.config.get('name', 'Medya Kaynağı'),
                        'type': provider.mode,
                        'host': provider.config.get('host', ''),
                        'm3uUrl': provider.config.get('m3uUrl', '') if self.is_local else redact_url_credentials(provider.config.get('m3uUrl', '')),
                        'localDir': provider.config.get('localDir', '') if self.is_local else '',
                        'epgUrl': (provider.config.get('epgUrl') or provider.config.get('discoveredEpgUrl', '')) if self.is_local else redact_url_credentials(provider.config.get('epgUrl') or provider.config.get('discoveredEpgUrl', '')),
                    },
                    'profile': active_profile(),
                    'account': meta_get('account', {}),
                    'catalog': {**counts(), 'updatedAt': meta_get('catalog_updated'), **sync_info},
                    'network': {'localUrl': f'http://localhost:{HTTP_PORT}', 'lanUrls': [f'http://{ip}:{HTTP_PORT}' for ip in lan_ips()]},
                    'ffmpeg': playback.available,
                }
                if self.is_local: result['pairingCode'] = PAIR_CODE
                return self.send_json(result)
            if p.startswith('/api/') or p.startswith('/media/'):
                if not self.require_auth(): return
                if p == '/api/home': return self.send_json(home())
                if p == '/api/surprise': return self.send_json(surprise_pick())
                if p == '/api/profiles': return self.send_json({'activeProfileId': active_profile_id(), 'profiles': list_profiles()})
                if p == '/api/sports':
                    day = sports.selected_date(q.get('date', [''])[0])
                    epg_url = q.get('epgUrl', [''])[0].strip() or provider.config.get('epgUrl') or provider.config.get('discoveredEpgUrl', '')
                    if epg_url: epg_url = validate_source_url(epg_url)
                    source_mode = q.get('source', ['auto'])[0].strip().lower() or 'auto'
                    if source_mode not in ('auto', 'sporekrani', 'xmltv'):
                        raise ValueError('Geçersiz spor rehberi kaynağı.')
                    guide = sports.get_listings(day, remote, epg_url=epg_url, refresh=q.get('refresh') == ['1'], source_mode=source_mode)
                    if not self.is_local and guide.get('source'):
                        guide['source'] = redact_url_credentials(guide['source'])
                    guide['hasEpg'] = bool(epg_url)
                    with connect() as c:
                        channels = c.execute("SELECT id,name FROM items WHERE kind='live' ORDER BY id").fetchall()
                    guide['channels'] = sports.match_channels(guide['events'], channels)
                    return self.send_json(guide)
                if p == '/api/catalog': return self.send_json(catalog(q))
                if p.startswith('/api/items/'): return self.send_json(detail(p[len('/api/items/'):]))
                if p.startswith('/api/tracks/'): return self.send_json(tracks_response(p[len('/api/tracks/'):], probe=q.get('probe') == ['1'], force=q.get('force') == ['1']))
                if p.startswith('/api/preview/'): return self.serve_preview(p[len('/api/preview/'):], q)
                if p.startswith('/api/subtitles/'): return self.serve_subtitle_route(p[len('/api/subtitles/'):], q)
                if p == '/api/playlists': return self.send_json(playlists())
                if p == '/api/favorites':
                    with connect() as c: rows = c.execute(ITEM_SELECT + ' WHERE f.item_id IS NOT NULL ORDER BY f.created_at DESC').fetchall()
                    return self.send_json({'items': [item_json(r) for r in rows]})
                if p == '/api/progress':
                    with connect() as c: rows = c.execute(ITEM_SELECT + ' WHERE p.item_id IS NOT NULL ORDER BY p.updated_at DESC').fetchall()
                    return self.send_json({'items': [item_json(r) for r in rows]})
                if p.startswith('/api/image'): return self.image(q.get('url', [''])[0])
                if p.startswith('/api/epg/'): return self.epg(p[len('/api/epg/'):])
                if p == '/api/export':
                    return self.send_json(export_state_dict(), extra={'Content-Disposition': 'attachment; filename="mavie-yedek.json"'})
                if p.startswith('/media/'): return self.media(p)
                return self.send_json({'error': 'Sayfa bulunamadı.', 'error_code': 'not_found'}, 404)
            if p == '/tv':
                loc = '/tv/' + (('?' + u.query) if u.query else '')
                self.headers_out(302, 'text/plain; charset=utf-8', 0, {'Location': loc})
                return
            if p.startswith('/tv/'):
                return self.static_tv(p)
            return self.static(p)
        except Exception as e: self.handle_error(e)
    def do_POST(self): self.mutate('POST')
    def do_PATCH(self): self.mutate('PATCH')
    def do_PUT(self):
        try:
            if not self.guard(): return
            self.send_json({'error': 'Bu HTTP yöntemi desteklenmiyor.', 'error_code': 'method_not_allowed'}, 405, {'Allow': 'GET, HEAD, POST, PATCH, DELETE'})
        except Exception as e:
            self.handle_error(e)
    def do_DELETE(self): self.mutate('DELETE')
    def mutate(self, method):
        global provider, _library_version
        try:
            if not self.guard(mutation=True): return
            p = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
            if p == '/api/pair' and method == 'POST':
                code_attempt = str(self.body().get('code', ''))
                now = time.monotonic(); ip = self.client_address[0]
                with resource_lock:
                    pair_attempts[ip] = [x for x in pair_attempts[ip] if x > now - 300]
                    if len(pair_attempts[ip]) >= 10: return self.send_json({'error': 'Çok fazla deneme. 5 dakika sonra yeniden deneyin.', 'error_code': 'rate_limited'}, 429)
                    pair_attempts[ip].append(now)
                    if not secrets.compare_digest(code_attempt, PAIR_CODE): return self.send_json({'error': 'Eşleştirme kodu yanlış.', 'error_code': 'invalid_pairing_code'}, 403)
                    pair_attempts[ip].clear()
                return self.send_json({'ok': True}, extra={'Set-Cookie': self.device_cookie()})
            if not self.require_auth(): return
            d = self.body() if method != 'DELETE' or int(self.headers.get('Content-Length', '0') or 0) > 0 else {}
            if p == '/api/demo' and method == 'POST':
                if not self.is_local: return self.send_json({'error': 'Demo kaynağı yalnızca ana cihaz üzerinden açılabilir.', 'error_code': 'local_only'}, 403)
                if get_sync_state()['syncing']: raise ValueError('Katalog güncelleniyor. Bittikten sonra tekrar deneyin.')
                stop_all()
                subtitle_store.clear_all()
                _reset_thumbnail_store()
                with profile_lock:
                    with connect() as c:
                        for table in ('items', 'categories', 'favorites', 'progress', 'playlist_items', 'media_tracks', 'track_preferences', 'profile_snapshots'): c.execute('DELETE FROM ' + table)
                        c.execute("DELETE FROM meta WHERE key='catalog_updated'")
                with _home_lock:
                    _library_version += 1
                config = {'type': 'demo', 'name': 'Açık Sinema (Demo)'}
                save_config(config); provider = Provider(config); sync_catalog()
                return self.send_json({'ok': True})
            if p == '/api/profiles' and method == 'POST':
                name = string(d.get('name'), 60).strip()
                if not name: raise ValueError('Profil adı boş olamaz.')
                raw_kids = bool(d.get('isKids', False))
                age_limit = normalize_age_limit(d.get('ageLimit'), raw_kids)
                is_kids = raw_kids or age_limit <= 7
                color = str(d.get('avatarColor') or '#7C3AED')
                if not re.fullmatch(r'#[0-9A-Fa-f]{6}', color): color = '#7C3AED'
                raw_pin = str(d.get('pin', '')).strip()
                pin_hash = _hash_pin(raw_pin)
                pid = 'p_' + secrets.token_urlsafe(8)
                with profile_lock:
                    with connect() as c:
                        c.execute('INSERT INTO profiles(id,name,avatar_color,is_kids,pin_hash,created_at,age_limit) VALUES(?,?,?,?,?,?,?)', (pid, name, color, int(is_kids), pin_hash, stamp(), age_limit))
                return self.send_json({'ok': True, 'profile': {'id': pid, 'name': name, 'avatarColor': color, 'isKids': is_kids, 'ageLimit': age_limit, 'hasPin': bool(pin_hash)}}, 201)
            if p.startswith('/api/profiles/') and method == 'PATCH':
                pid = p[len('/api/profiles/'):]
                if not pid or '/' in pid:
                    return self.send_json({'error': 'Profil bulunamadı.', 'error_code': 'not_found'}, 404)
                ip = self.client_address[0]
                key = 'pin:' + ip + ':' + pid
                now = time.monotonic()
                with resource_lock:
                    attempts = [x for x in pair_attempts[key] if x > now - 300]
                    pair_attempts[key] = attempts
                    if len(attempts) >= 10:
                        return self.send_json({'error': 'Çok fazla PIN denemesi. 5 dakika bekleyin.', 'error_code': 'rate_limited'}, 429)
                with profile_lock:
                    with connect() as c:
                        row = c.execute('SELECT id,name,avatar_color,is_kids,pin_hash,age_limit FROM profiles WHERE id=?', (pid,)).fetchone()
                        if not row:
                            return self.send_json({'error': 'Profil bulunamadı.', 'error_code': 'not_found'}, 404)
                        existing_pin_hash = row['pin_hash']
                        if existing_pin_hash:
                            cur_pin = str(d.get('currentPin', '')).strip()
                            if not _verify_pin(cur_pin, existing_pin_hash):
                                with resource_lock:
                                    pair_attempts[key].append(time.monotonic())
                                return self.send_json({'error': 'Mevcut profil PIN kodu hatalı.', 'error_code': 'invalid_pin'}, 403)
                        with resource_lock:
                            pair_attempts[key].clear()
                        new_name = string(d.get('name'), 60).strip() if 'name' in d else row['name']
                        if not new_name:
                            raise ValueError('Profil adı boş olamaz.')
                        new_color = str(d.get('avatarColor') or row['avatar_color'])
                        if not re.fullmatch(r'#[0-9A-Fa-f]{6}', new_color):
                            new_color = row['avatar_color']
                        if 'ageLimit' in d or 'isKids' in d:
                            raw_kids = bool(d.get('isKids', False))
                            new_age = normalize_age_limit(d.get('ageLimit'), raw_kids)
                            new_kids = raw_kids or new_age <= 7
                        else:
                            new_kids = bool(row['is_kids'])
                            new_age = normalize_age_limit(row['age_limit'], new_kids)
                        new_pin_hash = existing_pin_hash
                        if d.get('clearPin'):
                            new_pin_hash = ''
                        elif str(d.get('pin', '')).strip():
                            new_pin_hash = _hash_pin(str(d.get('pin', '')).strip())
                        c.execute(
                            'UPDATE profiles SET name=?, avatar_color=?, is_kids=?, pin_hash=?, age_limit=? WHERE id=?',
                            (new_name, new_color, int(new_kids), new_pin_hash, new_age, pid),
                        )
                with _home_lock:
                    _home_cache.update(rec_key=None, recommendations=None)
                return self.send_json({'ok': True, 'profile': {'id': pid, 'name': new_name, 'avatarColor': new_color, 'isKids': new_kids, 'ageLimit': new_age, 'hasPin': bool(new_pin_hash), 'active': pid == active_profile_id()}})
            if p == '/api/profiles/switch' and method == 'POST':
                pid = str(d.get('id', '')).strip()
                ip = self.client_address[0]
                key = 'pin:' + ip + ':' + pid
                now = time.monotonic()
                with resource_lock:
                    attempts = [x for x in pair_attempts[key] if x > now - 300]
                    pair_attempts[key] = attempts
                    if len(attempts) >= 10:
                        return self.send_json({'error': 'Çok fazla PIN denemesi. 5 dakika bekleyin.', 'error_code': 'rate_limited'}, 429)
                try:
                    profile = switch_profile(pid, d.get('pin', ''))
                except ValueError as err:
                    if 'PIN' in str(err):
                        with resource_lock:
                            pair_attempts[key].append(time.monotonic())
                        return self.send_json({'error': str(err), 'error_code': 'invalid_pin'}, 403)
                    raise
                with resource_lock:
                    pair_attempts[key].clear()
                return self.send_json({'ok': True, 'profile': profile})
            if p.startswith('/api/profiles/') and method == 'DELETE':
                pid = p[len('/api/profiles/'):]
                if not pid:
                    return self.send_json({'error': 'Profil bulunamadı.', 'error_code': 'not_found'}, 404)
                if pid == 'default': raise ValueError('Ana profil silinemez.')
                with profile_lock:
                    with connect() as c:
                        exists = c.execute('SELECT 1 FROM profiles WHERE id=?', (pid,)).fetchone()
                    if not exists:
                        return self.send_json({'error': 'Profil bulunamadı.', 'error_code': 'not_found'}, 404)
                    if pid == active_profile_id(): switch_profile('default')
                    with connect() as c:
                        c.execute('DELETE FROM profiles WHERE id=?', (pid,))
                        c.execute('DELETE FROM profile_snapshots WHERE profile_id=?', (pid,))
                return self.send_json({'ok': True})
            if p == '/api/settings' and method == 'POST':
                if not self.is_local: return self.send_json({'error': 'Medya kaynağını yalnızca ana cihaz üzerinden değiştirebilirsiniz.', 'error_code': 'local_only'}, 403)
                if get_sync_state()['syncing']: raise ValueError('Katalog güncelleniyor. Bittikten sonra kaynağı değiştirin.')
                source_type = str(d.get('type') or ('local' if d.get('localDir') else ('m3u' if d.get('m3uUrl') else 'xtream'))).strip().lower()
                epg_url = validate_source_url(d['epgUrl']) if str(d.get('epgUrl', '')).strip() else ''
                allow_lan_opt = bool(d['allowLanSources']) if 'allowLanSources' in d else None
                if source_type == 'local':
                    local_dir = str(local_media.validate_local_dir(d.get('localDir', '')))
                    config = {'type': 'local', 'name': string(d.get('name') or 'Yerel Klasör', 80), 'localDir': local_dir, 'epgUrl': epg_url}
                    if epg_url:
                        with _lan_override(allow_lan_opt): safe_public_url(epg_url)
                    test_provider = Provider(config); account = test_provider.account()
                    changed = config.get('localDir') != provider.config.get('localDir') or provider.mode != 'local'
                elif source_type == 'm3u':
                    m3u_url = validate_source_url(d.get('m3uUrl', ''))
                    config = {'type': 'm3u', 'name': string(d.get('name') or 'M3U Listesi', 80), 'm3uUrl': m3u_url, 'epgUrl': epg_url}
                    if allow_lan_opt:
                        config['allowLanSources'] = True
                    with _lan_override(allow_lan_opt):
                        safe_public_url(m3u_url)
                        if epg_url: safe_public_url(epg_url)
                        raw = remote_read(m3u_url, timeout=35, max_bytes=200 * 1024 * 1024)
                    parsed = m3u.parse_m3u(raw.decode('utf-8-sig', errors='replace'))
                    if not parsed['items']:
                        raise ValueError('M3U listesinde oynatılabilir yayın veya içerik bulunamadı.')
                    _set_prefetched_m3u(m3u_url, parsed)
                    test_provider = Provider(config); account = test_provider.account()
                    changed = config.get('m3uUrl') != provider.config.get('m3uUrl') or provider.mode != 'm3u'
                else:
                    config = {'type': 'xtream', 'name': string(d.get('name') or 'Sunucu', 80), 'host': validate_host(d.get('host', '')), 'username': str(d.get('username') or provider.config.get('username', '')).strip()[:200], 'password': str(d.get('password') or provider.config.get('password', ''))[:200], 'epgUrl': epg_url}
                    if allow_lan_opt:
                        config['allowLanSources'] = True
                    if not config['username'] or not config['password']: raise ValueError('Kullanıcı adı ve şifre gerekli.')
                    with _lan_override(allow_lan_opt):
                        if epg_url: safe_public_url(epg_url)
                        test_provider = Provider(config); account = test_provider.account()
                    changed = provider.mode != 'xtream' or any(config[k] != provider.config.get(k) for k in ('host', 'username', 'password'))
                if changed:
                    stop_all()
                    subtitle_store.clear_all()
                    _reset_thumbnail_store()
                    with profile_lock:
                        with connect() as c:
                            for table in ('items', 'categories', 'favorites', 'progress', 'playlist_items', 'media_tracks', 'track_preferences', 'profile_snapshots'): c.execute('DELETE FROM ' + table)
                            c.execute("DELETE FROM meta WHERE key='catalog_updated'")
                    with _home_lock:
                        _library_version += 1
                save_config(config); provider = test_provider; meta_set('account', account); launch_sync()
                return self.send_json({'ok': True})
            if p == '/api/catalog/sync' and method == 'POST': launch_sync(); return self.send_json({'ok': True}, 202)
            if p == '/api/favorites' and method == 'POST':
                iid = str(d.get('id', '')); get_row(iid)
                with profile_lock:
                    with connect() as c:
                        if d.get('favorite', True): c.execute('INSERT OR IGNORE INTO favorites VALUES(?,?)', (iid, stamp()))
                        else: c.execute('DELETE FROM favorites WHERE item_id=?', (iid,))
                return self.send_json({'ok': True})
            if p == '/api/progress' and method == 'POST':
                iid = str(d.get('id', '')); r = get_row(iid)
                if d.get('sessionId'):
                    with resource_lock: session = media_sessions.get(str(d['sessionId']))
                    if not session or session['item'] != iid:
                        return self.send_json({'error': 'İzleme başka bir oturumda devam ediyor.', 'error_code': 'session_expired'}, 410)
                if r['kind'] not in ('vod', 'episode'): return self.send_json({'ok': True})
                pos = max(0, number(d.get('position'))); dur = max(0, number(d.get('duration')))
                if dur: pos = min(pos, dur)
                completed = bool(d.get('completed')) or (dur > 0 and pos / dur >= .95)
                with profile_lock:
                    with connect() as c: c.execute('INSERT OR REPLACE INTO progress VALUES(?,?,?,?,?)', (iid, pos, dur, int(completed), stamp()))
                return self.send_json({'ok': True})
            if p.startswith('/api/progress/') and method == 'DELETE':
                with profile_lock:
                    with connect() as c: c.execute('DELETE FROM progress WHERE item_id=?', (p[len('/api/progress/'):],))
                return self.send_json({'ok': True})
            if p == '/api/playlists' and method == 'POST':
                name = string(d.get('name'), 100).strip()
                if not name: raise ValueError('Liste adı boş olamaz.')
                pid = secrets.token_urlsafe(12)
                with profile_lock:
                    with connect() as c: c.execute('INSERT INTO playlists VALUES(?,?,?)', (pid, name, stamp()))
                return self.send_json({'ok': True, 'id': pid}, 201)
            if p.startswith('/api/playlists/') and method in ('PATCH', 'DELETE'):
                pid = p[len('/api/playlists/'):]
                with profile_lock:
                    with connect() as c:
                        if not c.execute('SELECT 1 FROM playlists WHERE id=?', (pid,)).fetchone(): raise ValueError('Liste bulunamadı.')
                        if method == 'DELETE': c.execute('DELETE FROM playlists WHERE id=?', (pid,))
                        else:
                            if 'name' in d:
                                name = string(d['name'], 100).strip()
                                if not name: raise ValueError('Liste adı boş olamaz.')
                                c.execute('UPDATE playlists SET name=? WHERE id=?', (name, pid))
                            if d.get('itemId'):
                                iid = str(d['itemId']); get_row(iid)
                                n = c.execute('SELECT coalesce(max(position),-1)+1 FROM playlist_items WHERE playlist_id=?', (pid,)).fetchone()[0]
                                c.execute('INSERT OR IGNORE INTO playlist_items VALUES(?,?,?)', (pid, iid, n))
                            if d.get('removeItemId'): c.execute('DELETE FROM playlist_items WHERE playlist_id=? AND item_id=?', (pid, str(d['removeItemId'])))
                            if isinstance(d.get('order'), list):
                                existing = {r[0] for r in c.execute('SELECT item_id FROM playlist_items WHERE playlist_id=?', (pid,))}
                                order = d['order']
                                if not all(isinstance(x, str) for x in order) or len(order) != len(existing) or set(order) != existing: raise ValueError('Sıralama listedeki tüm içerikleri içermeli.')
                                c.executemany('UPDATE playlist_items SET position=? WHERE playlist_id=? AND item_id=?', [(i, pid, iid) for i, iid in enumerate(order)])
                return self.send_json({'ok': True})
            if p == '/api/play' and method == 'POST': return self.send_json(play_item(str(d.get('id', '')), str(d.get('mode', 'direct')), d.get('start', 0), d))
            if p.startswith('/api/play/'):
                parts = p.strip('/').split('/')
                sid = parts[2] if len(parts) >= 3 else ''
                if not sid:
                    return self.send_json({'error': 'Oynatma oturumu kimliği geçersiz.', 'error_code': 'invalid_session'}, 400)
                with resource_lock:
                    s = media_sessions.get(sid)
                    if s: s['touched'] = time.monotonic()
                if method == 'DELETE' and len(parts) == 3:
                    stop_session(sid)
                    return self.send_json({'ok': True})
                if method == 'POST' and len(parts) == 4 and parts[3] == 'ping':
                    if not s: return self.send_json({'error': 'Oynatma başka cihazda başlatıldı veya oturum sona erdi.', 'error_code': 'session_expired', 'code': 'session_expired'}, 410)
                    if s.get('sourceToken'):
                        try:
                            window = playback.ping(sid, position=d.get('position'))
                        except FileNotFoundError as exc:
                            stop_session(sid)
                            return self.send_json({'error': str(exc) or 'Oynatma oturumu sona erdi.', 'error_code': 'session_expired', 'code': 'session_expired'}, 410)
                    else:
                        window = {}
                    return self.send_json({'ok': True, **(window or {})})
                if method == 'POST' and len(parts) == 4 and parts[3] == 'pause':
                    if not s: return self.send_json({'error': 'Oynatma oturumu sona erdi.', 'error_code': 'session_expired', 'code': 'session_expired'}, 410)
                    desired = bool(d.get('paused'))
                    if s.get('sourceToken'):
                        try:
                            pause_state = playback.pause(sid, desired)
                        except FileNotFoundError as exc:
                            stop_session(sid)
                            return self.send_json({'error': str(exc) or 'Oynatma oturumu sona erdi.', 'error_code': 'session_expired', 'code': 'session_expired'}, 410)
                    else:
                        pause_state = {'paused': desired, 'processPaused': False, 'softPause': False}
                    return self.send_json({'ok': True, **(pause_state or {})})
            if p == '/api/track-preferences' and method == 'POST':
                iid = str(d.get('id', '')); get_row(iid)
                return self.send_json({'ok': True, 'selection': save_track_preferences(iid, d)})
            if p.startswith('/api/subtitles/') and p.endswith('/upload') and method == 'POST':
                tail = p[len('/api/subtitles/'):-len('/upload')].strip('/')
                return self.handle_subtitle_upload(tail, d)
            if p == '/api/import' and method == 'POST': return self.import_state(d.get('data'))
            if p == '/api/devices/revoke' and method == 'POST':
                if not self.is_local: return self.send_json({'error': 'Bu işlem yalnızca ana cihaz üzerinde kullanılabilir.', 'error_code': 'local_only'}, 403)
                with connect() as c: c.execute('DELETE FROM devices')
                stop_all()
                return self.send_json({'ok': True}, extra={'Set-Cookie': self.device_cookie()})
            self.send_json({'error': 'İşlem bulunamadı.', 'error_code': 'not_found'}, 404)
        except Exception as e: self.handle_error(e)
    def static_tv(self, p):
        rel = p[len('/tv/'):]
        if rel == '':
            rel = 'index.html'
        if rel.startswith('/') or '\\' in rel or '..' in rel.split('/'):
            return self.send_json({'error': 'Dosya bulunamadı.', 'error_code': 'not_found'}, 404)
        if rel.startswith('vendor/'):
            vendor_root = (PUBLIC / 'vendor').resolve()
            vendor_rel = rel[len('vendor/'):]
            if not vendor_rel or vendor_rel.startswith('/') or '..' in vendor_rel.split('/'):
                return self.send_json({'error': 'Dosya bulunamadı.', 'error_code': 'not_found'}, 404)
            target = (vendor_root / vendor_rel).resolve()
            if not target.is_relative_to(vendor_root) or not target.is_file():
                return self.send_json({'error': 'Dosya bulunamadı.', 'error_code': 'not_found'}, 404)
        else:
            tv_root = TV_DIR.resolve()
            target = (tv_root / rel).resolve()
            if not target.is_relative_to(tv_root) or not target.is_file():
                return self.send_json({'error': 'Dosya bulunamadı.', 'error_code': 'not_found'}, 404)
        ext = {}
        if self.is_local and rel == 'index.html' and not self.authorized():
            ext['Set-Cookie'] = self.device_cookie()
        # Keep strict script-src 'self' while permitting TV browsers to play open/standalone HLS/HTTP streams.
        ext['Content-Security-Policy'] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' https: http: data: blob:; media-src 'self' https: http: blob:; "
            "connect-src 'self' https: http:; worker-src 'self' blob:; "
            "object-src 'none'; frame-ancestors 'none'; base-uri 'self'"
        )
        raw = target.read_bytes()
        ext_types = {
            '.html': 'text/html; charset=utf-8',
            '.js': 'application/javascript; charset=utf-8',
            '.css': 'text/css; charset=utf-8',
            '.json': 'application/json; charset=utf-8',
            '.svg': 'image/svg+xml',
            '.png': 'image/png',
            '.ico': 'image/x-icon',
            '.webmanifest': 'application/manifest+json; charset=utf-8',
        }
        ctype = ext_types.get(target.suffix.lower())
        if not ctype:
            typ = mimetypes.guess_type(str(target))[0] or 'application/octet-stream'
            ctype = typ + ('; charset=utf-8' if typ.startswith('text/') else '')
        self.headers_out(200, ctype, len(raw), ext)
        if self.command != 'HEAD':
            self.wfile.write(raw)
    def static(self, p):
        if p == '/': p = '/index.html'
        target = (PUBLIC / p.lstrip('/')).resolve()
        if not target.is_relative_to(PUBLIC.resolve()) or not target.is_file():
            return self.send_json({'error': 'Dosya bulunamadı.', 'error_code': 'not_found'}, 404)
        ext = {}
        if self.is_local and p == '/index.html' and not self.authorized(): ext['Set-Cookie'] = self.device_cookie()
        # Assets are app-owned; provider metadata never becomes HTML.
        ext['Content-Security-Policy'] = "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; worker-src 'self' blob:; object-src 'none'; frame-ancestors 'none'; base-uri 'self'"
        raw = target.read_bytes()
        typ = mimetypes.guess_type(str(target))[0] or 'application/octet-stream'
        ct = typ + ('; charset=utf-8' if typ.startswith('text/') else '')
        total_len = len(raw)
        if typ.startswith(('video/', 'audio/')):
            ext['Accept-Ranges'] = 'bytes'
            rng = self.headers.get('Range', '').strip()
            m_rng = re.fullmatch(r'bytes=(\d*)-(\d*)', rng)
            if m_rng and total_len > 0:
                s_str, e_str = m_rng.groups()
                start_b = int(s_str) if s_str else max(0, total_len - int(e_str or 0))
                end_b = int(e_str) if (s_str and e_str) else total_len - 1
                end_b = min(end_b, total_len - 1)
                if 0 <= start_b <= end_b:
                    chunk = raw[start_b:end_b + 1]
                    ext['Content-Range'] = f'bytes {start_b}-{end_b}/{total_len}'
                    self.headers_out(206, ct, len(chunk), ext)
                    if self.command != 'HEAD': self.wfile.write(chunk)
                    return
        self.headers_out(200, ct, total_len, ext)
        if self.command != 'HEAD': self.wfile.write(raw)
    def image(self, url):
        if not url: return self.send_json({'error': 'Görsel yok.', 'error_code': 'not_found'}, 404)
        url = validate_source_url(url)
        digest = hashlib.sha256(url.encode()).hexdigest()
        folder = DATA / 'images'; folder.mkdir(exist_ok=True)
        target = folder / digest
        with image_locks[int(digest[0], 16)]:
            if target.exists():
                b = target.read_bytes()
            else:
                with remote(url, timeout=12) as r:
                    if not r.headers.get('Content-Type', '').lower().startswith('image/'): return self.send_json({'error': 'Görsel bulunamadı.', 'error_code': 'not_found'}, 404)
                    b = r.read(5 * 1024 * 1024 + 1)
                if len(b) > 5 * 1024 * 1024: raise ValueError('Görsel çok büyük.')
                # Persist only raster images, never active SVG/HTML returned by a provider.
                if not (b.startswith(b'\xff\xd8\xff') or b.startswith(b'\x89PNG') or b.startswith(b'GIF8') or (b.startswith(b'RIFF') and b[8:12] == b'WEBP')):
                    return self.send_json({'error': 'Görsel biçimi desteklenmiyor.', 'error_code': 'unsupported_media_type'}, 404)
                target.write_bytes(b)
        typ = 'image/jpeg' if b.startswith(b'\xff\xd8') else ('image/png' if b.startswith(b'\x89PNG') else ('image/gif' if b.startswith(b'GIF') else 'image/webp'))
        self.headers_out(200, typ, len(b), {'Cache-Control': 'private, max-age=86400'})
        if self.command != 'HEAD': self.wfile.write(b)
    def epg(self, iid):
        r = get_row(iid)
        if r['kind'] != 'live': raise ValueError('Yayın akışı yalnızca canlı yayınlar için kullanılabilir.')
        if provider.mode != 'xtream':
            return self.send_json({'programs': []})
        d = provider.api('get_short_epg', stream_id=r['provider_id'], limit=12)
        programs = []
        def decode(x):
            try: return base64.b64decode(str(x), validate=True).decode('utf-8')
            except (ValueError, UnicodeError): return string(x, 10000)
        for e in d.get('epg_listings', []) if isinstance(d, dict) else []:
            if not isinstance(e, dict): continue
            programs.append({'title': decode(e.get('title', '')), 'description': decode(e.get('description', '')), 'start': e.get('start_timestamp') or e.get('start'), 'end': e.get('stop_timestamp') or e.get('end')})
        return self.send_json({'programs': programs})
    def source_failure(self, message, code, sid=None, source_token=None):
        with resource_lock:
            owner = media_sessions.get(sid) if sid else internal_sources.get(source_token)
            if owner is not None: owner['source_error'] = {'error': message, 'code': code}
        return PlaybackError(message, code=code)
    @staticmethod
    def _ass_to_vtt(text):
        cues, _ = subtitles_mod.parse_subtitle_bytes(str(text or '').encode('utf-8'), fmt_hint='ass')
        return subtitles_mod.cues_to_vtt(cues)

    def _resolve_local_sidecar_path(self, row, idx):
        if provider.mode != 'local':
            raise PermissionError('Yerel altyazı yalnızca yerel klasör modunda kullanılabilir.')
        subs = json.loads(row['extra']).get('subtitles') or []
        if idx < 0 or idx >= len(subs):
            raise FileNotFoundError('Altyazı bulunamadı.')
        root = local_media.validate_local_dir(provider.config.get('localDir', ''))
        target = Path(subs[idx]).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            raise FileNotFoundError('Altyazı dosyası bulunamadı.')
        return target

    def _prepare_subtitle_track(self, iid, row, track_id, sid=None):
        """Ensure sidecar / local / direct-MP4 tracks are populated in SubtitleStore and return track_meta."""
        norm_tid = _normalize_track_pref_value('subtitle', track_id)
        if not isinstance(norm_tid, str) or not _SUBTITLE_PREF_RE.fullmatch(norm_tid) or norm_tid == 'off':
            raise ValueError('Altyazı kimliği geçersiz.')
        if norm_tid.startswith('sidecar:'):
            idx = int(norm_tid.split(':', 1)[1])
            target = self._resolve_local_sidecar_path(row, idx)
            lang = subtitles_mod.normalize_language('und', target.stem)
            subtitle_store.load_sidecar_file(iid, norm_tid, target, language=lang)
            return norm_tid, {'id': norm_tid, 'kind': 'text', 'bitmap': False, 'supported': True, 'source': 'sidecar'}
        if norm_tid.startswith('external:'):
            meta = next((e for e in subtitle_store.list_external(iid) if e['id'] == norm_tid), None)
            if meta is None:
                raise FileNotFoundError('Harici altyazı bulunamadı.')
            return norm_tid, meta

        # Embedded stream:N
        stream_idx = int(norm_tid.split(':', 1)[1])
        tracks = cached_tracks(iid, fresh=False) or {'subtitles': []}
        track_meta = next((s for s in tracks.get('subtitles', []) if s.get('id') == norm_tid or s.get('index') == stream_idx), None)
        if track_meta:
            codec_l = str(track_meta.get('codec') or '').strip().lower()
            caps = subtitles_mod.subtitle_codec_capabilities(codec_l)
            is_burnin = (
                track_meta.get('burnInRequired') is True
                or subtitles_mod.is_burnin_bitmap_codec(codec_l)
                or (not codec_l and bool(track_meta.get('bitmap')))
            )
            if is_burnin:
                return norm_tid, {
                    **track_meta,
                    'kind': 'bitmap',
                    'bitmap': True,
                    'overlaySupported': False,
                    'burnInRequired': True,
                }
            if track_meta.get('supported') is False or caps['kind'] == 'unsupported':
                return norm_tid, {**track_meta, 'kind': 'unsupported', 'supported': False}

        # Check whether active sidetap or cache already serves this track.
        probe_res = subtitle_store.get_cues(iid, norm_tid, since_version=0, session_id=sid, track_meta=track_meta)
        if probe_res['complete'] or probe_res['status'] in ('streaming', 'extracting') or probe_res['totalCount'] > 0:
            return norm_tid, track_meta

        # Fast on-demand extraction for local files (text + HDMV PGS) or direct-play seekable MP4s (when maxConnections >= 2).
        if playback is not None and playback.available:
            src = provider.source(row, hls=False)
            codec = (track_meta or {}).get('codec', '')
            lang = (track_meta or {}).get('language', 'und')
            ffmpeg_bin = _get_ffmpeg_path()
            if isinstance(src, str) and src.startswith('local://') and ffmpeg_bin:
                try:
                    root = local_media.validate_local_dir(provider.config.get('localDir', ''))
                    local_target = Path(src[len('local://'):]).resolve()
                    if local_target.is_relative_to(root) and local_target.is_file():
                        subtitle_store.extract_local_track(
                            ffmpeg_bin, local_target, iid, norm_tid, stream_idx,
                            codec=codec, language=lang, timeout=25.0,
                        )
                except ValueError:
                    pass
            elif isinstance(src, str) and src.startswith(('http://', 'https://')) and ffmpeg_bin:
                if _account_max_connections() >= 2:
                    ext = str(row['extension'] or '').lower()
                    if ext in ('mp4', 'm4v', 'mov') and subtitles_mod.classify_subtitle_codec(codec) == 'text':
                        tok = secrets.token_urlsafe(24)
                        with resource_lock:
                            internal_sources[tok] = {'url': src, 'touched': time.monotonic()}
                        try:
                            subtitle_store.extract_local_track(
                                ffmpeg_bin,
                                f'http://127.0.0.1:{HTTP_PORT}/internal/source/{tok}',
                                iid, norm_tid, stream_idx,
                                codec=codec, language=lang, timeout=15.0,
                            )
                        finally:
                            with resource_lock:
                                s_obj = internal_sources.pop(tok, None)
                                _notify_source_cond(s_obj)
                            if s_obj:
                                abort_connections(list(s_obj.get('connections', ())))
        return norm_tid, track_meta

    def handle_subtitle_upload(self, iid_raw, body):
        iid = urllib.parse.unquote(iid_raw)
        get_row(iid)
        filename = str(body.get('filename') or 'harici.srt').strip()[:180]
        language = str(body.get('language') or '').strip()[:24]
        raw_bytes = None
        if isinstance(body.get('contentBase64'), str) and body['contentBase64']:
            try:
                raw_bytes = base64.b64decode(body['contentBase64'], validate=True)
            except ValueError:
                raise ValueError('Altyazı verisi (base64) okunamadı.') from None
        elif isinstance(body.get('content'), str):
            raw_bytes = body['content'].encode('utf-8')
        else:
            raise ValueError('Altyazı içeriği eksik.')
        meta = subtitle_store.upload_external(iid, filename, raw_bytes, language=language)
        meta['url'] = f'/api/subtitles/{urllib.parse.quote(iid, safe="")}/track/{urllib.parse.quote(meta["id"], safe="")}.vtt'
        cues_data = subtitle_store.get_cues(iid, meta['id'], since_version=0)
        return self.send_json({
            'ok': True,
            'track': meta,
            'cues': cues_data['cues'],
            'totalCount': cues_data['totalCount'],
            'encoding': meta.get('encoding', 'utf-8'),
        })

    def serve_preview(self, raw_iid, q):
        iid = urllib.parse.unquote(raw_iid.strip('/'))
        if not iid or '/' in iid or not ID_RE.fullmatch(iid):
            return self.send_json({'error': 'İçerik bulunamadı.', 'error_code': 'not_found'}, 404)
        try:
            row = get_row(iid)
        except ValueError:
            return self.send_json({'error': 'İçerik katalogda bulunamadı.', 'error_code': 'not_found'}, 404)

        raw_t = (q.get('t') or [''])[0]
        try:
            target_sec = float(raw_t)
        except (TypeError, ValueError):
            return self.send_json({'error': 'Geçersiz zaman damgası.', 'error_code': 'invalid_request'}, 400)
        if not math.isfinite(target_sec) or target_sec < 0:
            return self.send_json({'error': 'Geçersiz zaman damgası.', 'error_code': 'invalid_request'}, 400)

        sid = (q.get('sessionId') or [''])[0].strip() or None
        session_window = None
        if sid:
            with resource_lock:
                sess = media_sessions.get(sid)
            if (
                sess
                and sess.get('item') == iid
                and playback is not None
                and callable(getattr(playback, 'get_session_media_window', None))
            ):
                win = playback.get_session_media_window(sid)
                if isinstance(win, dict):
                    session_window = win

        raw_src = ''
        if row['kind'] != 'series':
            try:
                raw_src = provider.source(row, hls=False)
            except ValueError:
                raw_src = ''

        is_local = False
        local_path = None
        if isinstance(raw_src, str) and raw_src.startswith('local://') and provider.mode == 'local':
            try:
                root = local_media.validate_local_dir(provider.config.get('localDir', ''))
                cand = Path(raw_src[len('local://'):]).resolve()
                if cand.is_relative_to(root) and cand.is_file():
                    is_local = True
                    local_path = cand
            except (ValueError, OSError):
                pass

        allow_remote = (
            (not is_local)
            and row['kind'] not in ('live', 'series')
            and _account_max_connections() >= 2
            and isinstance(raw_src, str)
            and raw_src.startswith(('http://', 'https://'))
        )
        chapters = (cached_tracks(iid, fresh=False) or {}).get('chapters', [])

        preview_source_url = ''
        preview_tok = None
        if allow_remote:
            preview_tok = secrets.token_urlsafe(24)
            with resource_lock:
                internal_sources[preview_tok] = {'url': raw_src, 'touched': time.monotonic()}
            preview_source_url = f'http://127.0.0.1:{HTTP_PORT}/internal/source/{preview_tok}'

        try:
            result = thumbnail_store.get_preview(
                iid,
                target_sec,
                source_url=preview_source_url,
                is_local=is_local,
                local_path=local_path,
                session_window=session_window,
                allow_remote=allow_remote,
                chapters=chapters,
            )
        finally:
            if preview_tok is not None:
                with resource_lock:
                    s_obj = internal_sources.pop(preview_tok, None)
                    _notify_source_cond(s_obj)
                if s_obj:
                    abort_connections(list(s_obj.get('connections', ())))

        chapter_title = str(result.get('chapterTitle') or '').strip()
        chapter_hdr = urllib.parse.quote(chapter_title, safe=' -_.,:()') if chapter_title else ''

        if result.get('available') and result.get('data'):
            data = result['data']
            extra_hdrs = {
                'Cache-Control': 'private, max-age=120',
                'X-Preview-Time': str(result.get('exactTime', target_sec)),
                'X-Preview-Source': str(result.get('source', 'cache')),
            }
            if chapter_hdr:
                extra_hdrs['X-Preview-Chapter'] = chapter_hdr
            self.headers_out(200, 'image/jpeg', len(data), extra_hdrs)
            if self.command != 'HEAD':
                self.wfile.write(data)
            return

        raw_reason = str(result.get('reason') or '')
        if raw_reason == 'single_connection':
            reason = 'single_connection'
        elif raw_reason == 'coalesced':
            reason = 'buffering'
        else:
            reason = 'unavailable'
        self.send_response(204)
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Content-Security-Policy', "default-src 'none'; sandbox")
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Preview-Reason', reason)
        if chapter_hdr:
            self.send_header('X-Preview-Chapter', chapter_hdr)
        self.end_headers()

    def serve_subtitle_route(self, tail, q):
        parts = [p for p in tail.strip('/').split('/') if p]
        if not parts or '..' in parts:
            return self.send_json({'error': 'Altyazı adresi geçersiz.', 'error_code': 'not_found'}, 404)
        iid = urllib.parse.unquote(parts[0])

        # 0. GET /api/subtitles/{item_id}/bitmap/{track_id}/{cue_id}.png
        if len(parts) == 4 and parts[1] == 'bitmap' and parts[3].endswith('.png'):
            get_row(iid)
            raw_tid = urllib.parse.unquote(parts[2])
            cue_id = urllib.parse.unquote(parts[3][:-4])
            if not re.fullmatch(r'[A-Za-z0-9._-]{1,64}', cue_id) or '..' in cue_id:
                return self.send_json({'error': 'Altyazı görsel kimliği geçersiz.', 'error_code': 'invalid_request'}, 400)
            norm_tid = _normalize_track_pref_value('subtitle', raw_tid)
            if not isinstance(norm_tid, str) or not _SUBTITLE_PREF_RE.fullmatch(norm_tid) or norm_tid == 'off':
                return self.send_json({'error': 'Altyazı kimliği geçersiz.', 'error_code': 'invalid_request'}, 400)
            png = subtitle_store.get_bitmap(iid, norm_tid, cue_id)
            if png is None:
                return self.send_json({'error': 'Altyazı görseli bulunamadı.', 'error_code': 'not_found'}, 404)
            self.headers_out(200, 'image/png', len(png), {'Cache-Control': 'private, max-age=300'})
            if self.command != 'HEAD':
                self.wfile.write(png)
            return

        # 1. GET /api/subtitles/{item_id}/cues?track={track_id}&since={version}&sessionId={sid}
        if len(parts) == 2 and parts[1] == 'cues':
            row = get_row(iid)
            raw_track = (q.get('track') or [''])[0]
            sid = (q.get('sessionId') or [None])[0] or None
            try:
                since = max(0, int((q.get('since') or ['0'])[0] or 0))
            except ValueError:
                since = 0
            try:
                norm_tid, track_meta = self._prepare_subtitle_track(iid, row, raw_track, sid=sid)
            except PermissionError as err:
                return self.send_json({'error': str(err), 'error_code': 'forbidden'}, 403)
            except FileNotFoundError as err:
                return self.send_json({'error': str(err), 'error_code': 'not_found'}, 404)
            payload = subtitle_store.get_cues(iid, norm_tid, since_version=since, session_id=sid, track_meta=track_meta)
            return self.send_json(payload)

        # 2. GET /api/subtitles/{item_id}/track/{track_id}.vtt
        if len(parts) == 3 and parts[1] == 'track' and parts[2].endswith('.vtt'):
            row = get_row(iid)
            raw_tid = urllib.parse.unquote(parts[2][:-4])
            sid = (q.get('sessionId') or [None])[0] or None
            try:
                norm_tid, _ = self._prepare_subtitle_track(iid, row, raw_tid, sid=sid)
            except PermissionError as err:
                return self.send_json({'error': str(err), 'error_code': 'forbidden'}, 403)
            except FileNotFoundError as err:
                return self.send_json({'error': str(err), 'error_code': 'not_found'}, 404)
            vtt = subtitle_store.export_vtt(iid, norm_tid, session_id=sid).encode('utf-8')
            self.headers_out(200, 'text/vtt; charset=utf-8', len(vtt))
            if self.command != 'HEAD':
                self.wfile.write(vtt)
            return

        # 3. Legacy sidecar route: GET /api/subtitles/{item_id}/{idx}.vtt
        if len(parts) == 2 and parts[1].endswith('.vtt'):
            return self.serve_sidecar_subtitle(tail)

        return self.send_json({'error': 'Altyazı adresi geçersiz.', 'error_code': 'not_found'}, 404)

    def serve_sidecar_subtitle(self, tail):
        parts = tail.strip('/').split('/')
        if len(parts) != 2 or not parts[1].endswith('.vtt') or '..' in parts:
            return self.send_json({'error': 'Altyazı adresi geçersiz.', 'error_code': 'not_found'}, 404)
        if provider.mode != 'local':
            return self.send_json({'error': 'Yerel altyazı yalnızca yerel klasör modunda kullanılabilir.', 'error_code': 'forbidden'}, 403)
        iid = urllib.parse.unquote(parts[0])
        try:
            idx = int(parts[1][:-4])
        except ValueError:
            return self.send_json({'error': 'Altyazı dizini geçersiz.', 'error_code': 'not_found'}, 404)
        r = get_row(iid)
        try:
            target = self._resolve_local_sidecar_path(r, idx)
        except PermissionError as err:
            return self.send_json({'error': str(err), 'error_code': 'forbidden'}, 403)
        except FileNotFoundError as err:
            return self.send_json({'error': str(err), 'error_code': 'not_found'}, 404)
        track_id = f'sidecar:{idx}'
        lang = subtitles_mod.normalize_language('und', target.stem)
        subtitle_store.load_sidecar_file(iid, track_id, target, language=lang)
        out = subtitle_store.export_vtt(iid, track_id).encode('utf-8')
        self.headers_out(200, 'text/vtt; charset=utf-8', len(out))
        if self.command != 'HEAD':
            self.wfile.write(out)

    def proxy_local(self, raw_path, sid=None):
        if provider.mode != 'local':
            return self.send_json({'error': 'Yerel dosya modu etkin değil.', 'error_code': 'forbidden'}, 403)
        try:
            root = local_media.validate_local_dir(provider.config.get('localDir', ''))
            target = Path(raw_path).resolve()
            if not target.is_relative_to(root) or not target.is_file():
                return self.send_json({'error': 'Medya dosyası bulunamadı.', 'error_code': 'not_found'}, 404)
            size = target.stat().st_size
            typ = mimetypes.guess_type(str(target))[0] or 'video/mp4'
            range_hdr = self.headers.get('Range', '')
            start, end, status = 0, size - 1, 200
            extra = {'Accept-Ranges': 'bytes'}
            m = re.fullmatch(r'bytes=(\d+)-(\d*)', range_hdr.strip())
            if m and size > 0:
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
                if start >= size or start > end:
                    return self.send_json({'error': 'Geçersiz zaman aralığı.', 'error_code': 'range_not_satisfiable'}, 416)
                end = min(end, size - 1)
                status = 206
                extra['Content-Range'] = f'bytes {start}-{end}/{size}'
            remaining = max(0, end - start + 1) if size > 0 else 0
            self.headers_out(status, typ, remaining, extra)
            if self.command == 'HEAD' or remaining == 0:
                return
            with target.open('rb') as f:
                f.seek(start)
                while remaining > 0:
                    if sid:
                        with resource_lock:
                            session = media_sessions.get(sid)
                            if not session: break
                            session['touched'] = time.monotonic()
                    chunk = f.read(min(128 * 1024, remaining))
                    if not chunk: break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except ValueError:
            return self.send_json({'error': 'Medya dosyasına erişilemiyor.', 'error_code': 'forbidden'}, 403)
    def proxy(self, url, sid=None, source_token=None):
        if isinstance(url, str) and url.startswith('local://'):
            return self.proxy_local(url[len('local://'):], sid)
        hdr = {}
        for k in ('Range', 'If-Range'):
            if self.headers.get(k): hdr[k] = self.headers[k]
        handoff_gen = None
        proxy_cond = None
        source_owner = None
        counted_active = False
        upstream_eof = False
        if source_token and not sid:
            with resource_lock:
                source_owner = internal_sources.get(source_token)
                if source_owner is None:
                    return self.send_json({'error': 'Oynatma oturumu sona erdi.', 'error_code': 'session_expired', 'code': 'session_expired'}, 410)
                handoff_gen = source_owner.get('proxyGen', 0) + 1
                source_owner['proxyGen'] = handoff_gen
                proxy_cond = source_owner.setdefault('proxyCond', threading.Condition(resource_lock))
                old_conns = list(source_owner.get('connections', ()))
                source_owner['connections'] = set()
            if old_conns:
                abort_connections(old_conns)
            deadline = time.monotonic() + 0.5
            with proxy_cond:
                while True:
                    cur = internal_sources.get(source_token)
                    if cur is None:
                        return self.send_json({'error': 'Oynatma oturumu sona erdi.', 'error_code': 'session_expired', 'code': 'session_expired'}, 410)
                    if cur.get('proxyGen') != handoff_gen:
                        self.close_connection = True
                        return
                    if cur.get('activeProxies', 0) <= 0:
                        # Give the upstream peer a brief TCP FIN/RST teardown beat
                        # after an aborted stream so strict maxConnections=1 servers
                        # release the prior slot before the next SYN arrives.
                        settle_rem = (cur.get('lastAbortedAt', 0.0) + 0.015) - time.monotonic()
                        if settle_rem <= 0:
                            break
                        rem = min(settle_rem, deadline - time.monotonic())
                        if rem <= 0:
                            break
                        proxy_cond.wait(rem)
                        continue
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        break
                    proxy_cond.wait(rem)
                cur = internal_sources.get(source_token)
                if cur is None:
                    return self.send_json({'error': 'Oynatma oturumu sona erdi.', 'error_code': 'session_expired', 'code': 'session_expired'}, 410)
                if cur.get('proxyGen') != handoff_gen:
                    self.close_connection = True
                    return
                source_owner = cur
                source_owner['activeProxies'] = source_owner.get('activeProxies', 0) + 1
                counted_active = True

        def _is_source_stale():
            if not (source_token and not sid):
                return False
            with resource_lock:
                cur_src = internal_sources.get(source_token)
                return cur_src is None or cur_src.get('proxyGen') != handoff_gen

        try:
            try: upstream = remote(url, timeout=30, headers=hdr)
            except urllib.error.HTTPError as e:
                e.close()
                if _is_source_stale():
                    self.close_connection = True
                    return
                if e.code == 416:
                    return self.send_json({'error': 'Bu zaman aralığı sunucu tarafından desteklenmiyor.', 'error_code': 'range_not_satisfiable'}, 416)
                raise self.source_failure(_http_error_message(e.code), 'upstream_unavailable', sid, source_token) from None
            except ValueError as e:
                if _is_source_stale():
                    self.close_connection = True
                    return
                raise self.source_failure(str(e) or 'Geçersiz yayın adresi.', 'upstream_unavailable', sid, source_token) from None
            except (urllib.error.URLError, TimeoutError, http.client.HTTPException, OSError):
                if _is_source_stale():
                    self.close_connection = True
                    return
                raise self.source_failure('IPTV video sunucusuna ulaşılamadı. Daha sonra yeniden deneyin.', 'upstream_unavailable', sid, source_token) from None
            with upstream as r:
                expired = False
                superseded = False
                with resource_lock:
                    owner = media_sessions.get(sid) if sid else internal_sources.get(source_token)
                    if (sid or source_token) and owner is None:
                        expired = True
                    elif source_token and not sid and owner.get('proxyGen', 0) != handoff_gen:
                        superseded = True
                    else:
                        if owner is not None:
                            # Completed responses are discarded on the next request to bound bookkeeping.
                            owner['connections'] = {x for x in owner.get('connections', ()) if not x.closed}
                            owner['connections'].add(r)
                        tap = owner.get('mkvTap') if isinstance(owner, dict) else None
                if expired:
                    abort_connections([r])
                    return self.send_json({'error': 'Oynatma oturumu sona erdi.', 'error_code': 'session_expired', 'code': 'session_expired'}, 410)
                if superseded:
                    abort_connections([r])
                    self.close_connection = True
                    return
                conn_id = object()
                tap_open = False
                try:
                    typ = (r.headers.get('Content-Type') or '').split(';')[0].strip() or 'application/octet-stream'
                    if typ.lower() in ('text/html', 'application/xhtml+xml', 'image/svg+xml'):
                        try:
                            has_body = bool(r.read(1))
                        except (http.client.HTTPException, OSError, TimeoutError):
                            has_body = False
                        if _is_source_stale():
                            self.close_connection = True
                            return
                        if not has_body:
                            raise self.source_failure('IPTV sağlayıcısı bu içerik için video göndermiyor (boş yanıt). Daha sonra yeniden deneyin.', 'upstream_empty', sid, source_token)
                        raise self.source_failure('IPTV sağlayıcısı video yerine bir hata sayfası döndürdü. Daha sonra yeniden deneyin.', 'upstream_unavailable', sid, source_token)
                    final_url = r.geturl()
                    is_hls = 'mpegurl' in typ.lower() or urllib.parse.urlsplit(final_url).path.endswith('.m3u8')
                    if sid and is_hls:
                        try:
                            content = r.read(3 * 1024 * 1024 + 1)
                            if len(content) > 3 * 1024 * 1024: raise self.source_failure('Yayın listesi çok büyük.', 'upstream_unavailable', sid, source_token)
                            content = _gunzip_limited(content, 3 * 1024 * 1024, r.headers.get('Content-Encoding', ''))
                        except PlaybackError:
                            raise
                        except (http.client.HTTPException, OSError, TimeoutError, zlib.error, EOFError, ValueError):
                            raise self.source_failure('IPTV yayın listesi okunamadı. Daha sonra yeniden deneyin.', 'upstream_unavailable', sid, source_token) from None
                        text = content.decode('utf-8-sig', errors='replace')
                        if not text.lstrip().startswith('#EXTM3U'): raise self.source_failure('Sunucu geçerli bir HLS yayını göndermedi.', 'upstream_unavailable', sid, source_token)
                        def rewrite(match): return 'URI="' + resource_for(sid, urllib.parse.urljoin(final_url, match[1])) + '"'
                        lines = []
                        for line in text.splitlines():
                            if line.startswith('#'): lines.append(re.sub(r'URI="([^"]+)"', rewrite, line))
                            elif line.strip(): lines.append(resource_for(sid, urllib.parse.urljoin(final_url, line.strip())))
                            else: lines.append(line)
                        b = ('\n'.join(lines) + '\n').encode()
                        self.headers_out(200, 'application/vnd.apple.mpegurl', len(b))
                        if self.command != 'HEAD': self.wfile.write(b)
                        return
                    extra = {k: r.headers[k] for k in ('Content-Range', 'Accept-Ranges', 'ETag', 'Last-Modified') if r.headers.get(k)}
                    length = r.headers.get('Content-Length')
                    try:
                        first_block = r.read(1) if self.command != 'HEAD' else b''
                    except (http.client.HTTPException, OSError, TimeoutError):
                        if _is_source_stale():
                            self.close_connection = True
                            return
                        raise self.source_failure('IPTV video sunucusuna ulaşılamadı. Daha sonra yeniden deneyin.', 'upstream_unavailable', sid, source_token) from None
                    if self.command != 'HEAD' and not first_block:
                        if _is_source_stale():
                            self.close_connection = True
                            return
                        raise self.source_failure('IPTV sağlayıcısı bu içerik için video göndermiyor (boş yanıt). Daha sonra yeniden deneyin.', 'upstream_empty', sid, source_token)
                    self.headers_out(r.status, typ, length, extra)
                    if self.command == 'HEAD':
                        upstream_eof = True
                        return
                    expected_len = None
                    if length is not None:
                        with contextlib.suppress(ValueError):
                            expected_len = int(length)
                    bytes_read = len(first_block)
                    req_start = None
                    if r.status == 200:
                        req_start = 0
                    elif r.status == 206:
                        cr_match = re.search(r'bytes\s+(\d+)-', r.headers.get('Content-Range') or '', re.IGNORECASE)
                        if cr_match:
                            with contextlib.suppress(ValueError):
                                req_start = int(cr_match.group(1))
                    if tap is not None and tap.active and not tap.is_not_mkv and req_start is not None:
                        with contextlib.suppress(Exception):
                            tap.open_stream(conn_id, req_start)
                            tap_open = True
                    try:
                        self.wfile.write(first_block)
                        if tap_open and tap.active and not tap.is_not_mkv:
                            with contextlib.suppress(Exception):
                                tap.submit_chunk(conn_id, first_block)
                        while True:
                            if sid:
                                with resource_lock:
                                    session = media_sessions.get(sid)
                                    if not session: break
                                    session['touched'] = time.monotonic()
                            elif source_token:
                                while True:
                                    with resource_lock:
                                        source = internal_sources.get(source_token)
                                        if not source or source.get('proxyGen') != handoff_gen:
                                            flow_sid = None
                                            stopped = True
                                        else:
                                            source['touched'] = time.monotonic()
                                            flow_sid = source.get('sessionId')
                                            stopped = False
                                    if stopped:
                                        return
                                    if not flow_sid or playback is None or not callable(getattr(playback, 'wait_unpaused', None)):
                                        break
                                    if playback.wait_unpaused(flow_sid, timeout=0.5) is not False:
                                        break
                            # Forward available bytes without waiting for a full 128 KiB
                            # block, especially on slower live feeds.
                            block = r.read1(64 * 1024) if hasattr(r, 'read1') else r.read(64 * 1024)
                            if not block:
                                if (expected_len is None or bytes_read >= expected_len) and not _is_source_stale():
                                    upstream_eof = True
                                break
                            bytes_read += len(block)
                            self.wfile.write(block)
                            if tap_open and tap.active and not tap.is_not_mkv:
                                with contextlib.suppress(Exception):
                                    tap.submit_chunk(conn_id, block)
                    except (http.client.HTTPException, OSError, TimeoutError):
                        return
                finally:
                    if tap_open and tap is not None:
                        with contextlib.suppress(Exception):
                            tap.end_stream(conn_id)
                    abort_connections([r])
                    if owner is not None:
                        with resource_lock:
                            conns = owner.get('connections')
                            if isinstance(conns, set):
                                conns.discard(r)
        finally:
            if counted_active:
                with resource_lock:
                    if source_owner is not None:
                        if not upstream_eof:
                            source_owner['lastAbortedAt'] = time.monotonic()
                        source_owner['activeProxies'] = max(0, source_owner.get('activeProxies', 0) - 1)
                    if proxy_cond is not None:
                        proxy_cond.notify_all()
    def media(self, p):
        parts = p.strip('/').split('/')
        if len(parts) < 3: raise ValueError('Yayın adresi geçersiz.')
        sid = parts[1]
        with resource_lock:
            s = media_sessions.get(sid)
            if not s: return self.send_json({'error': 'Oynatma oturumu sona erdi.', 'error_code': 'session_expired', 'code': 'session_expired'}, 410)
            s['touched'] = time.monotonic()
        if len(parts) == 4 and parts[2] == 'proxy':
            with resource_lock: url = s['resources'].get(parts[3])
            if not url: return self.send_json({'error': 'Yayın parçası bulunamadı.', 'error_code': 'not_found'}, 404)
            return self.proxy(url, sid)
        if len(parts) != 3: raise ValueError('Yayın dosyası geçersiz.')
        try: path = playback.get_file(sid, parts[2])
        except SessionExpiredError:
            stop_session(sid)
            return self.send_json({'error': 'Oynatma oturumu sona erdi.', 'error_code': 'session_expired', 'code': 'session_expired'}, 410)
        except (ValueError, FileNotFoundError): return self.send_json({'error': 'Yayın parçası hazırlanıyor veya oturum sona erdi.', 'error_code': 'segment_not_ready'}, 404)
        typ = (
            'application/vnd.apple.mpegurl' if path.suffix == '.m3u8' else
            'text/vtt; charset=utf-8' if path.suffix == '.vtt' else
            'video/mp4' if path.suffix in ('.mp4', '.m4s') else
            'video/mp2t'
        )
        # Segments are immutable for their opaque session. Stream them instead
        # of allocating an entire high bitrate segment in every request thread.
        try:
            with path.open('rb') as content:
                size = os.fstat(content.fileno()).st_size
                self.headers_out(200, typ, size)
                if self.command != 'HEAD':
                    while block := content.read(64 * 1024): self.wfile.write(block)
        except FileNotFoundError:
            return self.send_json({'error': 'Yayın parçası hazırlanıyor veya oturum sona erdi.', 'error_code': 'segment_not_ready'}, 404)
    def import_state(self, data):
        merge_state_dict(data)
        return self.send_json({'ok': True})


def export_state_dict():
    with profile_lock:
        with connect() as c:
            return {
                'version': 1,
                'exportedAt': stamp(),
                'favorites': [dict(r) for r in c.execute('SELECT * FROM favorites')],
                'progress': [dict(r) for r in c.execute('SELECT * FROM progress')],
                'playlists': [dict(r) for r in c.execute('SELECT * FROM playlists')],
                'playlistItems': [dict(r) for r in c.execute('SELECT * FROM playlist_items')],
                'trackPreferences': [dict(r) for r in c.execute('SELECT * FROM track_preferences')],
                'items': backup_items(c),
            }


def merge_state_dict(data):
    global _library_version
    if not isinstance(data, dict) or data.get('version') != 1: raise ValueError('Geçerli bir Mavie yedeği seçin.')
    tables = ('favorites', 'progress', 'playlists', 'playlistItems', 'trackPreferences', 'items')
    if any(not isinstance(data.get(t, []), list) or len(data.get(t, [])) > 100000 for t in tables): raise ValueError('Yedek biçimi veya boyutu geçersiz.')
    metadata = [portable_item_row(r) for r in data.get('items', [])]
    def parse_iso(value):
        if value is None or value == '': return stamp()
        if not isinstance(value, str) or len(value) > 64: raise ValueError('Yedek zaman bilgisi geçersiz.')
        try:
            parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
            if parsed.tzinfo is None: parsed = parsed.replace(tzinfo=dt.timezone.utc)
            return parsed.astimezone(dt.timezone.utc).isoformat()
        except ValueError: raise ValueError('Yedek zaman bilgisi geçersiz.') from None
    def is_newer(c, table, item_id, incoming_iso):
        row = c.execute(f'SELECT updated_at FROM {table} WHERE item_id=?', (item_id,)).fetchone()
        if not row or not row[0]: return True
        try:
            existing = dt.datetime.fromisoformat(str(row[0]).replace('Z', '+00:00'))
            if existing.tzinfo is None: existing = existing.replace(tzinfo=dt.timezone.utc)
            incoming = dt.datetime.fromisoformat(incoming_iso.replace('Z', '+00:00'))
            return incoming >= existing
        except ValueError: return True
    # Merge state; never run SQL or accept settings/credentials from an imported backup.
    try:
        with profile_lock:
            with connect() as c:
                c.executemany('INSERT OR IGNORE INTO items VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)', metadata)
                for r in data.get('favorites', []):
                    if ID_RE.fullmatch(str(r['item_id'])): c.execute('INSERT OR IGNORE INTO favorites VALUES(?,?)', (r['item_id'], parse_iso(r.get('created_at'))))
                for r in data.get('progress', []):
                    if ID_RE.fullmatch(str(r['item_id'])):
                        updated = parse_iso(r.get('updated_at'))
                        if is_newer(c, 'progress', r['item_id'], updated):
                            pos = max(0, number(r.get('position'))); dur = max(0, number(r.get('duration')))
                            c.execute('INSERT OR REPLACE INTO progress VALUES(?,?,?,?,?)', (r['item_id'], min(pos, dur) if dur else pos, dur, int(bool(r.get('completed'))), updated))
                for r in data.get('playlists', []):
                    if re.fullmatch(r'[A-Za-z0-9_-]{1,100}', str(r['id'])):
                        c.execute('INSERT OR IGNORE INTO playlists VALUES(?,?,?)', (r['id'], string(r.get('name') or 'İçe aktarılan liste', 100), parse_iso(r.get('created_at'))))
                for r in data.get('playlistItems', []):
                    if ID_RE.fullmatch(str(r['item_id'])) and c.execute('SELECT 1 FROM playlists WHERE id=?', (r['playlist_id'],)).fetchone():
                        c.execute('INSERT OR IGNORE INTO playlist_items VALUES(?,?,?)', (r['playlist_id'], r['item_id'], int(number(r.get('position')))))
                for r in data.get('trackPreferences', []):
                    if not isinstance(r, dict) or not ID_RE.fullmatch(str(r.get('item_id', ''))): raise ValueError('Yedekteki parça seçimi geçersiz.')
                    updated = parse_iso(r.get('updated_at'))
                    pref = r.get('data', '{}')
                    if isinstance(pref, str): pref = json.loads(pref)
                    if not isinstance(pref, dict): raise ValueError('Yedekteki parça seçimi geçersiz.')
                    checks = {
                        'audio': _AUDIO_PREF_RE,
                        'subtitle': _SUBTITLE_PREF_RE,
                        'clientAudio': _CLIENT_AUDIO_PREF_RE,
                        'clientSubtitle': _CLIENT_SUBTITLE_PREF_RE,
                    }
                    if any(value is not None and (key not in checks or not isinstance(value, str) or not checks[key].fullmatch(value)) for key, value in pref.items()):
                        raise ValueError('Yedekteki parça seçimi geçersiz.')
                    if pref.get('audio', 'auto') is None or pref.get('subtitle', 'off') is None: raise ValueError('Parça seçimi boş olamaz.')
                    if is_newer(c, 'track_preferences', r['item_id'], updated):
                        c.execute('INSERT OR REPLACE INTO track_preferences VALUES(?,?,?)', (r['item_id'], json.dumps({key:value for key,value in pref.items() if key in checks}), updated))
        if metadata:
            with _home_lock:
                _library_version += 1

    except (KeyError, TypeError, sqlite3.IntegrityError): raise ValueError('Yedek verileri geçersiz. Hiçbir değişiklik kaydedilmedi.') from None


def cleanup_loop(stop_event):
    while not stop_event.wait(5):
        now = time.monotonic()
        with resource_lock: stale = [sid for sid, s in media_sessions.items() if now - s['touched'] > 65]
        for sid in stale:
            stop_session(sid)


def run_server(
    host='0.0.0.0',
    port=8844,
    parent_pid=None,
    install_signals=True,
    stop_event=None,
    ready_event=None,
):
    global HTTP_PORT, playback
    configure_utf8_stdio()
    HTTP_PORT = int(port)
    initialize()
    ffmpeg_path = None
    try:
        import imageio_ffmpeg
        ffmpeg_path = imageio_ffmpeg.get_ffmpeg_exe()
    except (ImportError, RuntimeError):
        pass
    playback = PlaybackManager(
        DATA,
        ffmpeg_path,
        on_session_cleanup=_on_playback_session_cleanup,
        on_segment_ready=_on_playback_segment_ready,
    )
    server = ThreadingHTTPServer((host, int(port)), Handler)
    server.daemon_threads = True
    HTTP_PORT = int(server.server_address[1])
    (DATA / 'server.pid').write_text(str(os.getpid()), encoding='utf-8')
    if stop_event is None:
        stop_event = threading.Event()

    def stop(signum=None, frame=None):
        stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    if install_signals and threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)

    def watch_stop():
        stop_event.wait()
        with contextlib.suppress(Exception):
            server.shutdown()

    threading.Thread(target=watch_stop, daemon=True, name='server-stop-watcher').start()
    threading.Thread(target=cleanup_loop, args=(stop_event,), daemon=True).start()
    if parent_pid is not None:
        def watch_app():
            while not stop_event.wait(.5):
                if os.getppid() != parent_pid:
                    stop(None, None)
                    return
        threading.Thread(target=watch_app, daemon=True, name='app-lifetime').start()
    if provider.configured:
        if not meta_get('catalog_updated'):
            launch_sync()
        else:
            def check_account():
                try:
                    meta_set('account', provider.account())
                except (ValueError, RuntimeError):
                    pass
            threading.Thread(target=check_account, daemon=True).start()
    if ready_event is not None:
        ready_event.set()
    print(f'Mavie hazır: http://localhost:{HTTP_PORT}', flush=True)
    try:
        server.serve_forever(poll_interval=.3)
    finally:
        stop_event.set()
        stop_all()
        playback.close()
        subtitle_store.clear_all()
        if thumbnail_store is not None:
            thumbnail_store.close()
        server.server_close()
        with contextlib.suppress(OSError):
            if (DATA / 'server.pid').read_text(encoding='utf-8', errors='replace').strip() == str(os.getpid()):
                (DATA / 'server.pid').unlink()


def main():
    p = argparse.ArgumentParser(description='Mavie yerel medya sunucusu')
    p.add_argument('--host', default='0.0.0.0')
    p.add_argument('--port', type=int, default=8844)
    p.add_argument('--parent-pid', type=int, default=None, help='Exit when the owning app process exits')
    args = p.parse_args()
    run_server(host=args.host, port=args.port, parent_pid=args.parent_pid, install_signals=True)


if __name__ == '__main__':
    main()
