// The drop-down panel (design FT2.2 sections 3.2-3.4, 3.6, 3.9, 4.3a). Renders the service
// worker's state and active-tab probe over one port; keeps no durable state of its own.
//
// States (highest first): Off (A4), App not running (S4), Confirm (S2), Connect (S1),
// Connecting / Can't connect, Can't send this tab (A3), This tab is on the TV (E2),
// This tab plays a video (E1), No video in this tab (E3 + TV strip), Ready (S3).

import { posterInitials, posterShift } from "./capture.js";

const port = chrome.runtime.connect({ name: "panel" });
const $ = (id) => document.getElementById(id);
const RETRY_MS = 5000; // while the panel is open and the app does not answer (design S4)
const DRM_TEXT = "This video uses copy protection (DRM), so it can't be cast.";
const BROWSER_ONLY_TEXT = "This video's server only answers inside the browser, so it can't be cast.";

const rawTabParam = new URLSearchParams(location.search).get("tab");
const targetTabId = rawTabParam && /^\d+$/.test(rawTabParam) ? Number(rawTabParam) : null;

let current = null;
let tabInfo = null;
let confirming = false;
let sending = false;
let sendError = "";
let retry = null;
let autoFocus = true; // the first state with a card puts focus on its primary button (design 3.9)

function svgIcon(name, cls = "icon") {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("class", cls);
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS(ns, "use");
  use.setAttribute("href", `icons.svg#i-${name}`);
  svg.append(use);
  return svg;
}

function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (key === "onclick") el.addEventListener("click", value);
    else if (value !== undefined && value !== null) el.setAttribute(key, value);
  }
  el.append(...children.filter((c) => c !== null && c !== undefined));
  return el;
}

function button(label, onclick, { primary = false, id, disabled = false, icon = null } = {}) {
  const attrs = {
    class: `btn btn--block${primary ? " btn--primary" : ""}`,
    type: "button",
    onclick: disabled ? () => {} : onclick,
  };
  if (id) attrs.id = id;
  if (disabled) attrs["aria-disabled"] = "true";
  return h("button", attrs, icon, label);
}

function centred(icon, title, text, ...rest) {
  return h(
    "div",
    { class: "hero hero--center" },
    icon,
    h("div", {}, h("p", { class: "hero__title" }, title), text ? h("p", { class: "hero__text" }, text) : null),
    ...rest,
  );
}

function tile(name, extra = "") {
  return h("span", { class: `tile tile--lg ${extra}`.trim() }, svgIcon(name));
}

function errorLine(message) {
  return message ? h("p", { class: "hero__error", role: "alert" }, message) : null;
}

function spaced(code) {
  return `${code.slice(0, 3)} ${code.slice(3)}`;
}

function episodeLine(meta) {
  if (!meta) return "";
  const parts = [];
  if (meta.season != null) parts.push(`Season ${meta.season}`);
  if (meta.episode != null) parts.push(`Episode ${meta.episode}`);
  if (meta.episode_title) parts.push(meta.episode_title);
  if (meta.audio_label) parts.push(meta.audio_label);
  return parts.join(" · ");
}

function shortTitle(meta, domain) {
  const base = meta?.title || domain || "";
  if (meta?.season != null && meta?.episode != null) return `${base} · S${meta.season} E${meta.episode}`;
  if (meta?.episode != null) return `${base} · E${meta.episode}`;
  return base;
}

function posterSlot(title, posterDataUrl, { none = false } = {}) {
  if (none) {
    return h("span", { class: "poster poster--none", "aria-hidden": "true" }, svgIcon("tv-minimal-play"));
  }
  if (posterDataUrl) {
    const slot = h("span", { class: "poster", "aria-hidden": "true" });
    const img = h("img", { class: "poster__img", src: posterDataUrl, alt: "" });
    img.addEventListener("load", () => {
      if (!img.naturalWidth || !img.naturalHeight) return;
      const ratio = img.naturalWidth / img.naturalHeight;
      if (ratio < 0.58 || ratio > 0.76) {
        slot.classList.add("poster--fit");
        slot.prepend(h("img", { class: "poster__bg", src: posterDataUrl, alt: "" }));
      }
    });
    slot.append(img);
    return slot;
  }
  const slot = h("span", { class: "poster poster--default", "aria-hidden": "true" }, posterInitials(title));
  slot.style.setProperty("--ws-shift", String(posterShift(title)));
  return slot;
}

