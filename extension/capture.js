// Pure capture helpers (FT2.4): HLS/subtitle classification and parsing, DRM detection (L9),
// candidate master ranking (FT2.1 T1), URL normalisation for history marks (Q4), and default
// poster hash/initials (design 4.3a). No browser APIs, no remote URLs, no site names.

const LANG_NAMES = {
  en: "English", eng: "English",
  fr: "French", fre: "French", fra: "French",
  es: "Spanish", spa: "Spanish",
  de: "German", deu: "German", ger: "German",
  it: "Italian", ita: "Italian",
  pt: "Portuguese", por: "Portuguese",
  ja: "Japanese", jpn: "Japanese",
  ko: "Korean", kor: "Korean",
  zh: "Chinese", zho: "Chinese", chi: "Chinese",
  ru: "Russian", rus: "Russian",
  pl: "Polish", pol: "Polish",
  nl: "Dutch", nld: "Dutch", dut: "Dutch",
  ro: "Romanian", ron: "Romanian", rum: "Romanian",
  ar: "Arabic", ara: "Arabic",
  tr: "Turkish", tur: "Turkish",
  sv: "Swedish", swe: "Swedish",
  el: "Greek", ell: "Greek", gre: "Greek",
};

const TRACKING_PARAMS = /^(utm_|fbclid$|gclid$|ref$|si$)/i;

export function stripBom(text) {
  return typeof text === "string" ? text.replace(/^\uFEFF/, "") : "";
}

export function resolveUrl(uri, base) {
  try {
    const u = new URL(uri, base);
    return u.protocol === "http:" || u.protocol === "https:" ? u.href : null;
  } catch {
    return null;
  }
}

export function pathKey(url) {
  try {
    const u = new URL(url);
    return u.origin + u.pathname;
  } catch {
    return url;
  }
}

export function dirKey(url) {
  try {
    const u = new URL(url);
    return u.origin + u.pathname.replace(/[^/]*$/, "");
  } catch {
    return url;
  }
}

// Parse HLS attribute-list syntax: KEY=VALUE or KEY="quoted, value"
export function parseAttrList(raw) {
  const attrs = {};
  const re = /([A-Z0-9-]+)=("(?:[^"\\]|\\.)*"|[^,]*)/g;
  let m;
  while ((m = re.exec(raw)) !== null) {
    let val = m[2].trim();
    if (val.startsWith('"') && val.endsWith('"')) val = val.slice(1, -1);
    attrs[m[1]] = val;
  }
  return attrs;
}

// Classify fetched text by content (FT2.1 Q2): never rely on filename alone.
export function classifyText(raw) {
  const text = stripBom(raw).trimStart();
  if (!text) return "other";
  if (text.startsWith("#EXTM3U")) {
    return text.includes("#EXT-X-STREAM-INF") ? "hls_master" : "hls_media";
  }
  if (/^WEBVTT(?:\s|$)/m.test(text.slice(0, 64))) {
    return text.includes("#xywh=") ? "thumbnail_vtt" : "sub_vtt";
  }
  if (/^\d+\s*\r?\n\d{2}:\d{2}:\d{2}[,.]\d{3}\s*-->/.test(text.slice(0, 128))) {
    return "sub_srt";
  }
  if (text.includes("[Script Info]") && text.includes("[Events]")) {
    return "sub_ass";
  }
  if (text.includes("<MPD")) {
    return "dash";
  }
  return "other";
}

// Check HLS master or media playlist for DRM key tags (L9). Plain AES-128 without a DRM KEYFORMAT
// is clear-key HLS, not DRM; SAMPLE-AES or non-identity KEYFORMAT (Widevine, FairPlay, PlayReady)
// is refused.
export function hasDrmKey(playlistText) {
  const lines = stripBom(playlistText).split(/\r?\n/);
  for (const rawLine of lines) {
    const line = rawLine.trim();
    if (!line.startsWith("#EXT-X-KEY:") && !line.startsWith("#EXT-X-SESSION-KEY:")) continue;
    const attrs = parseAttrList(line.slice(line.indexOf(":") + 1));
    const method = (attrs.METHOD || "").toUpperCase();
    if (method === "NONE") continue;
    const keyformat = (attrs.KEYFORMAT || "").toLowerCase();
    if (method.startsWith("SAMPLE-AES")) return true;
    if (keyformat && keyformat !== "identity") return true;
  }
  return false;
}

