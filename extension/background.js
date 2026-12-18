// ChromecastPlaylist extension service worker (FT2.3 + FT2.4): the one connection to the app's
// loopback listener (core/extension_listener.py), pairing, webRequest capture (pinned by frameId
// and documentId), poster/favicon fetch, history marks, keyboard shortcut, toolbar badge, and
// panel state. No remote code, no build step, no site names.
//
// Protocol (JSON text frames, each {"v": 1, "type": ...}):
//   hello {token, enabled}  -> welcome {browser} | error {code, message}  (token "": just probing)
//   pair_request {browser}  -> pair_code {code, expires_s} -> pair_result {token} | error
//   pair_cancel, state {enabled}, ping -> pong, unpair
//   stream {id, tab_id, page_url, domain, kind, master_url, headers, variants, audio_renditions,
//           subtitles, server_label, metadata, episodes, poster, favicon}
//           (audio_renditions[] and subtitles[] carry `active: true` on the page's choice, BF7.5)
//     -> stream_ack {id, ok, code?, message?}
// Secrets (token, captured headers, signed URLs) are never logged.

import { APP_PORT } from "./config.js";
import {
  classifyText,
  constantParams,
  hasDrmKey,
  isDashDrm,
  langLabel,
  normaliseUrl,
  pageAudioChoice,
  pageSubtitleChoice,
  parseMaster,
  parseMediaPlaylist,
  rankMasters,
  selectCandidateUrls,
  subtitleLabelFromUrl,
  trimReqs,
} from "./capture.js";

const URL_WS = `ws://127.0.0.1:${APP_PORT}/ws`;
const PROTOCOL = 1;
const KEEPALIVE_MS = 20000; // a message at least every 30 s keeps this worker alive (Chrome 116+)
const RECONNECT_ALARM = "reconnect";
const CAPTURE_TYPES = new Set(["xmlhttprequest", "media", "other"]);
const HEADER_RE = /^(referer|origin|user-agent|cookie)$/i;
const MAX_REQS = 2500;
const SESSION_REQS = 1500;
const STREAM_ACK_MS = 10000;
const NO_STREAM_WAIT_MS = 3000;
const POSTER_WAIT_MS = 1000;
const NAV_WAIT_MS = 12000;
const EAGER_CAPTURE_WAIT_MS = 450;
const LOAD_HARD_LIMIT_MS = 8000;
const LOAD_POLL_MS = 350;
const MAX_POSTER_FETCH_BYTES = 2 * 1024 * 1024;
const MAX_POSTER_OUT_BYTES = 64 * 1024;
const MAX_FAVICON_FETCH_BYTES = 256 * 1024;
const MAX_FAVICON_OUT_BYTES = 8 * 1024;
const BADGE_OK_BG = "#17744f";
const BADGE_WARN_BG = "#8a5a00";

// What the panel renders. app: "unknown" | "down" | "up".
const state = {
  app: "unknown",
  paired: false,
  online: false,
  enabled: true,
  pairing: null,
  error: null,
  browser: "",
  shortcut: "Alt+Shift+Y",
  sent: null, // { tabId, pageUrl, domain, metadata, posterDataUrl, faviconDataUrl, sentAt, masterUrl, documentId }
  tv: null, // latest tv_status pushed by the app (FT2.7)
  loading: null, // { id, tabId, episodeNumber, episodeTitle, step, needsClick, needsTab, showTab }
};
const panels = new Set(); // open panel ports
let socket = null; // the paired connection
let pairSocket = null; // a pairing request's connection
let keepalive = null;
let cancelled = false;
let iconOff = null;
let badgeTimer = null;
let badgeCheckUntil = 0;
let activeLoad = null; // current load_episode controller (FT2.7)
let followTabState = null; // { tabId, originMasterUrl, originDocId } during W7 (FT2.7)
const extensionNavTimes = new Map(); // normalised URL -> number[] timestamps of extension navigations

// Pending stream_ack promises keyed by message id
let msgSeq = 0;
const pendingAcks = new Map();

// Request capture log (in-memory + chrome.storage.session so SW restarts keep the master)
let reqs = [];
const byReqId = new Map();
const refetching = new Set(); // T3: exclude the extension's own in-frame refetches
let reqsDirty = false;
let flushTimer = null;
let watchingRequests = false;

// In-memory per-tab poster/favicon cache and refusal cache (never persisted)
const assetCache = new Map(); // `${tabId}|${pageUrl}` -> Promise<{ poster, favicon, posterDataUrl, faviconDataUrl }>
const tabRefused = new Map(); // tabId -> { pageUrl, code, message }

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const reqsReady = chrome.storage.session
  .get(["reqs"])
  .then((s) => {
    if (Array.isArray(s.reqs) && s.reqs.length) reqs = trimReqs(s.reqs.concat(reqs), MAX_REQS);
  })
  .catch(() => {});

function scheduleFlush() {
  reqsDirty = true;
  if (flushTimer !== null) return;
  flushTimer = setTimeout(() => {
    flushTimer = null;
    if (!reqsDirty || !state.enabled) return;
    reqsDirty = false;
    void chrome.storage.session.set({ reqs: trimReqs(reqs, SESSION_REQS) }).catch(() => {});
  }, 1000);
}

// ---- webRequest listeners (detached whenever the toggle is off, decision 8) ---------------

function onBeforeSendHeaders(details) {
  if (!state.enabled || details.tabId < 0) return;
  if (!CAPTURE_TYPES.has(details.type)) return;
  const rKey = `${details.tabId}:${details.frameId}:${details.url}`;
  if (refetching.has(rKey)) return; // T3: ignore our own refetches
  const headers = {};
  for (const h of details.requestHeaders || []) {
    if (!HEADER_RE.test(h.name) || typeof h.value !== "string") continue;
    const low = h.name.toLowerCase();
    const canon =
      low === "referer" ? "Referer" : low === "origin" ? "Origin" : low === "user-agent" ? "User-Agent" : "Cookie";
    headers[canon] = h.value;
  }
  const entry = {
    url: details.url,
    tabId: details.tabId,
    frameId: details.frameId,
    documentId: details.documentId || "",
    type: details.type,
    t: details.timeStamp || Date.now(),
    headers,
    status: 0,
    ctype: "",
  };
  reqs.push(entry);
  if (reqs.length > MAX_REQS) reqs = trimReqs(reqs, SESSION_REQS);
  byReqId.set(details.requestId, entry);
  scheduleFlush();
}

function onCompleted(details) {
  const entry = byReqId.get(details.requestId);
  byReqId.delete(details.requestId);
  if (!entry) return;
  entry.status = details.statusCode || 0;
  const ct = (details.responseHeaders || []).find((h) => h.name.toLowerCase() === "content-type");
  entry.ctype = ct?.value || "";
  scheduleFlush();
}

function onErrorOccurred(details) {
  byReqId.delete(details.requestId);
}

function setWatchingRequests(on) {
  if (on && !watchingRequests) {
    watchingRequests = true;
    const filter = { urls: ["http://*/*", "https://*/*"] };
    chrome.webRequest.onBeforeSendHeaders.addListener(onBeforeSendHeaders, filter, ["requestHeaders", "extraHeaders"]);
    chrome.webRequest.onCompleted.addListener(onCompleted, filter, ["responseHeaders"]);
    chrome.webRequest.onErrorOccurred.addListener(onErrorOccurred, filter);
  } else if (!on && watchingRequests) {
    watchingRequests = false;
    chrome.webRequest.onBeforeSendHeaders.removeListener(onBeforeSendHeaders);
    chrome.webRequest.onCompleted.removeListener(onCompleted);
    chrome.webRequest.onErrorOccurred.removeListener(onErrorOccurred);
    reqs = [];
    byReqId.clear();
    assetCache.clear();
    tabRefused.clear();
    void chrome.storage.session.remove("reqs").catch(() => {});
  }
}