function mediaBlock(info, { noPoster = false } = {}) {
  const domain = info.domain || "";
  const title = info.metadata?.title || domain;
  const ep = episodeLine(info.metadata);
  const fav = info.faviconDataUrl
    ? h("img", { class: "fav-img", src: info.faviconDataUrl, alt: "", "aria-hidden": "true" })
    : h("span", { class: "fav", "aria-hidden": "true" }, (domain[0] || "?").toUpperCase());
  return h(
    "div",
    { class: "media" },
    posterSlot(title, info.posterDataUrl, { none: noPoster }),
    h(
      "div",
      { class: "media__body" },
      h("p", { class: "media__host" }, fav, h("span", { class: "media__domain" }, domain)),
      h("p", { class: "media__title" }, title),
      ep ? h("p", { class: "media__ep" }, ep) : null,
    ),
  );
}

function formatTime(secs) {
  if (typeof secs !== "number" || !Number.isFinite(secs) || secs < 0) return "0:00";
  const total = Math.floor(secs);
  const hrs = Math.floor(total / 3600);
  const mins = Math.floor((total % 3600) / 60);
  const rem = total % 60;
  const pad = (n) => String(n).padStart(2, "0");
  return hrs > 0 ? `${hrs}:${pad(mins)}:${pad(rem)}` : `${mins}:${pad(rem)}`;
}

function tvStateLine(tv) {
  if (!tv) return { dot: "dot--ok", text: "Waiting in the app" };
  const dev = tv.device || "TV";
  if (tv.phase === "playing") {
    if (tv.player_state === "paused") return { dot: "dot--warn", text: `Paused on ${dev}` };
    const pos = typeof tv.position === "number" && tv.position > 0 ? ` · ${formatTime(tv.position)}` : "";
    return { dot: "dot--ok", text: `Playing on ${dev}${pos}` };
  }
  if (tv.phase === "loading") return { dot: "dot--ok", text: `Starting on ${dev}...` };
  if (tv.phase === "needs_click" || tv.phase === "needs_tab") return { dot: "dot--warn", text: `Ended on ${dev}` };
  return { dot: "dot--ok", text: "Waiting in the app" };
}

function tvStrip(sent, tv) {
  if (!sent) return null;
  const status = tvStateLine(tv);
  const jump = !sent.tabClosed
    ? h(
        "button",
        {
          class: "icon-btn icon-btn--ghost",
          type: "button",
          "aria-label": "Go to the episode tab",
          title: "Go to the episode tab",
          onclick: () => send({ cmd: "focus_tab", tabId: sent.tabId }),
        },
        svgIcon("app-window"),
      )
    : null;
  return h(
    "div",
    { class: "tv" },
    svgIcon("monitor", "icon icon--dev"),
    h(
      "div",
      { class: "tv__body" },
      h("p", { class: "tv__title" }, shortTitle(sent.metadata, sent.domain)),
      h(
        "p",
        { class: "tv__state" },
        h("span", { class: `dot ${status.dot}`, "aria-hidden": "true" }),
        status.text,
      ),
    ),
    jump,
  );
}

function progressSteps(step) {
  const order = { opened: 0, capturing: 1, starting: 2 };
  const active = order[step] ?? 0;
  const labels = ["Open page", "Get stream", "Start on TV"];
  return h(
    "ol",
    { class: "steps", "aria-label": "Progress" },
    ...labels.map((label, idx) => {
      const s = idx < active ? "done" : idx === active ? "now" : "todo";
      const mark =
        s === "done"
          ? h("span", { class: "steps__mark", "aria-hidden": "true" }, svgIcon("check"))
          : s === "now"
            ? h("span", { class: "steps__mark", "aria-hidden": "true" }, h("span", { class: "spinner" }))
            : h("span", { class: "steps__mark", "aria-hidden": "true" });
      const attrs = { "data-s": s };
      if (s === "now") attrs["aria-current"] = "step";
      return h("li", attrs, mark, h("span", {}, label));
    }),
  );
}

