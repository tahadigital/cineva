'use strict';
// Dedicated subtitle engine and custom DOM overlay renderer for Mavie.
// Decouples subtitle rendering from WebKit/HLS native TextTracks so subtitles
// survive seeks, FFmpeg restarts, mode fallbacks, and WKWebView fullscreen.
window.MavieSubtitles = (() => {
  const STORAGE_KEY = 'mavie:subtitles:v1';
  const MAX_STORED_OFFSETS = 60;
  const MAX_STORED_EXPLICIT_OFF = 120;
  const MAX_STORED_SECONDARY = 60;
  const MAX_UPLOAD_BYTES = 4 * 1024 * 1024;
  const DEFAULT_PREFS = Object.freeze({
    scale: 1,
    color: 'white',
    bgStyle: 'shadow',
    bgOpacity: 0.72,
    position: 'normal',
    autoSelect: true,
    preferredLang: 'tur',
    offsets: {},
    explicitOff: {},
    secondaryTracks: {},
  });

  const LANG_ALIASES = {
    tr: 'tur', tur: 'tur', turkish: 'tur', 'türkçe': 'tur', 'turkce': 'tur',
    en: 'eng', eng: 'eng', english: 'eng', ingilizce: 'eng',
    de: 'deu', deu: 'deu', ger: 'deu', german: 'deu', almanca: 'deu',
    fr: 'fra', fra: 'fra', fre: 'fra', french: 'fra', 'fransızca': 'fra',
    es: 'spa', spa: 'spa', spanish: 'spa', ispanyolca: 'spa',
    it: 'ita', ita: 'ita', italian: 'ita', italyanca: 'ita',
    ru: 'rus', rus: 'rus', russian: 'rus', 'rusça': 'rus',
    ar: 'ara', ara: 'ara', arabic: 'ara', 'arapça': 'ara',
    ja: 'jpn', jpn: 'jpn', japanese: 'jpn', japonca: 'jpn',
    ko: 'kor', kor: 'kor', korean: 'kor', korece: 'kor',
    pt: 'por', por: 'por', portuguese: 'por', portekizce: 'por',
    nl: 'nld', nld: 'nld', dut: 'nld',
    pl: 'pol', pol: 'pol',
    zh: 'zho', zho: 'zho', chi: 'zho',
    az: 'aze', aze: 'aze', azerice: 'aze',
    ku: 'kur', kur: 'kur', 'kürtçe': 'kur',
    el: 'ell', ell: 'ell', gre: 'ell',
    fa: 'fas', fas: 'fas', per: 'fas',
    hi: 'hin', hin: 'hin',
    uk: 'ukr', ukr: 'ukr',
  };

  const TITLE_LANG_HINTS = [
    [/\b(t[uü]rk[cç]e|turkish|tr|dublaj)\b/i, 'tur'],
    [/\b(ingilizce|english|eng|original|orijinal)\b/i, 'eng'],
    [/\b(almanca|german|deutsch|deu|ger)\b/i, 'deu'],
    [/\b(frans[ıi]zca|french|fran[cç]ais|fra|fre)\b/i, 'fra'],
    [/\b(rus[cç]a|russian|rus)\b/i, 'rus'],
    [/\b(arap[cç]a|arabic|ara)\b/i, 'ara'],
    [/\b(ispanyolca|spanish|espa[nñ]ol|spa)\b/i, 'spa'],
    [/\b(italyanca|italian|italiano|ita)\b/i, 'ita'],
    [/\b(japonca|japanese|jpn)\b/i, 'jpn'],
    [/\b(korece|korean|kor)\b/i, 'kor'],
    [/\b(portekizce|portuguese|por)\b/i, 'por'],
    [/\b(azerice|azerbaijani|aze)\b/i, 'aze'],
    [/\b(k[uü]rt[cç]e|kurdish|kur)\b/i, 'kur'],
  ];

  // State
  let prefs = loadPrefs();
  let bound = false;
  let activePlayer = null;
  let activeItemId = '';
  let activeTrackId = 'off';
  let activeTrackMeta = null;
  let activeSecondaryTrackId = 'off';
  let activeSecondaryTrackMeta = null;
  const pollSlots = {
    primary: { timer: null, abort: null, retries: 0, intervalMs: 350 },
    secondary: { timer: null, abort: null, retries: 0, intervalMs: 350 },
  };
  let rafId = 0;
  let vfcId = 0;
  let vfcVideo = null;
  let isSeeking = false;
  let lastRenderKey = '';
  let lastOverlayVisible = false;
  let stageObserver = null;
  let lastStageWidth = 0;
  let lastStageHeight = 0;
  let hlsCueGeneration = 0;
  const preloadedBitmaps = new Set();

  // Persistent in-memory caches keyed by itemId -> survive seeks, restarts, fallbacks
  const itemCaches = new Map(); // itemId -> Map<trackId, CueEntry>
  const localUploadedTracks = new Map(); // itemId -> Array<TrackMeta>
  const autoSelectedItems = new Set(); // itemIds that already ran auto-select this session
  const lastActiveByItem = new Map(); // itemId -> trackId (survives in-flight resets/restarts)
  const lastSecondaryByItem = new Map(); // itemId -> secondary trackId

  function el(id) {
    return typeof document !== 'undefined' ? document.getElementById(id) : null;
  }

  function qs(sel) {
    return typeof document !== 'undefined' ? document.querySelector(sel) : null;
  }

  function escapeHtml(value) {
    return String(value ?? '').replace(/[&<>"']/g, ch => (
      ch === '&' ? '&amp;' : ch === '<' ? '&lt;' : ch === '>' ? '&gt;' : ch === '"' ? '&quot;' : '&#39;'
    ));
  }

  function clamp(value, min, max) {
    return Math.max(min, Math.min(max, value));
  }

  function normalizeLang(raw, title = '') {
    const cleaned = String(raw || '').trim().toLowerCase().replace(/_/g, '-');
    const primary = cleaned.split('-')[0];
    if (primary && !['und', 'unk', 'unknown', 'mul', 'zxx'].includes(primary)) {
      return LANG_ALIASES[primary] || primary;
    }
    const text = String(title || '');
    if (text) {
      const folded = text.replace(/İ/g, 'i').replace(/I/g, 'ı').toLowerCase();
      for (const [pattern, iso] of TITLE_LANG_HINTS) {
        if (pattern.test(folded) || pattern.test(text)) return iso;
      }
    }
    return 'und';
  }

  function loadPrefs() {
    const out = {
      ...DEFAULT_PREFS,
      offsets: {},
      explicitOff: {},
      secondaryTracks: {},
    };
    try {
      if (typeof localStorage === 'undefined') return out;
      const raw = localStorage.getItem(STORAGE_KEY);
      if (!raw) return out;
      const parsed = JSON.parse(raw);
      if (!parsed || typeof parsed !== 'object') return out;
      const scale = Number(parsed.scale);
      if (Number.isFinite(scale) && scale >= 0.5 && scale <= 2.5) out.scale = scale;
      if (['white', 'yellow', 'ice'].includes(parsed.color)) out.color = parsed.color;
      if (['shadow', 'pill', 'box', 'none'].includes(parsed.bgStyle)) out.bgStyle = parsed.bgStyle;
      const bgOpacity = Number(parsed.bgOpacity);
      if (Number.isFinite(bgOpacity) && bgOpacity >= 0 && bgOpacity <= 1) out.bgOpacity = bgOpacity;
      if (['low', 'normal', 'high'].includes(parsed.position)) out.position = parsed.position;
      if (typeof parsed.autoSelect === 'boolean') out.autoSelect = parsed.autoSelect;
      if (typeof parsed.preferredLang === 'string' && parsed.preferredLang.trim()) {
        out.preferredLang = normalizeLang(parsed.preferredLang);
      }
      if (parsed.offsets && typeof parsed.offsets === 'object') {
        for (const [k, v] of Object.entries(parsed.offsets).slice(-MAX_STORED_OFFSETS)) {
          const num = Number(v);
          if (Number.isFinite(num) && Math.abs(num) <= 120) out.offsets[k] = Math.round(num * 100) / 100;
        }
      }
      if (parsed.explicitOff && typeof parsed.explicitOff === 'object') {
        for (const [k, v] of Object.entries(parsed.explicitOff).slice(-MAX_STORED_EXPLICIT_OFF)) {
          if (v) out.explicitOff[k] = 1;
        }
      }
      if (parsed.secondaryTracks && typeof parsed.secondaryTracks === 'object') {
        for (const [k, v] of Object.entries(parsed.secondaryTracks).slice(-MAX_STORED_SECONDARY)) {
          if (typeof v === 'string' && v.trim() && v !== 'off') out.secondaryTracks[k] = v.trim();
        }
      }
    } catch { /* ignore storage errors */ }
    return out;
  }

  function savePrefs() {
    try {
      if (typeof localStorage === 'undefined') return;
      const trimMap = (obj, max) => {
        const keys = Object.keys(obj);
        if (keys.length <= max) return obj;
        const trimmed = {};
        for (const k of keys.slice(-max)) trimmed[k] = obj[k];
        return trimmed;
      };
      prefs.offsets = trimMap(prefs.offsets, MAX_STORED_OFFSETS);
      prefs.explicitOff = trimMap(prefs.explicitOff, MAX_STORED_EXPLICIT_OFF);
      prefs.secondaryTracks = trimMap(prefs.secondaryTracks || {}, MAX_STORED_SECONDARY);
      localStorage.setItem(STORAGE_KEY, JSON.stringify(prefs));
    } catch { /* ignore quota/private mode errors */ }
  }

  function getItemOffset(itemId) {
    if (!itemId) return 0;
    const val = Number(prefs.offsets[itemId]);
    return Number.isFinite(val) ? val : 0;
  }

  function setItemOffset(itemId, seconds, announce = true) {
    if (!itemId) return 0;
    const next = Math.round(clamp(Number(seconds) || 0, -60, 60) * 100) / 100;
    if (Math.abs(next) < 0.001) {
      delete prefs.offsets[itemId];
    } else {
      prefs.offsets[itemId] = next;
    }
    savePrefs();
    syncControlsUi();
    renderFrame(true);
    if (announce && typeof window.showPlayerOsd === 'function') {
      const sign = next > 0 ? '+' : '';
      window.showPlayerOsd(`Altyazı zamanlama: ${sign}${next.toFixed(1)} sn`);
    }
    return next;
  }

  function nudgeOffset(deltaSeconds) {
    const itemId = activePlayer?.id || activeItemId;
    if (!itemId) return 0;
    return setItemOffset(itemId, getItemOffset(itemId) + deltaSeconds, true);
  }

  function setExplicitOff(itemId, isOff) {
    if (!itemId) return;
    if (isOff) prefs.explicitOff[itemId] = 1;
    else delete prefs.explicitOff[itemId];
    savePrefs();
  }

  function isExplicitOff(itemId) {
    return Boolean(itemId && prefs.explicitOff[itemId]);
  }

  // --- Encoding Auto-Detection (UTF-8 / UTF-16 / Turkish Windows-1254 / ISO-8859-9) ---

  function scoreTurkishText(text) {
    const sample = text.slice(0, 16000);
    let score = 0;
    for (let i = 0; i < sample.length; i++) {
      const ch = sample[i];
      if ('ğüşiöçĞÜŞİÖÇı'.includes(ch)) score += 4;
      else if (ch === '\uFFFD') score -= 25;
      else {
        const code = ch.charCodeAt(0);
        if ((code >= 0x80 && code <= 0x9F) || code === 0x00) score -= 8;
      }
    }
    return score;
  }

  function decodeSubtitleBytes(input) {
    const bytes = input instanceof Uint8Array ? input : new Uint8Array(input || 0);
    if (!bytes.length) return { text: '', encoding: 'utf-8' };
    if (typeof TextDecoder === 'undefined') {
      let s = '';
      for (let i = 0; i < bytes.length; i++) s += String.fromCharCode(bytes[i]);
      return { text: s.replace(/^\uFEFF/, ''), encoding: 'latin1' };
    }
    if (bytes.length >= 3 && bytes[0] === 0xEF && bytes[1] === 0xBB && bytes[2] === 0xBF) {
      return { text: new TextDecoder('utf-8').decode(bytes.subarray(3)), encoding: 'utf-8-bom' };
    }
    if (bytes.length >= 2 && bytes[0] === 0xFF && bytes[1] === 0xFE) {
      try { return { text: new TextDecoder('utf-16le').decode(bytes.subarray(2)), encoding: 'utf-16le' }; } catch {}
    }
    if (bytes.length >= 2 && bytes[0] === 0xFE && bytes[1] === 0xFF) {
      try { return { text: new TextDecoder('utf-16be').decode(bytes.subarray(2)), encoding: 'utf-16be' }; } catch {}
    }
    try {
      const utf8 = new TextDecoder('utf-8', { fatal: true }).decode(bytes);
      return { text: utf8.replace(/^\uFEFF/, ''), encoding: 'utf-8' };
    } catch { /* Not valid UTF-8, fall through to Turkish/Latin single-byte encodings */ }

    const candidates = ['windows-1254', 'iso-8859-9', 'windows-1252'];
    let best = null;
    for (const enc of candidates) {
      try {
        const decoded = new TextDecoder(enc).decode(bytes);
        const bonus = enc === 'windows-1254' ? 3 : enc === 'iso-8859-9' ? 1 : 0;
        const score = scoreTurkishText(decoded) + bonus;
        if (!best || score > best.score) best = { text: decoded, encoding: enc, score };
      } catch { /* encoding unavailable */ }
    }
    if (best) return { text: best.text.replace(/^\uFEFF/, ''), encoding: best.encoding };
    return { text: new TextDecoder('utf-8', { fatal: false }).decode(bytes).replace(/^\uFEFF/, ''), encoding: 'utf-8-lossy' };
  }

  // --- Safe Cue Sanitizer & Multi-Format Parser (SRT / WebVTT / ASS / SSA) ---

  function sanitizeCueHtml(rawHtml, fallbackText = '') {
    if (!rawHtml && !fallbackText) return '';
    if (!rawHtml) {
      return escapeHtml(fallbackText).replace(/\n/g, '<br>');
    }
    // Tokenize tags; allow ONLY <i>, </i>, <b>, </b>, <u>, </u>, <br>
    const openStack = [];
    const out = [];
    const tagRe = /<(\/?)\s*([a-zA-Z0-9]+)(?:\s[^>]*)?\s*\/?>/g;
    let lastIndex = 0;
    let match;
    while ((match = tagRe.exec(rawHtml)) !== null) {
      if (match.index > lastIndex) {
        out.push(escapeHtml(rawHtml.slice(lastIndex, match.index)).replace(/\n/g, '<br>'));
      }
      const closing = match[1] === '/';
      const name = match[2].toLowerCase();
      if (name === 'br') {
        if (!closing) out.push('<br>');
      } else if (name === 'i' || name === 'b' || name === 'u') {
        if (!closing) {
          openStack.push(name);
          out.push(`<${name}>`);
        } else {
          const idx = openStack.lastIndexOf(name);
          if (idx !== -1) {
            while (openStack.length > idx) {
              out.push(`</${openStack.pop()}>`);
            }
          }
        }
      }
      lastIndex = tagRe.lastIndex;
    }
    if (lastIndex < rawHtml.length) {
      out.push(escapeHtml(rawHtml.slice(lastIndex)).replace(/\n/g, '<br>'));
    }
    while (openStack.length) {
      out.push(`</${openStack.pop()}>`);
    }
    return out.join('');
  }

  function stripTagsToPlain(htmlOrText) {
    return String(htmlOrText || '')
      .replace(/<br\s*\/?>/gi, '\n')
      .replace(/<[^>]+>/g, '')
      .replace(/&amp;/g, '&')
      .replace(/&lt;/g, '<')
      .replace(/&gt;/g, '>')
      .replace(/&quot;/g, '"')
      .replace(/&#39;/g, "'")
      .replace(/\n{3,}/g, '\n\n')
      .trim();
  }

  function parseTimestamp(raw) {
    const s = String(raw || '').trim();
    // Matches H:MM:SS.mmm, MM:SS.mmm, H:MM:SS,cc (tolerant of 1-3 fractional digits)
    const m = s.match(/^(\d{1,3}):(\d{1,2})(?::(\d{1,2}))?(?:[.,](\d{1,3}))?$/);
    if (!m) return NaN;
    let hours = 0, minutes = 0, seconds = 0;
    if (m[3] !== undefined) {
      hours = Number(m[1]);
      minutes = Number(m[2]);
      seconds = Number(m[3]);
    } else {
      minutes = Number(m[1]);
      seconds = Number(m[2]);
    }
    const fracRaw = m[4] || '0';
    const ms = fracRaw.length === 1 ? Number(fracRaw) * 100
      : fracRaw.length === 2 ? Number(fracRaw) * 10
        : Number(fracRaw);
    if (!Number.isFinite(hours) || !Number.isFinite(minutes) || !Number.isFinite(seconds) || !Number.isFinite(ms)) {
      return NaN;
    }
    return hours * 3600 + minutes * 60 + seconds + ms / 1000;
  }

  function parseAssDialogueText(rawText) {
    let align = 'bottom';
    const anMatch = rawText.match(/\{\\[^}]*\\an([1-9])[^}]*\}|\{\\an([1-9])\}/);
    if (anMatch) {
      const num = Number(anMatch[1] || anMatch[2]);
      if (num >= 7 && num <= 9) align = 'top';
      else if (num >= 4 && num <= 6) align = 'middle';
    }
    // Walk through override blocks {...} and text segments to strip vector drawings (\p1..\p0)
    // and preserve safe <i>, <b>, <u> formatting.
    const parts = rawText.split(/(\{[^}]*\})/);
    let inDrawing = false;
    let italic = false;
    let bold = false;
    let underline = false;
    const htmlPieces = [];
    const plainPieces = [];

    const closeAll = () => {
      if (underline) { htmlPieces.push('</u>'); underline = false; }
      if (bold) { htmlPieces.push('</b>'); bold = false; }
      if (italic) { htmlPieces.push('</i>'); italic = false; }
    };

    for (const part of parts) {
      if (!part) continue;
      if (part.startsWith('{') && part.endsWith('}')) {
        const inner = part.slice(1, -1);
        const pMatches = [...inner.matchAll(/\\p(\d+)/g)];
        if (pMatches.length) {
          inDrawing = Number(pMatches[pMatches.length - 1][1]) > 0;
        }
        if (/\\r(?:[^a-zA-Z]|$)/.test(inner)) {
          closeAll();
        }
        const iMatch = inner.match(/\\i([01])/);
        if (iMatch) {
          const want = iMatch[1] === '1';
          if (want !== italic) {
            htmlPieces.push(want ? '<i>' : '</i>');
            italic = want;
          }
        }
        const bMatch = inner.match(/\\b(\d+)/);
        if (bMatch) {
          const want = Number(bMatch[1]) > 0;
          if (want !== bold) {
            htmlPieces.push(want ? '<b>' : '</b>');
            bold = want;
          }
        }
        const uMatch = inner.match(/\\u([01])/);
        if (uMatch) {
          const want = uMatch[1] === '1';
          if (want !== underline) {
            htmlPieces.push(want ? '<u>' : '</u>');
            underline = want;
          }
        }
        continue;
      }
      if (inDrawing) continue;
      const normalized = part
        .replace(/\\N/g, '\n')
        .replace(/\\n/g, '\n')
        .replace(/\\h/g, '\u00A0');
      plainPieces.push(normalized);
      htmlPieces.push(escapeHtml(normalized).replace(/\n/g, '<br>'));
    }
    closeAll();
    const text = plainPieces.join('').replace(/\n{3,}/g, '\n\n').trim();
    if (!text) return null;
    const html = sanitizeCueHtml(htmlPieces.join('').replace(/^(?:<br>)+|(?:<br>)+$/g, ''), text);
    return { text, html, align };
  }

  function parseAss(normText) {
    const cues = [];
    let inEvents = false;
    let startIdx = 1, endIdx = 2, textIdx = 9;
    const lines = normText.split('\n');
    for (let i = 0; i < lines.length; i++) {
      const line = lines[i].trim();
      if (!line) continue;
      if (line.startsWith('[') && line.endsWith(']')) {
        inEvents = line.toLowerCase() === '[events]';
        continue;
      }
      if (!inEvents) continue;
      const lower = line.toLowerCase();
      if (lower.startsWith('format:')) {
        const cols = line.slice(7).split(',').map(c => c.trim().toLowerCase());
        if (cols.includes('start')) startIdx = cols.indexOf('start');
        if (cols.includes('end')) endIdx = cols.indexOf('end');
        if (cols.includes('text')) textIdx = cols.indexOf('text');
        continue;
      }
      if (!lower.startsWith('dialogue:')) continue;
      const maxIdx = Math.max(startIdx, endIdx, textIdx);
      const rest = line.slice(9).replace(/^\s+/, '');
      const fields = [];
      let cursor = 0;
      for (let f = 0; f < maxIdx; f++) {
        const comma = rest.indexOf(',', cursor);
        if (comma === -1) break;
        fields.push(rest.slice(cursor, comma));
        cursor = comma + 1;
      }
      fields.push(rest.slice(cursor));
      if (fields.length <= maxIdx) continue;
      const start = parseTimestamp(fields[startIdx]);
      const end = parseTimestamp(fields[endIdx]);
      if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) continue;
      const parsed = parseAssDialogueText(fields[textIdx]);
      if (!parsed) continue;
      cues.push({
        id: `ass_${cues.length}_${start.toFixed(3)}_${end.toFixed(3)}`,
        start,
        end,
        text: parsed.text,
        html: parsed.html,
        align: parsed.align,
      });
    }
    return cues;
  }

  function parseVttOrSrt(normText, isVtt) {
    const cues = [];
    const blocks = normText.split(/\n{2,}/);
    for (const rawBlock of blocks) {
      const lines = rawBlock.split('\n').map(l => l.replace(/\r$/, '')).filter(l => l.length > 0);
      if (!lines.length) continue;
      const first = lines[0].trim();
      if (isVtt && (/^WEBVTT\b/i.test(first) || /^NOTE\b/i.test(first) || /^STYLE\b/i.test(first) || /^REGION\b/i.test(first) || /^X-TIMESTAMP-MAP=/i.test(first))) {
        continue;
      }
      let timeLineIdx = -1;
      for (let i = 0; i < Math.min(lines.length, 3); i++) {
        if (lines[i].includes('-->')) {
          timeLineIdx = i;
          break;
        }
      }
      if (timeLineIdx === -1) continue;
      const timeLine = lines[timeLineIdx];
      const arrowIdx = timeLine.indexOf('-->');
      const startStr = timeLine.slice(0, arrowIdx).trim();
      const afterArrow = timeLine.slice(arrowIdx + 3).trim();
      const afterParts = afterArrow.split(/\s+/);
      const endStr = afterParts[0] || '';
      const settingsStr = afterParts.slice(1).join(' ');
      const start = parseTimestamp(startStr);
      const end = parseTimestamp(endStr);
      if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) continue;

      let align = 'bottom';
      const lineSetting = settingsStr.match(/\bline:(-?\d+(?:\.\d+)?)(%?)/i);
      if (lineSetting) {
        const val = Number(lineSetting[1]);
        const isPct = lineSetting[2] === '%';
        if ((isPct && val >= 0 && val <= 28) || (!isPct && val >= 0 && val <= 3)) {
          align = 'top';
        }
      }

      const payloadRaw = lines.slice(timeLineIdx + 1).join('\n').trim();
      if (!payloadRaw) continue;
      if (/\{\\[^}]*\\an[789][^}]*\}/.test(payloadRaw)) align = 'top';
      // Strip VTT inline timestamps <00:01.000> and ASS override blocks {...}
      const cleaned = payloadRaw
        .replace(/<\d{1,2}:\d{2}(?::\d{2})?[.,]\d{1,3}>/g, '')
        .replace(/\{\\[^}]*\}/g, '')
        .replace(/\\N/g, '\n')
        .replace(/\\n/g, '\n')
        .trim();
      if (!cleaned) continue;
      const html = sanitizeCueHtml(cleaned, cleaned);
      const text = stripTagsToPlain(html);
      if (!text) continue;
      cues.push({
        id: `cue_${cues.length}_${start.toFixed(3)}_${end.toFixed(3)}`,
        start,
        end,
        text,
        html,
        align,
      });
    }
    return cues;
  }

  function parseSubtitleText(rawText, fmtHint = '') {
    const norm = String(rawText || '').replace(/^\uFEFF/, '').replace(/\r\n/g, '\n').replace(/\r/g, '\n').trim();
    if (!norm) return [];
    const hint = String(fmtHint || '').toLowerCase();
    let cues;
    if (hint.endsWith('.ass') || hint.endsWith('.ssa') || hint === 'ass' || hint === 'ssa' ||
        /^\[Script Info\]/im.test(norm) || /^Dialogue:\s*\d+,/im.test(norm)) {
      cues = parseAss(norm);
    } else if (hint.endsWith('.vtt') || hint === 'vtt' || hint === 'webvtt' || /^WEBVTT\b/i.test(norm)) {
      cues = parseVttOrSrt(norm, true);
    } else {
      cues = parseVttOrSrt(norm, false);
    }
    cues.sort((a, b) => (a.start - b.start) || (a.end - b.end));
    return cues;
  }

  // --- Cue Cache & Merging ---

  function ensureItemCache(itemId) {
    if (!itemId) return null;
    if (!itemCaches.has(itemId)) {
      if (itemCaches.size >= 16) {
        const oldest = itemCaches.keys().next().value;
        itemCaches.delete(oldest);
      }
      itemCaches.set(itemId, new Map());
    }
    return itemCaches.get(itemId);
  }

  function getEntry(itemId, trackId, create = true) {
    const map = ensureItemCache(itemId);
    if (!map || !trackId) return null;
    if (!map.has(trackId) && create) {
      map.set(trackId, {
        trackId,
        cues: [],
        cueIds: new Set(),
        cueById: new Map(),
        maxDuration: 0,
        version: 0,
        totalCount: 0,
        complete: false,
        status: 'idle', // idle | loading | streaming | ready | empty | bitmap | error | mirrored
        encoding: '',
        error: '',
        coveredRanges: [],
      });
    }
    return map.get(trackId) || null;
  }

  function isSafeBitmapUrl(url) {
    if (typeof url !== 'string') return false;
    const trimmed = url.trim();
    return /^\/api\/subtitles\//.test(trimmed) || /^blob:/.test(trimmed) || /^data:image\/(?:png|webp|jpeg);base64,/i.test(trimmed);
  }

  function normalizeCue(raw, fallbackIdx = 0) {
    if (!raw) return null;
    const start = Number(raw.start);
    const end = Number(raw.end);
    if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) return null;
    if (raw.bitmap === true) {
      const imageUrl = typeof raw.imageUrl === 'string' ? raw.imageUrl.trim() : '';
      if (!isSafeBitmapUrl(imageUrl)) return null;
      const id = raw.id ? String(raw.id) : `pgs_${start.toFixed(3)}_${end.toFixed(3)}_${fallbackIdx}`;
      return {
        id,
        start,
        end,
        bitmap: true,
        imageUrl,
        x: Math.max(0, Number(raw.x) || 0),
        y: Math.max(0, Number(raw.y) || 0),
        width: Math.max(0, Number(raw.width) || 0),
        height: Math.max(0, Number(raw.height) || 0),
        screenWidth: Math.max(0, Number(raw.screenWidth) || 0),
        screenHeight: Math.max(0, Number(raw.screenHeight) || 0),
        text: '',
        html: '',
        align: 'bitmap',
      };
    }
    const rawHtml = typeof raw.html === 'string' && raw.html.trim() ? raw.html : '';
    const text = typeof raw.text === 'string' && raw.text.trim() ? raw.text.trim() : stripTagsToPlain(rawHtml);
    if (!text) return null;
    const html = sanitizeCueHtml(rawHtml || escapeHtml(text).replace(/\n/g, '<br>'), text);
    const align = raw.align === 'top' ? 'top' : raw.align === 'middle' ? 'middle' : 'bottom';
    const id = raw.id ? String(raw.id) : `${start.toFixed(3)}|${end.toFixed(3)}|${text.slice(0, 64)}|${fallbackIdx}`;
    return { id, start, end, bitmap: false, text, html, align };
  }

  function mergeCues(entry, incoming) {
    if (!entry || !Array.isArray(incoming) || !incoming.length) return 0;
    if (!entry.cueById) entry.cueById = new Map();
    let changed = 0;
    let added = 0;
    for (let i = 0; i < incoming.length; i++) {
      const cue = normalizeCue(incoming[i], entry.cues.length + i);
      if (!cue) continue;
      // Handle live PGS cue end-time updates (e.g. when clear-screen PCS arrives)
      const existing = entry.cueById.get(cue.id);
      if (existing) {
        if (existing.end !== cue.end || existing.imageUrl !== cue.imageUrl || existing.text !== cue.text ||
            existing.x !== cue.x || existing.y !== cue.y || existing.width !== cue.width || existing.height !== cue.height) {
          existing.end = cue.end;
          if (cue.bitmap) {
            existing.imageUrl = cue.imageUrl;
            existing.x = cue.x;
            existing.y = cue.y;
            existing.width = cue.width;
            existing.height = cue.height;
            existing.screenWidth = cue.screenWidth;
            existing.screenHeight = cue.screenHeight;
          } else {
            existing.text = cue.text;
            existing.html = cue.html;
            existing.align = cue.align;
          }
          const dur = existing.end - existing.start;
          if (dur > entry.maxDuration) entry.maxDuration = dur;
          changed++;
        }
        continue;
      }
      const dedupeKey = cue.bitmap
        ? `bmp|${cue.start.toFixed(3)}|${cue.imageUrl}`
        : `${cue.start.toFixed(3)}|${cue.end.toFixed(3)}|${cue.text}`;
      if (entry.cueIds.has(cue.id) || entry.cueIds.has(dedupeKey)) continue;
      entry.cueIds.add(cue.id);
      entry.cueIds.add(dedupeKey);
      entry.cueById.set(cue.id, cue);
      entry.cues.push(cue);
      const dur = cue.end - cue.start;
      if (dur > entry.maxDuration) entry.maxDuration = dur;
      added++;
      changed++;
    }
    if (added > 0) {
      entry.cues.sort((a, b) => (a.start - b.start) || (a.end - b.end));
      entry.totalCount = Math.max(entry.totalCount, entry.cues.length);
    }
    return changed;
  }

  function findActiveCues(entry, timeSec) {
    if (!entry || !entry.cues.length || !Number.isFinite(timeSec)) return [];
    const cues = entry.cues;
    // Binary search for rightmost cue with start <= timeSec
    let lo = 0, hi = cues.length - 1, right = -1;
    while (lo <= hi) {
      const mid = (lo + hi) >>> 1;
      if (cues[mid].start <= timeSec) {
        right = mid;
        lo = mid + 1;
      } else {
        hi = mid - 1;
      }
    }
    if (right === -1) return [];
    const floorStart = timeSec - Math.max(entry.maxDuration || 20, 30) - 0.5;
    const active = [];
    for (let i = right; i >= 0; i--) {
      const cue = cues[i];
      if (cue.start < floorStart) break;
      if (cue.start <= timeSec && timeSec < cue.end) {
        active.push(cue);
      }
    }
    active.reverse();
    return active;
  }

  // --- Track List & Language Matching ---

  function allSubtitleTracks(player) {
    if (!player) return [];
    const out = [];
    const seenIds = new Set();
    const pushTrack = (track) => {
      if (!track || !track.id || seenIds.has(track.id)) return;
      seenIds.add(track.id);
      out.push(track);
    };

    // 1. User-uploaded local/external tracks for this item
    for (const t of localUploadedTracks.get(player.id) || []) {
      pushTrack({ ...t, source: t.source || 'external', kind: 'text', supported: true, bitmap: false });
    }

    // 2. Server-provided external / sidecar tracks
    for (const sub of player.externalSubtitles || []) {
      if (!sub || !sub.id) continue;
      pushTrack({
        ...sub,
        source: sub.source || (sub.id.startsWith('external:') ? 'external' : 'sidecar'),
        kind: 'text',
        supported: true,
        bitmap: false,
      });
    }

    // 3. Embedded probed tracks from backend
    for (const sub of player.tracks?.subtitles || []) {
      if (!sub || !sub.id) continue;
      const bitmap = Boolean(sub.bitmap || sub.kind === 'bitmap');
      const codec = String(sub.codec || '').trim().toLowerCase();
      const isPgs = codec === 'hdmv_pgs_subtitle' || codec === 'pgssub' || codec === 'pgs';
      const overlaySupported = sub.overlaySupported === true || (bitmap && isPgs && sub.overlaySupported !== false);
      const burnInRequired = bitmap
        ? (sub.burnInRequired === true && !overlaySupported) || (!overlaySupported && sub.burnInRequired !== false)
        : false;
      const supported = sub.supported !== false && sub.kind !== 'unsupported';
      pushTrack({
        ...sub,
        source: sub.source || 'embedded',
        kind: sub.kind || (bitmap ? 'bitmap' : (supported ? 'text' : 'unsupported')),
        bitmap,
        overlaySupported,
        burnInRequired,
        supported,
      });
    }

    // 4. Direct-mode in-band HLS or native TextTracks ONLY when no backend embedded tracks exist
    if (player.mode === 'direct' && !(player.tracks?.subtitles?.length)) {
      const hls = typeof state !== 'undefined' ? state.hls : null;
      if (hls?.subtitleTracks?.length) {
        Array.from(hls.subtitleTracks).forEach((track, i) => {
          pushTrack({
            ...track,
            id: `hls:${i}`,
            index: i,
            language: normalizeLang(track.lang || track.language || 'und', track.name || ''),
            title: track.name || track.label || '',
            source: 'hls',
            kind: 'text',
            supported: true,
            bitmap: false,
          });
        });
      } else {
        const video = qs('#video');
        const native = video?.textTracks;
        if (native?.length) {
          Array.from(native).forEach((track, i) => {
            if (!['subtitles', 'captions', ''].includes(track.kind)) return;
            pushTrack({
              id: `native:${i}`,
              index: i,
              language: normalizeLang(track.language || 'und', track.label || ''),
              title: track.label || '',
              source: 'native',
              kind: 'text',
              supported: true,
              bitmap: false,
            });
          });
        }
      }
    }

    return out;
  }

  function findTrackMeta(player, trackId) {
    if (!player || !trackId || trackId === 'off') return null;
    return allSubtitleTracks(player).find(t => t.id === trackId) || null;
  }

  function pickPreferredTrack(player) {
    if (!player || player.item?.kind === 'live') return null;
    const prefLang = normalizeLang(prefs.preferredLang || 'tur');
    const candidates = allSubtitleTracks(player).filter(t => t.supported !== false && !requiresBurnInRestart(t));
    if (!candidates.length) return null;

    const matchesPref = candidates.filter(t => normalizeLang(t.language || t.lang || 'und', t.title || t.name || '') === prefLang);
    if (!matchesPref.length) return null;

    // Priority: 1) uploaded/sidecar, 2) non-forced default text, 3) non-forced text, 4) text, 5) PGS overlay
    const textMatches = matchesPref.filter(t => !t.bitmap);
    const pool = textMatches.length ? textMatches : matchesPref;
    const externalMatch = pool.find(t => t.source === 'external' || t.source === 'sidecar');
    if (externalMatch) return externalMatch;
    const nonForcedDefault = pool.find(t => !t.forced && t.default);
    if (nonForcedDefault) return nonForcedDefault;
    const nonForced = pool.find(t => !t.forced);
    if (nonForced) return nonForced;
    return pool[0];
  }

  function isOverlayBitmapTrack(meta) {
    if (!meta || !meta.bitmap) return false;
    if (meta.overlaySupported === true) return true;
    if (meta.burnInRequired === true) return false;
    const codec = String(meta.codec || '').trim().toLowerCase();
    return codec === 'hdmv_pgs_subtitle' || codec === 'pgssub' || codec === 'pgs';
  }

  function requiresBurnInRestart(meta) {
    if (!meta) return false;
    if (meta.burnInRequired === true && !isOverlayBitmapTrack(meta)) return true;
    return Boolean(meta.bitmap && !isOverlayBitmapTrack(meta));
  }

  function isDecoupledTrack(player, trackId) {
    if (!trackId || trackId === 'off') return true;
    if (trackId.startsWith('local-sub:') || trackId.startsWith('sidecar:') || trackId.startsWith('external:') ||
        trackId.startsWith('hls:') || trackId.startsWith('native:')) {
      return true;
    }
    const meta = findTrackMeta(player, trackId);
    if (requiresBurnInRestart(meta)) return false;
    return Boolean(player?.subtitleCapabilities?.decoupled);
  }

  function hasActiveOverlayTrack() {
    const primaryOk = Boolean(activeTrackId && activeTrackId !== 'off' && !requiresBurnInRestart(activeTrackMeta));
    const secondaryOk = Boolean(activeSecondaryTrackId && activeSecondaryTrackId !== 'off' && !requiresBurnInRestart(activeSecondaryTrackMeta));
    return primaryOk || secondaryOk;
  }

  // --- Native TextTrack Suppression (Prevent Double Subtitles & WebKit Resets) ---

  function suppressNativeTextTracks(allowHiddenNativeIndex = -1) {
    const video = qs('#video');
    if (!video || !video.textTracks) return;
    const list = Array.from(video.textTracks);
    for (let i = 0; i < list.length; i++) {
      const tr = list[i];
      if (!['subtitles', 'captions', ''].includes(tr.kind)) continue;
      const desired = i === allowHiddenNativeIndex ? 'hidden' : 'disabled';
      if (tr.mode !== desired) {
        try { tr.mode = desired; } catch { /* ignore read-only mock */ }
      }
    }
  }

  // --- Backend Cue Polling & Fetching (Primary + Secondary Dual Slots) ---

  function getSlotTrackId(slotName) {
    return slotName === 'secondary' ? activeSecondaryTrackId : activeTrackId;
  }

  function stopSlotPolling(slotName) {
    const slot = pollSlots[slotName];
    if (!slot) return;
    if (slot.timer !== null) {
      clearTimeout(slot.timer);
      slot.timer = null;
    }
    if (slot.abort) {
      try { slot.abort.abort(); } catch {}
      slot.abort = null;
    }
  }

  function stopPolling(slotName = 'all') {
    if (slotName === 'all') {
      stopSlotPolling('primary');
      stopSlotPolling('secondary');
    } else {
      stopSlotPolling(slotName);
    }
  }

  function scheduleSlotPoll(slotName, delayMs) {
    const slot = pollSlots[slotName];
    if (!slot) return;
    if (slot.timer !== null) clearTimeout(slot.timer);
    const tid = getSlotTrackId(slotName);
    if (!activePlayer || !tid || tid === 'off') return;
    slot.timer = setTimeout(() => {
      slot.timer = null;
      pollSlotBackendCues(slotName, false);
    }, delayMs);
  }

  async function fetchVttFallback(slotName, player, trackId, meta, entry) {
    if (meta?.bitmap) return false;
    const url = meta?.url || (
      player.id && !player.localFile
        ? `/api/subtitles/${encodeURIComponent(player.id)}/track/${encodeURIComponent(trackId)}.vtt`
        : ''
    );
    if (!url || typeof fetch !== 'function') return false;
    const slot = pollSlots[slotName];
    try {
      const res = await fetch(url, slot?.abort ? { signal: slot.abort.signal } : undefined);
      if (!res.ok) return false;
      const buf = await res.arrayBuffer();
      const { text, encoding } = decodeSubtitleBytes(new Uint8Array(buf));
      const cues = parseSubtitleText(text, meta?.title || 'vtt');
      mergeCues(entry, cues);
      entry.encoding = encoding;
      entry.complete = true;
      entry.status = entry.cues.length ? 'ready' : 'empty';
      entry.error = '';
      updateStatusUi();
      renderFrame(true);
      return true;
    } catch {
      return false;
    }
  }

  async function pollSlotBackendCues(slotName = 'primary', immediate = false) {
    const slot = pollSlots[slotName];
    const player = activePlayer;
    const itemId = activeItemId;
    const trackId = getSlotTrackId(slotName);
    if (!slot || !player || !itemId || !trackId || trackId === 'off') return;
    if (trackId.startsWith('local-sub:') || trackId.startsWith('hls:') || trackId.startsWith('native:')) return;
    const meta = findTrackMeta(player, trackId);
    if (requiresBurnInRestart(meta)) {
      const entry = getEntry(itemId, trackId);
      if (entry) {
        entry.status = 'bitmap';
        entry.complete = true;
      }
      updateStatusUi();
      return;
    }

    const entry = getEntry(itemId, trackId);
    if (!entry) return;
    if (entry.complete && entry.cues.length > 0 && !immediate) {
      updateStatusUi();
      return;
    }

    if (slot.abort) {
      try { slot.abort.abort(); } catch {}
    }
    slot.abort = typeof AbortController !== 'undefined' ? new AbortController() : null;
    if (entry.status === 'idle' || entry.status === 'error') {
      entry.status = 'loading';
      entry.error = '';
      updateStatusUi();
    }

    const params = new URLSearchParams({
      track: trackId,
      since: String(entry.version || 0),
    });
    if (player.sessionId) params.set('sessionId', player.sessionId);
    const url = `/api/subtitles/${encodeURIComponent(itemId)}/cues?${params.toString()}`;

    try {
      if (typeof fetch !== 'function') return;
      const res = await fetch(url, slot.abort ? { signal: slot.abort.signal } : undefined);
      if (activeItemId !== itemId || getSlotTrackId(slotName) !== trackId) return;
      if (res.status === 404 || res.status === 405) {
        const ok = await fetchVttFallback(slotName, player, trackId, meta, entry);
        if (!ok && activeItemId === itemId && getSlotTrackId(slotName) === trackId) {
          entry.status = 'error';
          entry.error = 'Altyazı verisi alınamadı.';
          updateStatusUi();
        }
        return;
      }
      if (!res.ok) {
        let msg = `Altyazı yüklenemedi (${res.status})`;
        try {
          const errData = await res.json();
          if (errData?.error) msg = errData.error;
        } catch {}
        throw new Error(msg);
      }
      const data = await res.json();
      if (activeItemId !== itemId || getSlotTrackId(slotName) !== trackId) return;

      slot.retries = 0;
      if (Array.isArray(data.cues) && data.cues.length) {
        mergeCues(entry, data.cues);
      }
      if (Number.isFinite(Number(data.version))) {
        entry.version = Math.max(entry.version, Number(data.version));
      }
      if (Number.isFinite(Number(data.totalCount))) {
        entry.totalCount = Math.max(entry.totalCount, Number(data.totalCount), entry.cues.length);
      }
      if (Array.isArray(data.coveredRanges)) entry.coveredRanges = data.coveredRanges;
      if (data.encoding) entry.encoding = data.encoding;
      entry.complete = Boolean(data.complete);
      entry.error = '';

      if (data.status === 'bitmap' && !isOverlayBitmapTrack(meta)) {
        entry.status = 'bitmap';
        entry.complete = true;
      } else if (data.status === 'error') {
        entry.status = 'error';
        entry.error = data.error || 'Altyazı okunamadı.';
      } else if (entry.complete) {
        entry.status = entry.cues.length ? 'ready' : 'empty';
      } else {
        entry.status = entry.cues.length ? 'streaming' : 'loading';
      }

      updateStatusUi();
      renderFrame(true);

      if (!entry.complete && entry.status !== 'error' && entry.status !== 'bitmap') {
        const video = qs('#video');
        const nowMedia = currentMediaTime(player, video);
        const hasAhead = entry.cues.some(c => c.end > nowMedia + 5);
        slot.intervalMs = hasAhead ? Math.min(2000, Math.round(slot.intervalMs * 1.35)) : 450;
        scheduleSlotPoll(slotName, slot.intervalMs);
      }
    } catch (error) {
      if (error?.name === 'AbortError') return;
      if (activeItemId !== itemId || getSlotTrackId(slotName) !== trackId) return;
      slot.retries++;
      if (slot.retries <= 3) {
        scheduleSlotPoll(slotName, 450 * slot.retries);
      } else {
        entry.status = 'error';
        entry.error = error?.message || 'Altyazı bağlantısı kesildi.';
        updateStatusUi();
      }
    }
  }

  function pollBackendCues(immediate = false) {
    return pollSlotBackendCues('primary', immediate);
  }

  // --- Frame-Locked Timeline Calculation & Overlay Render Loop ---

  function currentMediaTime(player, video, frameMediaTime = null) {
    if (!player || !video) return 0;
    const raw = Number.isFinite(frameMediaTime) ? frameMediaTime : Number(video.currentTime);
    const vTime = Number.isFinite(raw) && raw >= 0 ? raw : 0;
    if (player.mode === 'direct') return vTime;
    const base = Number.isFinite(player.actualOffset) ? player.actualOffset : (Number(player.offset) || 0);
    return base + vTime;
  }

  function computeVideoDisplayRect(stage, video) {
    const rect = stage?.getBoundingClientRect ? stage.getBoundingClientRect() : null;
    const sw = rect?.width || lastStageWidth || (typeof window !== 'undefined' ? window.innerWidth : 1280) || 1280;
    const sh = rect?.height || lastStageHeight || (typeof window !== 'undefined' ? window.innerHeight : 720) || 720;
    const vw = Number(video?.videoWidth) || 0;
    const vh = Number(video?.videoHeight) || 0;
    if (!vw || !vh || !sw || !sh) {
      return { left: 0, top: 0, width: sw, height: sh };
    }
    const isCover = Boolean(video?.classList?.contains?.('video-cover'));
    const videoAspect = vw / vh;
    const stageAspect = sw / sh;
    let rw, rh;
    if (isCover ? videoAspect < stageAspect : videoAspect > stageAspect) {
      rw = sw;
      rh = sw / videoAspect;
    } else {
      rh = sh;
      rw = sh * videoAspect;
    }
    return {
      left: (sw - rw) / 2,
      top: (sh - rh) / 2,
      width: rw,
      height: rh,
    };
  }

  function preloadUpcomingBitmaps(entry, lookupTime) {
    if (!entry || !entry.cues.length || typeof Image !== 'function') return;
    let preloaded = 0;
    for (let i = 0; i < entry.cues.length && preloaded < 2; i++) {
      const c = entry.cues[i];
      if (!c.bitmap || !c.imageUrl || c.start <= lookupTime) continue;
      if (c.start > lookupTime + 15) break;
      if (!preloadedBitmaps.has(c.imageUrl)) {
        if (preloadedBitmaps.size >= 120) {
          const oldest = preloadedBitmaps.values().next().value;
          preloadedBitmaps.delete(oldest);
        }
        preloadedBitmaps.add(c.imageUrl);
        try {
          const img = new Image();
          img.decoding = 'async';
          img.src = c.imageUrl;
        } catch {}
      }
      preloaded++;
    }
  }

  function getMirroredNativeCues(trackIndex) {
    const video = qs('#video');
    const tr = video?.textTracks?.[trackIndex];
    if (!tr || !tr.activeCues?.length) return [];
    return Array.from(tr.activeCues, (c, i) => {
      const text = String(c.text || '').trim();
      if (!text) return null;
      return {
        id: `native_${trackIndex}_${i}_${Number(c.startTime || 0).toFixed(2)}_${text.slice(0, 32)}`,
        start: Number(c.startTime) || 0,
        end: Number(c.endTime) || 0,
        bitmap: false,
        text,
        html: sanitizeCueHtml(text, text),
        align: typeof c.line === 'number' && c.line >= 0 && c.line <= 3 ? 'top' : 'bottom',
      };
    }).filter(Boolean);
  }

  function activeNativeIndex() {
    if (activeTrackId && activeTrackId.startsWith('native:')) return Number(activeTrackId.split(':')[1]);
    if (activeSecondaryTrackId && activeSecondaryTrackId.startsWith('native:')) return Number(activeSecondaryTrackId.split(':')[1]);
    return -1;
  }

  function collectTrackCues(trackId, trackMeta, lookupTime) {
    if (!trackId || trackId === 'off' || requiresBurnInRestart(trackMeta)) return [];
    if (trackId.startsWith('native:')) {
      return getMirroredNativeCues(Number(trackId.split(':')[1]));
    }
    const entry = getEntry(activeItemId, trackId, false);
    if (!entry || !entry.cues.length) return [];
    const active = findActiveCues(entry, lookupTime);
    if (trackMeta?.bitmap || active.some(c => c.bitmap)) {
      preloadUpcomingBitmaps(entry, lookupTime);
    }
    return active;
  }

  function clearOverlayNodes(overlay, topRegion, middleRegion, bottomRegion, bitmapLayer) {
    overlay.hidden = true;
    topRegion.innerHTML = '';
    if (middleRegion) middleRegion.innerHTML = '';
    bottomRegion.innerHTML = '';
    if (bitmapLayer) {
      bitmapLayer.innerHTML = '';
      bitmapLayer.hidden = true;
    }
    lastRenderKey = '';
    lastOverlayVisible = false;
  }

  function renderFrame(force = false, frameMediaTime = null) {
    const overlay = el('subtitleOverlay');
    const topRegion = el('subtitleTopRegion');
    const middleRegion = el('subtitleMiddleRegion');
    const bottomRegion = el('subtitleBottomRegion');
    const bitmapLayer = el('subtitleBitmapLayer');
    if (!overlay || !topRegion || !bottomRegion) return;

    const player = activePlayer;
    const video = qs('#video');
    const isVisible = Boolean(player && video && !isSeeking && hasActiveOverlayTrack());

    if (!isVisible) {
      if (lastOverlayVisible || force) {
        clearOverlayNodes(overlay, topRegion, middleRegion, bottomRegion, bitmapLayer);
      }
      return;
    }

    suppressNativeTextTracks(activeNativeIndex());

    const delay = getItemOffset(activeItemId);
    // Positive delay = cues show later -> look up (frameLockedMediaTime - delay)
    const lookupTime = currentMediaTime(player, video, frameMediaTime) - delay;

    const primaryCues = collectTrackCues(activeTrackId, activeTrackMeta, lookupTime);
    const secondaryCues = (activeSecondaryTrackId && activeSecondaryTrackId !== 'off' && activeSecondaryTrackId !== activeTrackId)
      ? collectTrackCues(activeSecondaryTrackId, activeSecondaryTrackMeta, lookupTime)
      : [];

    if (!primaryCues.length && !secondaryCues.length) {
      if (lastRenderKey !== '' || !lastOverlayVisible || force) {
        clearOverlayNodes(overlay, topRegion, middleRegion, bottomRegion, bitmapLayer);
      }
      return;
    }

    const topCues = [];
    const middleCues = [];
    const bottomCues = [];
    const bitmapCues = [];

    for (const c of secondaryCues) {
      if (c.bitmap) bitmapCues.push({ ...c, role: 'secondary' });
      else topCues.push({ ...c, role: 'secondary' });
    }
    const hasSecondaryTop = topCues.length > 0;
    for (const c of primaryCues) {
      if (c.bitmap) {
        bitmapCues.push({ ...c, role: 'primary' });
      } else if (c.align === 'top' && !hasSecondaryTop) {
        topCues.push({ ...c, role: 'primary' });
      } else if (c.align === 'middle' && middleRegion) {
        middleCues.push({ ...c, role: 'primary' });
      } else {
        bottomCues.push({ ...c, role: 'primary' });
      }
    }

    let videoRect = null;
    let rectKey = '';
    if (bitmapCues.length) {
      videoRect = computeVideoDisplayRect(qs('.video-stage'), video);
      rectKey = `${Math.round(videoRect.left)},${Math.round(videoRect.top)},${Math.round(videoRect.width)},${Math.round(videoRect.height)}`;
    }

    const renderKey = [
      topCues.map(c => `${c.role}:${c.id}`).join('\u0001'),
      middleCues.map(c => c.id).join('\u0001'),
      bottomCues.map(c => c.id).join('\u0001'),
      bitmapCues.map(c => `${c.id}@${c.imageUrl}:${c.x},${c.y},${c.width},${c.height}`).join('\u0001'),
      rectKey,
    ].join('\u0002');
    if (!force && renderKey === lastRenderKey && lastOverlayVisible) return;

    lastRenderKey = renderKey;
    lastOverlayVisible = true;
    overlay.hidden = false;

    const renderCueList = (list) => list.map(cue => (
      `<div class="subtitle-cue${cue.role === 'secondary' ? ' subtitle-cue-secondary' : ''}"><span class="subtitle-cue-text">${cue.html}</span></div>`
    )).join('');

    topRegion.innerHTML = renderCueList(topCues);
    if (middleRegion) middleRegion.innerHTML = renderCueList(middleCues);
    bottomRegion.innerHTML = renderCueList(bottomCues);

    if (bitmapLayer) {
      if (bitmapCues.length && videoRect) {
        bitmapLayer.hidden = false;
        if (bitmapLayer.style) {
          bitmapLayer.style.left = `${videoRect.left.toFixed(1)}px`;
          bitmapLayer.style.top = `${videoRect.top.toFixed(1)}px`;
          bitmapLayer.style.width = `${videoRect.width.toFixed(1)}px`;
          bitmapLayer.style.height = `${videoRect.height.toFixed(1)}px`;
        }
        const fallbackW = Number(video.videoWidth) || 1920;
        const fallbackH = Number(video.videoHeight) || 1080;
        bitmapLayer.innerHTML = bitmapCues.map(cue => {
          const sw = cue.screenWidth > 0 ? cue.screenWidth : fallbackW;
          const sh = cue.screenHeight > 0 ? cue.screenHeight : fallbackH;
          if (cue.width > 0 && cue.height > 0 && sw > 0 && sh > 0) {
            const leftPct = clamp((cue.x / sw) * 100, 0, 100);
            const topPct = clamp((cue.y / sh) * 100, 0, 100);
            const widthPct = clamp((cue.width / sw) * 100, 0.5, 100);
            const heightPct = clamp((cue.height / sh) * 100, 0.5, 100);
            return `<img class="subtitle-bitmap-cue" src="${escapeHtml(cue.imageUrl)}" alt="" decoding="async" style="left:${leftPct.toFixed(3)}%;top:${topPct.toFixed(3)}%;width:${widthPct.toFixed(3)}%;height:${heightPct.toFixed(3)}%;">`;
          }
          return `<img class="subtitle-bitmap-cue subtitle-bitmap-fallback" src="${escapeHtml(cue.imageUrl)}" alt="" decoding="async">`;
        }).join('');
      } else {
        bitmapLayer.innerHTML = '';
        bitmapLayer.hidden = true;
      }
    }
  }

  function stopLoop() {
    if (vfcId && vfcVideo && typeof vfcVideo.cancelVideoFrameCallback === 'function') {
      try { vfcVideo.cancelVideoFrameCallback(vfcId); } catch {}
    }
    vfcId = 0;
    vfcVideo = null;
    if (rafId && typeof cancelAnimationFrame === 'function') {
      cancelAnimationFrame(rafId);
    }
    rafId = 0;
  }

  function scheduleNextTick(video) {
    if (!video || video.paused || video.ended || !activePlayer || !hasActiveOverlayTrack()) return;
    if (typeof video.requestVideoFrameCallback === 'function') {
      if (vfcId) return;
      vfcVideo = video;
      vfcId = video.requestVideoFrameCallback((_now, metadata) => {
        vfcId = 0;
        vfcVideo = null;
        if (!activePlayer || !hasActiveOverlayTrack()) {
          renderFrame(true);
          return;
        }
        const mTime = metadata && Number.isFinite(Number(metadata.mediaTime)) ? Number(metadata.mediaTime) : null;
        renderFrame(false, mTime);
        scheduleNextTick(video);
      });
      return;
    }
    if (rafId || typeof requestAnimationFrame !== 'function') return;
    rafId = requestAnimationFrame(() => {
      rafId = 0;
      if (!activePlayer || !hasActiveOverlayTrack()) {
        renderFrame(true);
        return;
      }
      renderFrame(false, null);
      scheduleNextTick(video);
    });
  }

  function ensureLoop() {
    renderFrame(true);
    const video = qs('#video');
    if (!video || video.paused || video.ended) return;
    if (!activePlayer || !hasActiveOverlayTrack()) return;
    scheduleNextTick(video);
  }

  // --- Responsive Scaling & Appearance ---

  function measureStage() {
    const stage = qs('.video-stage');
    const overlay = el('subtitleOverlay');
    if (!stage || !overlay || !overlay.style?.setProperty) return;
    const rect = stage.getBoundingClientRect ? stage.getBoundingClientRect() : { width: 0, height: 0 };
    const w = rect.width || (typeof window !== 'undefined' ? window.innerWidth : 1280) || 1280;
    const h = rect.height || (typeof window !== 'undefined' ? window.innerHeight : 720) || 720;
    if (Math.abs(w - lastStageWidth) < 2 && Math.abs(h - lastStageHeight) < 2) return;
    lastStageWidth = w;
    lastStageHeight = h;
    // Cinema proportional font size: ~28px at 600p window, ~44px at 4K/Retina fullscreen
    const basePx = clamp(Math.min(h * 0.048, w * 0.032), 16, 46);
    overlay.style.setProperty('--sub-base-size', `${basePx.toFixed(1)}px`);
  }

  function applyAppearance() {
    const surface = el('playerSurface');
    const overlay = el('subtitleOverlay');
    const preview = el('subtitleStylePreview');
    const scaleStr = String(prefs.scale);
    if (surface?.style?.setProperty) {
      surface.style.setProperty('--cue-scale', scaleStr);
    }
    for (const node of [overlay, preview]) {
      if (!node) continue;
      if (node.dataset) {
        node.dataset.color = prefs.color;
        node.dataset.bg = prefs.bgStyle;
        node.dataset.pos = prefs.position;
      }
      if (node.style?.setProperty) {
        node.style.setProperty('--sub-scale', scaleStr);
        node.style.setProperty('--sub-bg-opacity', String(prefs.bgOpacity));
      }
    }
    measureStage();
  }

  function syncControlsUi() {
    const setVal = (id, val) => {
      const node = el(id);
      if (node && String(node.value) !== String(val)) node.value = String(val);
    };
    setVal('subtitleScaleSelect', prefs.scale);
    setVal('subtitleColorSelect', prefs.color);
    setVal('subtitleBgSelect', prefs.bgStyle);
    setVal('subtitlePosSelect', prefs.position);
    const autoCheck = el('subtitleAutoSelect');
    if (autoCheck) autoCheck.checked = Boolean(prefs.autoSelect);
    const offsetOut = el('subtitleOffsetValue');
    if (offsetOut) {
      const off = getItemOffset(activePlayer?.id || activeItemId);
      const sign = off > 0 ? '+' : '';
      offsetOut.textContent = `${sign}${off.toFixed(1)} sn`;
    }
    applyAppearance();
  }

  function updateStatusUi() {
    const badge = el('subtitleStatusBadge');
    const retryBtn = el('subtitleRetryBtn');
    if (!badge) return;
    const hasPrimary = Boolean(activeTrackId && activeTrackId !== 'off');
    const hasSecondary = Boolean(activeSecondaryTrackId && activeSecondaryTrackId !== 'off');
    if (!activePlayer || (!hasPrimary && !hasSecondary)) {
      badge.hidden = true;
      badge.textContent = '';
      badge.dataset.state = 'off';
      if (retryBtn) retryBtn.hidden = true;
      return;
    }

    const inspectId = hasPrimary ? activeTrackId : activeSecondaryTrackId;
    const inspectMeta = hasPrimary ? activeTrackMeta : activeSecondaryTrackMeta;
    const dualTag = hasPrimary && hasSecondary ? ' · Çift Altyazı' : '';

    if (requiresBurnInRestart(inspectMeta)) {
      badge.hidden = false;
      badge.dataset.state = 'bitmap';
      badge.textContent = 'Görüntü altyazısı (videoya işlenir)';
      if (retryBtn) retryBtn.hidden = true;
      return;
    }

    if (inspectId.startsWith('native:')) {
      badge.hidden = false;
      badge.dataset.state = 'ready';
      badge.textContent = `Aktif · Yayın içi altyazı${dualTag}`;
      if (retryBtn) retryBtn.hidden = true;
      return;
    }

    const entry = getEntry(activeItemId, inspectId, false);
    if (!entry) {
      badge.hidden = true;
      if (retryBtn) retryBtn.hidden = true;
      return;
    }

    const isPgs = isOverlayBitmapTrack(inspectMeta);
    const unit = isPgs ? 'görüntü' : 'satır';
    badge.hidden = false;
    badge.dataset.state = isPgs && (entry.status === 'ready' || entry.status === 'streaming') ? 'bitmap' : entry.status;
    if (retryBtn) retryBtn.hidden = entry.status !== 'error';

    if (entry.status === 'loading') {
      badge.textContent = isPgs ? 'Görüntü altyazısı hazırlanıyor…' : 'Altyazı hazırlanıyor…';
    } else if (entry.status === 'streaming') {
      badge.textContent = `Aktif · ${entry.cues.length} ${unit} (yükleniyor…)${dualTag}`;
    } else if (entry.status === 'ready') {
      const encNote = !isPgs && entry.encoding && !entry.encoding.startsWith('utf-8') ? ` · ${entry.encoding.toUpperCase()}` : '';
      badge.textContent = `Aktif · ${entry.cues.length} ${unit}${encNote}${dualTag}`;
    } else if (entry.status === 'empty') {
      badge.textContent = isPgs ? 'Bu parçada görüntü altyazısı bulunamadı' : 'Bu parçada metin satırı bulunamadı';
    } else if (entry.status === 'error') {
      badge.textContent = entry.error || 'Altyazı yüklenemedi';
    } else {
      badge.hidden = true;
    }
  }

  // --- Public Lifecycle API ---

  function selectTrack(player, trackId, opts = {}) {
    if (!player) return;
    const { userAction = false, persist = false } = opts;
    activePlayer = player;
    activeItemId = player.id;
    const normalizedId = trackId || 'off';
    const meta = findTrackMeta(player, normalizedId);

    if (userAction) {
      setExplicitOff(player.id, normalizedId === 'off');
    }

    stopSlotPolling('primary');
    pollSlots.primary.retries = 0;
    pollSlots.primary.intervalMs = 350;
    activeTrackId = normalizedId;
    activeTrackMeta = meta;
    lastActiveByItem.set(player.id, normalizedId);
    if (!player.selection) player.selection = { audio: 'auto', subtitle: 'off' };
    player.selection.subtitle = normalizedId;

    if (normalizedId === 'off') {
      suppressNativeTextTracks(activeNativeIndex());
      const hls = typeof state !== 'undefined' ? state.hls : null;
      if (hls && player.mode === 'direct' && !activeSecondaryTrackId.startsWith('hls:')) {
        try { hls.subtitleTrack = -1; hls.subtitleDisplay = false; } catch {}
      }
      if (!hasActiveOverlayTrack()) stopLoop();
      renderFrame(true);
      updateStatusUi();
    } else if (requiresBurnInRestart(meta)) {
      suppressNativeTextTracks(activeNativeIndex());
      if (!hasActiveOverlayTrack()) stopLoop();
      const entry = getEntry(player.id, normalizedId);
      if (entry) { entry.status = 'bitmap'; entry.complete = true; }
      renderFrame(true);
      updateStatusUi();
    } else if (normalizedId.startsWith('hls:')) {
      const hls = typeof state !== 'undefined' ? state.hls : null;
      const idx = Number(normalizedId.split(':')[1]);
      suppressNativeTextTracks(activeNativeIndex());
      if (hls) {
        try { hls.subtitleTrack = idx; hls.subtitleDisplay = false; } catch {}
      }
      const entry = getEntry(player.id, normalizedId);
      if (entry && entry.status === 'idle') entry.status = 'streaming';
      updateStatusUi();
      ensureLoop();
    } else if (normalizedId.startsWith('native:')) {
      const idx = Number(normalizedId.split(':')[1]);
      suppressNativeTextTracks(idx);
      updateStatusUi();
      ensureLoop();
    } else if (normalizedId.startsWith('local-sub:')) {
      suppressNativeTextTracks(activeNativeIndex());
      updateStatusUi();
      ensureLoop();
    } else {
      // Embedded text track (stream:N), PGS overlay bitmap (stream:N), sidecar (sidecar:N), or uploaded (external:ID)
      suppressNativeTextTracks(activeNativeIndex());
      const entry = getEntry(player.id, normalizedId);
      if (entry && entry.cues.length > 0 && entry.complete) {
        entry.status = 'ready';
        updateStatusUi();
        ensureLoop();
      } else {
        pollSlotBackendCues('primary', true);
        ensureLoop();
      }
    }

    if (persist && !player.localFile && !normalizedId.startsWith('local-sub:') && typeof api === 'function') {
      const payload = normalizedId.startsWith('hls:') || normalizedId.startsWith('native:')
        ? { id: player.id, clientSubtitle: normalizedId }
        : { id: player.id, subtitle: normalizedId };
      api('/api/track-preferences', { method: 'POST', body: payload }).catch(() => {});
    }

    syncControlsUi();
  }

  function setSecondaryTrack(player, trackId, opts = {}) {
    if (!player) return;
    const { userAction = false, persist = true } = opts;
    activePlayer = player;
    activeItemId = player.id;
    const normalizedId = trackId || 'off';
    const meta = findTrackMeta(player, normalizedId);
    if (normalizedId !== 'off' && (meta?.supported === false || meta?.kind === 'unsupported' || requiresBurnInRestart(meta))) {
      if (userAction && typeof notify === 'function') {
        notify('Bu altyazı 2. üst altyazı katmanında desteklenmiyor.', true);
      }
      return;
    }

    stopSlotPolling('secondary');
    pollSlots.secondary.retries = 0;
    pollSlots.secondary.intervalMs = 350;
    activeSecondaryTrackId = normalizedId;
    activeSecondaryTrackMeta = meta;
    lastSecondaryByItem.set(player.id, normalizedId);
    if (!player.selection) player.selection = { audio: 'auto', subtitle: 'off' };
    player.selection.secondarySubtitle = normalizedId;

    if (persist && !normalizedId.startsWith('local-sub:')) {
      if (!prefs.secondaryTracks || typeof prefs.secondaryTracks !== 'object') prefs.secondaryTracks = {};
      if (normalizedId === 'off') delete prefs.secondaryTracks[player.id];
      else prefs.secondaryTracks[player.id] = normalizedId;
      savePrefs();
    }

    if (normalizedId === 'off') {
      if (!hasActiveOverlayTrack()) stopLoop();
      renderFrame(true);
      updateStatusUi();
    } else if (normalizedId.startsWith('hls:')) {
      const hls = typeof state !== 'undefined' ? state.hls : null;
      const idx = Number(normalizedId.split(':')[1]);
      if (hls && !activeTrackId.startsWith('hls:')) {
        try { hls.subtitleTrack = idx; hls.subtitleDisplay = false; } catch {}
      }
      ensureLoop();
      updateStatusUi();
    } else if (normalizedId.startsWith('native:')) {
      suppressNativeTextTracks(activeNativeIndex());
      ensureLoop();
      updateStatusUi();
    } else if (normalizedId.startsWith('local-sub:')) {
      ensureLoop();
      updateStatusUi();
    } else {
      const entry = getEntry(player.id, normalizedId);
      if (entry && entry.cues.length > 0 && entry.complete) {
        entry.status = 'ready';
        updateStatusUi();
        ensureLoop();
      } else {
        pollSlotBackendCues('secondary', true);
        ensureLoop();
      }
    }

    if (userAction && typeof window.showPlayerOsd === 'function') {
      if (normalizedId === 'off') {
        window.showPlayerOsd('2. Altyazı (Üst): Kapalı');
      } else {
        const lbl = meta && window.MavieTracks?.label ? window.MavieTracks.label(meta, 0, 'subtitle') : normalizedId;
        window.showPlayerOsd(`2. Altyazı (Üst): ${lbl}`);
      }
    }
    syncControlsUi();
  }

  function getSecondaryTrackId(itemId) {
    if (itemId && itemId === activeItemId) return activeSecondaryTrackId;
    if (itemId && lastSecondaryByItem.has(itemId)) return lastSecondaryByItem.get(itemId);
    if (itemId && prefs.secondaryTracks?.[itemId]) return prefs.secondaryTracks[itemId];
    return 'off';
  }

  function onPlaybackStarting(player) {
    // Preserve active primary & secondary tracks & cues across seeks / restarts of the SAME item!
    const sameItem = Boolean(player && activeItemId && player.id === activeItemId);
    activePlayer = player;
    isSeeking = false;
    if (!sameItem) {
      stopPolling('all');
      stopLoop();
      activeItemId = player?.id || '';
      activeTrackId = lastActiveByItem.get(activeItemId) || 'off';
      activeTrackMeta = null;
      activeSecondaryTrackId = lastSecondaryByItem.get(activeItemId) || prefs.secondaryTracks?.[activeItemId] || 'off';
      activeSecondaryTrackMeta = null;
      renderFrame(true);
      updateStatusUi();
    }
    syncControlsUi();
  }

  function onRestarting(player) {
    // Video session is restarting (e.g., seek out-of-cache or mode switch) on same item.
    // Keep cues & activeTrackId & activeSecondaryTrackId alive so subtitles NEVER vanish!
    if (!player) return;
    activePlayer = player;
    stopPolling('all');
  }

  function onPlaybackReady(player, result) {
    if (!player) return;
    activePlayer = player;
    activeItemId = player.id;
    isSeeking = false;
    player.externalSubtitles = Array.isArray(result?.externalSubtitles) ? result.externalSubtitles : (player.externalSubtitles || []);
    player.subtitleCapabilities = result?.subtitleCapabilities || player.subtitleCapabilities || null;
    if (Number.isFinite(Number(result?.actualStartOffset))) {
      player.actualOffset = Number(result.actualStartOffset);
    } else if (!Number.isFinite(player.actualOffset)) {
      player.actualOffset = Number(player.offset) || 0;
    }

    suppressNativeTextTracks(-1);
    const available = allSubtitleTracks(player);

    // Restore secondary subtitle (Dual Subtitles) cleanly across seeks / sessions
    const rememberedSecondary = lastSecondaryByItem.get(player.id) || prefs.secondaryTracks?.[player.id] || 'off';
    const validSecondary = rememberedSecondary && rememberedSecondary !== 'off' &&
      available.some(t => t.id === rememberedSecondary && t.supported !== false && !requiresBurnInRestart(t))
      ? rememberedSecondary : 'off';

    // Determine desired primary subtitle track without ever losing an in-flight choice:
    // 1. Last active track remembered for this item during this session (e.g. local-sub or seek race)
    // 2. Explicit selection from result (unless 'off')
    // 3. Turkish auto-select on fresh open when enabled & not explicitly turned off
    const serverSub = result?.selection?.subtitle || 'off';
    const serverClientSub = result?.selection?.clientSubtitle || null;
    const remembered = lastActiveByItem.get(player.id);
    let chosen = 'off';

    if (remembered && remembered !== 'off' && available.some(t => t.id === remembered)) {
      chosen = remembered;
    } else if (serverSub && serverSub !== 'off' && available.some(t => t.id === serverSub)) {
      chosen = serverSub;
    } else if (player.mode === 'direct' && serverClientSub && serverClientSub !== 'off' && available.some(t => t.id === serverClientSub)) {
      chosen = serverClientSub;
    } else if (prefs.autoSelect && !isExplicitOff(player.id) && !autoSelectedItems.has(player.id) && player.item?.kind !== 'live') {
      const picked = pickPreferredTrack(player);
      if (picked) {
        chosen = picked.id;
        autoSelectedItems.add(player.id);
        selectTrack(player, chosen, { userAction: false, persist: true });
        if (validSecondary !== 'off') setSecondaryTrack(player, validSecondary, { userAction: false, persist: false });
        return;
      }
    }

    if (chosen !== 'off') {
      autoSelectedItems.add(player.id);
      selectTrack(player, chosen, { userAction: false, persist: false });
    } else {
      selectTrack(player, 'off', { userAction: false, persist: false });
    }
    if (validSecondary !== 'off') {
      setSecondaryTrack(player, validSecondary, { userAction: false, persist: false });
    } else {
      activeSecondaryTrackId = 'off';
      activeSecondaryTrackMeta = null;
      if (player.selection) player.selection.secondarySubtitle = 'off';
    }
  }

  function onSeeking(player) {
    if (!player || activePlayer !== player) return;
    isSeeking = true;
    renderFrame(true);
  }

  function onSeeked(player) {
    if (!player || activePlayer !== player) return;
    isSeeking = false;
    suppressNativeTextTracks(activeNativeIndex());
    renderFrame(true);
    for (const [slotName, tid, meta] of [
      ['primary', activeTrackId, activeTrackMeta],
      ['secondary', activeSecondaryTrackId, activeSecondaryTrackMeta],
    ]) {
      if (tid && tid !== 'off' && !requiresBurnInRestart(meta) &&
          !tid.startsWith('local-sub:') && !tid.startsWith('hls:') && !tid.startsWith('native:')) {
        const entry = getEntry(activeItemId, tid, false);
        if (entry && !entry.complete) {
          pollSlots[slotName].intervalMs = 300;
          pollSlots[slotName].retries = 0;
          pollSlotBackendCues(slotName, true);
        }
      }
    }
    ensureLoop();
  }

  function bindHls(player, hls) {
    if (!player || !hls || typeof Hls === 'undefined') return;
    const gen = ++hlsCueGeneration;
    if (Hls.Events?.CUES_PARSED) {
      hls.on(Hls.Events.CUES_PARSED, (_ev, data) => {
        if (gen !== hlsCueGeneration || activePlayer !== player) return;
        const idx = typeof hls.subtitleTrack === 'number' && hls.subtitleTrack >= 0 ? hls.subtitleTrack : 0;
        const trackId = `hls:${idx}`;
        const entry = getEntry(player.id, trackId);
        if (!entry || !Array.isArray(data?.cues)) return;
        const mapped = data.cues.map((c, i) => ({
          id: c.id || `hls_${idx}_${Number(c.startTime || 0).toFixed(3)}_${i}`,
          start: Number(c.startTime) || 0,
          end: Number(c.endTime) || 0,
          text: String(c.text || '').trim(),
          align: typeof c.line === 'number' && c.line >= 0 && c.line <= 3 ? 'top' : 'bottom',
        }));
        if (mergeCues(entry, mapped) > 0) {
          entry.status = 'streaming';
          if (activeTrackId === trackId || activeSecondaryTrackId === trackId) {
            updateStatusUi();
            renderFrame(true);
          }
        }
      });
    }
  }

  async function loadExternalFile(file, player = activePlayer) {
    if (!file) return null;
    const targetPlayer = player || (typeof state !== 'undefined' ? state.player : null);
    if (!targetPlayer) throw new Error('Altyazı yüklemek için önce bir video aç.');
    if (file.size > MAX_UPLOAD_BYTES) {
      throw new Error('Altyazı dosyası 4 MB sınırını aşıyor.');
    }

    const buffer = await file.arrayBuffer();
    const bytes = new Uint8Array(buffer);
    const { text, encoding } = decodeSubtitleBytes(bytes);
    const cues = parseSubtitleText(text, file.name);
    if (!cues.length) {
      throw new Error('Dosyada geçerli altyazı satırı bulunamadı (.srt, .vtt, .ass desteklenir).');
    }

    const baseName = String(file.name || 'Harici Altyazı').replace(/\.[^.]+$/, '');
    const lang = normalizeLang('und', baseName);
    let trackId = `local-sub:${Date.now().toString(36)}`;
    let uploadedTrack = {
      id: trackId,
      title: file.name,
      language: lang,
      source: 'external',
      kind: 'text',
      supported: true,
      bitmap: false,
    };

    // Upload to backend when playing a library item so it persists across reloads & devices
    if (!targetPlayer.localFile && targetPlayer.id && typeof api === 'function') {
      try {
        const res = await api(`/api/subtitles/${encodeURIComponent(targetPlayer.id)}/upload`, {
          method: 'POST',
          body: { filename: file.name, content: text },
        });
        if (res?.track?.id) {
          trackId = res.track.id;
          uploadedTrack = {
            ...uploadedTrack,
            ...res.track,
            id: trackId,
            source: 'external',
            kind: 'text',
            supported: true,
            bitmap: false,
          };
        }
      } catch {
        // Keep instant client-side cues even if backend upload endpoint is unavailable
      }
    }

    const list = localUploadedTracks.get(targetPlayer.id) || [];
    const filtered = list.filter(t => t.id !== trackId && t.title !== uploadedTrack.title);
    filtered.unshift(uploadedTrack);
    localUploadedTracks.set(targetPlayer.id, filtered);

    const entry = getEntry(targetPlayer.id, trackId);
    if (entry) {
      entry.cues = [];
      entry.cueIds.clear();
      entry.cueById?.clear();
      entry.maxDuration = 0;
      mergeCues(entry, cues);
      entry.encoding = encoding;
      entry.complete = true;
      entry.status = 'ready';
      entry.error = '';
    }

    selectTrack(targetPlayer, trackId, { userAction: true, persist: !trackId.startsWith('local-sub:') });
    window.MavieTracks?.render(targetPlayer);
    if (typeof window.showPlayerOsd === 'function') {
      window.showPlayerOsd(`Altyazı yüklendi: ${file.name} (${cues.length} satır)`);
    }
    return uploadedTrack;
  }

  function toggleSubtitle(player = activePlayer) {
    const p = player || (typeof state !== 'undefined' ? state.player : null);
    if (!p) return;
    if (activeTrackId && activeTrackId !== 'off') {
      lastActiveByItem.set(`prev:${p.id}`, activeTrackId);
      if (window.MavieTracks?.change) {
        window.MavieTracks.change('subtitle', 'off').catch(() => {});
      } else {
        selectTrack(p, 'off', { userAction: true, persist: true });
      }
      if (typeof window.showPlayerOsd === 'function') window.showPlayerOsd('Altyazı: Kapalı');
      return;
    }
    const available = allSubtitleTracks(p).filter(t => t.supported !== false);
    if (!available.length) {
      if (typeof window.showPlayerOsd === 'function') window.showPlayerOsd('Bu kaynakta altyazı yok');
      return;
    }
    const prevId = lastActiveByItem.get(`prev:${p.id}`);
    const target = available.find(t => t.id === prevId) || pickPreferredTrack(p) || available.find(t => !t.bitmap) || available[0];
    if (window.MavieTracks?.change) {
      window.MavieTracks.change('subtitle', target.id).catch(() => {});
    } else {
      selectTrack(p, target.id, { userAction: true, persist: true });
    }
    if (typeof window.showPlayerOsd === 'function') {
      const lbl = window.MavieTracks?.label ? window.MavieTracks.label(target, 0, 'subtitle') : (target.title || target.language || 'Açık');
      window.showPlayerOsd(`Altyazı: ${lbl}`);
    }
  }

  function cycleSubtitle(player = activePlayer) {
    const p = player || (typeof state !== 'undefined' ? state.player : null);
    if (!p) return;
    const available = allSubtitleTracks(p).filter(t => t.supported !== false);
    if (!available.length) {
      if (typeof window.showPlayerOsd === 'function') window.showPlayerOsd('Bu kaynakta altyazı yok');
      return;
    }
    const order = ['off', ...available.map(t => t.id)];
    const curIdx = order.indexOf(activeTrackId || 'off');
    const nextId = order[(curIdx + 1) % order.length];
    if (window.MavieTracks?.change) {
      window.MavieTracks.change('subtitle', nextId).catch(() => {});
    } else {
      selectTrack(p, nextId, { userAction: true, persist: true });
    }
    if (typeof window.showPlayerOsd === 'function') {
      if (nextId === 'off') {
        window.showPlayerOsd('Altyazı: Kapalı');
      } else {
        const meta = available.find(t => t.id === nextId);
        const lbl = meta && window.MavieTracks?.label ? window.MavieTracks.label(meta, available.indexOf(meta), 'subtitle') : nextId;
        window.showPlayerOsd(`Altyazı: ${lbl}`);
      }
    }
  }

  function detach(clearActive = true) {
    stopPolling('all');
    stopLoop();
    isSeeking = false;
    if (clearActive) {
      activePlayer = null;
      activeItemId = '';
      activeTrackId = 'off';
      activeTrackMeta = null;
      activeSecondaryTrackId = 'off';
      activeSecondaryTrackMeta = null;
    }
    renderFrame(true);
    updateStatusUi();
  }

  function sync() {
    if (!activePlayer) return;
    isSeeking = false;
    suppressNativeTextTracks(activeNativeIndex());
    measureStage();
    renderFrame(true);
    ensureLoop();
  }

  function setPreference(key, value) {
    if (key === 'scale') {
      const n = Number(value);
      if (Number.isFinite(n) && n >= 0.5 && n <= 2.5) prefs.scale = n;
    } else if (key === 'color' && ['white', 'yellow', 'ice'].includes(value)) {
      prefs.color = value;
    } else if (key === 'bgStyle' && ['shadow', 'pill', 'box', 'none'].includes(value)) {
      prefs.bgStyle = value;
    } else if (key === 'position' && ['low', 'normal', 'high'].includes(value)) {
      prefs.position = value;
    } else if (key === 'autoSelect') {
      prefs.autoSelect = Boolean(value);
    } else if (key === 'preferredLang') {
      prefs.preferredLang = normalizeLang(value);
    }
    savePrefs();
    syncControlsUi();
    renderFrame(true);
  }

  function getActiveTrackId(itemId) {
    if (itemId && itemId === activeItemId) return activeTrackId;
    if (itemId && lastActiveByItem.has(itemId)) return lastActiveByItem.get(itemId);
    return 'off';
  }

  function isSubtitleFile(filename) {
    return /\.(srt|vtt|ass|ssa)$/i.test(String(filename || ''));
  }

  function bind() {
    if (bound) return;
    bound = true;

    const video = qs('#video');
    if (video) {
      const onPlayEvent = () => {
        isSeeking = false;
        suppressNativeTextTracks(activeNativeIndex());
        ensureLoop();
      };
      video.addEventListener('play', onPlayEvent);
      video.addEventListener('playing', onPlayEvent);
      video.addEventListener('pause', () => { stopLoop(); renderFrame(true); });
      video.addEventListener('ended', () => { stopLoop(); renderFrame(true); });
      video.addEventListener('timeupdate', () => { if (!isSeeking) renderFrame(false); });
      video.addEventListener('seeking', () => onSeeking(activePlayer));
      video.addEventListener('waiting', () => {
        if (video.seeking) onSeeking(activePlayer);
        else renderFrame(false);
      });
      video.addEventListener('seeked', () => onSeeked(activePlayer));
      video.addEventListener('loadedmetadata', () => {
        isSeeking = false;
        suppressNativeTextTracks(activeNativeIndex());
        measureStage();
        renderFrame(true);
      });
      video.addEventListener('resize', () => {
        measureStage();
        renderFrame(true);
      });
      video.addEventListener('ratechange', () => {
        renderFrame(true);
        ensureLoop();
      });
      video.textTracks?.addEventListener?.('addtrack', () => {
        suppressNativeTextTracks(activeNativeIndex());
      });
      video.textTracks?.addEventListener?.('change', () => {
        suppressNativeTextTracks(activeNativeIndex());
      });
    }

    // Observe stage size for crisp 4K / Retina / windowed / WKWebView fullscreen scaling
    const stage = qs('.video-stage');
    if (stage && typeof ResizeObserver !== 'undefined') {
      stageObserver = new ResizeObserver(() => measureStage());
      stageObserver.observe(stage);
    }
    const onResize = () => {
      lastStageWidth = 0;
      lastStageHeight = 0;
      measureStage();
      renderFrame(true);
    };
    if (typeof window !== 'undefined' && window.addEventListener) {
      window.addEventListener('resize', onResize, { passive: true });
    }
    if (typeof document !== 'undefined' && document.addEventListener) {
      document.addEventListener('fullscreenchange', onResize);
      document.addEventListener('webkitfullscreenchange', onResize);
    }

    // Appearance & sync controls inside #trackPanel
    el('subtitleScaleSelect')?.addEventListener('change', e => {
      setPreference('scale', e.target.value);
    });
    el('subtitleColorSelect')?.addEventListener('change', e => {
      setPreference('color', e.target.value);
      if (typeof window.showPlayerOsd === 'function') {
        window.showPlayerOsd(`Altyazı rengi: ${e.target.selectedOptions?.[0]?.textContent || e.target.value}`);
      }
    });
    el('subtitleBgSelect')?.addEventListener('change', e => {
      setPreference('bgStyle', e.target.value);
      if (typeof window.showPlayerOsd === 'function') {
        window.showPlayerOsd(`Altyazı görünümü: ${e.target.selectedOptions?.[0]?.textContent || e.target.value}`);
      }
    });
    el('subtitlePosSelect')?.addEventListener('change', e => {
      setPreference('position', e.target.value);
      if (typeof window.showPlayerOsd === 'function') {
        window.showPlayerOsd(`Altyazı konumu: ${e.target.selectedOptions?.[0]?.textContent || e.target.value}`);
      }
    });
    el('subtitleAutoSelect')?.addEventListener('change', e => {
      setPreference('autoSelect', e.target.checked);
      if (typeof window.showPlayerOsd === 'function') {
        window.showPlayerOsd(e.target.checked ? 'Otomatik Türkçe altyazı: Açık' : 'Otomatik Türkçe altyazı: Kapalı');
      }
    });

    if (typeof document !== 'undefined' && document.querySelectorAll) {
      document.querySelectorAll('[data-sub-offset]').forEach(btn => {
        btn.addEventListener('click', () => nudgeOffset(Number(btn.dataset.subOffset) || 0));
      });
    }
    el('subtitleOffsetReset')?.addEventListener('click', () => {
      const id = activePlayer?.id || activeItemId;
      if (id) setItemOffset(id, 0, true);
    });
    el('subtitleRetryBtn')?.addEventListener('click', () => {
      pollSlots.primary.retries = 0;
      pollSlots.primary.intervalMs = 350;
      pollSlotBackendCues('primary', true);
      if (activeSecondaryTrackId && activeSecondaryTrackId !== 'off') {
        pollSlots.secondary.retries = 0;
        pollSlots.secondary.intervalMs = 350;
        pollSlotBackendCues('secondary', true);
      }
    });

    el('subtitleUploadBtn')?.addEventListener('click', () => {
      el('subtitleFileInput')?.click();
    });
    el('subtitleFileInput')?.addEventListener('change', e => {
      const file = e.target.files?.[0];
      e.target.value = '';
      if (!file) return;
      loadExternalFile(file).catch(err => {
        if (typeof notify === 'function') notify(err.message || 'Altyazı yüklenemedi.', true);
      });
    });

    syncControlsUi();
  }

  return {
    bind,
    onPlaybackStarting,
    onRestarting,
    onPlaybackReady,
    onSeeking,
    onSeeked,
    bindHls,
    selectTrack,
    setSecondaryTrack,
    detach,
    sync,
    allSubtitleTracks,
    findTrackMeta,
    isOverlayBitmapTrack,
    requiresBurnInRestart,
    isDecoupledTrack,
    getActiveTrackId,
    getSecondaryTrackId,
    loadExternalFile,
    toggleSubtitle,
    cycleSubtitle,
    nudgeOffset,
    setItemOffset,
    getItemOffset,
    setPreference,
    isSubtitleFile,
    // Exposed pure helpers for unit testing / diagnostics
    decodeSubtitleBytes,
    parseSubtitleText,
    sanitizeCueHtml,
    normalizeLang,
    findActiveCues,
    computeVideoDisplayRect,
    getPrefs: () => ({ ...prefs }),
  };
})();