export function isDashDrm(mpdText) {
  return /<ContentProtection\b/i.test(stripBom(mpdText));
}

export function parseMaster(text, baseUrl) {
  const lines = stripBom(text).split(/\r?\n/);
  const variants = [];
  const audioRenditions = [];
  const subtitles = [];
  const drm = hasDrmKey(text);
  let pendingStream = null;

  for (const rawLine of lines) {
    const line = rawLine.trim();
    if (!line) continue;
    if (line.startsWith("#EXT-X-MEDIA:")) {
      const a = parseAttrList(line.slice("#EXT-X-MEDIA:".length));
      const type = (a.TYPE || "").toUpperCase();
      const url = a.URI ? resolveUrl(a.URI, baseUrl) : null;
      if (type === "AUDIO" && a["GROUP-ID"] && a.NAME) {
        audioRenditions.push({
          group_id: a["GROUP-ID"],
          name: a.NAME,
          language: a.LANGUAGE || null,
          url,
          default: a.DEFAULT === "YES",
          autoselect: a.AUTOSELECT === "YES",
          channels: a.CHANNELS || null,
        });
      } else if (type === "SUBTITLES" && url) {
        subtitles.push({
          url,
          label: a.NAME || langLabel(a.LANGUAGE) || "Subtitles",
          language: a.LANGUAGE || null,
          format: "vtt",
          default: a.DEFAULT === "YES",
        });
      }
      continue;
    }
    if (line.startsWith("#EXT-X-STREAM-INF:")) {
      pendingStream = parseAttrList(line.slice("#EXT-X-STREAM-INF:".length));
      continue;
    }
    if (line.startsWith("#")) continue;
    if (pendingStream) {
      const url = resolveUrl(line, baseUrl);
      if (url) {
        let width = null;
        let height = null;
        const res = /^(\d+)x(\d+)$/.exec(pendingStream.RESOLUTION || "");
        if (res) {
          width = Number(res[1]);
          height = Number(res[2]);
        }
        const bw = Number(pendingStream.BANDWIDTH);
        const fps = Number(pendingStream["FRAME-RATE"]);
        variants.push({
          url,
          bandwidth: Number.isInteger(bw) && bw >= 0 ? bw : null,
          width: width && width > 0 ? width : null,
          height: height && height > 0 ? height : null,
          codecs: pendingStream.CODECS || null,
          frame_rate: Number.isFinite(fps) && fps > 0 && fps <= 240 ? fps : null,
          audio_group: pendingStream.AUDIO || null,
          name: pendingStream.NAME || null,
        });
      }
      pendingStream = null;
    }
  }
  return { variants, audioRenditions, subtitles, drm };
}

export function parseMediaPlaylist(text, baseUrl) {
  const lines = stripBom(text).split(/\r?\n/);
  const segments = [];
  let duration = 0;
  for (const rawLine of lines) {
    const line = rawLine.trim();
    if (!line) continue;
    if (line.startsWith("#EXTINF:")) {
      const d = Number.parseFloat(line.slice("#EXTINF:".length));
      if (Number.isFinite(d) && d > 0) duration += d;
    } else if (line.startsWith("#EXT-X-MAP:")) {
      const a = parseAttrList(line.slice("#EXT-X-MAP:".length));
      const u = a.URI ? resolveUrl(a.URI, baseUrl) : null;
      if (u) segments.push(u);
    } else if (!line.startsWith("#")) {
      const u = resolveUrl(line, baseUrl);
      if (u) segments.push(u);
    }
  }
  return { segments, duration, drm: hasDrmKey(text) };
}