// The one card (plus optional TV strip) for the state and its header status.
function view(state) {
  if (!state.enabled) {
    return {
      dot: "dot--hollow",
      word: "Off",
      nodes: [
        centred(
          tile("power", "tile--muted"),
          "Send to app is off",
          "No buttons on videos, and the app can't load the next episode.",
          button("Turn on", () => send({ cmd: "enabled", value: true }), { primary: true, id: "primary" }),
        ),
      ],
    };
  }
  if (state.app === "unknown") return { dot: "dot--hollow", word: "", nodes: [] };
  if (state.app === "down") {
    return {
      dot: "dot--warn",
      word: "App not running",
      nodes: [
        centred(
          tile("wifi-off", "tile--muted"),
          "Start ChromecastPlaylist",
          "The app must be running on this computer. This panel connects as soon as it starts.",
          button("Try again", () => send({ cmd: "retry" }), { id: "primary" }),
        ),
      ],
    };
  }
  if (state.pairing) {
    const code = state.pairing.code;
    return {
      dot: "dot--warn",
      word: "Waiting for the app",
      nodes: [
        centred(
          h("span", { class: "spinner", "aria-hidden": "true" }),
          "Allow this browser in the app",
          `ChromecastPlaylist asks you to allow ${state.browser}. Check that it shows this code:`,
          h("p", { class: "code", id: "code", "aria-label": `Code ${code.split("").join(" ")}` }, spaced(code)),
          button("Cancel", () => send({ cmd: "cancel" }), { id: "primary" }),
        ),
      ],
    };
  }
  if (!state.paired) {
    return {
      dot: "dot--hollow",
      word: "Not connected",
      nodes: [
        centred(
          tile("cast"),
          "Connect to ChromecastPlaylist",
          "Send videos you play in this browser to your TV, through the app on this computer.",
          button("Connect", () => send({ cmd: "connect" }), { primary: true, id: "primary" }),
          errorLine(state.error?.message),
          h("p", { class: "hero__alt" }, "Nothing leaves this computer."),
        ),
      ],
    };
  }
  if (!state.online && state.error) {
    return {
      dot: "dot--warn",
      word: "Not connected",
      nodes: [
        centred(
          tile("triangle-alert", "tile--muted"),
          "Can't connect to the app",
          "",
          errorLine(state.error.message),
          button("Try again", () => send({ cmd: "retry" }), { id: "primary" }),
        ),
      ],
    };
  }
  if (!state.online) {
    return {
      dot: "dot--warn",
      word: "Connecting...",
      nodes: [centred(h("span", { class: "spinner", "aria-hidden": "true" }), "Connecting to the app", "")],
    };
  }

  const keys = state.shortcut || "Alt+Shift+Y";
  const tv = state.tv;
  const loading = state.loading;

  // A2: Needs you (press play in the series tab or show hidden episode tab)
  const needsClick = Boolean(loading?.needsClick || tv?.phase === "needs_click");
  const needsTab = Boolean(loading?.needsTab || tv?.phase === "needs_tab");
  if (needsClick || needsTab) {
    const epNum = loading?.episodeNumber ?? tv?.target_episode;
    const epTabId = loading?.tabId ?? tv?.tab_id ?? state.sent?.tabId;
    const title = needsClick
      ? epNum != null
        ? `Press play on episode ${epNum}`
        : "Press play in your browser"
      : "Show the episode tab";
    const body = needsClick
      ? "Its player waits for a click. Casting continues as soon as the video starts."
      : "The episode is loading in a background tab. Show it so the player can start.";
    return {
      dot: "dot--warn",
      word: "Needs you",
      nodes: [
        h(
          "div",
          { class: "hero hero--warn", role: "alert" },
          h(
            "div",
            { class: "hero__top" },
            h("span", { class: "tile tile--warn" }, svgIcon(needsClick ? "mouse-pointer-click" : "app-window")),
            h("div", {}, h("p", { class: "hero__title" }, title), h("p", { class: "hero__text" }, body)),
          ),
          epTabId != null
            ? button("Go to the episode tab", () => send({ cmd: "focus_tab", tabId: epTabId }), {
                primary: true,
                id: "primary",
              })
            : null,
          button("Cancel", () => send({ cmd: "cancel_load" })),
        ),
        tvStrip(state.sent, tv),
      ].filter(Boolean),
    };
  }

  // A1: Loading next episode (3-step progress)
  if (loading || tv?.phase === "switching") {
    const step = loading?.step || tv?.switch_step || "opened";
    const epNum = loading?.episodeNumber ?? tv?.target_episode;
    const epTitle = loading?.episodeTitle || null;
    const showTab = loading ? loading.showTab : tv?.show_tab !== false;
    const targetInfo = state.sent
      ? {
          ...state.sent,
          metadata: {
            ...state.sent.metadata,
            episode: epNum ?? state.sent.metadata?.episode ?? null,
            episode_title: epTitle ?? state.sent.metadata?.episode_title ?? null,
          },
        }
      : null;
    return {
      dot: "dot--ok",
      word: "Connected",
      nodes: [
        h(
          "div",
          { class: "hero" },
          h("p", { class: "eyebrow" }, "Next episode"),
          targetInfo ? mediaBlock(targetInfo) : null,
          progressSteps(step),
          h(
            "p",
            { class: "hero__text" },
            showTab ? "The episode tab shows for a moment, then you go back to your tab." : "Keep the episode tab open.",
          ),
          button("Cancel", () => send({ cmd: "cancel_load" }), { id: "primary" }),
        ),
      ],
    };
  }

  // A3: Can't send this tab (DRM or browser-only host)
  if (tabInfo && (tabInfo.hasDrm || tabInfo.browserOnly)) {
    const isDrm = tabInfo.hasDrm;
    return {
      dot: "dot--ok",
      word: "Connected",
      nodes: [
        h(
          "div",
          { class: "hero" },
          h("p", { class: "eyebrow" }, "This tab"),
          mediaBlock(tabInfo, { noPoster: true }),
          h(
            "div",
            { class: "hero__top" },
            h("span", { class: "tile tile--warn" }, svgIcon(isDrm ? "shield-alert" : "triangle-alert")),
            h(
              "div",
              {},
              h("p", { class: "hero__title" }, isDrm ? "Protected video" : "Plays only in the browser"),
              h("p", { class: "hero__text" }, tabInfo.refusalMessage || (isDrm ? DRM_TEXT : BROWSER_ONLY_TEXT)),
            ),
          ),
        ),
        tvStrip(state.sent, tv),
      ].filter(Boolean),
    };
  }

  // E2: This tab is on the TV / waiting in the app
  const isSentTab = Boolean(
    tabInfo && state.sent && state.sent.tabId === tabInfo.tabId && state.sent.pageUrl === tabInfo.pageUrl,
  );
  if (isSentTab && state.sent) {
    const st = tvStateLine(tv);
    const hasProg = tv && typeof tv.duration === "number" && tv.duration > 0 && typeof tv.position === "number";
    const progBar = hasProg ? h("div", { class: "prog__bar" }) : null;
    if (progBar) progBar.style.setProperty("--p", String(Math.min(Math.max(tv.position / tv.duration, 0), 1)));
    const nextRow = tv?.up_next
      ? h(
          "div",
          { class: "next" },
          svgIcon("skip-forward"),
          "Up next ",
          h(
            "b",
            {},
            tv.up_next.number != null && tv.up_next.title
              ? `Episode ${tv.up_next.number} · ${tv.up_next.title}`
              : tv.up_next.number != null
                ? `Episode ${tv.up_next.number}`
                : tv.up_next.title || "",
          ),
          h("span", { class: "next__auto" }, tv.auto_next !== false ? "Auto" : "Off"),
        )
      : null;
    return {
      dot: "dot--ok",
      word: "Connected",
      nodes: [
        h(
          "div",
          { class: "hero" },
          h("p", { class: "eyebrow" }, h("span", { class: `dot ${st.dot}`, "aria-hidden": "true" }), st.text.split(" · ")[0]),
          mediaBlock(tabInfo),
          hasProg
            ? h(
                "div",
                { class: "prog" },
                progBar,
                h("div", { class: "prog__meta" }, h("span", {}, formatTime(tv.position)), h("span", {}, formatTime(tv.duration))),
              )
            : null,
          nextRow,
          errorLine(sendError),
        ),
        h(
          "button",
          {
            class: "btn btn--link hero__link",
            type: "button",
            disabled: sending ? "" : null,
            onclick: () => triggerSend(),
          },
          sending ? "Sending..." : "Send this tab again",
        ),
      ],
    };
  }

  // E1: This tab plays a video
  if (tabInfo?.hasVideo) {
    return {
      dot: "dot--ok",
      word: "Connected",
      nodes: [
        h(
          "div",
          { class: "hero" },
          h("p", { class: "eyebrow" }, "This tab"),
          mediaBlock(tabInfo),
          button(sending ? "Sending..." : "Send to app", () => triggerSend(), {
            primary: true,
            id: "primary",
            disabled: sending,
            icon: sending ? h("span", { class: "spinner", "aria-hidden": "true" }) : svgIcon("cast"),
          }),
          errorLine(sendError),
          h(
            "p",
            { class: "hero__alt" },
            "Or press ",
            h("b", {}, "Send to app"),
            " on the video · ",
            h("span", { class: "kbd" }, keys),
          ),
        ),
        tvStrip(state.sent, tv),
      ].filter(Boolean),
    };
  }

  // E3: No video in this tab, something sent this session
  if (state.sent) {
    return {
      dot: "dot--ok",
      word: "Connected",
      nodes: [
        h(
          "div",
          { class: "hero" },
          h(
            "div",
            { class: "hero__top" },
            h("span", { class: "tile tile--muted" }, svgIcon("tv-minimal-play")),
            h(
              "div",
              {},
              h("p", { class: "hero__title" }, "No video in this tab"),
              h("p", { class: "hero__text" }, "Play a video, then press ", h("b", {}, "Send to app"), " on it."),
            ),
          ),
        ),
        tvStrip(state.sent, tv),
      ].filter(Boolean),
    };
  }

  // S3: Ready (nothing sent yet)
  return {
    dot: "dot--ok",
    word: "Connected",
    nodes: [
      h(
        "div",
        { class: "hero" },
        h(
          "div",
          { class: "hero__top" },
          h("span", { class: "tile tile--ok" }, svgIcon("circle-check")),
          h(
            "div",
            {},
            h("p", { class: "hero__title" }, "Ready"),
            h("p", { class: "hero__text" }, "Play a video on any site, then press ", h("b", {}, "Send to app"), " on the video."),
          ),
        ),
        h(
          "div",
          { class: "s3-vid", "aria-hidden": "true" },
          h("span", { class: "s3-cpb" }, svgIcon("cast"), h("span", {}, "Send to app")),
          h("span", { class: "s3-vid__ctl" }),
        ),
        h("p", { class: "hero__alt" }, "No button, for example in fullscreen? Press ", h("span", { class: "kbd" }, keys)),
      ),
    ],
  };
}

