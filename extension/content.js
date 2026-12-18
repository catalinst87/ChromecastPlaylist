// ChromecastPlaylist content script (every http/https frame, FT2.4).
// Renders the top-layer on-video "Send to app" button (design 3.5), extracts generic page
// metadata (L10), episode list in page order, display-only server label, and poster candidates
// (design 4.3a), and performs in-frame playlist/subtitle refetches for the service worker.
// No site names or site-specific selectors; no remote code; no innerHTML.

(() => {
  if (globalThis.__cpContentLoaded) return;
  globalThis.__cpContentLoaded = true;

  const SVG_NS = "http://www.w3.org/2000/svg";
  const MIN_W = 200;
  const MIN_H = 112;
  const COMPACT_W = 400;
  const FADE_MS = 3000;
  const SEND_TIMEOUT_MS = 10000;
  const MAX_FETCH_CHARS = 256 * 1024;
  const DRM_TEXT = "This video uses copy protection (DRM), so it can't be cast.";
  const BROWSER_ONLY_TEXT = "This video's server only answers inside the browser, so it can't be cast.";
  const isTop = window === window.top;

  let enabled = false;
  let scanTimer = null;
  let pointerX = -1;
  let pointerY = -1;
  let pointerTime = 0;

  const playedVideos = new WeakSet();
  const drmVideos = new WeakSet();
  const videoActivity = new WeakMap(); // video -> timestamp of last play/pause/seek/show
  const entries = new Map(); // video -> { host, btn, iconSlot, labelEl, state, timer, compactSent }
  let videoSeq = 0;
  const videoIds = new WeakMap();

  function vidId(v) {
    let id = videoIds.get(v);
    if (!id) {
      id = `v${++videoSeq}`;
      videoIds.set(v, id);
    }
    return id;
  }

  function sendRuntime(msg) {
    return chrome.runtime.sendMessage(msg).catch(() => null);
  }

  // ---- SVG icons built via createElementNS (never innerHTML) -------------------------------

  function makeSvg(name) {
    const svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "1.75");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    svg.setAttribute("aria-hidden", "true");
    const add = (tag, attrs) => {
      const el = document.createElementNS(SVG_NS, tag);
      for (const [k, val] of Object.entries(attrs)) el.setAttribute(k, val);
      svg.append(el);
    };
    if (name === "cast") {
      add("path", { d: "M2 8V6a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2h-6" });
      add("path", { d: "M2 12a9 9 0 0 1 8 8" });
      add("path", { d: "M2 16a5 5 0 0 1 4 4" });
      add("line", { x1: "2", x2: "2.01", y1: "20", y2: "20" });
    } else if (name === "circle-check") {
      add("circle", { cx: "12", cy: "12", r: "10" });
      add("path", { d: "m16 9-5.5 5.5L8 12" });
    } else if (name === "info") {
      add("circle", { cx: "12", cy: "12", r: "10" });
      add("path", { d: "M12 16v-4" });
      add("path", { d: "M12 8h.01" });
    } else if (name === "shield-alert") {
      add("path", { d: "M20 13c0 5-3.5 7.5-7.66 8.95a1 1 0 0 1-.67-.01C7.5 20.5 4 18 4 13V6a1 1 0 0 1 1-1c2 0 4.5-1.2 6.24-2.72a1.17 1.17 0 0 1 1.52 0C14.51 3.81 17 5 19 5a1 1 0 0 1 1 1z" });
      add("path", { d: "M12 8v4" });
      add("path", { d: "M12 16h.01" });
    } else if (name === "wifi-off") {
      add("path", { d: "M12 20h.01" });
      add("path", { d: "M8.5 16.429a5 5 0 0 1 7 0" });
      add("path", { d: "M5 12.859a10 10 0 0 1 5.17-2.69" });
      add("path", { d: "M19 12.859a10 10 0 0 0-2.007-1.523" });
      add("path", { d: "M2 8.82a15 15 0 0 1 4.177-2.643" });
      add("path", { d: "M22 8.82a15 15 0 0 0-11.288-3.764" });
      add("path", { d: "m2 2 20 20" });
    } else {
      // triangle-alert
      add("path", { d: "m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3" });
      add("path", { d: "M12 9v4" });
      add("path", { d: "M12 17h.01" });
    }
    return svg;
  }

  const BUTTON_CSS = `
    :host {
      all: initial;
      position: fixed;
      margin: 0;
      padding: 0;
      border: 0;
      inset: auto;
      background: transparent;
      overflow: visible;
    }
    :host(:not(:popover-open)) {
      display: none !important;
    }
    .cpb {
      --cpb-bg: rgb(7 17 28 / 0.84);
      --cpb-text: #eaf3fc;
      --cpb-edge: rgb(255 255 255 / 0.22);
      --cpb-icon: #2dfaea;
      position: relative;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 8px;
      height: 36px;
      padding: 0 14px 0 10px;
      border-radius: 999px;
      border: 1px solid var(--cpb-edge);
      background: var(--cpb-bg);
      color: var(--cpb-text);
      font: 600 14px/1 system-ui, -apple-system, sans-serif;
      white-space: nowrap;
      cursor: pointer;
      box-shadow: 0 2px 8px rgb(0 0 0 / 0.45);
      -webkit-backdrop-filter: blur(8px);
      backdrop-filter: blur(8px);
      opacity: 1;
      transition: opacity 200ms ease;
    }
    .cpb::after {
      content: "";
      position: absolute;
      inset: -4px;
    }
    .cpb--hidden { opacity: 0; }
    .cpb:focus {
      opacity: 1;
      outline: none;
    }
    .cpb:focus-visible {
      opacity: 1;
      outline: 2px solid #ffffff;
      outline-offset: 2px;
      box-shadow: 0 0 0 2px rgb(7 17 28 / 0.85), 0 2px 8px rgb(0 0 0 / 0.45);
    }
    .cpb--compact { width: 36px; padding: 0; }
    .cpb--compact .cpb__label { display: none; }
    .cpb--sent { --cpb-icon: #5ee6a8; }
    .cpb--warn { --cpb-icon: #ffc266; }
    .cpb--danger { --cpb-icon: #ff7a85; }
    .cpb[aria-disabled="true"] { cursor: default; }
    .cpb__icon { display: inline-flex; align-items: center; justify-content: center; flex: none; }
    .cpb svg { width: 18px; height: 18px; color: var(--cpb-icon); display: block; }
    .cpb__spinner {
      width: 16px;
      height: 16px;
      border-radius: 50%;
      border: 2px solid rgb(255 255 255 / 0.25);
      border-top-color: #2dfaea;
      box-sizing: border-box;
      animation: cp-spin 0.8s linear infinite;
    }
    @keyframes cp-spin { to { transform: rotate(360deg); } }
    @media (prefers-reduced-motion: reduce) {
      .cpb { transition: none; }
      .cpb__spinner { animation: none; }
    }
  `;

  function createEntry(v) {
    const host = document.createElement("cp-send-btn");
    host.setAttribute("popover", "manual");
    host.dataset.cpVid = vidId(v);
    const root = host.attachShadow({ mode: "closed" });
    const style = document.createElement("style");
    style.textContent = BUTTON_CSS;
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "cpb";
    const iconSlot = document.createElement("span");
    iconSlot.className = "cpb__icon";
    const labelEl = document.createElement("span");
    labelEl.className = "cpb__label";
    btn.append(iconSlot, labelEl);
    root.append(style, btn);

    const entry = {
      video: v,
      host,
      btn,
      iconSlot,
      labelEl,
      state: "B1",
      timer: null,
      compactSent: false,
      focused: false,
      hovered: false,
    };

    const block = (e) => {
      e.stopPropagation();
    };
    btn.addEventListener("pointerdown", block);
    btn.addEventListener("pointerup", block);
    btn.addEventListener("mousedown", block);
    btn.addEventListener("mouseup", block);
    btn.addEventListener("focus", () => {
      entry.focused = true;
      updateVisibility(entry);
    });
    btn.addEventListener("blur", () => {
      entry.focused = false;
      updateVisibility(entry);
    });
    btn.addEventListener("pointerenter", () => {
      entry.hovered = true;
      updateVisibility(entry);
    });
    btn.addEventListener("pointerleave", () => {
      entry.hovered = false;
      updateVisibility(entry);
    });
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      e.preventDefault();
      if (btn.getAttribute("aria-disabled") === "true") return;
      void triggerCapture(entry);
    });

    if (drmVideos.has(v) || v.mediaKeys) {
      applyButtonState(entry, "B5");
    } else {
      applyButtonState(entry, "B1");
    }
    videoActivity.set(v, Date.now());
    (document.body || document.documentElement).append(host);
    try {
      host.showPopover();
    } catch {
      // ignore if detached before paint
    }
    return entry;
  }

  function applyButtonState(entry, state, detail = {}) {
    if (entry.timer) {
      clearTimeout(entry.timer);
      entry.timer = null;
    }
    entry.state = state;
    entry.compactSent = false;
    const { btn, iconSlot, labelEl } = entry;
    btn.classList.remove("cpb--sent", "cpb--warn", "cpb--danger");
    btn.removeAttribute("aria-disabled");
    btn.removeAttribute("title");

    let icon = "cast";
    let text = "Send to app";
    if (state === "B2") {
      icon = "spinner";
      text = "Sending...";
      btn.setAttribute("aria-disabled", "true");
    } else if (state === "B3") {
      btn.classList.add("cpb--sent");
      icon = "circle-check";
      text = "Sent to the app";
      entry.timer = setTimeout(() => {
        if (entry.state === "B3") {
          entry.compactSent = true;
          placeEntry(entry);
        }
      }, 4000);
    } else if (state === "B4") {
      btn.classList.add("cpb--warn");
      icon = "info";
      text = "Play the video first";
      entry.timer = setTimeout(() => applyButtonState(entry, "B1"), 4000);
    } else if (state === "B5") {
      btn.classList.add("cpb--warn");
      icon = "shield-alert";
      text = "Protected, can't send";
      btn.setAttribute("aria-disabled", "true");
      btn.title = detail.message || DRM_TEXT;
    } else if (state === "B6") {
      btn.classList.add("cpb--warn");
      icon = "triangle-alert";
      text = "Plays only in the browser";
      btn.setAttribute("aria-disabled", "true");
      btn.title = detail.message || BROWSER_ONLY_TEXT;
    } else if (state === "B7") {
      btn.classList.add("cpb--danger");
      icon = detail.icon || "triangle-alert";
      text = detail.label || "Couldn't send. Try again.";
      entry.timer = setTimeout(() => applyButtonState(entry, "B1"), 6000);
    }

    iconSlot.replaceChildren(
      icon === "spinner" ? Object.assign(document.createElement("span"), { className: "cpb__spinner" }) : makeSvg(icon),
    );
    labelEl.textContent = text;
    btn.setAttribute("aria-label", text);
    entry.host.dataset.cpState = state;
    entry.host.dataset.cpText = text;
    updateVisibility(entry);
    placeEntry(entry);
  }

  function updateVisibility(entry) {
    const r = entry.video.getBoundingClientRect();
    const overVideo =
      pointerTime > 0 &&
      Date.now() - pointerTime < FADE_MS &&
      pointerX >= r.left &&
      pointerX <= r.right &&
      pointerY >= r.top &&
      pointerY <= r.bottom;
    const recentAct = Date.now() - (videoActivity.get(entry.video) || 0) < FADE_MS;
    const keepVisible = entry.state !== "B1" || entry.focused || entry.hovered || overVideo || recentAct;
    entry.btn.classList.toggle("cpb--hidden", !keepVisible);
  }

  function placeEntry(entry) {
    const r = entry.video.getBoundingClientRect();
    const compact = r.width < COMPACT_W || entry.compactSent;
    entry.btn.classList.toggle("cpb--compact", compact);
    const bw = entry.btn.offsetWidth || (compact ? 36 : 132);
    const left = Math.max(4, Math.min(window.innerWidth - bw - 4, r.right - bw - 10));
    const top = Math.max(4, Math.min(window.innerHeight - 40, r.top + 10));
    entry.host.style.left = `${Math.round(left)}px`;
    entry.host.style.top = `${Math.round(top)}px`;
  }

  function describeVideo(v) {
    const r = v.getBoundingClientRect();
    const tracks = [];
    for (const el of v.querySelectorAll("track")) {
      const kind = (el.kind || "").toLowerCase();
      if (kind && kind !== "subtitles" && kind !== "captions") continue;
      if (el.src && /^https?:/.test(el.src)) {
        tracks.push({
          url: el.src,
          label: (el.label || "").trim(),
          language: (el.srclang || "").trim() || null,
          default: Boolean(el.default),
        });
      }
    }
    const textTracks = [];
    try {
      for (const t of v.textTracks || []) {
        if (t.kind === "subtitles" || t.kind === "captions") {
          textTracks.push({ label: t.label || "", language: t.language || "", mode: t.mode || "" });
        }
      }
    } catch {
      // ignore
    }
    return {
      id: vidId(v),
      w: Math.round(r.width),
      h: Math.round(r.height),
      paused: v.paused,
      played: hasPlayed(v),
      currentTime: Number.isFinite(v.currentTime) ? +v.currentTime.toFixed(2) : 0,
      duration: Number.isFinite(v.duration) && v.duration > 0 ? +v.duration.toFixed(2) : null,
      readyState: v.readyState,
      src: v.currentSrc && /^https?:/.test(v.currentSrc) ? v.currentSrc : "",
      drm: drmVideos.has(v) || Boolean(v.mediaKeys),
      tracks,
      textTracks,
    };
  }

  function hasPlayed(v) {
    if (playedVideos.has(v)) return true;
    try {
      if (v.played && v.played.length > 0) {
        playedVideos.add(v);
        return true;
      }
    } catch {
      // ignore
    }
    if (!v.paused && v.readyState >= 2) {
      playedVideos.add(v);
      return true;
    }
    return false;
  }

  function isVisibleVideo(v) {
    const r = v.getBoundingClientRect();
    if (r.width < MIN_W || r.height < MIN_H) return false;
    const style = getComputedStyle(v);
    return style.display !== "none" && style.visibility !== "hidden";
  }

  async function triggerCapture(entry) {
    if (!enabled) return;
    const desc = describeVideo(entry.video);
    if (desc.drm) {
      applyButtonState(entry, "B5");
      return;
    }
    applyButtonState(entry, "B2");
    let timedOut = false;
    const timeout = setTimeout(() => {
      timedOut = true;
      if (entry.state === "B2") applyButtonState(entry, "B7", { label: "Couldn't send. Try again." });
    }, SEND_TIMEOUT_MS);
    const res = await sendRuntime({ type: "capture_video", video: desc });
    clearTimeout(timeout);
    if (timedOut) return;
    applyCaptureResult(entry, res);
  }

  function applyCaptureResult(entry, res) {
    if (!res) {
      applyButtonState(entry, "B7", { label: "Couldn't send. Try again." });
      return;
    }
    if (res.ok) {
      applyButtonState(entry, "B3");
      return;
    }
    switch (res.code) {
      case "webstream_no_stream":
        applyButtonState(entry, "B4");
        break;
      case "webstream_protected":
        drmVideos.add(entry.video);
        applyButtonState(entry, "B5", { message: res.message });
        break;
      case "webstream_browser_only":
        applyButtonState(entry, "B6", { message: res.message });
        break;
      case "app_down":
        applyButtonState(entry, "B7", { icon: "wifi-off", label: "App not running" });
        break;
      case "webstream_not_connected":
        applyButtonState(entry, "B7", { label: "Connect the extension first" });
        break;
      default:
        applyButtonState(entry, "B7", { label: "Couldn't send. Try again." });
        break;
    }
  }

  function removeAllButtons() {
    for (const entry of entries.values()) {
      if (entry.timer) clearTimeout(entry.timer);
      entry.host.remove();
    }
    entries.clear();
  }

  let notifiedTab = false;
  let notifiedDrm = false;

  function scan() {
    if (!enabled) {
      removeAllButtons();
      return;
    }
    const fs = document.fullscreenElement;
    let foundQualifying = false;
    for (const v of document.querySelectorAll("video")) {
      if (v.mediaKeys) drmVideos.add(v);
      const isDrm = drmVideos.has(v);
      const qualifies = isVisibleVideo(v) && (hasPlayed(v) || isDrm);
      let entry = entries.get(v);
      if (!qualifies) {
        if (entry) {
          if (entry.timer) clearTimeout(entry.timer);
          entry.host.remove();
          entries.delete(v);
        }
        continue;
      }
      foundQualifying = true;
      if (!entry) {
        entry = createEntry(v);
        entries.set(v, entry);
      } else if (isDrm && entry.state !== "B5") {
        applyButtonState(entry, "B5");
      }
      // Fullscreen rules (spike Q1, design 3.5):
      // - <video> element fullscreen: hide (cannot be clicked there; shortcut works).
      // - Container fullscreen: move host into the fullscreen element so it is not inert.
      // - Another document (IFRAME) fullscreen: hide buttons in this document.
      const show = !fs || (fs.tagName !== "IFRAME" && fs !== v && fs.contains(v));
      const parent = fs && show ? fs : document.body || document.documentElement;
      if (parent && entry.host.parentNode !== parent) {
        if (entry.host.matches(":popover-open")) entry.host.hidePopover();
        parent.append(entry.host);
      }
      try {
        const open = entry.host.matches(":popover-open");
        if (show && !open) entry.host.showPopover();
        else if (!show && open) entry.host.hidePopover();
      } catch {
        // ignore
      }
      if (show) {
        placeEntry(entry);
        updateVisibility(entry);
      }
    }
    for (const [v, entry] of entries) {
      if (!v.isConnected) {
        if (entry.timer) clearTimeout(entry.timer);
        entry.host.remove();
        entries.delete(v);
      }
    }
    const hasDrm = [...entries.keys()].some((v) => drmVideos.has(v));
    if ((foundQualifying && !notifiedTab) || (hasDrm && !notifiedDrm)) {
      notifiedTab = true;
      if (hasDrm) notifiedDrm = true;
      void sendRuntime({ type: "video_ready", hasDrm });
    }
  }

  // ---- Capture-phase media listeners -------------------------------------------------------

  document.addEventListener(
    "playing",
    (e) => {
      if (!(e.target instanceof HTMLVideoElement)) return;
      playedVideos.add(e.target);
      videoActivity.set(e.target, Date.now());
      if (enabled) {
        scan();
        if (isVisibleVideo(e.target)) {
          void sendRuntime({ type: "video_playing", video: describeVideo(e.target) });
        }
      }
    },
    true,
  );

  for (const ev of ["play", "pause", "seeked"]) {
    document.addEventListener(
      ev,
      (e) => {
        if (!(e.target instanceof HTMLVideoElement)) return;
        videoActivity.set(e.target, Date.now());
        const entry = entries.get(e.target);
        if (entry) updateVisibility(entry);
      },
      true,
    );
  }

  document.addEventListener(
    "encrypted",
    (e) => {
      if (!(e.target instanceof HTMLVideoElement)) return;
      drmVideos.add(e.target);
      const entry = entries.get(e.target);
      if (entry) applyButtonState(entry, "B5");
      if (enabled) {
        scan();
        notifiedDrm = true;
        void sendRuntime({ type: "video_ready", hasDrm: true });
      }
    },
    true,
  );

  document.addEventListener(
    "loadstart",
    (e) => {
      if (!(e.target instanceof HTMLVideoElement)) return;
      const entry = entries.get(e.target);
      if (entry && (entry.state === "B3" || entry.state === "B6")) {
        applyButtonState(entry, "B1");
      }
    },
    true,
  );

  document.addEventListener(
    "pointermove",
    (e) => {
      pointerX = e.clientX;
      pointerY = e.clientY;
      pointerTime = Date.now();
      for (const entry of entries.values()) updateVisibility(entry);
    },
    { passive: true },
  );

  document.documentElement.addEventListener(
    "pointerleave",
    () => {
      pointerTime = 0;
      for (const entry of entries.values()) updateVisibility(entry);
    },
    { passive: true },
  );

  document.addEventListener("fullscreenchange", () => {
    for (const entry of entries.values()) {
      if (entry.host.matches(":popover-open")) {
        try {
          entry.host.hidePopover();
        } catch {
          // ignore
        }
      }
    }
    scan();
  });

  window.addEventListener(
    "resize",
    () => {
      for (const entry of entries.values()) placeEntry(entry);
    },
    { passive: true },
  );

  window.addEventListener(
    "scroll",
    () => {
      for (const entry of entries.values()) placeEntry(entry);
    },
    { passive: true, capture: true },
  );

  // ---- Generic top-frame extractors (L10, episodes, server label, 4.3a poster) -------------

  function cleanText(s, max = 300) {
    return String(s || "")
      .replace(/[\x00-\x1f\x7f]+/g, " ")
      .replace(/\s+/g, " ")
      .trim()
      .slice(0, max);
  }

  function parseJsonLd() {
    const nodes = [];
    const walk = (item) => {
      if (!item || typeof item !== "object") return;
      if (Array.isArray(item)) {
        for (const x of item) walk(x);
        return;
      }
      nodes.push(item);
      if (Array.isArray(item["@graph"])) walk(item["@graph"]);
    };
    for (const script of document.querySelectorAll('script[type="application/ld+json"]')) {
      try {
        walk(JSON.parse(script.textContent || ""));
      } catch {
        // ignore broken JSON-LD
      }
    }
    return nodes;
  }

  function hasType(node, wanted) {
    const t = node?.["@type"];
    if (Array.isArray(t)) return t.some((x) => String(x).toLowerCase() === wanted);
    return String(t || "").toLowerCase() === wanted;
  }

  function imageUrlFromLd(val) {
    if (!val) return null;
    if (typeof val === "string") return val.trim() || null;
    if (Array.isArray(val)) return imageUrlFromLd(val[0]);
    if (typeof val === "object") return imageUrlFromLd(val.url || val.contentUrl);
    return null;
  }

  function toIntInRange(val, lo, hi) {
    const n = Number.parseInt(String(val ?? ""), 10);
    return Number.isInteger(n) && n >= lo && n <= hi ? n : null;
  }

  function parseTitleString(raw) {
    const text = cleanText(raw, 300);
    if (!text) return {};
    // Strip common trailing site separator ("Title - SiteName" or "Title | SiteName")
    let main = text.replace(/\s+[|\u2014]\s+[^|\u2014]{1,40}$/, "").trim();
    const out = {};
    // Match S1 E7 / Season 1 Episode 7 / Episode 7 / Ep. 7
    const se =
      /\b(?:season\s*(\d{1,3})\s*[-·,:|/\s]*)?(?:episode|ep\.?)\s*(\d{1,4})\b/i.exec(main) ||
      /\bS(\d{1,3})\s*[-·.\s]*E(\d{1,4})\b/i.exec(main);
    if (se) {
      if (se[1]) out.season = toIntInRange(se[1], 1, 999);
      if (se[2]) out.episode = toIntInRange(se[2], 1, 9999);
      const before = main.slice(0, se.index).replace(/[\s\-·:,|]+$/, "").trim();
      const after = main.slice(se.index + se[0].length).replace(/^[\s\-·:,|]+/, "").trim();
      if (before) out.title = before;
      if (after && !/^(watch|online|free|sub|dub|hd)/i.test(after)) out.episode_title = after;
    } else {
      out.title = main;
    }
    return out;
  }

  function extractEpisodes() {
    const pageNoHash = location.href.split("#")[0].replace(/\/+$/, "");
    const origin = location.origin;
    const links = [...document.querySelectorAll("a[href]")];
    const epTextRe =
      /^(?:s\d{1,2}\s*[·.\-\s]*)?(ep(?:isode)?\.?\s*|e(?=\d))?(\d{1,4})(?:\s*[:.\-·\u2013\u2014]\s*(.+)|\s+([A-Za-z\u00C0-\u024F].+))?$/i;
    const epHrefRe = /(?:\/|^)(?:ep(?:isode)?[-_=/]?(\d{1,4})|watch\/[^/?#]+\/(\d{1,4}))(?:[/?#]|$)|[?&](?:ep|episode)=(\d{1,4})\b/i;
    const skipTextRe = /^(?:skip\b|next\b|prev(?:ious)?\b|home\b|menu\b|login\b|sign\s*in\b|watch\s+now\b)/i;
    // BF7.4: the page's own choices (for example audio=dub) that an episode link lacks are
    // carried over, so a switch opens the same version; never the episode parameter itself.
    const pageParams = [...new URL(location.href).searchParams].filter(([k]) => !/^(?:ep|episode)$/i.test(k));

    const candidates = [];
    for (const a of links) {
      if (a.closest("header, footer, nav[aria-label*='main' i], nav[aria-label*='site' i]")) continue;
      let href;
      try {
        const u = new URL(a.href, location.href);
        if (u.origin !== origin || (u.protocol !== "http:" && u.protocol !== "https:")) continue;
        u.hash = "";
        href = u.href;
      } catch {
        continue;
      }
      const rawText = cleanText(a.textContent || a.getAttribute("aria-label") || a.title || "", 120);
      if (!rawText || skipTextRe.test(rawText)) continue;
      // Skip same-page fragment links (e.g. "Skip to content")
      if (a.getAttribute("href")?.startsWith("#")) continue;

      const tm = epTextRe.exec(rawText);
      const hm = epHrefRe.exec(href);
      if (!tm && !hm) continue;
      // Drop links that only matched href when text is not an episode label or short title
      if (!tm && !/\d/.test(rawText) && rawText.length > 60) continue;

      const hasEpPrefix = Boolean(tm && tm[1]);
      const num = tm ? toIntInRange(tm[2], 0, 9999) : toIntInRange(hm[1] || hm[2] || hm[3], 0, 9999);
      let epTitle = tm && (tm[3] || tm[4]) ? cleanText(tm[3] || tm[4], 200) : null;
      // Cards often hold number, title and a description as separate lines; textContent glues
      // them together, so take the title from the rendered lines when the number has its own.
      const lines = (a.innerText || "").split("\n").map((l) => cleanText(l, 200)).filter(Boolean);
      if (lines.length > 1) {
        const i = lines.findIndex((l) => epTextRe.test(l));
        const lm = i >= 0 ? epTextRe.exec(lines[i]) : null;
        if (lm) epTitle = lm[3] || lm[4] ? cleanText(lm[3] || lm[4], 200) : lines[i + 1] || null;
      }
      // Avoid bare year-prefixed headlines ("2026 News") when there is no ep prefix or episode href
      if (!hasEpPrefix && !hm && epTitle && num !== null && num >= 1900 && num <= 2099) continue;
      const linkUrl = new URL(href);
      const carried = pageParams.filter(([k]) => !linkUrl.searchParams.has(k));
      if (carried.length) {
        // Append only, so the link's own query keeps its exact encoding.
        linkUrl.search = (linkUrl.search ? linkUrl.search + "&" : "?") + new URLSearchParams(carried);
        href = linkUrl.href;
      }
      const label = num !== null ? String(num) : rawText.slice(0, 40);
      const container =
        a.closest("ul, ol, [role=list], [role=listbox]") ||
        (a.parentElement && a.parentElement.querySelectorAll("a[href]").length >= 2
          ? a.parentElement
          : a.parentElement?.parentElement || a.parentElement);
      const activeAttr =
        a.getAttribute("aria-current") === "page" ||
        a.getAttribute("aria-current") === "true" ||
        a.getAttribute("aria-selected") === "true" ||
        /\b(active|current|selected)\b/i.test(a.className || "");
      const hrefTrim = href.replace(/\/+$/, "");
      candidates.push({
        container,
        number: num,
        label,
        title: epTitle,
        url: href,
        current: hrefTrim === pageNoHash,
        activeAttr,
      });
    }

    if (!candidates.length) return [];

    // Group by common container to pick the real episode list (drops stray nav links)
    const groups = new Map();
    for (const c of candidates) {
      const key = c.container || document.body;
      let list = groups.get(key);
      if (!list) {
        list = [];
        groups.set(key, list);
      }
      list.push(c);
    }
    let best = [];
    for (const list of groups.values()) {
      if (list.length > best.length) best = list;
    }
    if (best.length < 2) {
      // Fall back to all candidates if each link had its own wrapper div
      const seen = new Set();
      best = candidates.filter((c) => {
        if (seen.has(c.url)) return false;
        seen.add(c.url);
        return true;
      });
    }

    // Dedupe by URL without fragment while preserving exact page order
    const deduped = [];
    const seenUrls = new Set();
    for (const item of best) {
      if (seenUrls.has(item.url)) continue;
      seenUrls.add(item.url);
      deduped.push({
        number: item.number,
        label: item.label,
        title: item.title,
        url: item.url,
        current: item.current,
        opened: false,
      });
      if (deduped.length >= 500) break;
    }
    if (!deduped.some((e) => e.current)) {
      const idx = best.findIndex((x) => x.activeAttr);
      if (idx >= 0) {
        const hit = deduped.find((e) => e.url === best[idx].url);
        if (hit) hit.current = true;
      }
    }
    return deduped;
  }

  function extractMetadata(episodes, jsonLd) {
    let title = "";
    let season = null;
    let episode = null;
    let episodeTitle = null;

    // 1. JSON-LD (TVEpisode, partOfSeason, partOfSeries, TVSeries, Movie, VideoObject)
    for (const node of jsonLd) {
      if (hasType(node, "tvepisode")) {
        const epNum = toIntInRange(node.episodeNumber, 1, 9999);
        if (epNum !== null && episode === null) episode = epNum;
        const sNum = toIntInRange(node.partOfSeason?.seasonNumber ?? node.seasonNumber, 1, 999);
        if (sNum !== null && season === null) season = sNum;
        const seriesName = cleanText(node.partOfSeries?.name, 300);
        if (seriesName && !title) title = seriesName;
        const epName = cleanText(node.name, 300);
        if (epName && epName !== seriesName && !episodeTitle) episodeTitle = epName;
      } else if (hasType(node, "tvseries") || hasType(node, "movie") || hasType(node, "videoobject")) {
        const name = cleanText(node.name, 300);
        if (name && !title) title = name;
        const sNum = toIntInRange(node.seasonNumber, 1, 999);
        if (sNum !== null && season === null) season = sNum;
      }
    }

    // 2. og:title
    const ogTitle = document.querySelector('meta[property="og:title"], meta[name="og:title"]')?.getAttribute("content");
    if (ogTitle) {
      const p = parseTitleString(ogTitle);
      if (!title && p.title) title = p.title;
      if (season === null && p.season != null) season = p.season;
      if (episode === null && p.episode != null) episode = p.episode;
      if (!episodeTitle && p.episode_title) episodeTitle = p.episode_title;
    }

    // 3. <title> (and visible h1)
    if (document.title) {
      const p = parseTitleString(document.title);
      if (!title && p.title) title = p.title;
      if (season === null && p.season != null) season = p.season;
      if (episode === null && p.episode != null) episode = p.episode;
      if (!episodeTitle && p.episode_title) episodeTitle = p.episode_title;
    }
    if (!title) {
      const h1 = document.querySelector("h1");
      if (h1) title = cleanText(h1.textContent, 300);
    }

    // 4. Active episode-list item
    const activeEp = episodes.find((e) => e.current);
    if (activeEp) {
      if (episode === null && activeEp.number !== null && activeEp.number >= 1) episode = activeEp.number;
      if (!episodeTitle && activeEp.title) episodeTitle = activeEp.title;
    }

    // 5. URL slugs (never an opaque URL ID like ?ep=135296, lesson L10)
    if (episode === null || season === null) {
      const path = location.pathname;
      const sePath = /\/(?:s|season[-_]?)(\d{1,3})[-_/]?(?:e|ep|episode[-_]?)(\d{1,4})(?:\/|$)/i.exec(path);
      if (sePath) {
        if (season === null) season = toIntInRange(sePath[1], 1, 999);
        if (episode === null) episode = toIntInRange(sePath[2], 1, 2000);
      } else if (episode === null) {
        const epPath = /\/(?:episode|ep)[-_]?(\d{1,4})(?:\/|$)/i.exec(path) || /\/watch\/[^/]+\/(\d{1,4})(?:\/|$)/i.exec(path);
        if (epPath) episode = toIntInRange(epPath[1], 1, 2000);
      }
      if (episode === null) {
        const params = new URLSearchParams(location.search);
        const qEp = params.get("episode") || params.get("ep");
        // Reject large opaque IDs (e.g. ?ep=135296) per L10
        if (qEp && /^\d{1,4}$/.test(qEp)) {
          const n = Number.parseInt(qEp, 10);
          if (n >= 1 && n <= 2000) episode = n;
        }
      }
    }

    // Display-only audio label (Sub / Dub) if explicitly marked in query or active toggle
    let audioLabel = null;
    const qAudio = (new URLSearchParams(location.search).get("audio") || "").toLowerCase();
    if (qAudio === "dub") audioLabel = "Dub";
    else if (qAudio === "sub") audioLabel = "Sub";

    return {
      title: title || location.hostname,
      season,
      episode,
      episode_title: episodeTitle,
      audio_label: audioLabel,
    };
  }

  function extractServerLabel() {
    // Generic display-only server label: check <select> or an active button/tab inside a container
    // labelled Server / Source / Mirror / Host. Never uses site-specific selectors.
    const labelWord = /\b(servers?|sources?|mirrors?|hosts?)\b/i;
    for (const sel of document.querySelectorAll("select")) {
      const id = sel.id ? document.querySelector(`label[for="${CSS.escape(sel.id)}"]`)?.textContent : "";
      const ctx = `${sel.getAttribute("aria-label") || ""} ${sel.name || ""} ${sel.id || ""} ${id || ""}`;
      if (labelWord.test(ctx) && sel.selectedOptions[0]) {
        const val = cleanText(sel.selectedOptions[0].textContent, 64);
        if (val) return val;
      }
    }

    const activeSel =
      '[aria-pressed="true"], [aria-current="true"], [aria-selected="true"], [data-active="true"], [data-selected="true"], .active, .selected, .current, .is-active';
    const groups = document.querySelectorAll("section, div, ul, fieldset, [role=group], [role=radiogroup], [role=tablist]");
    let best = null;
    let bestDepth = -1;
    for (const group of groups) {
      const aria = group.getAttribute("aria-label") || "";
      const heading = group.querySelector(":scope > h1, :scope > h2, :scope > h3, :scope > h4, :scope > label, :scope > legend, :scope > span, :scope > p");
      const headText = cleanText(heading?.textContent || aria, 60);
      if (!labelWord.test(headText)) continue;
      // Prefer the deepest (most specific) container whose own label says Server/Source
      const depth = group.querySelectorAll("*").length;
      if (depth > 80) continue;
      const active = group.querySelector(activeSel);
      if (!active) continue;
      const txt = cleanText(active.textContent || active.getAttribute("aria-label") || "", 64);
      if (!txt || txt.length > 32 || labelWord.test(txt) && txt.split(/\s+/).length === 1) continue;
      if (bestDepth < 0 || depth < bestDepth) {
        best = txt;
        bestDepth = depth;
      }
    }
    return best;
  }

  function extractPosterCandidates(seriesTitle, jsonLd) {
    const out = [];
    const seen = new Set();
    const push = (raw, source) => {
      if (!raw) return;
      let url;
      try {
        url = new URL(raw, location.href).href;
      } catch {
        return;
      }
      if (!/^(https?|data):/i.test(url) || seen.has(url)) return;
      seen.add(url);
      out.push({ url, source });
    };

    // 1. JSON-LD order (design 4.3a): TVSeries.image -> partOfSeries.image -> TVEpisode.image
    for (const node of jsonLd) {
      if (hasType(node, "tvseries")) push(imageUrlFromLd(node.image), "jsonld");
    }
    for (const node of jsonLd) {
      if (hasType(node, "tvepisode") || hasType(node, "tvseason")) {
        push(imageUrlFromLd(node.partOfSeries?.image), "jsonld");
      }
    }
    for (const node of jsonLd) {
      if (hasType(node, "tvepisode")) push(imageUrlFromLd(node.image), "jsonld");
    }

    // 2-4. <img> rules near the title (design 4.3a)
    const lowerTitle = (seriesTitle || "").toLowerCase();
    const headings = [...document.querySelectorAll("h1, h2, h3")].filter((el) => {
      const r = el.getBoundingClientRect();
      return r.width > 0 && r.height > 0;
    });
    const titleEl =
      (lowerTitle && headings.find((h) => (h.textContent || "").toLowerCase().includes(lowerTitle))) ||
      headings.find((h) => h.tagName === "H1") ||
      null;
    const titleCenter = titleEl
      ? (() => {
          let r = titleEl.getBoundingClientRect();
          try {
            const range = document.createRange();
            range.selectNodeContents(titleEl);
            const tr = range.getBoundingClientRect();
            if (tr.width > 0 && tr.height > 0) r = tr;
          } catch {
            // fall back to element rect
          }
          return { x: r.left + r.width / 2 + window.scrollX, y: r.top + r.height / 2 + window.scrollY };
        })()
      : null;

    const isInsidePlayer = (img) => {
      if (img.closest("video")) return true;
      const ir = img.getBoundingClientRect();
      if (ir.width < 1 || ir.height < 1) return false;
      for (const v of document.querySelectorAll("video")) {
        const vr = v.getBoundingClientRect();
        if (vr.width < 1 || vr.height < 1) continue;
        const ox = Math.max(0, Math.min(ir.right, vr.right) - Math.max(ir.left, vr.left));
        const oy = Math.max(0, Math.min(ir.bottom, vr.bottom) - Math.max(ir.top, vr.top));
        if (ox * oy > 0.25 * ir.width * ir.height) return true;
      }
      return false;
    };

    // Cover hints (BF7.1.3): "cover" in the class or id, then a "cover" segment in the src path.
    // A class like Tailwind's object-cover is common, so hinted images still pass the portrait and
    // natural-size checks; only the rendered-size minimum is dropped (sites show covers small).
    const coverPath = (src) => {
      try {
        return /(^|\/)covers?(\/|$)/i.test(new URL(src, location.href).pathname);
      } catch {
        return false;
      }
    };
    const classHinted = [];
    const pathHinted = [];
    const imgCandidates = [];
    for (const img of document.querySelectorAll("img")) {
      const src = img.currentSrc || img.src;
      if (!src || !/^(https?|data):/i.test(src)) continue;
      if (img.closest("header, nav, footer, aside, [role=navigation], [role=complementary]")) continue;
      if (isInsidePlayer(img)) continue;
      const nw = img.naturalWidth;
      const nh = img.naturalHeight;
      if (nw < 120 || nh < 180) continue;
      const ratio = nw / nh;
      if (ratio < 0.55 || ratio > 0.8) continue;
      const r = img.getBoundingClientRect();
      if (r.width < 1 || r.height < 1) continue;
      const cx = r.left + r.width / 2 + window.scrollX;
      const cy = r.top + r.height / 2 + window.scrollY;
      const dist = titleCenter
        ? Math.hypot(cx - titleCenter.x, cy - titleCenter.y)
        : r.top + window.scrollY;
      const hint = /cover/i.test(`${img.getAttribute("class") || ""} ${img.id || ""}`)
        ? classHinted
        : coverPath(src)
          ? pathHinted
          : null;
      if (hint) {
        hint.push({ url: src, dist });
        continue;
      }
      if (r.width < 80 || r.height < 110) continue;
      if (titleCenter) {
        if (dist > 600) continue;
      } else if (!img.closest("main, [role=main]") || r.top + window.scrollY > 1200) {
        continue;
      }
      imgCandidates.push({ url: src, area: r.width * r.height, dist });
    }
    // Hinted: the one nearest the title first (a list of other shows' covers lies further away).
    for (const hinted of [classHinted, pathHinted]) {
      hinted.sort((a, b) => a.dist - b.dist);
      for (const c of hinted.slice(0, 3)) push(c.url, "img");
    }
    imgCandidates.sort((a, b) => b.area - a.area || a.dist - b.dist);
    for (const c of imgCandidates.slice(0, 3)) push(c.url, "img");

    // 3. og:image, then og:image:secure_url
    for (const sel of ['meta[property="og:image"]', 'meta[property="og:image:secure_url"]']) {
      const content = document.querySelector(sel)?.getAttribute("content");
      if (content) push(content, "og");
    }

    return out;
  }

  function extractFaviconUrl() {
    for (const link of document.querySelectorAll('link[rel~="icon"], link[rel="shortcut icon"]')) {
      if (link.href && /^(https?|data):/i.test(link.href)) return link.href;
    }
    return null;
  }

  function collectPageInfo() {
    const jsonLd = parseJsonLd();
    const episodes = extractEpisodes();
    const metadata = extractMetadata(episodes, jsonLd);
    const serverLabel = extractServerLabel();
    const posters = extractPosterCandidates(metadata.title, jsonLd);
    const faviconUrl = extractFaviconUrl();
    return {
      page_url: location.href,
      domain: location.hostname.toLowerCase(),
      metadata,
      server_label: serverLabel,
      episodes,
      posters,
      favicon_url: faviconUrl,
    };
  }

  // ---- FT2.7: In-page notice, muted start, pause/mute, Next control ------------------------

  const NOTICE_CSS = `
    :host {
      all: initial;
      position: fixed;
      top: 12px;
      left: 50%;
      transform: translateX(-50%);
      margin: 0;
      padding: 0;
      border: 0;
      inset: 12px auto auto 50%;
      background: transparent;
      overflow: visible;
      pointer-events: none;
    }
    :host(:not(:popover-open)) { display: none !important; }
    .cpn {
      display: inline-flex;
      align-items: center;
      gap: 10px;
      max-width: 30rem;
      padding: 10px 14px;
      border-radius: 14px;
      border: 1px solid rgb(255 255 255 / 0.22);
      background: rgb(7 17 28 / 0.9);
      color: #eaf3fc;
      font: 500 14px/1.35 system-ui, -apple-system, sans-serif;
      box-shadow: 0 6px 24px rgb(0 0 0 / 0.5);
      -webkit-backdrop-filter: blur(8px);
      backdrop-filter: blur(8px);
    }
    .cpn svg { width: 20px; height: 20px; color: #2dfaea; flex: none; }
    .cpn--warn svg { color: #ffc266; }
  `;

  let noticeHost = null;
  let noticeEl = null;
  let noticeIcon = null;
  let noticeText = null;
  let watchingUserAct = false;
  let pauseGuardUntil = 0;

  function onUserInput(e) {
    if (!e.isTrusted) return;
    pauseGuardUntil = 0;
    if (watchingUserAct) {
      watchingUserAct = false;
      void sendRuntime({ type: "user_acted" });
    }
  }
  document.addEventListener("pointerdown", onUserInput, true);
  document.addEventListener("keydown", onUserInput, true);

  function showNotice(text, tone = "progress") {
    if (!isTop) return;
    if (!noticeHost) {
      noticeHost = document.createElement("cp-notice");
      noticeHost.setAttribute("popover", "manual");
      const root = noticeHost.attachShadow({ mode: "closed" });
      const style = document.createElement("style");
      style.textContent = NOTICE_CSS;
      noticeEl = document.createElement("div");
      noticeEl.className = "cpn";
      noticeIcon = document.createElement("span");
      noticeIcon.style.display = "inline-flex";
      noticeText = document.createElement("span");
      noticeEl.append(noticeIcon, noticeText);
      root.append(style, noticeEl);
    }
    const isWarn = tone === "warn";
    noticeEl.className = isWarn ? "cpn cpn--warn" : "cpn";
    noticeEl.setAttribute("role", isWarn ? "alert" : "status");
    noticeIcon.replaceChildren(makeSvg(isWarn ? "triangle-alert" : "cast"));
    noticeText.textContent = text;
    noticeHost.dataset.cpTone = tone;
    noticeHost.dataset.cpText = text;
    const parent = document.body || document.documentElement;
    if (parent && noticeHost.parentNode !== parent) parent.append(noticeHost);
    try {
      if (!noticeHost.matches(":popover-open")) noticeHost.showPopover();
    } catch {
      // ignore if detached
    }
    watchingUserAct = tone === "progress";
  }

  function hideNotice() {
    watchingUserAct = false;
    if (!noticeHost) return;
    try {
      if (noticeHost.matches(":popover-open")) noticeHost.hidePopover();
    } catch {
      // ignore
    }
    noticeHost.remove();
    noticeHost = null;
    noticeEl = null;
    noticeIcon = null;
    noticeText = null;
  }

  function startPlayerMuted(tryClick = false) {
    const videos = [...document.querySelectorAll("video")];
    let playing = false;
    for (const v of videos) {
      try {
        v.muted = true;
        if (!v.paused && v.readyState >= 2) {
          playing = true;
          continue;
        }
        // Do not await play(): in a hidden tab the promise stays pending (spike Q3).
        const p = v.play();
        if (p && typeof p.catch === "function") p.catch(() => {});
      } catch {
        // ignore
      }
    }
    let clicked = false;
    if (tryClick && !playing) {
      // Generic play button selector (never site-specific)
      const playBtn = document.querySelector(
        'button[aria-label*="play" i], [role="button"][aria-label*="play" i], .play-button, .play-overlay, [data-play]',
      );
      if (playBtn instanceof HTMLElement) {
        const r = playBtn.getBoundingClientRect();
        if (r.width > 0 && r.height > 0) {
          playBtn.click();
          clicked = true;
        }
      } else if (!isTop && window.innerWidth >= MIN_W && window.innerHeight >= MIN_H) {
        // Embedded player iframe with a custom overlay (spike Q3)
        const el = document.elementFromPoint(window.innerWidth / 2, window.innerHeight / 2);
        if (el instanceof HTMLElement && el.tagName !== "CP-SEND-BTN") {
          el.click();
          clicked = true;
        }
      }
    }
    return { hasVideo: videos.length > 0, playing, clicked };
  }

  function pauseAndMuteAll() {
    pauseGuardUntil = Date.now() + 1500;
    const enforce = () => {
      for (const v of document.querySelectorAll("video")) {
        try {
          v.muted = true;
          if (!v.paused) v.pause();
        } catch {
          // ignore
        }
      }
    };
    enforce();
    // FT2.11 finding 3: some sites briefly unmute/resume right after capture.
    const guardTimer = setInterval(() => {
      if (Date.now() >= pauseGuardUntil) {
        clearInterval(guardTimer);
        return;
      }
      enforce();
    }, 250);
  }

  function isElementVisible(el) {
    if (!(el instanceof HTMLElement)) return false;
    if (el.hasAttribute("disabled") || el.getAttribute("aria-disabled") === "true") return false;
    const style = getComputedStyle(el);
    if (style.display === "none" || style.visibility === "hidden" || style.pointerEvents === "none") return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  }

  function clickNextControl(episodeNumber, episodeLabel, allowNext = true) {
    if (!isTop) return { clicked: false };
    // 1. If a specific episode was requested on a button-only episode list, match its button.
    if (episodeNumber != null || episodeLabel) {
      const wanted = episodeNumber != null ? String(episodeNumber) : String(episodeLabel);
      const numRe = /^(?:ep(?:isode)?\.?\s*)?(\d{1,4})(?:\s*[:.\-·].*)?$/i;
      for (const btn of document.querySelectorAll('button, [role="button"]')) {
        if (!isElementVisible(btn) || btn.closest("header, footer, nav")) continue;
        const txt = cleanText(btn.textContent || btn.getAttribute("aria-label") || "", 80);
        const m = numRe.exec(txt);
        if ((m && m[1] === wanted) || txt.toLowerCase() === wanted.toLowerCase()) {
          btn.click();
          return { clicked: true };
        }
      }
    }
    if (!allowNext) return { clicked: false };
    // 2. Generic "Next" / "Next episode" control (strict whole-label match: never matches brand names).
    const nextRe = /^(?:next(?:\s+ep(?:isode)?)?|ep(?:isode)?\s+next|next\s*[›»→]|[›»→])$/i;
    for (const el of document.querySelectorAll('button, a, [role="button"]')) {
      if (!isElementVisible(el) || el.closest("header, footer")) continue;
      const label = cleanText(el.textContent || "", 60);
      const aria = cleanText(el.getAttribute("aria-label") || el.title || "", 60);
      if ((label && nextRe.test(label)) || (aria && nextRe.test(aria))) {
        el.click();
        return { clicked: true };
      }
    }
    // 3. Fallback: button immediately following an active episode button in a button-only group.
    const activeSel = '[aria-current="true"], [aria-current="page"], [aria-pressed="true"], [aria-selected="true"], .active, .current, .selected';
    const epBtnRe = /^(?:ep(?:isode)?\.?\s*)?\d{1,4}\b/i;
    for (const active of document.querySelectorAll(activeSel)) {
      if (!(active instanceof HTMLElement) || active.closest("header, footer, nav")) continue;
      const actText = cleanText(active.textContent || "", 60);
      if (!epBtnRe.test(actText)) continue;
      const parent = active.parentElement;
      if (!parent) continue;
      const siblings = [...parent.querySelectorAll('button, [role="button"]')].filter(isElementVisible);
      const idx = siblings.indexOf(active);
      if (idx >= 0 && idx + 1 < siblings.length) {
        siblings[idx + 1].click();
        return { clicked: true };
      }
    }
    return { clicked: false };
  }

  // ---- Messages from background.js ---------------------------------------------------------

  chrome.runtime.onMessage.addListener((msg, _sender, reply) => {
    if (!msg || typeof msg.type !== "string") return;
    if (msg.type === "fetch" && typeof msg.url === "string") {
      fetch(msg.url)
        .then(async (r) => {
          const text = (await r.text()).slice(0, MAX_FETCH_CHARS);
          reply({ status: r.status, ctype: r.headers.get("content-type") || "", text });
        })
        .catch((e) => reply({ status: 0, error: String(e) }));
      return true;
    }
    if (msg.type === "videos") {
      const list = [...document.querySelectorAll("video")]
        .filter((v) => isVisibleVideo(v))
        .map((v) => describeVideo(v));
      reply({ videos: list, frameUrl: location.href });
      return;
    }
    if (msg.type === "page_info" && isTop) {
      reply(collectPageInfo());
      return;
    }
    if (msg.type === "button_state") {
      for (const [v, entry] of entries) {
        if (!msg.videoId || vidId(v) === msg.videoId) {
          applyCaptureResult(entry, msg.result);
        }
      }
      reply({ ok: true });
      return;
    }
    if (msg.type === "start_player_muted") {
      reply(startPlayerMuted(Boolean(msg.tryClick)));
      return;
    }
    if (msg.type === "pause_and_mute") {
      pauseAndMuteAll();
      reply({ ok: true });
      return;
    }
    if (msg.type === "click_next_control" && isTop) {
      reply(clickNextControl(msg.episode_number ?? null, msg.episode_label ?? null, msg.allow_next !== false));
      return;
    }
    if (msg.type === "show_notice" && isTop) {
      showNotice(String(msg.text || ""), msg.tone === "warn" ? "warn" : "progress");
      reply({ ok: true });
      return;
    }
    if (msg.type === "hide_notice" && isTop) {
      hideNotice();
      reply({ ok: true });
      return;
    }
  });

  // ---- Toggle lifecycle --------------------------------------------------------------------

  function setActive(on) {
    enabled = Boolean(on);
    if (!enabled) {
      if (scanTimer) clearInterval(scanTimer);
      scanTimer = null;
      notifiedTab = false;
      notifiedDrm = false;
      removeAllButtons();
      hideNotice();
      return;
    }
    if (!scanTimer) scanTimer = setInterval(scan, 500);
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", scan, { once: true });
    } else {
      scan();
    }
  }

  chrome.storage.onChanged.addListener((changes, area) => {
    if (area === "local" && "enabled" in changes) {
      setActive(changes.enabled.newValue !== false);
    }
  });

  chrome.storage.local.get(["enabled"]).then(
    ({ enabled: stored = true }) => setActive(stored !== false),
    () => setActive(true),
  );
})();
