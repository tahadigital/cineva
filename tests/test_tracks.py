"""Track discovery, language switching and WebVTT tested with local media only."""
import array
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from unittest.mock import patch
import urllib.parse

_TESTS_DIR = Path(__file__).resolve().parent
_ROOT_DIR = _TESTS_DIR.parent
for _p in (str(_TESTS_DIR), str(_ROOT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import test_codec_playback as codec_fixture
from playback import PlaybackManager, find_ffmpeg, parse_tracks
import subtitles as subtitles_mod

class TrackAPITests(unittest.TestCase):
    setUpClass = classmethod(codec_fixture.CodecPlaybackTests.setUpClass.__func__)
    tearDownClass = classmethod(codec_fixture.CodecPlaybackTests.tearDownClass.__func__)
    setUp = codec_fixture.CodecPlaybackTests.setUp
    tearDown = codec_fixture.CodecPlaybackTests.tearDown
    @staticmethod
    def started_playback(_source, **kwargs):
        return {'sessionId':'a'*32,'url':'/media/fixture/index.m3u8','type':'hls','startOffset':kwargs.get('start',0),'duration':kwargs.get('duration')}
    episode = codec_fixture.CodecPlaybackTests.episode
    request_play = codec_fixture.CodecPlaybackTests.request_play

    def tracks(self):
        data={'scanned':True,'audio':[{'id':'stream:1','index':1,'language':'tur','default':True,'codec':'aac'},{'id':'stream:2','index':2,'language':'eng','codec':'aac'}],
              'subtitles':[{'id':'stream:3','index':3,'language':'tur','codec':'subrip','bitmap':False},{'id':'stream:4','index':4,'language':'eng','codec':'ass','bitmap':False}]}
        self.app.playback.probe.return_value=data
        return data

    def request(self, path, method='GET', data=None):
        c=HTTPConnection('127.0.0.1',self.http.server_port,timeout=10)
        try:
            c.request(method,path,json.dumps(data) if data is not None else None,{'Content-Type':'application/json','Cookie':'akis_device=codec-device'})
            r=c.getresponse();return r.status,json.loads(r.read())
        finally:c.close()

    def test_track_selection_is_validated_cached_and_shared_per_content(self):
        self.tracks();iid=self.episode('h264','yuv420p')
        code,data=self.request('/api/play','POST',{'id':iid,'mode':'remux','audioTrack':'stream:2','subtitleTrack':'stream:4','start':125})
        self.assertEqual(code,200);self.assertEqual(data['selection']['audio'],'stream:2')
        kwargs=self.app.playback.start.call_args.kwargs
        self.assertEqual(kwargs['audio_index'],2);self.assertEqual(kwargs['subtitle_index'],4);self.assertEqual(kwargs['start'],125)
        self.assertEqual(kwargs['subtitle_codec'],'ass')
        code,cached=self.request('/api/tracks/'+iid)
        self.assertEqual(code,200);self.assertEqual(cached['selection']['subtitle'],'stream:4');self.assertEqual(len(cached['tracks']['audio']),2)
        self.request_play(iid);self.assertEqual(self.app.playback.probe.call_count,1)
        self.assertEqual(self.app.playback.start.call_args.kwargs['audio_index'],2)
        code,backup=self.request('/api/export');self.assertEqual(len(backup['trackPreferences']),1)
        with self.app.connect() as c:c.execute('DELETE FROM track_preferences')
        self.assertEqual(self.request('/api/import','POST',{'data':backup})[0],200)
        self.assertEqual(self.app.track_preferences(iid)['subtitle'],'stream:4')

    def test_direct_selection_keeps_text_subs_decoupled_upgrades_audio_and_allows_off(self):
        self.tracks();iid=self.episode('h264','yuv420p')
        # Text subtitle selection stays decoupled in direct mode (no forced FFmpeg restart).
        code,data=self.request('/api/play','POST',{'id':iid,'mode':'direct','quality':'max','subtitleTrack':'stream:3'})
        self.assertEqual((code,data['mode']),(200,'direct'))
        self.assertEqual(data['subtitleCapabilities'],{
            'mode':'cues','decoupled':True,'bitmapOverlay':True,'dualSubtitles':True,'uploadSupported':True,
        })
        self.assertEqual(data['maxConnections'],1)
        self.assertEqual(data['chapters'],[])
        # Explicit downscale quality (1080p) still upgrades direct -> transcode.
        code,down=self.request('/api/play','POST',{'id':iid,'mode':'direct','quality':'1080p'})
        self.assertEqual((code,down['mode']),(200,'transcode'))
        # Alternate audio selection still upgrades direct -> remux.
        code,data=self.request('/api/play','POST',{'id':iid,'mode':'direct','audioTrack':'stream:2','subtitleTrack':'stream:3'})
        self.assertEqual((code,data['mode']),(200,'remux'))
        code,data=self.request('/api/play','POST',{'id':iid,'mode':'remux','subtitleTrack':'off'})
        self.assertEqual(code,200);self.assertNotIn('subtitle_index',self.app.playback.start.call_args.kwargs)

    def test_upload_cues_vtt_probe_failure_preserves_preference_and_4k_capabilities(self):
        self.tracks();iid=self.episode('hevc','yuv420p10le')
        # With HEVC10+fMP4 client capabilities, 4K HEVC stays in zero-reencode remux!
        caps={'hevc':True,'hevc10':True,'fmp4':True,'av1':False,'vp9':True,'dpr':2}
        code,data=self.request('/api/play','POST',{'id':iid,'mode':'remux','quality':'original','capabilities':caps,'subtitleTrack':'stream:3'})
        self.assertEqual((code,data['mode']),(200,'remux'))
        self.assertEqual(data['videoInfo']['packaging'],'fmp4')
        self.assertEqual(data['videoInfo']['encoder'],'copy')
        self.assertIn('actualStartOffset',data)

        # Transient probe failure must NEVER wipe saved track_preferences to 'off'!
        self.app.playback.probe.return_value={'scanned':False,'audio':[],'subtitles':[]}
        with self.app.connect() as c:
            c.execute('DELETE FROM media_tracks')
        code,data=self.request('/api/play','POST',{'id':iid,'mode':'remux','capabilities':caps})
        self.assertEqual(code,200)
        self.assertEqual(self.app.track_preferences(iid)['subtitle'],'stream:3')

        # Upload CP1254 Turkish external subtitle in non-local provider mode!
        raw_cp1254="1\n00:00:01,000 --> 00:00:04,000\nŞafak vakti: ğüşiöç ĞÜŞİÖÇ\n".encode('cp1254')
        code,up=self.request(f'/api/subtitles/{iid}/upload','POST',{
            'filename':'Dune.tr.srt',
            'contentBase64':base64.b64encode(raw_cp1254).decode('ascii'),
        })
        self.assertEqual(code,200,up)
        ext_id=up['track']['id']
        self.assertTrue(ext_id.startswith('external:'))
        self.assertEqual(up['track']['language'],'tur')
        self.assertEqual(up['encoding'],'cp1254')
        self.assertIn('ğüşiöç ĞÜŞİÖÇ',up['cues'][0]['text'])

        # Fetch via /api/subtitles/{iid}/cues and /api/subtitles/{iid}/track/{tid}.vtt
        code,cues=self.request(f'/api/subtitles/{iid}/cues?track={ext_id}&since=0')
        self.assertEqual(code,200)
        self.assertEqual(cues['status'],'ready')
        self.assertEqual(cues['totalCount'],1)
        self.assertIn('ğüşiöç ĞÜŞİÖÇ',cues['cues'][0]['text'])

        c=HTTPConnection('127.0.0.1',self.http.server_port,timeout=10)
        try:
            c.request('GET',f'/api/subtitles/{iid}/track/{ext_id}.vtt',headers={'Cookie':'akis_device=codec-device'})
            r=c.getresponse();vtt=r.read().decode('utf-8')
            self.assertEqual(r.status,200)
            self.assertIn('text/vtt',r.getheader('Content-Type',''))
            self.assertTrue(vtt.startswith('WEBVTT'))
            self.assertIn('ğüşiöç ĞÜŞİÖÇ',vtt)
        finally:
            c.close()

        # Save external & raw-digit preferences cleanly
        code,pref=self.request('/api/track-preferences','POST',{'id':iid,'subtitle':ext_id})
        self.assertEqual(code,200);self.assertEqual(pref['selection']['subtitle'],ext_id)
        code,pref=self.request('/api/track-preferences','POST',{'id':iid,'subtitle':'3'})
        self.assertEqual(code,200);self.assertEqual(pref['selection']['subtitle'],'stream:3')
        code,pref=self.request('/api/track-preferences','POST',{'id':iid,'subtitle':'sidecar:0'})
        self.assertEqual(code,200);self.assertEqual(pref['selection']['subtitle'],'sidecar:0')

    def test_bitmap_caption_pgs_zero_blackout_dvd_burnin_and_invalid_track_rejected(self):
        data=self.tracks()
        data['subtitles'][0].update(codec='hdmv_pgs_subtitle',bitmap=True)
        data['subtitles'][1].update(codec='dvd_subtitle',bitmap=True)
        iid=self.episode('h264','yuv420p')
        # HDMV PGS stays in zero-blackout remux (overlaySupported=True, burnInRequired=False).
        code,pgs_res=self.request('/api/play','POST',{'id':iid,'mode':'remux','subtitleTrack':'stream:3'})
        self.assertEqual((code,pgs_res['mode']),(200,'remux'))
        pgs_meta=next(s for s in pgs_res['tracks']['subtitles'] if s['id']=='stream:3')
        self.assertTrue(pgs_meta['bitmap'])
        self.assertTrue(pgs_meta['overlaySupported'])
        self.assertFalse(pgs_meta['burnInRequired'])
        # Legacy DVD bitmap subtitle still forces transcode burn-in.
        code,dvd_res=self.request('/api/play','POST',{'id':iid,'mode':'remux','subtitleTrack':'stream:4'})
        self.assertEqual((code,dvd_res['mode']),(200,'transcode'))
        dvd_meta=next(s for s in dvd_res['tracks']['subtitles'] if s['id']=='stream:4')
        self.assertTrue(dvd_meta['bitmap'])
        self.assertFalse(dvd_meta['overlaySupported'])
        self.assertTrue(dvd_meta['burnInRequired'])
        code,_=self.request('/api/play','POST',{'id':iid,'mode':'remux','audioTrack':'stream:99'})
        self.assertEqual(code,400)
        self.assertEqual(self.request('/api/play','POST',{'id':iid,'mode':'remux','audioTrack':'../secret'})[0],400)

    def test_pgs_bitmap_png_route_and_validation(self):
        iid=self.episode('h264','yuv420p')
        self.addCleanup(lambda: self.app.subtitle_store.clear_item(iid))
        png_bytes=subtitles_mod.encode_rgba_png(2,2,bytes([255,0,0,255]*4))
        with self.app.subtitle_store._lock:
            self.app.subtitle_store._bitmaps[(iid,'stream:3',42)]=png_bytes

        def raw_get(path):
            c=HTTPConnection('127.0.0.1',self.http.server_port,timeout=10)
            try:
                c.request('GET',path,headers={'Cookie':'akis_device=codec-device'})
                r=c.getresponse()
                return r.status,{k.lower():v for k,v in r.getheaders()},r.read()
            finally:
                c.close()

        st,hdrs,body=raw_get(f'/api/subtitles/{iid}/bitmap/stream:3/42.png')
        self.assertEqual(st,200)
        self.assertEqual(hdrs.get('content-type'),'image/png')
        self.assertIn('max-age=300',hdrs.get('cache-control',''))
        self.assertTrue(body.startswith(b'\x89PNG\r\n\x1a\n'))
        self.assertEqual(body,png_bytes)

        # Numeric track_id shorthand normalizes to stream:3
        st2,_,body2=raw_get(f'/api/subtitles/{iid}/bitmap/3/42.png')
        self.assertEqual(st2,200)
        self.assertEqual(body2,png_bytes)

        # Missing cue -> 404 JSON not_found
        st_miss,_,raw_miss=raw_get(f'/api/subtitles/{iid}/bitmap/stream:3/999.png')
        self.assertEqual(st_miss,404)
        self.assertEqual(json.loads(raw_miss).get('error_code'),'not_found')

        # Invalid cue_id rejected
        st_bad,_,_=raw_get(f'/api/subtitles/{iid}/bitmap/stream:3/..bad.png')
        self.assertEqual(st_bad,400)
        st_bad2,_,_=raw_get(f'/api/subtitles/{iid}/bitmap/stream:3/bad$cue.png')
        self.assertEqual(st_bad2,400)

    def test_dovi_forwarding_chapters_max_quality_media_summary_and_stale_cache_reprobe(self):
        iid=self.episode('hevc','yuv420p10le','eac3')
        # Insert legacy pre-DoVi/pre-chapter cached row lacking 'chapters' -> must be treated as stale on fresh play!
        legacy_row={'scanned':True,'videoCodec':'hevc','width':3840,'height':1608,'audio':[],'subtitles':[]}
        with self.app.connect() as db:
            db.execute('INSERT OR REPLACE INTO media_tracks VALUES(?,?,?)',(iid,json.dumps(legacy_row),9999999999.0))

        probed={
            'scanned':True,'duration':1800.0,'videoCodec':'hevc','pixelFormat':'yuv420p10le',
            'width':3840,'height':1608,'bitDepth':10,'hdr':True,'hdrFormat':'dovi',
            'colorTransfer':'smpte2084','colorPrimaries':'bt2020','colorSpace':'bt2020nc',
            'doviProfile':7,'doviCompatId':6,'doviHasEl':True,
            'audio':[
                {'id':'stream:1','index':1,'language':'tur','codec':'eac3','channels':'5.1','channelCount':6,'default':True},
                {'id':'stream:2','index':2,'language':'eng','codec':'truehd','channels':'7.1','channelCount':8},
            ],
            'subtitles':[
                {'id':'stream:3','index':3,'language':'tur','codec':'subrip'},
                {'id':'stream:4','index':4,'language':'eng','codec':'hdmv_pgs_subtitle'},
            ],
            'chapters':[
                {'index':0,'start':0.0,'end':320.5,'title':'Çöl Şafağı'},
                {'index':1,'start':320.5,'end':1800.0,'title':'Arrakis'},
            ],
        }
        self.app.playback.probe.return_value=probed
        caps={'hevc':True,'hevc10':True,'fmp4':True,'av1':False,'vp9':True,'dpr':2}

        captured_plan_vinfo=[]
        real_plan=self.app.plan_playback
        def spy_plan(*args,**kwargs):
            captured_plan_vinfo.append(dict(kwargs.get('video_info') or {}))
            return real_plan(*args,**kwargs)

        with patch.object(self.app,'plan_playback',side_effect=spy_plan):
            code,res=self.request('/api/play','POST',{'id':iid,'mode':'remux','quality':'max','capabilities':caps})

        self.assertEqual(code,200,res)
        self.assertEqual(self.app.playback.probe.call_count,1)
        self.assertEqual(res['mode'],'remux')
        self.assertEqual(res['videoInfo']['hdrFormat'],'dovi')
        self.assertEqual(res['videoInfo']['doviProfile'],7)
        self.assertEqual(res['videoInfo']['quality'],'max')
        self.assertEqual(len(res['chapters']),2)
        self.assertEqual(res['chapters'][0]['title'],'Çöl Şafağı')
        self.assertTrue(captured_plan_vinfo)
        self.assertTrue(captured_plan_vinfo[-1]['scanned'])
        self.assertEqual(captured_plan_vinfo[-1]['doviProfile'],7)
        self.assertEqual(captured_plan_vinfo[-1]['doviCompatId'],6)
        self.assertTrue(captured_plan_vinfo[-1]['doviHasEl'])

        # Second play hits cache cleanly (probe_count stays 1 now that 'chapters' was persisted)
        code2,_=self.request('/api/play','POST',{'id':iid,'mode':'remux','quality':'max','capabilities':caps})
        self.assertEqual(code2,200)
        self.assertEqual(self.app.playback.probe.call_count,1)

        # GET /api/tracks/{iid} includes top-level chapters
        code_tr,tr_resp=self.request(f'/api/tracks/{iid}')
        self.assertEqual(code_tr,200)
        self.assertEqual(len(tr_resp['chapters']),2)

        # GET /api/items/{iid} includes rich mediaSummary built from cached_tracks + extra
        code_det,det=self.request(f'/api/items/{iid}')
        self.assertEqual(code_det,200)
        ms=det['mediaSummary']
        self.assertEqual((ms['width'],ms['height']),(3840,1608))
        self.assertTrue(ms['hdr'])
        self.assertEqual(ms['hdrFormat'],'dovi')
        self.assertEqual(ms['doviProfile'],7)
        self.assertEqual(ms['videoCodec'],'hevc')
        self.assertEqual(len(ms['audio']),2)
        self.assertEqual(ms['audioCodec'],'eac3')
        self.assertEqual(ms['audioChannels'],'5.1')
        self.assertEqual(ms['subtitlesCount'],2)
        self.assertEqual(ms['subtitleCount'],2)
        self.assertEqual(ms['subtitlesLanguages'],['tur','eng'])
        self.assertTrue(ms['hasTurkishSub'])
        self.assertEqual(ms['chaptersCount'],2)
        self.assertEqual(ms['chapterCount'],2)

    def test_preview_route_single_connection_safe_mode_headers_and_direct_sub_guard(self):
        iid=self.episode('h264','yuv420p')
        self.addCleanup(lambda: self.app.thumbnail_store.clear_item(iid))
        self.addCleanup(lambda: self.app.subtitle_store.clear_item(iid))
        with self.app.connect() as db:
            db.execute('INSERT OR REPLACE INTO media_tracks VALUES(?,?,?)',(
                iid,
                json.dumps({
                    'scanned':True,'videoCodec':'h264','width':1920,'height':1080,
                    'audio':[],'subtitles':[{'id':'stream:3','index':3,'language':'tur','codec':'subrip'}],
                    'chapters':[{'index':0,'start':0.0,'end':120.0,'title':'Çöl Şafağı'}],
                }),
                9999999999.0,
            ))

        def raw_get(path):
            c=HTTPConnection('127.0.0.1',self.http.server_port,timeout=10)
            try:
                c.request('GET',path,headers={'Cookie':'akis_device=codec-device'})
                r=c.getresponse()
                return r.status,{k.lower():v for k,v in r.getheaders()},r.read()
            finally:
                c.close()

        # Default maxConnections=1 -> instant 204 single_connection with zero internal_sources created
        self.app.meta_set('account',{'status':'Active','maxConnections':1})
        st,hdrs,body=raw_get(f'/api/preview/{iid}?t=42')
        self.assertEqual(st,204)
        self.assertEqual(body,b'')
        self.assertEqual(hdrs.get('x-preview-reason'),'single_connection')
        self.assertIn('X-Preview-Chapter'.lower(),hdrs)
        self.assertEqual(self.app.internal_sources,{})

        # Invalid t -> 400; missing item -> 404
        self.assertEqual(raw_get(f'/api/preview/{iid}?t=-5')[0],400)
        self.assertEqual(raw_get(f'/api/preview/{iid}?t=NaN')[0],400)
        self.assertEqual(raw_get('/api/preview/vod:doesnotexist?t=10')[0],404)

        # Cached frame returns 200 image/jpeg with safe ASCII chapter header and cache-control
        fake_jpeg=b'\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9'
        self.app.thumbnail_store._cache_put(iid,40.0,fake_jpeg,exact_time=40.5,source='harvest')
        st_hit,hdrs_hit,body_hit=raw_get(f'/api/preview/{iid}?t=41')
        self.assertEqual(st_hit,200)
        self.assertEqual(hdrs_hit.get('content-type'),'image/jpeg')
        self.assertIn('max-age=120',hdrs_hit.get('cache-control',''))
        self.assertEqual(hdrs_hit.get('x-preview-source'),'cache')
        self.assertEqual(hdrs_hit.get('x-preview-time'),'40.5')
        self.assertTrue(hdrs_hit.get('x-preview-chapter','').isascii())
        self.assertEqual(body_hit,fake_jpeg)

        # Direct-mode HTTP subtitle extraction guard: blocked at maxConnections=1, allowed at maxConnections=2
        self.app.playback.ffmpeg_path='/fake/ffmpeg'
        with patch.object(self.app.subtitle_store,'extract_local_track') as mock_ext:
            self.app.meta_set('account',{'status':'Active','maxConnections':1})
            code,_=self.request(f'/api/subtitles/{iid}/cues?track=stream:3&since=0')
            self.assertEqual(code,200)
            mock_ext.assert_not_called()

            self.app.meta_set('account',{'status':'Active','maxConnections':2})
            code2,_=self.request(f'/api/subtitles/{iid}/cues?track=stream:3&since=0')
            self.assertEqual(code2,200)
            mock_ext.assert_called_once()
            self.assertEqual(self.app.internal_sources,{})

    def test_hist_key_does_not_invalidate_discovery_on_periodic_progress_ticks(self):
        row1=self.app.normalize_item({'stream_id':'501','name':'Dune (2021)','info':{'duration_secs':7200,'genre':'Sci-Fi'}},'vod',{'1':'Bilim Kurgu'})
        row2=self.app.normalize_item({'stream_id':'502','name':'Arrival (2016)','info':{'duration_secs':6900,'genre':'Sci-Fi'}},'vod',{'1':'Bilim Kurgu'})
        with self.app.connect() as db:
            db.executemany(self.app.UPSERT_ITEM,[row1,row2])
        self.app._home_cache.update(lib_key=None,library=[],rec_key=None,recommendations=None)

        with patch.object(self.app.discovery,'build',wraps=self.app.discovery.build) as spy_build:
            self.request('/api/progress','POST',{'id':'vod:501','position':100,'duration':7200})
            self.assertEqual(self.request('/api/home')[0],200)
            initial_calls=spy_build.call_count
            self.assertEqual(initial_calls,1)

            # Periodic 10s saveProgress() ticks must NOT re-run discovery.build()!
            for pos in (110,120,130,245.7):
                self.request('/api/progress','POST',{'id':'vod:501','position':pos,'duration':7200})
                self.assertEqual(self.request('/api/home')[0],200)
            self.assertEqual(spy_build.call_count,initial_calls)

            # Completing the title MUST invalidate hist_key and rebuild discovery!
            self.request('/api/progress','POST',{'id':'vod:501','position':7100,'duration':7200,'completed':True})
            self.assertEqual(self.request('/api/home')[0],200)
            self.assertEqual(spy_build.call_count,initial_calls+1)

            # Adding a favorite MUST also invalidate hist_key!
            self.request('/api/favorites','POST',{'id':'vod:502','favorite':True})
            self.assertEqual(self.request('/api/home')[0],200)
            self.assertEqual(spy_build.call_count,initial_calls+2)

    def test_browser_track_preferences_and_backup_validation(self):
        iid=self.episode('h264','yuv420p')
        code,pref=self.request('/api/track-preferences','POST',{'id':iid,'clientAudio':'hls:1','clientSubtitle':'off'})
        self.assertEqual(code,200);self.assertEqual(pref['selection']['clientAudio'],'hls:1')
        self.assertEqual(self.request('/api/track-preferences','POST',{'id':iid,'clientAudio':'<script>'})[0],400)
        backup={'version':1,'trackPreferences':[{'item_id':iid,'data':'{"audio":"stream:2;rm"}'}]}
        self.assertEqual(self.request('/api/import','POST',{'data':backup})[0],400)
        self.assertEqual(self.app.track_preferences(iid)['clientAudio'],'hls:1')

    @staticmethod
    def _ebml_vint_size(n: int) -> bytes:
        for width in range(1, 9):
            max_val = (1 << (7 * width)) - 2
            if n <= max_val:
                val = (1 << (7 * width)) | n
                return val.to_bytes(width, 'big')
        raise ValueError(n)

    @classmethod
    def _ebml_elem(cls, eid: int, payload: bytes) -> bytes:
        if eid <= 0xFF:
            id_bytes = bytes([eid])
        elif eid <= 0xFFFF:
            id_bytes = struct.pack('>H', eid)
        elif eid <= 0xFFFFFF:
            id_bytes = eid.to_bytes(3, 'big')
        else:
            id_bytes = struct.pack('>I', eid)
        return id_bytes + cls._ebml_vint_size(len(payload)) + payload

    @staticmethod
    def _ebml_unknown_elem(eid: int, payload: bytes) -> bytes:
        id_bytes = struct.pack('>I', eid)
        return id_bytes + b'\x01\xff\xff\xff\xff\xff\xff\xff' + payload

    @classmethod
    def _build_synthetic_mkv_t45(cls):
        """Return (full_bytes, header_end, cluster_44_5_offset) for a synthetic MKV with Turkish SRT at t=45s."""
        def mk_block(track_num: int, rel_ts: int, flags: int, body: bytes) -> bytes:
            return bytes([0x80 | track_num]) + struct.pack('>hB', rel_ts, flags) + body

        ebml_hdr = cls._ebml_elem(
            0x1A45DFA3,
            cls._ebml_elem(0x4286, b'\x01')
            + cls._ebml_elem(0x4282, b'matroska')
            + cls._ebml_elem(0x4287, b'\x04'),
        )
        info = cls._ebml_elem(0x1549A966, cls._ebml_elem(0x2AD7B1, (1_000_000).to_bytes(4, 'big')))
        tr_vid = cls._ebml_elem(0xAE, cls._ebml_elem(0xD7, b'\x01') + cls._ebml_elem(0x83, b'\x01') + cls._ebml_elem(0x86, b'V_MPEG4/ISO/AVC'))
        tr_aud = cls._ebml_elem(0xAE, cls._ebml_elem(0xD7, b'\x02') + cls._ebml_elem(0x83, b'\x02') + cls._ebml_elem(0x86, b'A_AAC'))
        tr_srt = cls._ebml_elem(0xAE, cls._ebml_elem(0xD7, b'\x03') + cls._ebml_elem(0x83, b'\x11') + cls._ebml_elem(0x86, b'S_TEXT/UTF8'))
        tracks = cls._ebml_elem(0x1654AE6B, tr_vid + tr_aud + tr_srt)
        header = ebml_hdr + cls._ebml_unknown_elem(0x18538067, info + tracks + cls._ebml_elem(0xEC, b'\x00' * 4096))

        vid_sb = cls._ebml_elem(0xA3, mk_block(1, 0, 0x80, b'\xAA' * 32768))
        aud_sb = cls._ebml_elem(0xA3, mk_block(2, 0, 0x80, b'\x55' * 2048))
        cluster_0 = cls._ebml_elem(0x1F43B675, cls._ebml_elem(0xE7, (0).to_bytes(4, 'big')) + vid_sb + aud_sb)

        cue1 = cls._ebml_elem(
            0xA0,
            cls._ebml_elem(0xA1, mk_block(3, 500, 0x00, 'Çöl fırtınası başlıyor: ğüşiöç ĞÜŞİÖÇ!'.encode('utf-8')))
            + cls._ebml_elem(0x9B, (3000).to_bytes(2, 'big')),
        )
        cue2 = cls._ebml_elem(
            0xA0,
            cls._ebml_elem(0xA1, mk_block(3, 5500, 0x00, 'Şafak vakti geldi!'.encode('utf-8')))
            + cls._ebml_elem(0x9B, (2500).to_bytes(2, 'big')),
        )
        cluster_44_5 = cls._ebml_elem(
            0x1F43B675,
            cls._ebml_elem(0xE7, (44_500).to_bytes(4, 'big')) + vid_sb + aud_sb + cue1 + cue2,
        )
        full = header + cluster_0 + cluster_44_5
        return full, len(header), len(header) + len(cluster_0)

    def _insert_vod(self, pid: str, ext: str):
        row = self.app.normalize_item(
            {'stream_id': pid, 'name': f'Range Fixture {pid}', 'container_extension': ext, 'info': {'duration_secs': 1800}},
            'vod',
            {'1': 'Filmler'},
        )
        with self.app.connect() as db:
            db.execute(self.app.UPSERT_ITEM, row)
        return f'vod:{pid}'

    def _start_range_server(self, payloads: dict[str, bytes], slow_event: threading.Event | None = None):
        requests_log: list[tuple[str, str | None]] = []
        log_lock = threading.Lock()
        slow_stop = threading.Event()

        class RangeHandler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *_args):
                pass

            def do_GET(self):
                rng = self.headers.get('Range')
                with log_lock:
                    requests_log.append((self.path, rng))
                if self.path == '/slow.mkv':
                    data = payloads['/slow.mkv']
                    self.send_response(200)
                    self.send_header('Content-Type', 'video/x-matroska')
                    self.send_header('Content-Length', str(len(data) + 4 * 1024 * 1024))
                    self.send_header('Accept-Ranges', 'bytes')
                    self.end_headers()
                    try:
                        self.wfile.write(data)
                        self.wfile.flush()
                        filler = b'\x00' * 8192
                        for _ in range(512):
                            if slow_stop.is_set():
                                break
                            self.wfile.write(filler)
                            self.wfile.flush()
                            time.sleep(0.02)
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                    finally:
                        if slow_event is not None:
                            slow_event.set()
                    return

                body = payloads.get(self.path)
                if body is None:
                    self.send_response(404)
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                    return
                total = len(body)
                if rng and rng.startswith('bytes='):
                    spec = rng[len('bytes='):].split(',', 1)[0].strip()
                    start_s, _, end_s = spec.partition('-')
                    start = int(start_s) if start_s else 0
                    end = int(end_s) if end_s else total - 1
                    end = min(end, total - 1)
                    if start > end or start >= total:
                        self.send_response(416)
                        self.send_header('Content-Range', f'bytes */{total}')
                        self.send_header('Content-Length', '0')
                        self.end_headers()
                        return
                    chunk = body[start:end + 1]
                    self.send_response(206)
                    self.send_header('Content-Type', 'video/x-matroska' if self.path.endswith('.mkv') else 'application/octet-stream')
                    self.send_header('Accept-Ranges', 'bytes')
                    self.send_header('Content-Range', f'bytes {start}-{end}/{total}')
                    self.send_header('Content-Length', str(len(chunk)))
                    self.end_headers()
                    self.wfile.write(chunk)
                else:
                    self.send_response(200)
                    self.send_header('Content-Type', 'video/x-matroska' if self.path.endswith('.mkv') else 'application/octet-stream')
                    self.send_header('Accept-Ranges', 'bytes')
                    self.send_header('Content-Length', str(total))
                    self.end_headers()
                    self.wfile.write(body)

        srv = ThreadingHTTPServer(('127.0.0.1', 0), RangeHandler)
        srv.daemon_threads = True
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()

        def cleanup():
            slow_stop.set()
            srv.shutdown()
            srv.server_close()
            th.join(timeout=3)

        self.addCleanup(cleanup)
        return srv, requests_log, log_lock

    def test_raw_mkv_proxy_range_seek_taps_cues_without_second_connection(self):
        mkv_bytes, header_end, cluster_44_5_off = self._build_synthetic_mkv_t45()
        range_srv, req_log, log_lock = self._start_range_server({'/movie.mkv': mkv_bytes})
        iid = self._insert_vod('mkv45', 'mkv')
        self.addCleanup(lambda: self.app.subtitle_store.clear_item(iid))

        self.app.provider.source.return_value = f'http://127.0.0.1:{range_srv.server_port}/movie.mkv'
        self.app.playback.probe.return_value = {
            'scanned': True,
            'duration': 1800.0,
            'videoCodec': 'h264',
            'audio': [{'id': 'stream:1', 'index': 1, 'language': 'tur', 'default': True, 'codec': 'aac'}],
            'subtitles': [{'id': 'stream:2', 'index': 2, 'language': 'tur', 'codec': 'subrip', 'bitmap': False}],
        }
        captured = {}

        def fake_start(source_url, **kwargs):
            captured['source_url'] = source_url
            captured['kwargs'] = dict(kwargs)
            return {
                'sessionId': 'b' * 32,
                'url': '/media/' + 'b' * 32 + '/index.m3u8',
                'type': 'hls',
                'startOffset': kwargs.get('start', 0),
                'duration': kwargs.get('duration'),
            }

        self.app.playback.start.side_effect = fake_start

        code, play_res = self.request('/api/play', 'POST', {
            'id': iid, 'mode': 'remux', 'start': 45, 'subtitleTrack': 'stream:2',
        })
        self.assertEqual(code, 200, play_res)
        # 1. MKV never attaches FFmpeg subs.mks sidetap.
        self.assertIs(captured['kwargs']['enable_sidetap'], False)
        sid = play_res['sessionId']
        proxy_path = urllib.parse.urlsplit(captured['source_url']).path
        token = proxy_path.rsplit('/', 1)[-1]
        with self.app.resource_lock:
            tap = self.app.internal_sources[token]['mkvTap']
        self.assertTrue(tap.active)

        # Simulate FFmpeg's initial bytes=0- header read + Range seek directly to the t=44.5s Cluster.
        def proxy_get(byte_range):
            conn = HTTPConnection('127.0.0.1', self.http.server_port, timeout=10)
            try:
                conn.request('GET', proxy_path, headers={'Range': byte_range})
                resp = conn.getresponse()
                return resp.status, resp.read()
            finally:
                conn.close()

        st1, b1 = proxy_get(f'bytes=0-{header_end - 1}')
        self.assertEqual(st1, 206)
        self.assertEqual(b1, mkv_bytes[:header_end])

        st2, b2 = proxy_get(f'bytes={cluster_44_5_off}-{len(mkv_bytes) - 1}')
        self.assertEqual(st2, 206)
        self.assertEqual(b2, mkv_bytes[cluster_44_5_off:])

        with self.app.resource_lock:
            self.assertEqual(self.app.internal_sources[token].get('connections', set()), set())
        with log_lock:
            self.assertEqual(len(req_log), 2)

        # 2. /api/subtitles/{id}/cues returns tapped Cluster cues with ZERO extra upstream HTTP connections!
        deadline = time.monotonic() + 3.0
        cues_res = None
        while time.monotonic() < deadline:
            st_c, cues_res = self.request(f'/api/subtitles/{iid}/cues?track=stream:2&since=0&session={sid}')
            self.assertEqual(st_c, 200)
            if cues_res.get('totalCount', 0) >= 2:
                break
            time.sleep(0.02)
        self.assertIsNotNone(cues_res)
        self.assertIn(cues_res['status'], ('streaming', 'ready'))
        texts = [c['text'] for c in cues_res['cues']]
        self.assertIn('Çöl fırtınası başlıyor: ğüşiöç ĞÜŞİÖÇ!', texts)
        self.assertIn('Şafak vakti geldi!', texts)
        c0 = next(c for c in cues_res['cues'] if 'Çöl fırtınası' in c['text'])
        self.assertAlmostEqual(c0['start'], 45.0, delta=0.1)
        self.assertAlmostEqual(c0['end'], 48.0, delta=0.1)
        with log_lock:
            self.assertEqual(len(req_log), 2)

        # Stopping the session closes and joins the RawMkvStreamTap worker cleanly.
        st_del, _ = self.request(f'/api/play/{sid}', 'DELETE')
        self.assertEqual(st_del, 200)
        self.assertEqual(self.app.internal_sources, {})
        self.assertFalse(tap._worker.is_alive())
        # Cues remain persisted after session teardown.
        st_after, after_res = self.request(f'/api/subtitles/{iid}/cues?track=stream:2&since=0')
        self.assertEqual(st_after, 200)
        self.assertEqual(after_res['status'], 'ready')
        self.assertEqual(after_res['totalCount'], 2)

    def test_raw_mkv_tap_non_mkv_detection_and_midstream_disconnect_socket_cleanup(self):
        mkv_bytes, header_end, _ = self._build_synthetic_mkv_t45()
        mp4_fake = b'\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2avc1mp41' + b'\x00' * 128
        upstream_closed = threading.Event()
        range_srv, _, _ = self._start_range_server(
            {'/not_mkv.bin': mp4_fake, '/slow.mkv': mkv_bytes[:header_end]},
            slow_event=upstream_closed,
        )

        # 3. Non-MKV bytes at offset=0 cleanly mark tap.is_not_mkv = True.
        iid_bin = self._insert_vod('unknownbin', 'bin')
        self.addCleanup(lambda: self.app.subtitle_store.clear_item(iid_bin))
        self.app.provider.source.return_value = f'http://127.0.0.1:{range_srv.server_port}/not_mkv.bin'
        self.app.playback.probe.return_value = {'scanned': True, 'duration': 600.0, 'videoCodec': 'h264', 'audio': [], 'subtitles': []}
        captured_src = []
        self.app.playback.start.side_effect = lambda src, **kw: (
            captured_src.append(src)
            or {'sessionId': 'c' * 32, 'url': '/media/' + 'c' * 32 + '/index.m3u8', 'type': 'hls', 'startOffset': 0, 'duration': 600}
        )
        code, res_bin = self.request('/api/play', 'POST', {'id': iid_bin, 'mode': 'remux', 'start': 0})
        self.assertEqual(code, 200, res_bin)
        bin_path = urllib.parse.urlsplit(captured_src[-1]).path
        bin_tok = bin_path.rsplit('/', 1)[-1]
        with self.app.resource_lock:
            tap_bin = self.app.internal_sources[bin_tok]['mkvTap']
        conn = HTTPConnection('127.0.0.1', self.http.server_port, timeout=10)
        try:
            conn.request('GET', bin_path, headers={'Range': 'bytes=0-63'})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 206)
            self.assertEqual(resp.read(), mp4_fake[:64])
        finally:
            conn.close()
        self.assertTrue(tap_bin.is_not_mkv)
        self.assertFalse(tap_bin.active)
        self.assertEqual(self.request(f"/api/play/{res_bin['sessionId']}", 'DELETE')[0], 200)
        self.assertFalse(tap_bin._worker.is_alive())

        # 4. Mid-stream client disconnect runs end_stream and immediately aborts/closes the upstream socket.
        iid_slow = self._insert_vod('slowmkv', 'mkv')
        self.addCleanup(lambda: self.app.subtitle_store.clear_item(iid_slow))
        self.app.provider.source.return_value = f'http://127.0.0.1:{range_srv.server_port}/slow.mkv'
        code, res_slow = self.request('/api/play', 'POST', {'id': iid_slow, 'mode': 'remux', 'start': 0})
        self.assertEqual(code, 200, res_slow)
        slow_path = urllib.parse.urlsplit(captured_src[-1]).path
        slow_tok = slow_path.rsplit('/', 1)[-1]
        with self.app.resource_lock:
            tap_slow = self.app.internal_sources[slow_tok]['mkvTap']

        end_called = threading.Event()
        orig_end_stream = tap_slow.end_stream

        def spy_end_stream(cid):
            try:
                return orig_end_stream(cid)
            finally:
                end_called.set()

        tap_slow.end_stream = spy_end_stream

        conn2 = HTTPConnection('127.0.0.1', self.http.server_port, timeout=10)
        try:
            conn2.request('GET', slow_path)
            resp2 = conn2.getresponse()
            self.assertEqual(resp2.status, 200)
            chunk = resp2.read(2048)
            self.assertEqual(len(chunk), 2048)
        finally:
            conn2.close()

        self.assertTrue(end_called.wait(timeout=3.0), 'tap.end_stream was not called on client disconnect')
        self.assertTrue(upstream_closed.wait(timeout=3.0), 'upstream socket was not closed immediately on client disconnect')
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            with self.app.resource_lock:
                conns = set(self.app.internal_sources.get(slow_tok, {}).get('connections', ()))
            if not conns:
                break
            time.sleep(0.02)
        self.assertEqual(conns, set())
        self.assertEqual(self.request(f"/api/play/{res_slow['sessionId']}", 'DELETE')[0], 200)
        self.assertFalse(tap_slow._worker.is_alive())

    def test_proxy_source_token_range_seek_handoff_strict_single_connection(self):
        # Regression test for maxConnections=1 Range-seek handoff overlap race in Handler.proxy():
        # When an open-ended Range: bytes=0- client disconnects mid-body (or is still open) as
        # the next Range seek arrives on the same /internal/source/<token>, Handler.proxy() must
        # abort and tear down the prior upstream socket before dialing the next upstream request.
        payload = bytes((i * 31) % 256 for i in range(65536)) * 32  # 2 MiB
        state_lock = threading.Lock()
        state = {
            'active_requests': 0,
            'max_concurrent_requests': 0,
            'active_sockets': 0,
            'max_concurrent_sockets': 0,
            'rejected_503': 0,
            'ok_206': 0,
        }
        stop_evt = threading.Event()

        class StrictSingleConnHandler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *_args):
                pass

            def handle(self):
                with state_lock:
                    state['active_sockets'] += 1
                    state['max_concurrent_sockets'] = max(
                        state['max_concurrent_sockets'], state['active_sockets'],
                    )
                try:
                    super().handle()
                finally:
                    with state_lock:
                        state['active_sockets'] -= 1

            def do_GET(self):
                with state_lock:
                    state['active_requests'] += 1
                    cur = state['active_requests']
                    state['max_concurrent_requests'] = max(state['max_concurrent_requests'], cur)
                try:
                    if cur > 1:
                        with state_lock:
                            state['rejected_503'] += 1
                        self.send_response(503)
                        self.send_header('Content-Length', '0')
                        self.send_header('Connection', 'close')
                        self.end_headers()
                        return
                    total = len(payload)
                    rng = self.headers.get('Range') or ''
                    start, end = 0, total - 1
                    status = 200
                    if rng.startswith('bytes='):
                        spec = rng[len('bytes='):].split(',', 1)[0].strip()
                        s, _, e = spec.partition('-')
                        start = int(s) if s else 0
                        end = min(int(e), total - 1) if e else total - 1
                        status = 206
                    chunk_data = payload[start:end + 1]
                    self.send_response(status)
                    self.send_header('Content-Type', 'video/x-matroska')
                    self.send_header('Accept-Ranges', 'bytes')
                    if status == 206:
                        self.send_header('Content-Range', f'bytes {start}-{end}/{total}')
                    self.send_header('Content-Length', str(len(chunk_data)))
                    self.send_header('Connection', 'close')
                    self.end_headers()
                    if status == 206:
                        with state_lock:
                            state['ok_206'] += 1
                    pos = 0
                    while pos < len(chunk_data) and not stop_evt.is_set():
                        self.wfile.write(chunk_data[pos:pos + 16384])
                        self.wfile.flush()
                        pos += 16384
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    with state_lock:
                        state['active_requests'] -= 1

        strict_srv = ThreadingHTTPServer(('127.0.0.1', 0), StrictSingleConnHandler)
        strict_srv.daemon_threads = True
        strict_th = threading.Thread(target=strict_srv.serve_forever, daemon=True)
        strict_th.start()

        def cleanup_strict():
            stop_evt.set()
            strict_srv.shutdown()
            strict_srv.server_close()
            strict_th.join(timeout=3)

        self.addCleanup(cleanup_strict)

        iid = self._insert_vod('strict_handoff', 'mkv')
        self.addCleanup(lambda: self.app.subtitle_store.clear_item(iid))
        self.app.provider.source.return_value = f'http://127.0.0.1:{strict_srv.server_port}/strict.mkv'
        self.app.playback.probe.return_value = {
            'scanned': True, 'duration': 1800.0, 'videoCodec': 'h264',
            'audio': [{'id': 'stream:1', 'index': 1, 'language': 'tur', 'default': True, 'codec': 'aac'}],
            'subtitles': [],
        }
        captured = {}
        self.app.playback.start.side_effect = lambda src, **kw: (
            captured.setdefault('source_url', src)
            and {'sessionId': 'd' * 32, 'url': '/media/' + 'd' * 32 + '/index.m3u8', 'type': 'hls', 'startOffset': 0, 'duration': 1800}
        )

        code, play_res = self.request('/api/play', 'POST', {'id': iid, 'mode': 'remux', 'start': 0})
        self.assertEqual(code, 200, play_res)
        sid = play_res['sessionId']
        proxy_path = urllib.parse.urlsplit(captured['source_url']).path
        token = proxy_path.rsplit('/', 1)[-1]

        # 1. Sequential mid-body abort -> immediate Range seek handoff (mimics FFmpeg SeekHead -> Cues).
        for _ in range(5):
            c1 = HTTPConnection('127.0.0.1', self.http.server_port, timeout=10)
            try:
                c1.request('GET', proxy_path, headers={'Range': 'bytes=0-'})
                r1 = c1.getresponse()
                self.assertEqual(r1.status, 206)
                head = r1.read(4096)
                self.assertEqual(head, payload[:4096])
            finally:
                c1.close()

            c2 = HTTPConnection('127.0.0.1', self.http.server_port, timeout=10)
            try:
                c2.request('GET', proxy_path, headers={'Range': 'bytes=524288-540671'})
                r2 = c2.getresponse()
                body2 = r2.read()
                self.assertEqual(r2.status, 206)
                self.assertEqual(body2, payload[524288:540672])
            finally:
                c2.close()

        # 2. Overlapping concurrent arrival: second Range seek arrives while first open-ended client is still open.
        for _ in range(3):
            c1 = HTTPConnection('127.0.0.1', self.http.server_port, timeout=10)
            c2 = HTTPConnection('127.0.0.1', self.http.server_port, timeout=10)
            try:
                c1.request('GET', proxy_path, headers={'Range': 'bytes=0-'})
                r1 = c1.getresponse()
                self.assertEqual(r1.status, 206)
                self.assertEqual(r1.read(4096), payload[:4096])

                c2.request('GET', proxy_path, headers={'Range': 'bytes=1048576-1064959'})
                r2 = c2.getresponse()
                body2 = r2.read()
                self.assertEqual(r2.status, 206)
                self.assertEqual(body2, payload[1048576:1064960])
            finally:
                c2.close()
                c1.close()

        with state_lock:
            self.assertLessEqual(state['max_concurrent_requests'], 1, state)
            self.assertLessEqual(state['max_concurrent_sockets'], 1, state)
            self.assertEqual(state['rejected_503'], 0, state)
            self.assertEqual(state['ok_206'], 16, state)

        with self.app.resource_lock:
            self.assertEqual(self.app.internal_sources[token].get('activeProxies', 0), 0)
            self.assertEqual(self.app.internal_sources[token].get('connections', set()), set())

        self.assertEqual(self.request(f'/api/play/{sid}', 'DELETE')[0], 200)
        self.assertEqual(self.app.internal_sources, {})

    def test_enable_sidetap_policy_for_mp4_mkv_local_and_start_failure_cleanup(self):
        self.tracks()
        mp4_iid = self._insert_vod('policy_mp4', 'mp4')
        mkv_iid = self._insert_vod('policy_mkv', 'mkv')
        local_iid = self._insert_vod('policy_local', 'mp4')
        for iid in (mp4_iid, mkv_iid, local_iid):
            self.addCleanup(lambda i=iid: self.app.subtitle_store.clear_item(i))

        # 5a. MP4 at start=0 -> enable_sidetap=True, no RawMkvStreamTap
        self.app.provider.source.return_value = f'http://127.0.0.1:{self.upstream.server_port}/movie.mp4'
        code, res = self.request('/api/play', 'POST', {'id': mp4_iid, 'mode': 'remux', 'start': 0})
        self.assertEqual(code, 200, res)
        self.assertIs(self.app.playback.start.call_args.kwargs['enable_sidetap'], True)
        with self.app.resource_lock:
            self.assertTrue(all('mkvTap' not in s for s in self.app.internal_sources.values()))

        # 5b. MP4 at start=15 -> enable_sidetap=False, no RawMkvStreamTap
        code, res = self.request('/api/play', 'POST', {'id': mp4_iid, 'mode': 'remux', 'start': 15})
        self.assertEqual(code, 200, res)
        self.assertIs(self.app.playback.start.call_args.kwargs['enable_sidetap'], False)
        with self.app.resource_lock:
            self.assertTrue(all('mkvTap' not in s for s in self.app.internal_sources.values()))

        # 5c. MKV at start=0 and start=15 -> enable_sidetap=False, RawMkvStreamTap attached
        self.app.provider.source.return_value = f'http://127.0.0.1:{self.upstream.server_port}/movie.mkv'
        for start_sec in (0, 15):
            code, res = self.request('/api/play', 'POST', {'id': mkv_iid, 'mode': 'remux', 'start': start_sec})
            self.assertEqual(code, 200, res)
            self.assertIs(self.app.playback.start.call_args.kwargs['enable_sidetap'], False)
            with self.app.resource_lock:
                taps = [s['mkvTap'] for s in self.app.internal_sources.values() if 'mkvTap' in s]
            self.assertEqual(len(taps), 1)
            self.assertTrue(taps[0].active)

        # 5d. local:// source -> enable_sidetap=False, no RawMkvStreamTap
        self.app.provider.source.return_value = 'local:///tmp/local-movie.mp4'
        code, res = self.request('/api/play', 'POST', {'id': local_iid, 'mode': 'remux', 'start': 0})
        self.assertEqual(code, 200, res)
        self.assertIs(self.app.playback.start.call_args.kwargs['enable_sidetap'], False)
        with self.app.resource_lock:
            self.assertTrue(all('mkvTap' not in s for s in self.app.internal_sources.values()))

        # 5e. Playback start failure cleans up internal_sources and closes/joins the RawMkvStreamTap worker.
        self.app.provider.source.return_value = f'http://127.0.0.1:{self.upstream.server_port}/movie.mkv'
        seen_taps = []

        def fail_start(_src, **_kw):
            with self.app.resource_lock:
                for s in self.app.internal_sources.values():
                    if 'mkvTap' in s:
                        seen_taps.append(s['mkvTap'])
            raise RuntimeError('Simulated FFmpeg startup failure')

        self.app.playback.start.side_effect = fail_start
        code, _ = self.request('/api/play', 'POST', {'id': mkv_iid, 'mode': 'remux', 'start': 0})
        self.assertEqual(code, 502)
        self.assertEqual(self.app.internal_sources, {})
        self.assertEqual(len(seen_taps), 1)
        self.assertFalse(seen_taps[0]._worker.is_alive())

class TrackMediaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ffmpeg=find_ffmpeg()
        if not cls.ffmpeg:raise unittest.SkipTest('FFmpeg missing')
        cls.temp=tempfile.TemporaryDirectory(prefix='akis-multitrack-');cls.root=Path(cls.temp.name)
        for name,text in [('tr','Türkçe altyazı denemesi'),('en','English subtitle fixture')]:
            (cls.root/(name+'.srt')).write_text('\n'.join(f'{i+1}\n00:00:{sec:02d},000 --> 00:00:{sec+2:02d},000\n{text} {i+1}\n' for i,sec in enumerate(range(0,33,3))),encoding='utf-8')
        cls.file=cls.root/'fixture.mkv'
        command=[cls.ffmpeg,'-v','error','-f','lavfi','-i','color=navy:s=320x180:r=24:d=35','-f','lavfi','-i','sine=frequency=440:duration=35','-f','lavfi','-i','sine=frequency=880:duration=35',
                 '-i',str(cls.root/'tr.srt'),'-i',str(cls.root/'en.srt'),'-map','0:v','-map','1:a','-map','2:a','-map','3:s','-map','4:s','-c:v','libx264','-g','48','-c:a','aac','-c:s','srt',
                 '-metadata:s:a:0','language=tur','-metadata:s:a:0','title=Türkçe Dublaj','-metadata:s:a:1','language=eng','-metadata:s:s:0','language=tur','-metadata:s:s:1','language=eng','-t','35',str(cls.file)]
        subprocess.run(command,capture_output=True,check=True,timeout=60)
    @classmethod
    def tearDownClass(cls):cls.temp.cleanup()

    def test_real_probe_exposes_both_audio_languages_and_both_subtitles(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager=PlaybackManager(Path(tmp))
            try:
                tracks=manager.probe(str(self.file))
                self.assertEqual([x['language'] for x in tracks['audio']],['tur','eng'])
                self.assertEqual([x['id'] for x in tracks['subtitles']],['stream:3','stream:4'])
                self.assertEqual(tracks['audio'][0]['title'],'Türkçe Dublaj')
            finally:manager.close()

    def test_selected_audio_is_encoded_and_decoupled_subtitles_stream_via_sidetap(self):
        with tempfile.TemporaryDirectory() as tmp:
            store=subtitles_mod.SubtitleStore()
            manager=PlaybackManager(Path(tmp),on_session_cleanup=lambda sid,eof:store.finish_session(sid,completed_eof=eof))
            try:
                tracks=manager.probe(str(self.file))
                result=manager.start(
                    str(self.file),audio_index=2,subtitle_index=4,subtitle_codec='subrip',
                    subtitle_name='English',subtitle_language='eng',subtitle_tracks=tracks['subtitles'],
                )
                sid=result['sessionId']
                self.assertEqual(result['url'],f'/media/{sid}/index.m3u8')
                sidetap=result['sidetap']
                store.register_session(sid,'vod:fixture',sidetap['path'],sidetap['trackMap'],start_offset=result['actualStartOffset'])
                # Wait briefly for FFmpeg sidetap to flush cues for BOTH Turkish and English tracks
                deadline=time.monotonic()+8.0
                en_cues=store.get_cues('vod:fixture','stream:4',session_id=sid)
                tr_cues=store.get_cues('vod:fixture','stream:3',session_id=sid)
                while time.monotonic()<deadline and not (
                    any('English subtitle fixture' in c['text'] for c in en_cues['cues'])
                    and any('Türkçe altyazı denemesi' in c['text'] for c in tr_cues['cues'])
                ):
                    time.sleep(0.05)
                    en_cues=store.get_cues('vod:fixture','stream:4',session_id=sid)
                    tr_cues=store.get_cues('vod:fixture','stream:3',session_id=sid)
                self.assertTrue(any('English subtitle fixture' in c['text'] for c in en_cues['cues']))
                self.assertTrue(any('Türkçe altyazı denemesi' in c['text'] for c in tr_cues['cues']))
                self.assertIn('English subtitle fixture',store.export_vtt('vod:fixture','stream:4',session_id=sid))
                segment=manager.get_file(sid,'seg_000000000.ts')
                pcm=subprocess.run([self.ffmpeg,'-v','error','-i',str(segment),'-map','0:a:0','-ss','0.2','-t','1','-ac','1','-ar','8000','-f','f32le','pipe:1'],capture_output=True,check=True,timeout=30).stdout
                samples=array.array('f',pcm);crossings=sum(a<=0<b for a,b in zip(samples,samples[1:]));frequency=crossings/(len(samples)/8000)
                self.assertAlmostEqual(frequency,880,delta=20)
                manager.stop(sid)
                # Cues persist in SubtitleStore even after session directory is deleted!
                self.assertGreater(store.get_cues('vod:fixture','stream:4')['totalCount'],0)
                result=manager.start(str(self.file),start=4,audio_index=1,subtitle_index=3,subtitle_codec='subrip',subtitle_tracks=tracks['subtitles'])
                self.assertEqual(result['startOffset'],4)
                self.assertIn('actualStartOffset',result)
                sid2=result['sessionId']
                store.register_session(sid2,'vod:fixture2',result['sidetap']['path'],result['sidetap']['trackMap'],start_offset=result['actualStartOffset'])
                deadline2=time.monotonic()+8.0
                tr2=store.get_cues('vod:fixture2','stream:3',session_id=sid2)
                while time.monotonic()<deadline2 and not any('Türkçe altyazı' in c['text'] for c in tr2['cues']):
                    time.sleep(0.05)
                    tr2=store.get_cues('vod:fixture2','stream:3',session_id=sid2)
                self.assertTrue(any('Türkçe altyazı' in c['text'] for c in tr2['cues']))
                with self.assertRaises(FileNotFoundError):manager.get_file(sid2,'../config.json')
            finally:manager.close()

    def test_probe_parser_handles_transport_pids_flags_and_styled_subtitles(self):
        data=parse_tracks('Stream #0:2[0x111](tur): Audio: ac3, 48000 Hz, 5.1(side), fltp (default)\n Metadata:\n title : Dublaj\n Stream #0:8[0x112](eng): Subtitle: ass (forced)\n')
        self.assertEqual(data['audio'][0]['index'],2);self.assertTrue(data['subtitles'][0]['forced'])
        self.assertEqual(data['subtitles'][0]['codec'],'ass')

    def test_decoupled_video_starts_at_zero_and_reports_exact_actual_start_offset(self):
        # Output 1 HLS video starts cleanly near PTS 0 (no 1.4 s TS delay or WebVTT preroll skew)
        # while actualStartOffset accurately tracks the movie timeline across remux & transcode seeks.
        with tempfile.TemporaryDirectory() as tmp:
            manager = PlaybackManager(Path(tmp))
            try:
                tracks = manager.probe(str(self.file))
                for mode in ('remux', 'transcode'):
                    for offset in (0, 4, 18):
                        with self.subTest(mode=mode, offset=offset):
                            result = manager.start(str(self.file), mode=mode, start=offset,
                                subtitle_index=4, subtitle_codec='subrip', subtitle_tracks=tracks['subtitles'])
                            segment = manager.get_file(result['sessionId'], 'seg_000000000.ts')
                            decoded = subprocess.run([self.ffmpeg, '-hide_banner', '-copyts',
                                '-i', str(segment), '-vf', 'showinfo', '-frames:v', '1',
                                '-f', 'null', '-'], capture_output=True, text=True,
                                check=True, timeout=30)
                            match = re.search(r'pts_time:([0-9.]+)', decoded.stderr)
                            self.assertIsNotNone(match)
                            self.assertAlmostEqual(float(match[1]), 0.0, delta=0.25,
                                msg='Decoupled video segment must start near PTS 0 without 1.4 s muxdelay')
                            self.assertLessEqual(result['actualStartOffset'], offset + 0.1)
                            if mode == 'transcode':
                                self.assertAlmostEqual(result['actualStartOffset'], offset, delta=0.1)
            finally:
                manager.close()

    def test_english_cues_survive_silent_gaps_and_rolling_cache_after_seek(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def stamp(t):
                return f'{t // 3600:02d}:{t // 60 % 60:02d}:{t % 60:02d},000'
            subtitle = root / 'english.srt'
            subtitle.write_text('\n'.join(
                f'{i}\n{stamp(t)} --> {stamp(t + 3)}\nEnglish cue {t}\n'
                for i, t in enumerate([0, 20, 160, 220, 300], 1)))
            source = root / 'long.mkv'
            subprocess.run([self.ffmpeg, '-v', 'error', '-f', 'lavfi', '-i',
                'color=navy:s=160x90:r=10:d=320', '-f', 'lavfi', '-i',
                'sine=duration=320', '-i', str(subtitle), '-map', '0:v',
                '-map', '1:a', '-map', '2:s', '-c:v', 'libx264', '-preset',
                'ultrafast', '-g', '20', '-c:a', 'aac', '-c:s', 'srt', str(source)],
                capture_output=True, check=True, timeout=60)
            store = subtitles_mod.SubtitleStore()
            manager = PlaybackManager(root / 'sessions')
            try:
                tracks = manager.probe(str(source))
                for offset in (0, 170):
                    output = root / f'out-{offset}'
                    output.mkdir()
                    tmap = {}
                    cmd = manager._command(
                        str(source), output, 'remux', offset, False, None, None, '',
                        sidetap_tracks=tracks['subtitles'], sidetap_track_map=tmap,
                    )
                    subprocess.run(cmd, capture_output=True, check=True, timeout=60)
                    video = (output / 'index.m3u8').read_text()
                    sequence = re.search(r'MEDIA-SEQUENCE:(\d+)', video)[1]
                    self.assertGreater(int(sequence), 0)
                    # Rolling HLS segments rolled past 128s, yet decoupled subs.mks + SubtitleStore
                    # retain ALL cues across silent gaps and seeks without deletion!
                    sid = f'sess-{offset}'
                    store.register_session(sid, 'vod:longgap', output / 'subs.mks', tmap, start_offset=offset)
                    res = store.get_cues('vod:longgap', 'stream:2', session_id=sid)
                    texts = [c['text'] for c in res['cues']]
                    self.assertIn('English cue 300', texts)
                    if offset == 0:
                        for t in (0, 20, 160, 220, 300):
                            self.assertIn(f'English cue {t}', texts)
                    store.finish_session(sid, completed_eof=(offset == 0))
                # Even after sessions end, every cue from 0s..300s remains cached in SubtitleStore!
                persisted = store.get_cues('vod:longgap', 'stream:2')
                self.assertEqual([c['text'] for c in persisted['cues']], [f'English cue {t}' for t in (0, 20, 160, 220, 300)])
            finally:
                manager.close()

    def test_real_segment_hook_harvests_thumbnails_into_thumbnail_store(self):
        import thumbnails as thumbnails_mod
        with tempfile.TemporaryDirectory() as tmp:
            tstore = thumbnails_mod.ThumbnailStore(lambda: self.ffmpeg)
            manager = PlaybackManager(Path(tmp))
            try:
                manager.set_segment_hook(
                    lambda sid, d, pkg, sp, ss, se, off: tstore.harvest_segment_async(
                        'vod:harvest-fixture', sp, ss, se,
                        actual_start_offset=off, packaging=pkg, directory=d,
                    )
                )
                result = manager.start(str(self.file), mode='remux', start=0)
                sid = result['sessionId']
                win = manager.get_session_media_window(sid)
                self.assertIsNotNone(win)
                self.assertTrue(len(win['segments']) >= 1)
                # Preview from active HLS disk window (0 HTTP) succeeds immediately
                preview = tstore.get_preview(
                    'vod:harvest-fixture', 1.0,
                    session_window=win, allow_remote=False,
                )
                self.assertTrue(preview['available'])
                self.assertTrue(preview['data'].startswith(b'\xff\xd8\xff'))
                self.assertIn(preview['source'], ('cache', 'segment'))
                tstore.flush_harvest(timeout=5.0)
                self.assertGreaterEqual(tstore.stats()['entries'], 1)
            finally:
                manager.close()
                tstore.close()