function confirmCard() {
  return centred(
    tile("log-out", "tile--muted"),
    "Disconnect this browser?",
    "You can connect it again from this panel.",
    h(
      "div",
      { class: "hero__actions" },
      h("button", { class: "btn btn--danger", type: "button", id: "primary", onclick: disconnect }, "Disconnect"),
      h("button", { class: "btn", type: "button", onclick: () => setConfirming(false) }, "Cancel"),
    ),
  );
}

function triggerSend() {
  if (sending) return;
  sending = true;
  sendError = "";
  render(current, true);
  send({ cmd: "send_tab", tabId: targetTabId });
}

function render(state, force = false) {
  if (!state) return;
  const wasOnline = Boolean(current?.online);
  const changed = force || !current || JSON.stringify(current) !== JSON.stringify(state);
  current = state;
  if (!state.paired) confirming = false;
  $("menu-shortcut-keys").textContent = state.shortcut || "Alt+Shift+Y";
  const { dot, word, nodes } = view(state);
  $("status-dot").className = `dot ${dot}`;
  $("status-text").textContent = word;
  $("enabled").checked = state.enabled;
  $("more").hidden = !state.paired;
  if (!state.paired) closeMenu(false);
  const body = $("body");
  const focusWasInBody = body.contains(document.activeElement);
  if (changed || confirming) body.replaceChildren(...(confirming ? [confirmCard()] : nodes));
  if ((autoFocus && state.app !== "unknown") || focusWasInBody) {
    const active = document.activeElement;
    if (!autoFocus || active === document.body || active === $("enabled") || focusWasInBody) {
      ($("primary") ?? $("enabled")).focus();
    }
    if (!state.online || !state.enabled || tabInfo !== null) autoFocus = false;
  }
  clearInterval(retry);
  retry = state.app === "down" ? setInterval(() => send({ cmd: "retry" }), RETRY_MS) : null;
  if (state.online && state.enabled && !wasOnline) {
    send({ cmd: "tab_probe", tabId: targetTabId });
  }
}