// Register synchronously on SW start so early page requests are never missed; setEnabled(false)
// detaches them if the stored preference is off.
setWatchingRequests(true);

chrome.tabs.onRemoved.addListener((tabId) => {
  reqs = reqs.filter((r) => r.tabId !== tabId);
  tabRefused.delete(tabId);
  for (const key of assetCache.keys()) {
    if (key.startsWith(`${tabId}|`)) assetCache.delete(key);
  }
  if (state.sent?.tabId === tabId) setState({ sent: { ...state.sent, tabClosed: true } });
  if (followTabState?.tabId === tabId) followTabState = null;
});

chrome.tabs.onActivated.addListener((info) => {
  if (activeLoad && activeLoad.fronted && info.tabId !== activeLoad.tabId) {
    activeLoad.userActed = true;
  }
  if (activeLoad && activeLoad.needsTab && info.tabId === activeLoad.tabId) {
    void triggerTabRevealedCapture(activeLoad);
  }
});

chrome.webNavigation.onCommitted.addListener((details) => {
  if (details.frameId !== 0) return;
  reqs = reqs.filter((r) => r.tabId !== details.tabId);
  tabRefused.delete(details.tabId);
  for (const key of assetCache.keys()) {
    if (key.startsWith(`${details.tabId}|`)) assetCache.delete(key);
  }
  scheduleFlush();
});

// ---- State, toolbar icon, tooltip and badge (design 3.1) ----------------------------------

function statusWord() {
  if (!state.enabled) return "Off";
  if (state.app === "down") return "App not running";
  if (state.pairing) return "Waiting for the app";
  if (!state.paired) return "Not connected";
  if (!state.online) return state.error ? "Not connected" : "Connecting...";
  if (
    state.loading?.needsClick ||
    state.loading?.needsTab ||
    state.tv?.phase === "needs_click" ||
    state.tv?.phase === "needs_tab"
  ) {
    return "Needs you";
  }
  return "Connected";
}

function publish() {
  for (const port of panels) port.postMessage({ type: "state", state });
}

function setState(changes) {
  Object.assign(state, changes);
  publish();
  if ("enabled" in changes) void paintIcon();
  void updateActionBadgeAndTitle();
}

async function updateActionBadgeAndTitle() {
  const title = `ChromecastPlaylist: ${statusWord()}`;
  await chrome.action.setTitle({ title }).catch(() => {});
  if (!state.enabled || state.app === "down") {
    await chrome.action.setBadgeText({ text: "" }).catch(() => {});
    return;
  }
  if (Date.now() < badgeCheckUntil) {
    await chrome.action.setBadgeBackgroundColor({ color: BADGE_OK_BG }).catch(() => {});
    await chrome.action.setBadgeTextColor({ color: "#ffffff" }).catch(() => {});
    await chrome.action.setBadgeText({ text: "✓" }).catch(() => {});
    return;
  }
  if (
    state.loading?.needsClick ||
    state.loading?.needsTab ||
    state.tv?.phase === "needs_click" ||
    state.tv?.phase === "needs_tab" ||
    (state.paired && !state.online && state.error)
  ) {
    await chrome.action.setBadgeBackgroundColor({ color: BADGE_WARN_BG }).catch(() => {});
    await chrome.action.setBadgeTextColor({ color: "#ffffff" }).catch(() => {});
    await chrome.action.setBadgeText({ text: "!" }).catch(() => {});
    return;
  }
  await chrome.action.setBadgeText({ text: "" }).catch(() => {});
}

function flashSentBadge() {
  badgeCheckUntil = Date.now() + 4000;
  if (badgeTimer !== null) clearTimeout(badgeTimer);
  void updateActionBadgeAndTitle();
  badgeTimer = setTimeout(() => {
    badgeTimer = null;
    badgeCheckUntil = 0;
    void updateActionBadgeAndTitle();
  }, 4000);
}

// ---- WebSocket connection & pairing (FT2.3) -----------------------------------------------

function send(ws, type, fields = {}) {
  if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ v: PROTOCOL, type, ...fields }));
}

function browserName() {
  const brands = (self.navigator.userAgentData?.brands || []).map((b) => b.brand).join(" ");
  if (/Brave/.test(brands) || self.navigator.brave) return "Brave";
  if (/Edge/.test(brands)) return "Edge";
  if (/Google Chrome/.test(brands)) return "Chrome";
  return "Chromium";
}

function open(onMessage, onClose) {
  const ws = new WebSocket(URL_WS);
  let opened = false;
  ws.onopen = () => {
    opened = true;
    setState({ app: "up" });
  };
  ws.onmessage = (event) => {
    let msg;
    try {
      msg = JSON.parse(event.data);
    } catch {
      return;
    }
    onMessage(ws, msg);
  };
  ws.onclose = () => onClose(opened);
  return { ws, sendWhenOpen: (type, fields) => ws.addEventListener("open", () => send(ws, type, fields)) };
}

function startKeepalive(ws) {
  stopKeepalive();
  keepalive = setInterval(() => send(ws, "ping"), KEEPALIVE_MS);
}

function stopKeepalive() {
  if (keepalive !== null) clearInterval(keepalive);
  keepalive = null;
}

async function stored() {
  const { token = "", enabled = true } = await chrome.storage.local.get(["token", "enabled"]);
  return { token, enabled };
}

function failPendingAcks(code) {
  for (const [id, entry] of pendingAcks) {
    clearTimeout(entry.timer);
    entry.resolve({ ok: false, code, message: "" });
    pendingAcks.delete(id);
  }
}

async function connect() {
  if (socket || pairSocket) return;
  const { token, enabled } = await stored();
  if (socket || pairSocket) return;
  setWatchingRequests(enabled);
  setState({ paired: Boolean(token), enabled });
  const opened = open(
    onSession,
    (wasOpen) => {
      if (socket?.ws !== opened.ws) return;
      lost(wasOpen);
    },
  );
  socket = opened;
  opened.sendWhenOpen("hello", { token, enabled, status_updates: true });
}

function onSession(ws, msg) {
  if (msg.type === "welcome") {
    setState({ online: true, error: null });
    startKeepalive(ws);
  } else if (msg.type === "stream_ack" && typeof msg.id === "string") {
    const waiter = pendingAcks.get(msg.id);
    if (waiter) {
      clearTimeout(waiter.timer);
      pendingAcks.delete(msg.id);
      waiter.resolve({
        ok: Boolean(msg.ok),
        code: msg.code ? String(msg.code) : null,
        message: msg.message ? String(msg.message) : "",
      });
    }
  } else if (msg.type === "tv_status") {
    setState({ tv: msg });
  } else if (msg.type === "load_episode") {
    void handleLoadEpisode(msg);
  } else if (msg.type === "show_tab" && typeof msg.tab_id === "number") {
    void focusSeriesTab(msg.tab_id);
  } else if (msg.type === "cancel_load") {
    void cancelActiveLoad(typeof msg.id === "string" ? msg.id : null, false);
  } else if (msg.type === "follow_tab") {
    if (msg.active && typeof msg.tab_id === "number") {
      followTabState = {
        tabId: msg.tab_id,
        originMasterUrl: state.sent?.masterUrl || "",
        originDocId: state.sent?.documentId || "",
      };
    } else {
      followTabState = null;
    }
  } else if (msg.type === "error") {
    if (msg.code === "webstream_not_connected") {
      void chrome.storage.local.remove("token");
      failPendingAcks("webstream_not_connected");
      void cancelActiveLoad(null, false);
      setState({ paired: false, online: false, sent: null, tv: null, loading: null, error: state.paired ? errorOf(msg) : null });
    } else {
      failPendingAcks(String(msg.code));
      setState({ error: errorOf(msg) });
    }
  }
}

