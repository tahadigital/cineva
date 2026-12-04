/* Mavie TV — ES2018 / ES5-Safe M3U, Xtream & Open-License Demo Catalog Module
 * Works standalone inside Samsung Tizen (.wgt), LG webOS (.ipk), and /tv browsers.
 */
(function (root) {
  'use strict';

  var VOD_EXTS = { mp4: 1, mkv: 1, avi: 1, mov: 1, webm: 1, m4v: 1, flv: 1 };

  var DEMO_CATALOG = [
    {
      id: 'vod:demo_bbb',
      providerId: 'demo_bbb',
      kind: 'vod',
      name: 'Big Buck Bunny (Demo · 1080p)',
      poster: 'https://peach.blender.org/wp-content/uploads/poster_bunny_small.jpg',
      backdrop: 'https://peach.blender.org/wp-content/uploads/poster_bunny_small.jpg',
      categoryId: 'demo_anim',
      categoryName: 'Açık Sinema / Demo',
      year: '2008',
      rating: 8.2,
      extension: 'mp4',
      duration: 596,
      genre: 'Animasyon, Komedi, Aile',
      plot: 'Blender Vakfı tarafından Creative Commons Attribution 3.0 lisansıyla sunulan açık kaynaklı kısa animasyon filmi.',
      url: 'https://distribution.bbb3d.renderfarming.net/video/mp4/bbb_sunflower_1080p_30fps_normal.mp4'
    },
    {
      id: 'vod:demo_sintel',
      providerId: 'demo_sintel',
      kind: 'vod',
      name: 'Sintel (Demo · 1080p)',
      poster: 'https://archive.org/download/Sintel/Poster.jpg',
      backdrop: 'https://archive.org/download/Sintel/Poster.jpg',
      categoryId: 'demo_anim',
      categoryName: 'Açık Sinema / Demo',
      year: '2010',
      rating: 8.5,
      extension: 'mp4',
      duration: 888,
      genre: 'Animasyon, Fantastik, Macera',
      plot: 'Genç bir gezginin yavru ejderhasını arayışını konu alan Blender açık kaynak kısa filmi.',
      url: 'https://archive.org/download/Sintel/sintel-2048-stereo.mp4'
    },
    {
      id: 'vod:demo_tears',
      providerId: 'demo_tears',
      kind: 'vod',
      name: 'Tears of Steel (Demo · Bilim Kurgu)',
      poster: 'https://archive.org/download/Tears-of-Steel/tos-poster.jpg',
      backdrop: 'https://archive.org/download/Tears-of-Steel/tos-poster.jpg',
      categoryId: 'demo_scifi',
      categoryName: 'Bilim Kurgu / Demo',
      year: '2012',
      rating: 7.9,
      extension: 'mp4',
      duration: 734,
      genre: 'Bilim Kurgu, Aksiyon',
      plot: 'Amsterdam’da geçen, Creative Commons açık lisanslı bilim kurgu kısa filmi.',
      url: 'https://archive.org/download/Tears-of-Steel/tears_of_steel_720p.mp4'
    },
    {
      id: 'vod:demo_elephants',
      providerId: 'demo_elephants',
      kind: 'vod',
      name: 'Elephants Dream (Demo · Open Movie)',
      poster: 'https://download.blender.org/ED/cover.jpg',
      backdrop: 'https://download.blender.org/ED/cover.jpg',
      categoryId: 'demo_anim',
      categoryName: 'Açık Sinema / Demo',
      year: '2006',
      rating: 7.5,
      extension: 'mp4',
      duration: 653,
      genre: 'Animasyon, Bilim Kurgu',
      plot: 'Dünyanın ilk açık kaynaklı 3D kısa animasyon filmi (Orange Open Movie Project).',
      url: 'https://archive.org/download/ElephantsDream/ed_1024_512kb.mp4'
    }
  ];

  function hashId(str) {
    var h = 2166136261;
    var i;
    var s = String(str || '');
    for (i = 0; i < s.length; i++) {
      h ^= s.charCodeAt(i);
      h = (h + (h << 1) + (h << 4) + (h << 7) + (h << 8) + (h << 24)) >>> 0;
    }
    return h.toString(36);
  }

  function splitExtinfTitle(line) {
    var inQuotes = false;
    var escaped = false;
    var i, ch;
    for (i = 0; i < line.length; i++) {
      ch = line.charAt(i);
      if (escaped) {
        escaped = false;
        continue;
      }
      if (ch === '\\' && inQuotes) {
        escaped = true;
        continue;
      }
      if (ch === '"') {
        inQuotes = !inQuotes;
        continue;
      }
      if (ch === ',' && !inQuotes) {
        return line.slice(i + 1).trim();
      }
    }
    return '';
  }

  function extractAttrs(line) {
    var attrs = {};
    var re = /([A-Za-z0-9_-]+)="([^"]*)"/g;
    var m;
    while ((m = re.exec(line)) !== null) {
      attrs[m[1].toLowerCase()] = m[2];
    }
    return attrs;
  }

  function detectExtension(url) {
    var m = /\.([a-z0-9]{2,5})(?:[?#]|$)/i.exec(String(url || ''));
    return m ? m[1].toLowerCase() : '';
  }

  function classifyKind(url, groupTitle, title, ext) {
    var g = String(groupTitle || '').toLowerCase();
    var u = String(url || '').toLowerCase();
    var t = String(title || '').toLowerCase();
    if (/\/series\//i.test(u) || /s\d{1,2}\s*e\d{1,2}/i.test(t) || g.indexOf('dizi') >= 0 || g.indexOf('series') >= 0) {
      return 'series';
    }
    if (/\/movie\//i.test(u) || VOD_EXTS[ext] || g.indexOf('film') >= 0 || g.indexOf('vod') >= 0 || g.indexOf('sinema') >= 0 || g.indexOf('movie') >= 0) {
      return 'vod';
    }
    return 'live';
  }

  function parseM3U(rawText) {
    var clean = String(rawText || '').replace(/^\uFEFF/, '');
    var lines = clean.split(/\r?\n/);
    var epgUrl = '';
    var items = [];
    var currentMeta = null;
    var i, line, attrs, title, ext, kind, groupName, id;

    for (i = 0; i < lines.length; i++) {
      line = lines[i].trim();
      if (!line) continue;

      if (line.indexOf('#EXTM3U') === 0) {
        attrs = extractAttrs(line);
        epgUrl = attrs['url-tvg'] || attrs['x-tvg-url'] || epgUrl;
        continue;
      }

      if (line.indexOf('#EXTINF') === 0) {
        attrs = extractAttrs(line);
        title = splitExtinfTitle(line) || attrs['tvg-name'] || 'Adsız Yayın';
        currentMeta = {
          title: title,
          logo: attrs['tvg-logo'] || '',
          group: attrs['group-title'] || 'Genel',
          tvgId: attrs['tvg-id'] || ''
        };
        continue;
      }

      if (line.charAt(0) === '#') continue;

      if (/^https?:\/\//i.test(line)) {
        if (!currentMeta) {
          currentMeta = { title: 'Yayın ' + (items.length + 1), logo: '', group: 'Genel', tvgId: '' };
        }
        ext = detectExtension(line);
        kind = classifyKind(line, currentMeta.group, currentMeta.title, ext);
        groupName = currentMeta.group || (kind === 'live' ? 'Canlı TV' : (kind === 'series' ? 'Diziler' : 'Filmler'));
        id = kind + ':' + hashId(line + '|' + currentMeta.title);
        items.push({
          id: id,
          providerId: id,
          kind: kind,
          name: currentMeta.title,
          poster: currentMeta.logo,
          backdrop: currentMeta.logo,
          categoryId: 'cat_' + hashId(kind + ':' + groupName),
          categoryName: groupName,
          year: '',
          rating: 0,
          extension: ext || (kind === 'live' ? 'm3u8' : 'mp4'),
          url: line,
          tvgId: currentMeta.tvgId,
          plot: ''
        });
        currentMeta = null;
      }
    }

    return {
      epgUrl: epgUrl,
      items: items
    };
  }

  function normalizeBaseHost(host) {
    var clean = String(host || '').trim().replace(/\/+$/, '');
    if (!clean) return '';
    if (!/^https?:\/\//i.test(clean)) {
      clean = 'http://' + clean;
    }
    return clean;
  }

  function buildXtreamApiUrl(host, username, password, action) {
    var base = normalizeBaseHost(host);
    var url = base + '/player_api.php?username=' + encodeURIComponent(username) + '&password=' + encodeURIComponent(password);
    if (action) url += '&action=' + encodeURIComponent(action);
    return url;
  }

  function normalizeXtreamStreams(host, username, password, kind, rows, categoryMap) {
    var base = normalizeBaseHost(host);
    var list = Array.isArray(rows) ? rows : [];
    var cats = categoryMap || {};
    var out = [];
    var i, row, sid, ext, streamUrl, catId, catName;

    for (i = 0; i < list.length; i++) {
      row = list[i] || {};
      sid = String(row.stream_id || row.series_id || i);
      catId = String(row.category_id || 'genel');
      catName = cats[catId] || (kind === 'live' ? 'Canlı TV' : (kind === 'series' ? 'Diziler' : 'Filmler'));
      ext = String(row.container_extension || (kind === 'live' ? 'm3u8' : 'mp4')).replace(/^\./, '');

      if (kind === 'live') {
        streamUrl = base + '/live/' + encodeURIComponent(username) + '/' + encodeURIComponent(password) + '/' + encodeURIComponent(sid) + '.m3u8';
      } else if (kind === 'vod') {
        streamUrl = base + '/movie/' + encodeURIComponent(username) + '/' + encodeURIComponent(password) + '/' + encodeURIComponent(sid) + '.' + ext;
      } else {
        streamUrl = '';
      }

      out.push({
        id: kind + ':' + sid,
        providerId: sid,
        kind: kind,
        name: String(row.name || row.title || 'İsimsiz'),
        poster: String(row.stream_icon || row.cover || ''),
        backdrop: String(row.stream_icon || row.cover || ''),
        categoryId: catId,
        categoryName: catName,
        year: String(row.year || '').slice(0, 4),
        rating: Number(row.rating_5based ? Number(row.rating_5based) * 2 : (row.rating || 0)) || 0,
        extension: ext,
        url: streamUrl,
        plot: String(row.plot || '')
      });
    }
    return out;
  }

  var SPOREKRANI_MARKER = 'window.__INITIAL_STATE__=';
  var REGION_RE = /^\s*(?:\[\s*(?:tr|en|us|uk|de|fr|es)\s*\]\s*|(?:(?:vip\s+)?(?:tr|en|us|uk|de|fr|es)|turkey|intl)\s*[:|\u27A4\u2605\u2022\-]+\s*)/;
  var QUALITY_RE = /(?:[\s|\[\]()\-]+(?:fhd|hd|uhd|sd|raw|hevc|h265|4k|1080p|720p|50fps|fps)\b[\s|\[\]()\-]*)+$/;
  var NONALNUM_RE = /[^a-z0-9+]/g;
  var COMMENTARY_NOISE_RE = /basin toplantisi|spor bulteni|mac (?:onu|sonu|ozel)|tekrar/;
  var CHANNEL_ALIASES = {
    ssport1: 'ssport',
    smartsporhd: 'sporsmart',
    smartspor: 'sporsmart',
    smartspor2: 'sporsmart2',
    trtsporstar: 'trtsporyildiz',
    beinsport1: 'beinsports1',
    beinsport2: 'beinsports2',
    beinsport3: 'beinsports3',
    beinsport4: 'beinsports4',
    beinsport5: 'beinsports5',
    beinsportmax1: 'beinsportsmax1',
    beinsportmax2: 'beinsportsmax2',
    beinsportshaber: 'beinsportshaber'
  };

  function asciiFold(value) {
    var text = String(value || '')
      .replace(/\u0131/g, 'i')
      .replace(/\u0130/g, 'i')
      .replace(/I/g, 'i')
      .replace(/\u015f/g, 's').replace(/\u015e/g, 's')
      .replace(/\u011f/g, 'g').replace(/\u011e/g, 'g')
      .replace(/\u00fc/g, 'u').replace(/\u00dc/g, 'u')
      .replace(/\u00f6/g, 'o').replace(/\u00d6/g, 'o')
      .replace(/\u00e7/g, 'c').replace(/\u00c7/g, 'c');
    if (typeof text.normalize === 'function') {
      text = text.normalize('NFKD').replace(/[\u0300-\u036f]/g, '');
    }
    return text.toLowerCase();
  }

  function channelKey(name) {
    var text = asciiFold(name);
    text = text.replace(REGION_RE, '');
    text = text.replace(QUALITY_RE, '');
    var normalized = text.replace(NONALNUM_RE, '');
    return CHANNEL_ALIASES[normalized] || normalized;
  }

  function cleanLabel(value, limit) {
    if (typeof value !== 'string') return '';
    return value.replace(/\s+/g, ' ').trim().slice(0, limit || 180);
  }

  function getTurkeyDateIso(dateObj) {
    var baseMs = dateObj && typeof dateObj.getTime === 'function' ? dateObj.getTime() : Date.now();
    var tr = new Date(baseMs + 3 * 3600 * 1000);
    var y = tr.getUTCFullYear();
    var m = tr.getUTCMonth() + 1;
    var d = tr.getUTCDate();
    return y + '-' + (m < 10 ? '0' + m : String(m)) + '-' + (d < 10 ? '0' + d : String(d));
  }

  function extractJsonObjectAfter(page, marker) {
    var src = String(page || '');
    var idx = src.indexOf(marker);
    if (idx < 0) return null;
    var i = idx + marker.length;
    var len = src.length;
    while (i < len && /\s/.test(src.charAt(i))) i++;
    if (i >= len || src.charAt(i) !== '{') return null;
    var start = i;
    var depth = 0;
    var inStr = false;
    var escaped = false;
    var ch;
    for (; i < len; i++) {
      ch = src.charAt(i);
      if (inStr) {
        if (escaped) {
          escaped = false;
        } else if (ch === '\\') {
          escaped = true;
        } else if (ch === '"') {
          inStr = false;
        }
      } else {
        if (ch === '"') {
          inStr = true;
        } else if (ch === '{') {
          depth += 1;
        } else if (ch === '}') {
          depth -= 1;
          if (depth === 0) {
            return JSON.parse(src.slice(start, i + 1));
          }
        }
      }
    }
    return null;
  }

  function parseSporekrani(page, dayIso) {
    var data = extractJsonObjectAfter(page, SPOREKRANI_MARKER);
    if (!data || !data.common) {
      throw new Error('Spor yayın rehberi şu anda okunamadı.');
    }
    var common = data.common;
    var rows = null;
    var channelMap = {};
    if (Array.isArray(common.eventRows)) {
      rows = common.eventRows;
      if (common.eventChannels && typeof common.eventChannels === 'object') {
        channelMap = common.eventChannels;
      }
    } else if (Array.isArray(common.events)) {
      rows = common.events;
    } else {
      throw new Error('Spor yayın rehberi verisi bulunamadı.');
    }

    var date = String(dayIso || getTurkeyDateIso());
    var timeRe = new RegExp('^' + date.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + ' (?:[01]\\d|2[0-3]):[0-5]\\d:[0-5]\\d$');
    var events = [];
    var seen = {};
    var matchedDayRows = false;
    var i, row, iid, start, sport, title, etype, league, rawChannels, channels, j, entry, chObj, chName, qualifier;

    for (i = 0; i < rows.length; i++) {
      row = rows[i];
      if (!row || typeof row !== 'object') continue;
      start = row.date_time;
      if (typeof start === 'string' && start.indexOf(date + ' ') === 0) {
        matchedDayRows = true;
      }
      iid = row.id;
      if ((typeof iid !== 'number' && typeof iid !== 'string') || seen[String(iid)]) continue;
      sport = cleanLabel(row.sport_name, 50);
      title = cleanLabel(row.name, 180);
      if (!sport || !title) continue;
      if (typeof start !== 'string' || !timeRe.test(start)) continue;
      etype = row.event_type_name;
      if (asciiFold(sport) === 'programlar' || (etype !== 'match' && etype !== 'commentary')) continue;
      if (etype === 'commentary' && COMMENTARY_NOISE_RE.test(asciiFold(title))) continue;

      league = cleanLabel(row.league_name, 180);
      channels = [];
      rawChannels = Array.isArray(row.channels) ? row.channels : [];
      for (j = 0; j < rawChannels.length; j++) {
        entry = rawChannels[j];
        chObj = null;
        if (entry && typeof entry === 'object') {
          chObj = entry;
        } else if (typeof entry === 'number' || typeof entry === 'string') {
          chObj = channelMap[String(entry)] || channelMap[entry] || null;
        }
        if (!chObj || typeof chObj !== 'object') continue;
        if (chObj.active === 0 || chObj.active === '0' || chObj.active === false) continue;
        chName = cleanLabel(chObj.name, 100);
        if (!chName || channelKey(chName) === 'yayinyok') continue;
        if (channels.indexOf(chName) === -1) channels.push(chName);
      }
      if (channels.length === 0) continue;

      qualifier = cleanLabel(row.post_fix, 90);
      if (qualifier && title.indexOf(qualifier) === -1) {
        title = title + ' \u00b7 ' + qualifier;
      }
      seen[String(iid)] = 1;
      events.push({
        id: String(iid),
        title: title,
        sport: sport,
        league: league,
        time: start.slice(11, 16),
        featured: row.featured === 1 || row.featured === '1' || row.featured === true,
        channels: channels
      });
    }

    if (rows.length > 0 && !matchedDayRows) {
      throw new Error('Spor yayın rehberi seçilen gün için doğrulanamadı.');
    }

    events.sort(function (a, b) {
      if (a.time < b.time) return -1;
      if (a.time > b.time) return 1;
      if (a.id < b.id) return -1;
      if (a.id > b.id) return 1;
      return 0;
    });
    return events;
  }

  function matchSportsChannels(events, liveItems) {
    var wanted = {};
    var i, j, ev, label, k;
    var evList = Array.isArray(events) ? events : [];
    for (i = 0; i < evList.length; i++) {
      ev = evList[i];
      if (!ev || !Array.isArray(ev.channels)) continue;
      for (j = 0; j < ev.channels.length; j++) {
        k = channelKey(ev.channels[j]);
        if (k) wanted[k] = 1;
      }
    }

    var bestByKey = {};
    var items = Array.isArray(liveItems) ? liveItems : [];
    var it, text, quality, regionPref, score;
    for (i = 0; i < items.length; i++) {
      it = items[i];
      if (!it || !it.id || !it.name) continue;
      k = channelKey(it.name);
      if (!k || !wanted[k]) continue;
      text = asciiFold(it.name);
      quality = /\b(?:4k|uhd)\b/.test(text) ? 4 : (/\b(?:fhd|1080p)\b/.test(text) ? 3 : (/\b(?:hd|720p)\b/.test(text) ? 2 : 1));
      regionPref = /^(?:tr|en)\s*[:|\-]/.test(text) ? 1 : 0;
      score = quality * 10 + regionPref;
      if (!bestByKey[k] || score > bestByKey[k].score) {
        bestByKey[k] = {
          score: score,
          item: { id: it.id, kind: 'live', name: it.name }
        };
      }
    }

    var out = {};
    for (i = 0; i < evList.length; i++) {
      ev = evList[i];
      if (!ev || !Array.isArray(ev.channels)) continue;
      for (j = 0; j < ev.channels.length; j++) {
        label = ev.channels[j];
        k = channelKey(label);
        if (k && bestByKey[k]) {
          out[label] = bestByKey[k].item;
        }
      }
    }
    return out;
  }

  function getDemoCatalog() {
    return DEMO_CATALOG.slice();
  }

  var api = {
    parseM3U: parseM3U,
    getDemoCatalog: getDemoCatalog,
    normalizeBaseHost: normalizeBaseHost,
    buildXtreamApiUrl: buildXtreamApiUrl,
    normalizeXtreamStreams: normalizeXtreamStreams,
    channelKey: channelKey,
    getTurkeyDateIso: getTurkeyDateIso,
    parseSporekrani: parseSporekrani,
    matchSportsChannels: matchSportsChannels
  };

  root.MavieM3U = api;
  if (typeof module !== 'undefined' && module.exports) {
    module.exports = api;
  }
})(typeof window !== 'undefined' ? window : this);