// FT2.1 T1: rank competing HLS masters in the same document by real media-segment activity and
// duration consistency with the button's <video>, never fooled by a polled ad master with 0
// segments or a short preroll/midroll ad.
export function rankMasters({ masters, mediaUrls, texts, inFrame, videoDuration, now }) {
  const rows = [];
  const masterSet = new Set(masters.map(pathKey));
  const mediaSet = new Set(mediaUrls.map(pathKey));

  for (const masterUrl of masters) {
    const parsed = parseMaster(texts[masterUrl] || "", masterUrl);
    const childPaths = new Set([
      ...parsed.variants.map((v) => pathKey(v.url)),
      ...parsed.audioRenditions.filter((a) => a.url).map((a) => pathKey(a.url)),
    ]);
    const matchedMedia = mediaUrls.filter((u) => childPaths.has(pathKey(u)));
    const segPaths = new Set();
    let playlistDuration = null;
    let mediaDrm = false;
    for (const mUrl of matchedMedia) {
      const mp = parseMediaPlaylist(texts[mUrl] || "", mUrl);
      if (mp.drm) mediaDrm = true;
      for (const s of mp.segments) segPaths.add(pathKey(s));
      if (playlistDuration === null && mp.duration > 0) playlistDuration = mp.duration;
    }
    const segTimes = inFrame
      .filter((r) => {
        const pk = pathKey(r.url);
        return segPaths.has(pk) && !masterSet.has(pk) && !mediaSet.has(pk);
      })
      .map((r) => r.t);
    const segLast = segTimes.length ? Math.max(...segTimes) : 0;
    const segRecent = segTimes.filter((t) => t >= now - 30000).length;
    const dir = dirKey(masterUrl);
    const nonMasterDirTimes = inFrame
      .filter((r) => r.url.startsWith(dir) && pathKey(r.url) !== pathKey(masterUrl))
      .map((r) => r.t);
    const dirLast = nonMasterDirTimes.length ? Math.max(...nonMasterDirTimes) : 0;
    const masterTimes = inFrame.filter((r) => r.url === masterUrl).map((r) => r.t);
    const masterLast = masterTimes.length ? Math.max(...masterTimes) : 0;

    let durClose = 0;
    if (videoDuration && videoDuration > 0 && playlistDuration && playlistDuration > 0) {
      const ratio = Math.min(videoDuration, playlistDuration) / Math.max(videoDuration, playlistDuration);
      if (ratio >= 0.7) durClose = 1;
    }
    rows.push({
      url: masterUrl,
      parsed,
      hasChildMedia: matchedMedia.length > 0,
      drm: parsed.drm || mediaDrm,
      hasSegments: segTimes.length > 0 ? 1 : 0,
      durClose,
      segLast,
      segRecent,
      dirLast,
      masterLast,
    });
  }

  rows.sort(
    (a, b) =>
      b.hasSegments - a.hasSegments ||
      b.durClose - a.durClose ||
      b.segLast - a.segLast ||
      b.segRecent - a.segRecent ||
      b.dirLast - a.dirLast ||
      b.masterLast - a.masterLast,
  );
  return rows;
}

// A media URL as the server sees it: full URL with query, fragment dropped (URL() canonicalises
// the rest the same way resolveUrl and webRequest do).
function urlKey(url) {
  try {
    const u = new URL(url);
    u.hash = "";
    return u.href;
  } catch {
    return url;
  }
}