function lost(wasOpen) {
  socket = null;
  stopKeepalive();
  const wasOnline = state.online;
  failPendingAcks(wasOpen ? "webstream_not_connected" : "app_down");
  setState({ online: false, app: wasOpen ? state.app : "down" });
  if (wasOnline && state.paired) setTimeout(() => void connect(), 500);
}

function errorOf(msg) {
  return { code: String(msg.code), message: String(msg.message || "") };
}

function pair() {
  if (pairSocket) return;
  cancelled = false;
  setState({ error: null });
  const opened = open(
    (ws, msg) => {
      if (socket?.ws === ws) {
        onSession(ws, msg);
      } else if (msg.type === "pair_code") {
        setState({ pairing: { code: String(msg.code), expiresAt: Date.now() + msg.expires_s * 1000 } });
      } else if (msg.type === "pair_result") {
        void chrome.storage.local.set({ token: String(msg.token) });
        detach()?.close();
        socket = opened;
        pairSocket = null;
        setState({ paired: true, online: true, pairing: null, error: null });
        send(ws, "state", { enabled: state.enabled });
        startKeepalive(ws);
      } else if (msg.type === "error") {
        setState({ pairing: null, error: cancelled ? null : errorOf(msg) });
      }
    },
    (wasOpen) => {
      if (pairSocket?.ws === opened.ws) {
        pairSocket = null;
        stopKeepalive();
        setState({ pairing: null, app: wasOpen ? state.app : "down" });
      } else if (socket?.ws === opened.ws) {
        lost(true);
      }
    },
  );
  pairSocket = opened;
  opened.sendWhenOpen("pair_request", { browser: browserName(), status_updates: true });
  startKeepalive(opened.ws);
}

function cancelPairing() {
  cancelled = true;
  if (pairSocket) send(pairSocket.ws, "pair_cancel");
  setState({ pairing: null });
}

function detach() {
  const ws = socket?.ws;
  socket = null;
  if (ws) ws.onmessage = null;
  return ws;
}

async function disconnect() {
  send(detach(), "unpair");
  stopKeepalive();
  failPendingAcks("webstream_not_connected");
  await cancelActiveLoad(null, false);
  await chrome.storage.local.remove("token");
  setState({ paired: false, online: false, sent: null, tv: null, loading: null, error: null });
}

async function setEnabled(enabled) {
  await chrome.storage.local.set({ enabled });
  setWatchingRequests(enabled);
  if (!enabled) await cancelActiveLoad(null, false);
  if (socket) send(socket.ws, "state", { enabled });
  setState({ enabled });
}

// Greyscale toolbar icon while off (design 3.1).
async function paintIcon() {
  if (state.enabled) {
    await chrome.action.setIcon({ path: { 16: "icons/app-16.png", 32: "icons/app-32.png" } });
    return;
  }
  if (iconOff === null) {
    iconOff = {};
    for (const size of [16, 32]) {
      const blob = await (await fetch(chrome.runtime.getURL(`icons/app-${size}.png`))).blob();
      const canvas = new OffscreenCanvas(size, size);
      const ctx = canvas.getContext("2d");
      ctx.drawImage(await createImageBitmap(blob), 0, 0, size, size);
      const image = ctx.getImageData(0, 0, size, size);
      const px = image.data;
      for (let i = 0; i < px.length; i += 4) {
        const grey = Math.round(0.299 * px[i] + 0.587 * px[i + 1] + 0.114 * px[i + 2]);
        px[i] = px[i + 1] = px[i + 2] = grey;
      }
      iconOff[size] = image;
    }
  }
  await chrome.action.setIcon({ imageData: iconOff });
}

// ---- Poster & favicon fetch + WebP/PNG transcode (design 4.3a & 10.7) ---------------------

function bytesToBase64(bytes) {
  let bin = "";
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    bin += String.fromCharCode(...bytes.subarray(i, i + chunk));
  }
  return btoa(bin);
}

async function fetchImageBlob(url, maxBytes, timeoutMs) {
  const resp = await fetch(url, {
    credentials: "omit",
    cache: "force-cache",
    signal: AbortSignal.timeout(timeoutMs),
  });
  if (!resp.ok) return null;
  const ct = (resp.headers.get("content-type") || "").toLowerCase();
  if (ct && !ct.startsWith("image/") && !url.startsWith("data:image/")) return null;
  const buf = await resp.arrayBuffer();
  if (!buf.byteLength || buf.byteLength > maxBytes) return null;
  return new Blob([buf], { type: ct.split(";")[0] || "image/png" });
}

async function encodePosterCandidate(candidate) {
  try {
    const blob = await fetchImageBlob(candidate.url, MAX_POSTER_FETCH_BYTES, 3000);
    if (!blob) return null;
    const bmp = await createImageBitmap(blob);
    try {
      if (bmp.width < 64 || bmp.height < 64) return null;
      // BF7.3.2: some sites put the show's wide banner in JSON-LD; a poster is never landscape.
      if (candidate.source === "jsonld" && bmp.width > bmp.height) return null;
      const scale = Math.min(1, 320 / bmp.width, 480 / bmp.height);
      const w = Math.max(32, Math.round(bmp.width * scale));
      const h = Math.max(32, Math.round(bmp.height * scale));
      const canvas = new OffscreenCanvas(w, h);
      const ctx = canvas.getContext("2d");
      ctx.drawImage(bmp, 0, 0, w, h);
      for (const quality of [0.82, 0.6]) {
        const out = await canvas.convertToBlob({ type: "image/webp", quality });
        if (out.size <= MAX_POSTER_OUT_BYTES) {
          const data = bytesToBase64(new Uint8Array(await out.arrayBuffer()));
          return {
            wire: { type: "image/webp", data, source: candidate.source },
            dataUrl: `data:image/webp;base64,${data}`,
          };
        }
      }
    } finally {
      bmp.close();
    }
  } catch {
    // skip broken/unreadable image
  }
  return null;
}

async function encodeFavicon(url) {
  if (!url) return null;
  try {
    const blob = await fetchImageBlob(url, MAX_FAVICON_FETCH_BYTES, 1500);
    if (!blob) return null;
    const bmp = await createImageBitmap(blob);
    try {
      if (bmp.width < 16 || bmp.height < 16) return null;
      const scale = Math.min(1, 32 / bmp.width, 32 / bmp.height);
      const w = Math.max(16, Math.round(bmp.width * scale));
      const h = Math.max(16, Math.round(bmp.height * scale));
      const canvas = new OffscreenCanvas(w, h);
      const ctx = canvas.getContext("2d");
      ctx.drawImage(bmp, 0, 0, w, h);
      const out = await canvas.convertToBlob({ type: "image/png" });
      if (out.size <= MAX_FAVICON_OUT_BYTES) {
        const data = bytesToBase64(new Uint8Array(await out.arrayBuffer()));
        return {
          wire: { type: "image/png", data },
          dataUrl: `data:image/png;base64,${data}`,
        };
      }
    } finally {
      bmp.close();
    }
  } catch {
    // skip broken favicon
  }
  return null;
}