function send(msg) {
  port.postMessage(msg);
}

function setConfirming(on) {
  confirming = on;
  render(current, true);
  if (!on) $("more").focus();
}

function disconnect() {
  confirming = false;
  send({ cmd: "disconnect" });
}

function menuItems() {
  return [...$("menu").querySelectorAll('[role="menuitem"]')].filter((el) => !el.hidden);
}

function openMenu() {
  $("menu").hidden = false;
  $("more").setAttribute("aria-expanded", "true");
  menuItems()[0]?.focus();
}

function closeMenu(refocus = true) {
  if ($("menu").hidden) return;
  $("menu").hidden = true;
  $("more").setAttribute("aria-expanded", "false");
  if (refocus) $("more").focus();
}

$("enabled").addEventListener("change", (event) => send({ cmd: "enabled", value: event.target.checked }));
$("more").addEventListener("click", () => ($("menu").hidden ? openMenu() : closeMenu()));
$("menu-shortcut").addEventListener("click", () => {
  closeMenu(false);
  send({ cmd: "open_shortcuts" });
});
$("menu-help").addEventListener("click", () => {
  closeMenu(false);
  void chrome.tabs.create({ url: chrome.runtime.getURL("help.html") });
});
$("menu-disconnect").addEventListener("click", () => {
  closeMenu(false);
  setConfirming(true);
  $("primary")?.focus();
});
document.addEventListener("keydown", (event) => {
  if ($("menu").hidden) return;
  if (event.key === "Escape") {
    event.preventDefault();
    closeMenu();
  } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
    event.preventDefault();
    const items = menuItems();
    const idx = items.indexOf(document.activeElement);
    const next = event.key === "ArrowDown" ? (idx + 1) % items.length : (idx - 1 + items.length) % items.length;
    items[next]?.focus();
  }
});
document.addEventListener("click", (event) => {
  if (!$("menu").hidden && !$("menu").contains(event.target) && !$("more").contains(event.target)) closeMenu(false);
});
port.onMessage.addListener((msg) => {
  if (msg?.type === "state") {
    render(msg.state);
  } else if (msg?.type === "tab_info") {
    tabInfo = msg.tab;
    render(current, true);
  } else if (msg?.type === "send_result") {
    sending = false;
    sendError = msg.result?.ok ? "" : msg.result?.message || "Couldn't send. Try again.";
    render(current, true);
  }
});
send({ cmd: "tab_probe", tabId: targetTabId });