// BF7.5: the audio rendition the page's player plays. Players often load the DEFAULT rendition's
// playlist first and then switch, so a fetched playlist alone is ambiguous: the rendition whose
// media segments the frame requested most recently wins; with no segment request, the only
// rendition playlist fetched; otherwise null (unknown). URLs match by full URL (path and query);
// the path alone counts only when it points to a single rendition, because proxies route every
// playlist and segment through one path. Any tie is null, so the relay keeps its old rules.
export function pageAudioChoice(audioRenditions, mediaUrls, texts, inFrame) {
  const withUrl = audioRenditions.filter((a) => a.url);
  const rows = [];
  for (const a of withUrl) {
    const pathUnique = withUrl.filter((b) => pathKey(b.url) === pathKey(a.url)).length === 1;
    const fetched =
      mediaUrls.find((u) => urlKey(u) === urlKey(a.url)) ||
      (pathUnique ? mediaUrls.find((u) => pathKey(u) === pathKey(a.url)) : undefined);
    if (!fetched) continue;
    const segments = parseMediaPlaylist(texts[fetched] || "", fetched).segments;
    rows.push({
      url: a.url,
      segs: new Set(segments.map(urlKey)),
      paths: new Set(segments.map(pathKey)),
      segLast: 0,
    });
  }
  for (const r of inFrame) {
    const key = urlKey(r.url);
    let hit = rows.filter((row) => row.segs.has(key));
    if (!hit.length) {
      const byPath = rows.filter((row) => row.paths.has(pathKey(r.url)));
      if (byPath.length === 1) hit = byPath;
    }
    for (const row of hit) row.segLast = Math.max(row.segLast, r.t);
  }
  const best = Math.max(0, ...rows.map((row) => row.segLast));
  if (best > 0) {
    const top = rows.filter((row) => row.segLast === best);
    return top.length === 1 ? top[0].url : null;
  }
  return rows.length === 1 ? rows[0].url : null;
}

// BF7.5: the subtitle the page's player shows. A native text track in mode "showing" (matched by
// label, then language) is certain; players that draw their own captions keep every native track
// "disabled", so otherwise the subtitle file the frame fetched most recently wins. Null when
// nothing was fetched, or when several files were and that is all of them (a preloading player).
export function pageSubtitleChoice(subtitles, inFrame, textTracks = []) {
  const low = (s) => (s || "").trim().toLowerCase();
  const showing = textTracks.find((t) => t.mode === "showing");
  if (showing) {
    const hit =
      (low(showing.label) && subtitles.find((s) => low(s.label) === low(showing.label))) ||
      (low(showing.language) && subtitles.find((s) => low(s.language) === low(showing.language)));
    if (hit) return hit.url;
  }
  const last = new Map();
  for (const r of inFrame) last.set(r.url, Math.max(last.get(r.url) || 0, r.t));
  const fetched = subtitles.filter((s) => last.has(s.url));
  if (!fetched.length || (fetched.length > 1 && fetched.length === subtitles.length)) return null;
  return fetched.reduce((a, b) => (last.get(b.url) > last.get(a.url) ? b : a)).url;
}

const PLAYLIST_URL_RE = /\.(m3u8|mpd)(\?|$)|m3u8/i;
const PLAYLIST_CT_RE = /mpegurl|dash\+xml/i;
const SUB_URL_RE = /\.(vtt|srt|ass|ssa)(\?|$)/i;
const SUB_CT_RE = /text\/vtt|subrip|x-ssa/i;
const MAX_PER_PATH_UNCOLLAPSED = 6;

function isPlaylistReq(req) {
  return Boolean(req && (PLAYLIST_URL_RE.test(req.url) || PLAYLIST_CT_RE.test(req.ctype || "")));
}

export function isCandidateReq(req) {
  return Boolean(
    req && (isPlaylistReq(req) || SUB_URL_RE.test(req.url) || SUB_CT_RE.test(req.ctype || "")),
  );
}