function startAssetLookup(tabId, pageInfo) {
  if (!pageInfo?.page_url) return Promise.resolve({ poster: null, favicon: null, posterDataUrl: null, faviconDataUrl: null });
  const posters = pageInfo.posters || [];
  const favUrl = pageInfo.favicon_url || "";
  if (!posters.length && !favUrl) {
    return Promise.resolve({ poster: null, favicon: null, posterDataUrl: null, faviconDataUrl: null });
  }
  const key = `${tabId}|${pageInfo.page_url}|${posters.map((p) => p.url).join(",")}|${favUrl}`;
  const existing = assetCache.get(key);
  if (existing) return existing;
  const promise = (async () => {
    let poster = null;
    for (const candidate of posters) {
      poster = await encodePosterCandidate(candidate);
      if (poster) break;
    }
    const favicon = await encodeFavicon(favUrl);
    return {
      poster: poster?.wire || null,
      posterDataUrl: poster?.dataUrl || null,
      favicon: favicon?.wire || null,
      faviconDataUrl: favicon?.dataUrl || null,
    };
  })();
  assetCache.set(key, promise);
  return promise;
}

// ---- Capture pipeline (FT2.4) -------------------------------------------------------------

async function frameFetch(tabId, frameId, url) {
  const key = `${tabId}:${frameId}:${url}`;
  refetching.add(key);
  try {
    return await chrome.tabs.sendMessage(tabId, { type: "fetch", url }, { frameId }).catch(() => null);
  } finally {
    setTimeout(() => refetching.delete(key), 250);
  }
}

async function getPageInfo(tabId) {
  return chrome.tabs.sendMessage(tabId, { type: "page_info" }, { frameId: 0 }).catch(() => null);
}

function recordExtensionNav(url) {
  if (!url) return;
  const key = normaliseUrl(url);
  const times = extensionNavTimes.get(key) || [];
  times.push(Date.now());
  if (times.length > 20) times.shift();
  extensionNavTimes.set(key, times);
}

function isOnlyExtensionVisit(url, visits, ignore) {
  const key = normaliseUrl(url, ignore);
  const ownTimes = extensionNavTimes.get(normaliseUrl(url)) || extensionNavTimes.get(key);
  if (!ownTimes || !ownTimes.length || !visits.length) return false;
  return visits.every((v) => ownTimes.some((t) => Math.abs((v.visitTime || 0) - t) <= 6000));
}

async function applyHistoryMarks(pageUrl, episodes) {
  if (!episodes.length) return episodes;
  const urls = episodes.map((e) => e.url).filter(Boolean);
  if (!urls.length) return episodes;
  let host = "";
  try {
    host = new URL(pageUrl).hostname.replace(/^www\./, "");
  } catch {
    return episodes;
  }
  const ignore = constantParams(urls);
  let seen = new Set();
  try {
    const items = await chrome.history.search({ text: host, startTime: 0, maxResults: 10000 });
    seen = new Set(items.filter((h) => h.url).map((h) => normaliseUrl(h.url, ignore)));
  } catch {
    // ignore history error
  }
  const out = [];
  for (const ep of episodes) {
    let opened = false;
    if (ep.url) {
      const norm = normaliseUrl(ep.url, ignore);
      const hasOwn = extensionNavTimes.has(normaliseUrl(ep.url)) || extensionNavTimes.has(norm);
      if (seen.has(norm) && !hasOwn) {
        opened = true;
      } else {
        try {
          const visits = await chrome.history.getVisits({ url: ep.url });
          opened = visits.length > 0 && !isOnlyExtensionVisit(ep.url, visits, ignore);
        } catch {
          opened = false;
        }
      }
    }
    out.push({ ...ep, opened });
  }
  return out;
}

async function inspectFrameOnce(tabId, frameId, documentId, video) {
  await reqsReady;
  const inFrame = reqs.filter(
    (r) => r.tabId === tabId && r.frameId === frameId && (!documentId || !r.documentId || r.documentId === documentId),
  );
  const trackUrls = (video?.tracks || []).map((t) => t.url);
  const candidateUrls = selectCandidateUrls(inFrame, trackUrls, 40);

  const masters = [];
  const mediaUrls = [];
  const subUrls = []; // { url, format }
  const thumbUrls = new Set();
  const dashUrls = [];
  const texts = {};

  for (const url of candidateUrls) {
    const res = await frameFetch(tabId, frameId, url);
    if (!res || res.status !== 200 || typeof res.text !== "string") continue;
    texts[url] = res.text;
    const kind = classifyText(res.text);
    if (kind === "hls_master") masters.push(url);
    else if (kind === "hls_media") mediaUrls.push(url);
    else if (kind === "thumbnail_vtt") thumbUrls.add(url);
    else if (kind === "sub_vtt") subUrls.push({ url, format: "vtt" });
    else if (kind === "sub_srt") subUrls.push({ url, format: "srt" });
    else if (kind === "sub_ass") subUrls.push({ url, format: "ass" });
    else if (kind === "dash") dashUrls.push(url);
  }

  // Check DASH DRM (L9)
  for (const u of dashUrls) {
    if (isDashDrm(texts[u])) return { drm: true };
  }

  // Pick master using T1 ranking (segment activity + duration match)
  let picked = null;
  let variants = [];
  let audioRenditions = [];
  let hlsSubtitles = [];

  if (masters.length) {
    const ranked = rankMasters({
      masters,
      mediaUrls,
      texts,
      inFrame,
      videoDuration: video?.duration || null,
      now: Date.now(),
    });
    const top = ranked[0];
    if (top.drm) return { drm: true };
    // Also inspect first variant playlist if none of its child playlists was fetched yet
    if (top.parsed.variants.length && !top.hasChildMedia) {
      const probe = await frameFetch(tabId, frameId, top.parsed.variants[0].url);
      if (probe?.status === 200 && hasDrmKey(probe.text)) return { drm: true };
    }
    const req = inFrame.filter((r) => r.url === top.url).at(-1);
    picked = { kind: "hls", url: top.url, headers: req?.headers || {} };
    variants = top.parsed.variants;
    // BF7.5: mark the rendition the page's player plays, so the app casts the same audio.
    const playing = pageAudioChoice(top.parsed.audioRenditions, mediaUrls, texts, inFrame);
    audioRenditions = top.parsed.audioRenditions.map((a) => ({ ...a, active: a.url !== null && a.url === playing }));
    hlsSubtitles = top.parsed.subtitles;
  } else if (mediaUrls.length) {
    const lastMedia = mediaUrls.at(-1);
    const mp = parseMediaPlaylist(texts[lastMedia] || "", lastMedia);
    if (mp.drm) return { drm: true };
    const req = inFrame.filter((r) => r.url === lastMedia).at(-1);
    picked = { kind: "hls_media", url: lastMedia, headers: req?.headers || {} };
  } else if (video?.src && /^https?:/.test(video.src)) {
    const req = inFrame.filter((r) => r.url === video.src).at(-1);
    let headers = req?.headers || {};
    if (!headers.Referer) {
      const frame = await chrome.webNavigation.getFrame({ tabId, frameId }).catch(() => null);
      if (frame?.url && /^https?:/.test(frame.url)) headers = { ...headers, Referer: frame.url };
    }
    picked = { kind: "file", url: video.src, headers };
  }

  if (!picked) return null;

  // Combine subtitles with labels, skipping every #xywh= thumbnail VTT
  const subtitles = [];
  const subSeen = new Set();
  const addSub = (item) => {
    if (!item.url || thumbUrls.has(item.url) || subSeen.has(item.url)) return;
    subSeen.add(item.url);
    subtitles.push(item);
  };

  for (const t of video?.tracks || []) {
    if (thumbUrls.has(t.url)) continue;
    const guessed = subtitleLabelFromUrl(t.url);
    addSub({
      url: t.url,
      label: t.label || langLabel(t.language) || guessed.label,
      language: t.language || guessed.language,
      format: /\.srt(\?|$)/i.test(t.url) ? "srt" : /\.(ass|ssa)(\?|$)/i.test(t.url) ? "ass" : "vtt",
      default: Boolean(t.default),
    });
  }
  for (const s of hlsSubtitles) {
    addSub(s);
  }
  for (const s of subUrls) {
    const guessed = subtitleLabelFromUrl(s.url);
    const matchedTrack = (video?.textTracks || []).find(
      (t) => t.language && guessed.language && t.language.toLowerCase().startsWith(guessed.language),
    );
    addSub({
      url: s.url,
      label: matchedTrack?.label || guessed.label,
      language: matchedTrack?.language || guessed.language,
      format: s.format,
      default: false,
    });
  }

  // BF7.5: mark the subtitle the page shows, so the app turns the same one on.
  const shown = pageSubtitleChoice(subtitles, inFrame, video?.textTracks || []);
  for (const s of subtitles) s.active = s.url === shown;

  return { drm: false, picked, variants, audioRenditions, subtitles };
}

function sendStreamAndWait(payload) {
  return new Promise((resolve) => {
    if (!socket || socket.ws.readyState !== WebSocket.OPEN) {
      resolve({ ok: false, code: state.app === "down" ? "app_down" : "webstream_not_connected", message: "" });
      return;
    }
    const id = `s${++msgSeq}-${Date.now().toString(36)}`;
    const timer = setTimeout(() => {
      pendingAcks.delete(id);
      resolve({ ok: false, code: "timeout", message: "Couldn't send. Try again." });
    }, STREAM_ACK_MS);
    pendingAcks.set(id, { resolve, timer });
    send(socket.ws, "stream", { id, ...payload });
  });
}

async function captureAndSend(tabId, frameId, documentId, video, { fromLoad = false } = {}) {
  if (!state.enabled) return { ok: false, code: "off", message: "" };
  if (video?.drm) {
    const pageInfo = await getPageInfo(tabId);
    tabRefused.set(tabId, {
      pageUrl: pageInfo?.page_url || "",
      code: "webstream_protected",
      message: "This video uses copy protection (DRM), so it can't be cast.",
    });
    return {
      ok: false,
      code: "webstream_protected",
      message: "This video uses copy protection (DRM), so it can't be cast.",
    };
  }
  if (state.app === "down") return { ok: false, code: "app_down", message: "App not running" };
  if (!state.paired || !state.online) {
    return { ok: false, code: "webstream_not_connected", message: "Connect the extension first" };
  }

  // Collect page info and start/join poster lookup early
  const pageInfo = await getPageInfo(tabId);
  const tab = await chrome.tabs.get(tabId).catch(() => null);
  const pageUrl = pageInfo?.page_url || tab?.url || "";
  if (!/^https?:/.test(pageUrl)) {
    return { ok: false, code: "webstream_no_stream", message: "No video stream was found." };
  }
  const assetsPromise = pageInfo ? startAssetLookup(tabId, pageInfo) : Promise.resolve(null);

  // Poll up to 3 s if the stream has not been requested yet (design 3.5 B4)
  const deadline = Date.now() + NO_STREAM_WAIT_MS;
  let captured = await inspectFrameOnce(tabId, frameId, documentId, video);
  while (!captured && Date.now() < deadline) {
    await sleep(400);
    captured = await inspectFrameOnce(tabId, frameId, documentId, video);
  }
  if (!captured) {
    return {
      ok: false,
      code: "webstream_no_stream",
      message: "No video stream was found. Play the video in your browser first, then press Send to app again.",
    };
  }
  if (captured.drm) {
    tabRefused.set(tabId, {
      pageUrl,
      code: "webstream_protected",
      message: "This video uses copy protection (DRM), so it can't be cast.",
    });
    return {
      ok: false,
      code: "webstream_protected",
      message: "This video uses copy protection (DRM), so it can't be cast.",
    };
  }

  const episodes = await applyHistoryMarks(pageUrl, pageInfo?.episodes || []);
  const assets = await Promise.race([assetsPromise, sleep(POSTER_WAIT_MS).then(() => null)]);
  const domain = pageInfo?.domain || new URL(pageUrl).hostname.toLowerCase();
  const metadata = {
    title: pageInfo?.metadata?.title || domain,
    season: pageInfo?.metadata?.season ?? null,
    episode: pageInfo?.metadata?.episode ?? null,
    episode_title: pageInfo?.metadata?.episode_title ?? null,
    audio_label: pageInfo?.metadata?.audio_label ?? null,
    duration_s: video?.duration ?? null,
  };

  const payload = {
    tab_id: tabId,
    page_url: pageUrl,
    domain,
    kind: captured.picked.kind,
    master_url: captured.picked.url,
    headers: captured.picked.headers,
    variants: captured.variants,
    audio_renditions: captured.audioRenditions,
    subtitles: captured.subtitles,
    server_label: pageInfo?.server_label ?? null,
    metadata,
    episodes,
    poster: assets?.poster || null,
    favicon: assets?.favicon || null,
  };

  const ack = await sendStreamAndWait(payload);
  if (ack.ok) {
    if (!fromLoad) {
      await cancelActiveLoad(null, false);
      if (
        state.tv &&
        (state.tv.phase === "needs_click" || state.tv.phase === "needs_tab" || state.tv.phase === "switching")
      ) {
        setState({ tv: { ...state.tv, phase: "ready", target_episode: null, switch_step: null } });
      }
    }
    tabRefused.delete(tabId);
    flashSentBadge();
    setState({
      sent: {
        tabId,
        tabClosed: false,
        pageUrl,
        domain,
        metadata,
        posterDataUrl: assets?.posterDataUrl || null,
        faviconDataUrl: assets?.faviconDataUrl || null,
        sentAt: Date.now(),
        masterUrl: captured.picked.url,
        documentId: documentId || "",
      },
    });
    return { ok: true };
  }
  if (ack.code === "webstream_browser_only" || ack.code === "webstream_protected") {
    tabRefused.set(tabId, { pageUrl, code: ack.code, message: ack.message });
  }
  return ack;
}

async function findBestVideoInTab(tabId) {
  const frames = await chrome.webNavigation.getAllFrames({ tabId }).catch(() => []);
  const all = [];
  for (const f of frames) {
    const res = await chrome.tabs.sendMessage(tabId, { type: "videos" }, { frameId: f.frameId }).catch(() => null);
    for (const v of res?.videos || []) {
      all.push({ frameId: f.frameId, documentId: f.documentId || "", video: v });
    }
  }
  if (!all.length) return null;
  const byArea = (a, b) => b.video.w * b.video.h - a.video.w * a.video.h;
  const playing = all.filter((x) => !x.video.paused && x.video.played).sort(byArea);
  if (playing.length) return playing[0];
  const played = all.filter((x) => x.video.played || x.video.drm).sort(byArea);
  if (played.length) return played[0];
  return null;
}

async function sendFromTab(tabId) {
  const best = await findBestVideoInTab(tabId);
  if (!best) {
    return {
      ok: false,
      code: "webstream_no_stream",
      message: "No video stream was found. Play the video in your browser first, then press Send to app again.",
    };
  }
  const result = await captureAndSend(tabId, best.frameId, best.documentId, best.video);
  await chrome.tabs
    .sendMessage(tabId, { type: "button_state", videoId: best.video.id, result }, { frameId: best.frameId })
    .catch(() => {});
  return result;
}