// Collapse repeated/cache-busted URLs sharing one path while preserving up to 6 distinct URLs
// per path (e.g. same-path different-query streams or subtitles) and distinct stable query groups.
function collapseUrls(urls) {
  const byPath = new Map();
  for (const url of urls) {
    if (!url) continue;
    const pk = pathKey(url);
    let set = byPath.get(pk);
    if (!set) {
      set = new Map();
      byPath.set(pk, set);
    }
    set.delete(url);
    set.set(url, true);
  }

  const out = [];
  const seen = new Set();
  const push = (u) => {
    if (!seen.has(u)) {
      seen.add(u);
      out.push(u);
    }
  };

  for (const urlMap of byPath.values()) {
    const list = [...urlMap.keys()];
    if (list.length <= MAX_PER_PATH_UNCOLLAPSED) {
      for (const u of list) push(u);
      continue;
    }
    const parsed = list.map((u) => {
      try {
        return { url: u, params: [...new URL(u).searchParams] };
      } catch {
        return { url: u, params: [] };
      }
    });
    const valuesByKey = new Map();
    for (const item of parsed) {
      for (const [k, v] of item.params) {
        let set = valuesByKey.get(k);
        if (!set) {
          set = new Set();
          valuesByKey.set(k, set);
        }
        set.add(v);
      }
    }
    const groups = new Map();
    for (const item of parsed) {
      const stable = item.params
        .filter(([k]) => (valuesByKey.get(k)?.size || 0) <= MAX_PER_PATH_UNCOLLAPSED)
        .sort(([a, av], [b, bv]) => (a === b ? av.localeCompare(bv) : a.localeCompare(b)))
        .map(([k, v]) => `${k}=${v}`)
        .join("&");
      const g = groups.get(stable);
      if (!g) groups.set(stable, [item.url, item.url]);
      else g[1] = item.url;
    }
    if (groups.size > MAX_PER_PATH_UNCOLLAPSED) {
      // Bare/rotating query keys (e.g. ?1001, ?1002, ...): keep earliest and latest for this path.
      push(list[0]);
      push(list.at(-1));
    } else {
      for (const [first, last] of groups.values()) {
        push(first);
        if (last !== first) push(last);
      }
    }
  }
  return out;
}

// Pick up to `limit` unique candidate URLs for a frame without letting polled/cache-busted URLs,
// XHR subtitle bursts, or large <track> lists evict earlier HLS/DASH playlists.
export function selectCandidateUrls(inFrame, trackUrls = [], limit = 40) {
  if (limit <= 0) return [];
  const playlistUrls = [];
  const subUrls = [];
  for (const r of inFrame) {
    if (isPlaylistReq(r)) playlistUrls.push(r.url);
    else if (isCandidateReq(r)) subUrls.push(r.url);
  }

  // Priority: playlists > in-frame XHR subtitles > <track> URLs (inspected only for #xywh=).
  const out = collapseUrls(playlistUrls).slice(-limit);
  const seen = new Set(out);
  const appendCapped = (urls) => {
    const rem = limit - out.length;
    if (rem <= 0) return;
    const fresh = urls.filter((u) => u && !seen.has(u));
    const picked = fresh.length > rem ? fresh.slice(-rem) : fresh;
    for (const u of picked) {
      seen.add(u);
      out.push(u);
    }
  };

  appendCapped(collapseUrls(subUrls));

  const remForTracks = limit - out.length;
  if (remForTracks > 0) {
    const uniqueTracks = [...new Set(trackUrls.filter((u) => u && !seen.has(u)))];
    appendCapped(uniqueTracks.length > remForTracks ? collapseUrls(uniqueTracks) : uniqueTracks);
  }
  return out;
}