async function probeTab(requestedTabId) {
  let tab = null;
  if (typeof requestedTabId === "number") {
    tab = await chrome.tabs.get(requestedTabId).catch(() => null);
  } else {
    const [active] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
    tab = active || null;
  }
  if (!tab || !tab.url || !/^https?:/.test(tab.url)) {
    return { hasVideo: false, tabId: tab?.id ?? null };
  }
  const best = await findBestVideoInTab(tab.id);
  const pageInfo = await getPageInfo(tab.id);
  const refused = tabRefused.get(tab.id);
  const refusedHere = refused && (!refused.pageUrl || refused.pageUrl === tab.url) ? refused : null;
  const hasDrm = Boolean(best?.video?.drm || refusedHere?.code === "webstream_protected");
  const browserOnly = refusedHere?.code === "webstream_browser_only";
  const isSentTab = Boolean(state.sent && state.sent.tabId === tab.id && state.sent.pageUrl === tab.url);

  let assets = null;
  if ((best || isSentTab) && pageInfo && !hasDrm && !browserOnly) {
    const lookup = startAssetLookup(tab.id, pageInfo);
    assets = await Promise.race([lookup, sleep(250).then(() => null)]);
  }

  return {
    tabId: tab.id,
    pageUrl: tab.url,
    domain: pageInfo?.domain || new URL(tab.url).hostname.toLowerCase(),
    metadata: pageInfo?.metadata || { title: tab.title || new URL(tab.url).hostname },
    hasVideo: Boolean(best),
    hasDrm,
    browserOnly,
    refusalMessage: refusedHere?.message || "",
    isSentTab,
    posterDataUrl: assets?.posterDataUrl || (isSentTab ? state.sent?.posterDataUrl : null) || null,
    faviconDataUrl: assets?.faviconDataUrl || (isSentTab ? state.sent?.faviconDataUrl : null) || null,
  };
}

// ---- FT2.7: Episode switching, bring-to-front, pause/mute & follow-tab --------------------

function noticeProgressText(epNum) {
  return epNum != null
    ? `Loading episode ${epNum} for ChromecastPlaylist. You go back to your tab in a moment.`
    : "Loading the next episode for ChromecastPlaylist. You go back to your tab in a moment.";
}

function noticeWarnText(epNum) {
  return epNum != null
    ? `Press play to continue episode ${epNum} on the TV.`
    : "Press play to continue the next episode on the TV.";
}

async function sendToAllFrames(tabId, msg) {
  const frames = await chrome.webNavigation.getAllFrames({ tabId }).catch(() => []);
  const results = [];
  for (const f of frames) {
    const res = await chrome.tabs.sendMessage(tabId, msg, { frameId: f.frameId }).catch(() => null);
    results.push({ frameId: f.frameId, documentId: f.documentId || "", res });
  }
  return results;
}

async function pauseAndMuteTab(tabId) {
  await sendToAllFrames(tabId, { type: "pause_and_mute" });
}

async function showTabNotice(tabId, text, tone) {
  await chrome.tabs.sendMessage(tabId, { type: "show_notice", text, tone }, { frameId: 0 }).catch(() => {});
}

async function hideTabNotice(tabId) {
  await chrome.tabs.sendMessage(tabId, { type: "hide_notice" }, { frameId: 0 }).catch(() => {});
}

async function focusSeriesTab(tabId) {
  const tab = await chrome.tabs.get(tabId).catch(() => null);
  if (!tab) return;
  const win = await chrome.windows.get(tab.windowId).catch(() => null);
  if (win?.state === "minimized") {
    await chrome.windows.update(tab.windowId, { state: "normal", focused: true }).catch(() => {});
  } else {
    await chrome.windows.update(tab.windowId, { focused: true }).catch(() => {});
  }
  await chrome.tabs.update(tab.id, { active: true }).catch(() => {});
}

async function waitForTabComplete(tabId, timeoutMs = NAV_WAIT_MS) {
  const current = await chrome.tabs.get(tabId).catch(() => null);
  if (!current) return;
  return new Promise((resolve) => {
    let settled = false;
    const done = () => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      chrome.tabs.onUpdated.removeListener(onUpd);
      resolve();
    };
    const onUpd = (id, info) => {
      if (id === tabId && info.status === "complete") done();
    };
    const timer = setTimeout(done, timeoutMs);
    chrome.tabs.onUpdated.addListener(onUpd);
  });
}

async function restorePreviousFocus(load) {
  if (!load.fronted || load.userActed) return;
  if (load.prevTabId != null && load.prevTabId !== load.tabId) {
    await chrome.tabs.update(load.prevTabId, { active: true }).catch(() => {});
  }
  if (load.prevWindowId != null) {
    if (load.prevWindowState === "minimized") {
      await chrome.windows.update(load.prevWindowId, { state: "minimized" }).catch(() => {});
    } else if (load.prevWindowId !== load.seriesWindowId) {
      await chrome.windows.update(load.prevWindowId, { focused: true }).catch(() => {});
    }
  }
}

async function tryCaptureAnyFrame(tabId, { requireDifferentFrom = null, elapsedMs = 0 } = {}) {
  const frames = await chrome.webNavigation.getAllFrames({ tabId }).catch(() => []);
  const withVideo = [];
  const withoutVideo = [];
  for (const f of frames) {
    const res = await chrome.tabs.sendMessage(tabId, { type: "videos" }, { frameId: f.frameId }).catch(() => null);
    const vids = res?.videos || [];
    if (vids.length) {
      for (const v of vids) {
        withVideo.push({ frameId: f.frameId, documentId: f.documentId || "", video: v, area: v.w * v.h });
      }
    } else {
      withoutVideo.push({ frameId: f.frameId, documentId: f.documentId || "", video: null, area: 0 });
    }
  }
  // Prefer the largest visible video (main player over small ad decoys, design 3.5 / spike Q2).
  withVideo.sort((a, b) => b.area - a.area);
  const largestArea = withVideo.length ? withVideo[0].area : 0;
  const candidates = [...withVideo, ...withoutVideo];
  for (const c of candidates) {
    // While the main player is still loading (first 3 s), do not grab a much smaller decoy video.
    if (largestArea > 0 && c.area < largestArea * 0.5 && elapsedMs < 3000) continue;
    const cap = await inspectFrameOnce(tabId, c.frameId, c.documentId, c.video);
    if (!cap) continue;
    if (cap.drm) return { drm: true, frame: c };
    if (
      requireDifferentFrom &&
      cap.picked.url === requireDifferentFrom.masterUrl &&
      (!c.documentId || c.documentId === requireDifferentFrom.documentId)
    ) {
      continue;
    }
    return { drm: false, captured: cap, frame: c };
  }
  return null;
}

async function finishLoadCapture(load, found) {
  if (load.cancelled || activeLoad !== load) return false;
  if (found.drm) {
    await hideTabNotice(load.tabId);
    await restorePreviousFocus(load);
    if (socket && load.id && !load.refresh) {
      send(socket.ws, "switch_status", { id: load.id, status: "failed", code: "webstream_protected" });
    }
    if (activeLoad === load) {
      activeLoad = null;
      setState({ loading: null });
    }
    return true;
  }
  await pauseAndMuteTab(load.tabId);
  await hideTabNotice(load.tabId);
  if (socket && load.id && !load.refresh) {
    send(socket.ws, "switch_progress", { id: load.id, step: "starting" });
  }
  setState({
    loading: state.loading ? { ...state.loading, step: "starting", needsClick: false, needsTab: false } : null,
  });

  const { frame } = found;
  const result = await captureAndSend(load.tabId, frame.frameId, frame.documentId, frame.video, { fromLoad: true });
  await pauseAndMuteTab(load.tabId);
  await restorePreviousFocus(load);
  if (activeLoad === load) {
    activeLoad = null;
    setState({ loading: null });
  }
  if (!result.ok && socket && load.id && !load.refresh) {
    send(socket.ws, "switch_status", {
      id: load.id,
      status: "failed",
      code: result.code || "webstream_no_stream",
    });
  }
  return true;
}

async function cancelActiveLoad(id, notifyApp) {
  const load = activeLoad;
  if (load && (!id || load.id === id)) {
    load.cancelled = true;
    activeLoad = null;
    await hideTabNotice(load.tabId);
    if (notifyApp && socket && load.id && !load.refresh) {
      send(socket.ws, "switch_status", { id: load.id, status: "cancelled" });
    }
    setState({ loading: null });
  }
  if (!id) followTabState = null;
}

async function triggerTabRevealedCapture(load) {
  if (!load || load.cancelled || activeLoad !== load || load.completing) return;
  load.needsTab = false;
  setState({ loading: state.loading ? { ...state.loading, needsTab: false, step: "capturing" } : null });
  await sendToAllFrames(load.tabId, { type: "start_player_muted", tryClick: true });
  const deadline = Date.now() + 4000;
  while (!load.cancelled && activeLoad === load && Date.now() < deadline) {
    const found = await tryCaptureAnyFrame(load.tabId);
    if (found) {
      load.completing = true;
      await finishLoadCapture(load, found);
      return;
    }
    await sleep(LOAD_POLL_MS);
  }
}

async function handleLoadEpisode(msg) {
  if (!state.enabled) return;
  await cancelActiveLoad(null, false);
  followTabState = null;

  const id = typeof msg.id === "string" ? msg.id : "";
  const refresh = Boolean(msg.refresh);
  const showTab = msg.show_tab !== false;
  const epNum = typeof msg.episode_number === "number" ? msg.episode_number : null;
  const epTitle = typeof msg.episode_title === "string" ? msg.episode_title : null;
  const targetUrl = typeof msg.url === "string" && /^https?:/.test(msg.url) ? msg.url : null;
  const nextControl = Boolean(msg.next_control);

  // Remember the user's current tab and window before touching focus (design 3.7).
  const [prevTab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true }).catch(() => []);
  const prevWin = prevTab?.windowId != null ? await chrome.windows.get(prevTab.windowId).catch(() => null) : null;

  const load = {
    id,
    refresh,
    cancelled: false,
    completing: false,
    tabId: typeof msg.tab_id === "number" ? msg.tab_id : (state.sent?.tabId ?? -1),
    seriesWindowId: null,
    prevTabId: prevTab?.id ?? null,
    prevWindowId: prevTab?.windowId ?? null,
    prevWindowState: prevWin?.state || "normal",
    userActed: false,
    fronted: false,
    needsClick: false,
    needsTab: false,
    episodeNumber: epNum,
    episodeTitle: epTitle,
    showTab,
    originMasterUrl: state.sent?.masterUrl || "",
    originDocId: state.sent?.documentId || "",
  };
  activeLoad = load;

  if (!refresh) {
    setState({
      loading: { id, tabId: load.tabId, episodeNumber: epNum, episodeTitle: epTitle, step: "opened", needsClick: false, needsTab: false, showTab },
    });
    if (socket && id) send(socket.ws, "switch_progress", { id, step: "opened" });
  }

  let tab = load.tabId >= 0 ? await chrome.tabs.get(load.tabId).catch(() => null) : null;
  let requireDiff = null;

  if (targetUrl) {
    recordExtensionNav(targetUrl);
    if (tab) {
      const done = waitForTabComplete(tab.id);
      await chrome.tabs.update(tab.id, { url: targetUrl }).catch(() => null);
      await done;
    } else {
      const createOpts = { url: targetUrl, active: false };
      if (load.prevWindowId != null) createOpts.windowId = load.prevWindowId;
      tab = await chrome.tabs.create(createOpts).catch(() => null);
      if (!tab) {
        if (socket && id && !refresh) send(socket.ws, "switch_status", { id, status: "failed", code: "webstream_no_stream" });
        if (activeLoad === load) {
          activeLoad = null;
          setState({ loading: null });
        }
        return;
      }
      load.tabId = tab.id;
      await waitForTabComplete(tab.id);
    }
  } else if (tab && (nextControl || epNum != null || msg.episode_label)) {
    const clicked = await chrome.tabs
      .sendMessage(
        tab.id,
        {
          type: "click_next_control",
          episode_number: epNum,
          episode_label: msg.episode_label ?? null,
          allow_next: nextControl,
        },
        { frameId: 0 },
      )
      .catch(() => null);
    if (!clicked?.clicked) {
      followTabState = { tabId: tab.id, originMasterUrl: load.originMasterUrl, originDocId: load.originDocId };
      if (socket && id && !refresh) send(socket.ws, "switch_status", { id, status: "needs_pick" });
      if (activeLoad === load) {
        activeLoad = null;
        setState({ loading: null });
      }
      return;
    }
    requireDiff = { masterUrl: load.originMasterUrl, documentId: load.originDocId };
    await sleep(400);
  } else {
    followTabState = tab
      ? { tabId: tab.id, originMasterUrl: load.originMasterUrl, originDocId: load.originDocId }
      : null;
    if (socket && id && !refresh) send(socket.ws, "switch_status", { id, status: "needs_pick" });
    if (activeLoad === load) {
      activeLoad = null;
      setState({ loading: null });
    }
    return;
  }

  if (load.cancelled || activeLoad !== load) return;
  tab = await chrome.tabs.get(load.tabId).catch(() => null);
  if (!tab) return;
  load.seriesWindowId = tab.windowId;

  if (!refresh) {
    setState({
      loading: { id, tabId: load.tabId, episodeNumber: epNum, episodeTitle: epTitle, step: "capturing", needsClick: false, needsTab: false, showTab },
    });
    if (socket && id) send(socket.ws, "switch_progress", { id, step: "capturing" });
  }

  // First try muted start where the tab already is (captures eager players in background).
  await sendToAllFrames(load.tabId, { type: "start_player_muted", tryClick: true });
  await sleep(EAGER_CAPTURE_WAIT_MS);
  if (load.cancelled || activeLoad !== load) return;

  let found = await tryCaptureAnyFrame(load.tabId, { requireDifferentFrom: requireDiff, elapsedMs: 0 });
  if (found) {
    load.completing = true;
    await finishLoadCapture(load, found);
    return;
  }

  // Determine whether the series tab is currently hidden (background tab or minimised window).
  const curTab = await chrome.tabs.get(load.tabId).catch(() => null);
  const curWin = curTab ? await chrome.windows.get(curTab.windowId).catch(() => null) : null;
  const isHidden = Boolean(!curTab?.active || !curWin?.focused || curWin?.state === "minimized");

  if (isHidden && showTab) {
    await showTabNotice(load.tabId, noticeProgressText(epNum), "progress");
    if (curWin?.state === "minimized") {
      await chrome.windows.update(curTab.windowId, { state: "normal", focused: true }).catch(() => {});
    } else if (curTab) {
      await chrome.windows.update(curTab.windowId, { focused: true }).catch(() => {});
    }
    await chrome.tabs.update(load.tabId, { active: true }).catch(() => {});
    load.fronted = true;
    await sleep(250);
    await sendToAllFrames(load.tabId, { type: "start_player_muted", tryClick: true });
  } else if (!isHidden) {
    await showTabNotice(load.tabId, noticeProgressText(epNum), "progress");
  }

  // Poll up to LOAD_HARD_LIMIT_MS (8 s, design 3.7) for a capturable stream.
  const startedAt = Date.now();
  const limitMs = await chrome.storage.session
    .get(["testLoadLimitMs"])
    .then((s) => (typeof s.testLoadLimitMs === "number" && s.testLoadLimitMs > 0 ? s.testLoadLimitMs : LOAD_HARD_LIMIT_MS))
    .catch(() => LOAD_HARD_LIMIT_MS);
  let nudged = false;
  while (!load.cancelled && activeLoad === load && Date.now() - startedAt < limitMs) {
    // After 2 s on next_control, accept any playing stream even if test fixture reuses URL.
    const elapsedMs = Date.now() - startedAt;
    const diffCheck = requireDiff && elapsedMs < 2000 ? requireDiff : null;
    found = await tryCaptureAnyFrame(load.tabId, { requireDifferentFrom: diffCheck, elapsedMs });
    if (found) {
      load.completing = true;
      await finishLoadCapture(load, found);
      return;
    }
    if (!nudged && Date.now() - startedAt >= 1500) {
      nudged = true;
      await sendToAllFrames(load.tabId, { type: "start_player_muted", tryClick: true });
    }
    await sleep(LOAD_POLL_MS);
  }

  if (load.cancelled || activeLoad !== load) return;

  // Hard limit reached without capture: needs_tab (hidden + show_tab off) or needs_click (keep tab in front).
  if (isHidden && !showTab && !load.fronted) {
    load.needsTab = true;
    setState({ loading: state.loading ? { ...state.loading, needsTab: true } : null });
    if (socket && id && !refresh) send(socket.ws, "switch_status", { id, status: "needs_tab" });
  } else {
    load.needsClick = true;
    // Decision 3: when a real click is needed, the series tab stays in front (do not restore).
    load.fronted = false;
    await showTabNotice(load.tabId, noticeWarnText(epNum), "warn");
    setState({ loading: state.loading ? { ...state.loading, needsClick: true } : null });
    if (socket && id && !refresh) send(socket.ws, "switch_status", { id, status: "needs_click" });
  }
}