// Bound the global request buffer without evicting one-shot playlists/subtitles under sustained
// polling or long segment playback.
export function trimReqs(list, limit) {
  if (limit <= 0) return [];
  if (list.length <= limit) return list;
  const candByFrame = new Map();
  const otherIndices = [];
  for (let i = 0; i < list.length; i++) {
    const r = list[i];
    if (isCandidateReq(r)) {
      const fk = `${r.tabId}:${r.frameId}:${r.documentId || ""}`;
      let frameList = candByFrame.get(fk);
      if (!frameList) {
        frameList = [];
        candByFrame.set(fk, frameList);
      }
      frameList.push({ r, i });
    } else {
      otherIndices.push(i);
    }
  }

  let candIndices = [];
  for (const entries of candByFrame.values()) {
    const picked = new Set(selectCandidateUrls(entries.map((e) => e.r)));
    const latestIdx = new Map();
    for (const { r, i } of entries) {
      if (picked.has(r.url)) latestIdx.set(r.url, i);
    }
    for (const i of latestIdx.values()) candIndices.push(i);
  }
  candIndices.sort((a, b) => a - b);
  const maxCands = Math.ceil(limit / 2);
  if (candIndices.length > maxCands) {
    candIndices = maxCands > 0 ? candIndices.slice(-maxCands) : [];
  }

  const otherSlots = limit - candIndices.length;
  const keepOthers = otherSlots > 0 ? otherIndices.slice(-otherSlots) : [];
  const kept = new Set([...candIndices, ...keepOthers]);
  return list.filter((_, i) => kept.has(i));
}

export function langLabel(code) {
  if (!code) return null;
  const base = String(code).toLowerCase().split(/[-_]/)[0];
  return LANG_NAMES[base] || null;
}

export function subtitleLabelFromUrl(url) {
  try {
    const u = new URL(url);
    const file = decodeURIComponent(u.pathname.split("/").pop() || "");
    const stem = file.replace(/\.(vtt|srt|ass|ssa)$/i, "");
    const tokens = stem.split(/[._\-\s]+/).filter(Boolean);
    for (let i = tokens.length - 1; i >= 0; i--) {
      const name = langLabel(tokens[i]);
      if (name) return { label: name, language: tokens[i].toLowerCase() };
    }
    if (stem && stem.length <= 32 && !/^[0-9a-f]{12,}$/i.test(stem)) {
      return { label: stem, language: null };
    }
  } catch {
    // ignore
  }
  return { label: "Subtitles", language: null };
}

// Query parameters whose value is identical across every episode URL in a list (FT2.11: e.g. an
// audio=dub parameter that the site may later rewrite).
export function constantParams(urls) {
  if (urls.length < 2) return new Set();
  const parsed = [];
  for (const raw of urls) {
    try {
      parsed.push(new URL(raw));
    } catch {
      return new Set();
    }
  }
  const first = parsed[0].searchParams;
  const constant = new Set();
  for (const [k, v] of first) {
    if (parsed.every((u) => u.searchParams.get(k) === v)) constant.add(k.toLowerCase());
  }
  return constant;
}

export function normaliseUrl(raw, ignoreParams = new Set()) {
  try {
    const u = new URL(raw);
    u.hash = "";
    const host = u.hostname.replace(/^www\./, "").toLowerCase();
    const port = u.port ? `:${u.port}` : "";
    const params = [...u.searchParams]
      .filter(([k]) => !TRACKING_PARAMS.test(k) && !ignoreParams.has(k.toLowerCase()))
      .sort(([a, av], [b, bv]) => (a === b ? av.localeCompare(bv) : a.localeCompare(b)));
    const search = new URLSearchParams(params).toString();
    const path = u.pathname.replace(/\/+$/, "").toLowerCase();
    return `${u.protocol}//${host}${port}${path}${search ? `?${search}` : ""}`;
  } catch {
    return raw;
  }
}

// FNV-1a 32-bit hash of the normalised show title, identical to core/webstream.py (design 4.3a).
export function fnv1a32(title) {
  const norm = String(title || "").trim().toLowerCase().replace(/\s+/g, " ");
  const bytes = new TextEncoder().encode(norm);
  let h = 0x811c9dc5;
  for (const b of bytes) {
    h ^= b;
    h = Math.imul(h, 0x01000193) >>> 0;
  }
  return h >>> 0;
}

export function posterShift(title) {
  return fnv1a32(title) % 12;
}

export function posterInitials(title) {
  const words = String(title || "")
    .trim()
    .split(/\s+/)
    .filter(Boolean);
  if (!words.length) return "?";
  if (words.length === 1) return words[0].slice(0, 2).toUpperCase();
  return (words[0][0] + words[1][0]).toUpperCase();
}