// ---- Listeners: content scripts, shortcut, panel port, alarms -----------------------------

chrome.runtime.onMessage.addListener((msg, sender, reply) => {
  if (!msg || !sender.tab) return;
  if (msg.type === "user_acted") {
    if (activeLoad && activeLoad.tabId === sender.tab.id) activeLoad.userActed = true;
    return;
  }
  if (msg.type === "video_playing") {
    if (!state.enabled) return;
    const tabId = sender.tab.id;
    // 1. Waiting in needs_click / needs_tab on this tab -> capture & continue immediately!
    if (
      activeLoad &&
      activeLoad.tabId === tabId &&
      (activeLoad.needsClick || activeLoad.needsTab) &&
      !activeLoad.cancelled &&
      !activeLoad.completing
    ) {
      const load = activeLoad;
      void (async () => {
        const cap = await inspectFrameOnce(tabId, sender.frameId, sender.documentId || "", msg.video);
        if (!cap || load.cancelled || activeLoad !== load || load.completing) return;
        load.completing = true;
        await finishLoadCapture(load, {
          drm: Boolean(cap.drm),
          captured: cap,
          frame: { frameId: sender.frameId, documentId: sender.documentId || "", video: msg.video },
        });
      })();
      return;
    }
    // 2. W7 follow_tab mode (decision 13): next video started in the series tab is sent automatically!
    if (followTabState && followTabState.tabId === tabId) {
      const follow = followTabState;
      void (async () => {
        const cap = await inspectFrameOnce(tabId, sender.frameId, sender.documentId || "", msg.video);
        if (!cap || cap.drm || followTabState !== follow) return;
        if (
          cap.picked.url === follow.originMasterUrl &&
          (!sender.documentId || sender.documentId === follow.originDocId)
        ) {
          return;
        }
        followTabState = null;
        await pauseAndMuteTab(tabId);
        await captureAndSend(tabId, sender.frameId, sender.documentId || "", msg.video);
        await pauseAndMuteTab(tabId);
      })();
    }
    return;
  }
  if (msg.type === "video_ready") {
    if (!state.enabled) return;
    if (msg.hasDrm) {
      tabRefused.set(sender.tab.id, {
        pageUrl: sender.tab.url || "",
        code: "webstream_protected",
        message: "This video uses copy protection (DRM), so it can't be cast.",
      });
    } else {
      void getPageInfo(sender.tab.id).then((info) => info && startAssetLookup(sender.tab.id, info));
    }
    return;
  }
  if (msg.type === "capture_video") {
    captureAndSend(sender.tab.id, sender.frameId, sender.documentId || "", msg.video).then(
      reply,
      () => reply({ ok: false, code: "error", message: "Couldn't send. Try again." }),
    );
    return true;
  }
});

chrome.commands.onCommand.addListener(async (command) => {
  if (command !== "send-stream" || !state.enabled) return;
  const [tab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  if (tab?.id != null) await sendFromTab(tab.id);
});

async function refreshShortcut() {
  const cmds = await chrome.commands.getAll().catch(() => []);
  const hit = cmds.find((c) => c.name === "send-stream");
  state.shortcut = hit?.shortcut || "Alt+Shift+Y";
}

function shortcutsUrl() {
  if (state.browser === "Brave") return "brave://extensions/shortcuts";
  if (state.browser === "Edge") return "edge://extensions/shortcuts";
  return "chrome://extensions/shortcuts";
}

chrome.runtime.onConnect.addListener((port) => {
  if (port.name !== "panel" || port.sender?.id !== chrome.runtime.id) return;
  panels.add(port);
  void refreshShortcut().then(() => port.postMessage({ type: "state", state }));
  port.onDisconnect.addListener(() => panels.delete(port));
  port.onMessage.addListener((msg) => {
    switch (msg?.cmd) {
      case "retry":
        if (!state.online) void connect();
        break;
      case "connect":
        pair();
        break;
      case "cancel":
        cancelPairing();
        break;
      case "disconnect":
        void disconnect().then(() => connect());
        break;
      case "enabled":
        void setEnabled(Boolean(msg.value));
        break;
      case "tab_probe":
        void probeTab(msg.tabId).then((tab) => port.postMessage({ type: "tab_info", tab }));
        break;
      case "send_tab":
        void (async () => {
          let tabId = msg.tabId;
          if (typeof tabId !== "number") {
            const [active] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
            tabId = active?.id;
          }
          const result =
            typeof tabId === "number"
              ? await sendFromTab(tabId)
              : { ok: false, code: "webstream_no_stream", message: "No video stream was found." };
          port.postMessage({ type: "send_result", result });
          const tab = await probeTab(msg.tabId);
          port.postMessage({ type: "tab_info", tab });
        })();
        break;
      case "focus_tab":
        if (typeof msg.tabId === "number") {
          void focusSeriesTab(msg.tabId);
        }
        break;
      case "cancel_load":
        void cancelActiveLoad(null, true);
        break;
      case "open_shortcuts":
        void chrome.tabs.create({ url: shortcutsUrl() });
        break;
    }
  });
  void connect();
});

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === RECONNECT_ALARM && !state.online) void connect();
});

state.browser = browserName();
chrome.alarms.create(RECONNECT_ALARM, { periodInMinutes: 0.5 });
void refreshShortcut();
void stored().then(({ enabled }) => {
  state.enabled = enabled;
  setWatchingRequests(enabled);
  void updateActionBadgeAndTitle();
  return paintIcon();
});
void connect();
