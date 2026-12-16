// The Web stream view of the phone remote (FT2.8; design.md 5, the desktop rules of
// ui/web_stream.py). It renders snapshot.web_stream and sends play_web_stream, play_web_episode,
// cancel_web_stream_wait, clear_web_stream and the Autoplay setting; it never talks to the browser
// extension (only the core does). Pictures come from /api/web-stream/poster and /favicon.

import { deviceStatus, playMode, selectedDevice } from "./derived.js";
import { MODE_UI, applyWrite, el, icon, setIcon, setLabel, syncList } from "./dom.js";
import { formatTime } from "./format.js";
import { createMenu } from "./playlist.js";
import { S } from "./strings.js";
import { languageName } from "./tracks.js";

const AGE_EVERY_MS = 30_000;
const PORTRAIT = [0.58, 0.76]; // width / height that fills the 2:3 slot (design 4.3a)
const WAITING = new Set(["switching", "needs_click", "needs_browser", "needs_tab", "needs_pick"]);
const TARGET_LINE = new Set(["switching", "needs_click", "needs_browser", "needs_tab"]);
const STEP_ORDER = { opened: 0, capturing: 1, starting: 2 };

// ---- Pure helpers (tested directly) ------------------------------------------------------------

/** Default-poster hue shift 0..11: FNV-1a 32 of the trimmed, lower-cased, space-collapsed title
 * (core/webstream.py poster_shift; same colour on the desktop, the phone and the panel). */
export function posterShift(title) {
  let h = 0x811c9dc5;
  for (const b of new TextEncoder().encode(String(title).trim().toLowerCase().replace(/\s+/g, " "))) {
    h = Math.imul(h ^ b, 0x01000193) >>> 0;
  }
  return h % 12;
}

/** {tone, text} of the title-row extension status (design 4.3). */
export function extStatus(ext) {
  const browser = ext?.browser || S.ws.browser;
  switch (ext?.status) {
    case "connected":
      return { tone: "ok", text: S.ws.ext.connected(browser) };
    case "off":
      return { tone: "warn", text: S.ws.ext.off(browser) };
    case "disconnected":
      return { tone: "warn", text: S.ws.ext.disconnected };
    case "unavailable":
      return { tone: "danger", text: S.ws.ext.unavailable };
    default:
      return { tone: "hollow", text: S.ws.ext.none };
  }
}

/** "just now", "5 min ago", "2 h ago", "3 d ago" since `sentAt` (Unix seconds). */
export function sentAge(sentAt, nowS) {
  const delta = Math.max(nowS - sentAt, 0);
  if (delta < 60) return S.ws.justNow;
  const minutes = Math.floor(delta / 60);
  if (minutes < 60) return S.ws.minAgo(minutes);
  const hours = Math.floor(minutes / 60);
  return hours < 24 ? S.ws.hrAgo(hours) : S.ws.dAgo(Math.floor(hours / 24));
}

/** "Season 1 · Episode 7 · The Quiet Comet"; while switching or waiting: the target episode. */
export function episodeLine(ws, stream) {
  const parts = [];
  if (TARGET_LINE.has(ws.phase)) {
    const target = (ws.episodes ?? []).find((ep) => ep.current) ?? null;
    const n = target?.number ?? ws.target_episode ?? null;
    if (target !== null || n !== null) {
      if (stream.season != null) parts.push(S.ws.season(stream.season));
      if (n !== null) parts.push(S.ws.episode(n));
      if (target?.title) parts.push(target.title);
      if (parts.length) return parts.join(" · ");
    }
  }
  if (stream.season != null) parts.push(S.ws.season(stream.season));
  if (stream.episode != null) parts.push(S.ws.episode(stream.episode));
  if (stream.episode_title) parts.push(stream.episode_title);
  return parts.join(" · ");
}

/** {first, rest} of the subtitles chip ("English +17"), or null without subtitles. */
export function subtitlesChip(languages, count) {
  if (!(count > 0)) return null;
  if (!languages?.length) return { first: S.ws.tracks(count), rest: 0 };
  const raw = languages[0];
  const pretty = languageName(raw);
  return { first: pretty === S.unknownLanguage ? raw : pretty, rest: count - 1 };
}

/** {label, resume} of the ready card's primary button (design 4.4 W1, W10). */
export function primaryAction(stream, resumeOnPlay) {
  if (stream.resume_position > 0 && resumeOnPlay) return { label: S.ws.resumeFrom(formatTime(stream.resume_position)), resume: true };
  return { label: stream.watched ? S.ws.playAgain : S.play, resume: false };
}

/** The row's own title: its title, "Episode {n}", or its label. */
export function episodeTitle(ep) {
  if (ep.title) return ep.title;
  if (ep.number != null) return S.ws.episode(ep.number);
  return ep.label || S.ws.episodeWord;
}

/** True while this stream is the one loading or playing on the TV. */
export const playingThis = (ws) =>
  ws.stream != null && ws.current_source === "web_stream" && (ws.phase === "playing" || ws.phase === "loading");

/** {kind, text} of an episode row's mark (design 4.3; desktop _row_mark). */
export function rowMark(ep, index, ws, playerState) {
  if (ep.current) {
    if (ws.phase === "playing" && ws.current_source === "web_stream") {
      return playerState === "paused" ? { kind: "paused", text: S.ws.marks.paused } : { kind: "playing", text: S.ws.marks.playing };
    }
    if (["loading", "switching", "refreshing"].includes(ws.phase)) return { kind: "loading", text: S.ws.marks.loading };
    if (["needs_click", "needs_browser", "needs_tab"].includes(ws.phase)) return { kind: "waiting", text: S.ws.marks.waiting };
  }
  if (ws.up_next_index === index && !ep.current) return { kind: "up_next", text: S.ws.marks.up_next };
  if (ep.watched) return { kind: "watched", text: S.ws.marks.watched };
  if (ep.resume_fraction != null && ep.remaining_s != null) {
    return { kind: "progress", text: S.ws.minLeft(Math.max(1, Math.round(ep.remaining_s / 60))) };
  }
  if (ep.opened) return { kind: "opened", text: S.ws.marks.opened };
  return { kind: "none", text: "" };
}

/** The accessible name of a row: "Episode 7, The Quiet Comet, Playing". */
export function rowName(ep, mark) {
  const title = episodeTitle(ep);
  const n = ep.number != null && title !== S.ws.episode(ep.number) ? ep.number : null;
  return S.ws.rowName(n, title, mark.text);
}

/** The footer: {kind: "next" | "last" | "nolist", text}. */
export function upNextView(ws) {
  if (!ws.episodes?.length) return { kind: "nolist", text: S.ws.noList };
  const nxt = ws.up_next_index != null ? ws.episodes[ws.up_next_index] : undefined;
  if (!nxt) return { kind: "last", text: S.ws.lastEpisode };
  const text = nxt.number != null && nxt.title ? S.ws.episodeTitle(nxt.number, nxt.title) : episodeTitle(nxt);
  return { kind: "next", text };
}

/** The W4-W7 notice: {tone, glyph, title, body, steps} (desktop _render_notice). */
export function noticeView(ws, showTab) {
  const n = ws.target_episode;
  const ep = n != null ? S.ws.episodeRef(n) : S.ws.nextEpisodeRef;
  const browser = ws.extension?.browser || S.ws.yourBrowser;
  switch (ws.phase) {
    case "switching":
      return {
        tone: "progress",
        glyph: null,
        title: n != null ? S.ws.loadingEpisode(n) : S.ws.loadingNext,
        body: showTab ? S.ws.showTabBody : S.ws.keepTabBody,
        steps: true,
      };
    case "needs_click":
      return { tone: "warn", glyph: "mouse-pointer-click", title: S.ws.pressPlay, body: S.ws.pressPlayBody(ep), steps: false };
    case "needs_browser":
      return { tone: "warn", glyph: "app-window", title: S.ws.openBrowser, body: S.ws.openBrowserBody(browser), steps: false };
    case "needs_tab":
      return { tone: "warn", glyph: "app-window", title: S.ws.showTab, body: S.ws.showTabWaitBody, steps: false };
    default:
      return { tone: "warn", glyph: "app-window", title: S.ws.pick, body: S.ws.pickBody, steps: false };
  }
}

// ---- The view ----------------------------------------------------------------------------------

/** store; send(command) -> bool; online() -> bool; held() -> bool (reconnecting: Play is off). */
export function createWebStream({ store, send, online, held = () => false, now = () => Date.now() }) {
  const write = (tag, attrs, ...children) => el(tag, { ...attrs, "data-write": "" }, ...children);
  const clickable = (node, run) =>
    node.addEventListener("click", () => {
      if (node.getAttribute("aria-disabled") !== "true") run();
    });

  // ---- head: title, extension status, overflow menu
  const extDot = el("span", { class: "dot", "aria-hidden": "true" });
  const extText = el("span", { class: "truncate" });
  const moreBtn = el("button", { class: "icon-btn icon-btn--ghost", type: "button", "aria-label": S.more, "aria-haspopup": "menu", "aria-expanded": "false" }, icon("ellipsis"));
  const head = el(
    "div",
    { class: "ws-head" },
    el("h2", { class: "list-title", id: "webstream-title" }, S.webStream),
    el("p", { class: "ws-ext", role: "status" }, extDot, extText),
    moreBtn,
  );
  let menu = null; // made on the first open: no menu on the page until the user asks for it
  let fromStart = null;
  let clearItem = null;
  moreBtn.addEventListener("click", () => {
    if (menu === null) {
      menu = createMenu(S.ws.options);
      fromStart = menu.item(S.ws.playFromStart, () => send({ type: "play_web_stream", resume: false }), "button", menu.node, "play");
      clearItem = menu.item(S.ws.clear, () => send({ type: "clear_web_stream" }), "button", menu.node, "trash-2");
      fromStart.setAttribute("data-write", "");
      clearItem.setAttribute("data-write", "");
      renderMenu();
    }
    menu.toggle(moreBtn);
  });

  function renderMenu() {
    const snap = store.snapshot;
    if (menu === null || snap === null) return;
    if (canPlayReason(snap) !== null) fromStart.dataset.disabled = "";
    else delete fromStart.dataset.disabled;
    if (playingThis(snap.web_stream)) clearItem.dataset.disabled = "";
    else delete clearItem.dataset.disabled;
    for (const item of [fromStart, clearItem]) applyWrite(item, online()); // the menu lives on <body>
  }

  // ---- empty state (W0)
  const step = ([title, text], n) => {
    const disc = el("span", { class: "ws-step__n", "aria-hidden": "true" }, String(n));
    const t = el("p", { class: "ws-step__title" }, title);
    const c = el("p", { class: "caption" }, text);
    return { node: el("li", { class: "ws-step" }, disc, el("div", {}, t, c)), disc, t, c };
  };
  const steps = [step(S.ws.stepConnect, 1), step(S.ws.stepPlay, 2), step(S.ws.stepSend, 3)];
  const empty = el(
    "div",
    { class: "ws-empty" },
    el(
      "div",
      { class: "card empty-state" },
      icon("tv-minimal-play", "icon empty-state__icon"),
      el("p", { class: "empty-state__title" }, S.ws.emptyTitle),
      el("p", { class: "text-secondary" }, S.ws.emptyHint),
    ),
    el("ol", { class: "ws-howto", "aria-label": S.ws.howTo }, ...steps.map((s) => s.node)),
  );

  // ---- card: poster, host line, title, episode line, facts
  const posterBg = el("img", { class: "ws-poster__bg", alt: "", hidden: "" });
  const posterImg = el("img", { class: "ws-poster__img", alt: "", hidden: "" });
  const siteFav = el("img", { alt: "", hidden: "" });
  const siteLetter = el("span", {});
  const posterSite = el("span", { class: "ws-poster__site" }, siteFav, siteLetter);
  const posterTitle = el("span", { class: "ws-poster__title" });
  const posterInitials = el("span", { class: "ws-poster__initials" });
  const poster = el("span", { class: "ws-poster ws-poster--default", "aria-hidden": "true" }, posterBg, posterImg, posterSite, posterTitle, posterInitials);
  const fav = el("img", { class: "ws-fav", alt: "", hidden: "" });
  const globe = icon("globe", "icon ws-globe");
  const domain = el("span", { class: "truncate" });
  const age = el("span", { class: "caption ws-age" });
  const title = el("p", { class: "ws-card__title" });
  const epLine = el("p", { class: "ws-card__ep" });
  const facts = el("ul", { class: "ws-facts", "aria-label": S.ws.facts });
  const media = el(
    "div",
    { class: "ws-media" },
    poster,
    el("div", { class: "ws-media__text" }, el("p", { class: "ws-card__host" }, fav, globe, domain, age), title, epLine),
  );

  // ---- state area: ready (resume + primary), status row, notice
  const resumeBar = el("div", { class: "ws-resume__bar" });
  const resumeCaption = el("p", { class: "caption" });
  const resume = el("div", { class: "ws-resume" }, resumeBar, resumeCaption);
  const playText = el("span", {});
  const playBtn = write("button", { class: "btn btn--primary ws-play", type: "button" }, icon("play"), playText);
  let playResume = true;
  clickable(playBtn, () => send({ type: "play_web_stream", resume: playResume }));

  const badge = el("span", { class: "badge", hidden: "" }, icon("zap"), el("span", { class: "badge__label" }));
  const statusSpin = el("span", { class: "spinner", "aria-hidden": "true", hidden: "" });
  const statusText = el("span", {});
  const statusCancel = write("button", { class: "btn ws-cancel", type: "button" }, S.cancel);
  const status = el("div", { class: "ws-status", role: "status" }, badge, statusSpin, statusText, statusCancel);

  const noticeGlyph = el("span", { class: "ws-notice__glyph" });
  const noticeTitle = el("p", { class: "ws-notice__title" });
  const stepItems = S.ws.steps.map((label) => el("li", {}, el("span", { class: "ws-steps__mark" }), label));
  const stepList = el("ol", { class: "ws-steps", "aria-label": S.ws.stepsLabel }, ...stepItems);
  const noticeBody = el("p", { class: "ws-notice__body" });
  const noticeCancel = write("button", { class: "btn", type: "button" }, S.cancel);
  const notice = el("div", { class: "ws-notice" }, el("div", { class: "ws-notice__head" }, noticeGlyph, noticeTitle), stepList, noticeBody, noticeCancel);
  for (const b of [statusCancel, noticeCancel]) clickable(b, () => send({ type: "cancel_web_stream_wait" }));

  // ---- up-next footer with the Autoplay switch
  const nextIcon = el("span", { class: "ws-next__icon" }, icon("skip-forward"));
  const nextCaption = el("span", { class: "caption" }, S.ws.upNext);
  const nextLabel = el("b", {});
  const nextNote = el("span", {});
  const autoplay = write("input", { class: "switch", type: "checkbox", role: "switch", "aria-label": S.ws.autoplay });
  const auto = el("label", { class: "ws-auto" }, el("span", { "aria-hidden": "true" }, S.ws.autoplay), autoplay);
  const next = el("div", { class: "ws-next" }, nextIcon, el("span", { class: "ws-next__text" }, nextCaption, nextLabel, nextNote), auto);
  autoplay.addEventListener("change", () => {
    if (autoplay.getAttribute("aria-disabled") === "true") return render(); // offline: back as it was
    send({ type: "update_settings", web_stream_auto_next: autoplay.checked });
  });

  const card = el("section", { class: "card ws-card" }, media, facts, resume, playBtn, status, notice, next);

  // ---- episodes
  const epsMeta = el("span", { class: "caption" });
  const epsHead = el("div", { class: "ws-eps-head" }, el("h3", {}, S.ws.episodes), epsMeta);
  const list = el("ul", { class: "row-list ws-eps", "aria-label": S.ws.episodes });

  const node = el("div", { class: "ws-view" }, head, empty, card, epsHead, list);

  // ---- pictures: shown once loaded; a failed load keeps the default poster / globe
  function loadImg(img, url, onLoad, onFail) {
    if (url === null) {
      img.removeAttribute("src");
      img.hidden = true;
      onFail();
      return;
    }
    if (img.getAttribute("src") === url) return;
    img.hidden = true;
    onFail();
    img.onload = () => img.getAttribute("src") === url && onLoad();
    img.onerror = () => img.getAttribute("src") === url && onFail();
    img.src = url;
  }

  function showPoster(on) {
    poster.classList.toggle("ws-poster--default", !on);
    for (const n of [posterSite, posterTitle, posterInitials]) n.hidden = on;
    posterImg.hidden = !on;
    const ratio = on ? posterImg.naturalWidth / posterImg.naturalHeight : 1;
    const fit = on && !(ratio >= PORTRAIT[0] && ratio <= PORTRAIT[1]);
    poster.classList.toggle("ws-poster--fit", fit);
    posterBg.hidden = !fit;
  }

  function renderPictures(stream) {
    const v = encodeURIComponent(`${stream.page_key}-${stream.sent_at}`);
    const posterUrl = stream.has_poster ? `/api/web-stream/poster?v=${v}` : null;
    const favUrl = stream.has_favicon ? `/api/web-stream/favicon?v=${v}` : null;
    poster.style.setProperty("--ws-shift", String(posterShift(stream.title || stream.domain)));
    posterTitle.textContent = stream.title || stream.domain;
    posterInitials.textContent = (stream.title || stream.domain)
      .split(/\s+/)
      .filter(Boolean)
      .slice(0, 2)
      .map((w) => w[0])
      .join("")
      .toUpperCase();
    siteLetter.textContent = stream.domain.charAt(0).toUpperCase();
    if (posterUrl !== null && posterBg.getAttribute("src") !== posterUrl) posterBg.src = posterUrl;
    loadImg(posterImg, posterUrl, () => showPoster(true), () => showPoster(false));
    const showFav = (on) => {
      fav.hidden = !on;
      globe.toggleAttribute("hidden", on);
      siteFav.hidden = !on;
      siteLetter.hidden = on;
    };
    loadImg(fav, favUrl, () => showFav(true), () => showFav(false));
    if (favUrl !== null && siteFav.getAttribute("src") !== favUrl) siteFav.src = favUrl;
  }

  // ---- rows
  function createRow() {
    const num = el("span", { class: "chip num ws-ep__num", "aria-hidden": "true" });
    const t = el("span", { class: "row__title", "aria-hidden": "true" });
    const body = write("button", { class: "row__body", type: "button" }, num, t);
    const end = el("span", { class: "ws-ep__end", "aria-hidden": "true" });
    const progress = el("span", { class: "row-progress", "aria-hidden": "true", hidden: "" });
    const row = el("li", { class: "card card--row ws-ep" }, body, end, progress);
    row.refs = { num, t, body, end, progress };
    clickable(body, () => {
      const ws = store.snapshot?.web_stream;
      const index = Number(row.dataset.key);
      const ep = ws?.episodes?.[index];
      if (!ep || held() || (ep.current && playingThis(ws))) return; // the playing episode: nothing
      send({ type: "play_web_episode", index });
    });
    return row;
  }

  function markNodes(mark) {
    const word = (cls, ...kids) => el("span", { class: `ws-ep__mark ${cls}` }, ...kids);
    switch (mark.kind) {
      case "playing":
      case "paused":
        return [word("ws-ep__mark--now", icon("volume-2"), mark.text)];
      case "loading":
        return [word("ws-ep__mark--loading", el("span", { class: "spinner", "aria-hidden": "true" }), mark.text)];
      case "waiting":
        return [word("ws-ep__mark--waiting", icon("app-window"), mark.text)];
      case "up_next":
        return [word("ws-ep__mark--next", mark.text)];
      case "watched":
        return [el("span", { class: "row__watched" }, icon("check")), word("", mark.text)];
      case "opened":
        return [word("ws-ep__mark--opened", icon("eye"), mark.text)];
      case "progress":
        return [word("", mark.text)];
      default:
        return [];
    }
  }

  function updateRow(row, ep, ws, snap, index) {
    const r = row.refs;
    const mark = rowMark(ep, index, ws, snap.state);
    row.classList.toggle("card--current", ep.current === true);
    row.classList.toggle("ws-ep--watched", ep.watched === true);
    r.num.textContent = ep.number != null ? String(ep.number) : ep.label || String(index + 1);
    r.t.textContent = episodeTitle(ep);
    const markKey = `${mark.kind}:${mark.text}`;
    if (row.dataset.mark !== markKey) {
      row.dataset.mark = markKey;
      r.end.replaceChildren(...markNodes(mark));
    }
    const fraction = ep.resume_fraction;
    r.progress.hidden = fraction == null;
    if (fraction != null) r.progress.style.setProperty("--progress", String(fraction));
    setLabel(r.body, rowName(ep, mark), online());
    if (held()) r.body.dataset.disabled = "";
    else delete r.body.dataset.disabled;
  }

  // ---- render
  function renderAge() {
    const stream = store.snapshot?.web_stream?.stream;
    if (stream) age.textContent = S.ws.sentAge(sentAge(stream.sent_at, now() / 1000));
  }
  setInterval(() => {
    if (node.isConnected && node.closest("[hidden]") === null) renderAge();
  }, AGE_EVERY_MS);

  function canPlayReason(snap) {
    const st = deviceStatus(snap);
    if (st === "none" || st === "unreachable") return S.chooseDeviceFirst;
    return held() ? S.reconnecting : null;
  }

  function renderSteps(stepName) {
    const active = STEP_ORDER[stepName ?? "opened"] ?? 0;
    stepItems.forEach((li, i) => {
      const mark = li.firstChild;
      if (i < active) {
        li.dataset.s = "done";
        li.removeAttribute("aria-current");
        mark.replaceChildren(icon("check"));
      } else if (i === active) {
        li.dataset.s = "now";
        li.setAttribute("aria-current", "step");
        if (!mark.querySelector(".spinner")) mark.replaceChildren(el("span", { class: "spinner", "aria-hidden": "true" }));
      } else {
        delete li.dataset.s;
        li.removeAttribute("aria-current");
        mark.replaceChildren();
      }
    });
  }

  function render() {
    const snap = store.snapshot;
    if (snap === null) return;
    const ws = snap.web_stream ?? { extension: {}, stream: null, episodes: [], phase: "idle" };
    const ext = extStatus(ws.extension);
    extDot.className = ext.tone === "hollow" ? "dot dot--hollow" : `dot dot--${ext.tone}`;
    extText.textContent = ext.text;
    const stream = ws.stream;
    moreBtn.hidden = stream == null;
    empty.hidden = stream != null;
    card.hidden = stream == null;
    if (stream == null) {
      menu?.close(false);
      const connected = ws.extension?.status === "connected" || ws.extension?.status === "off";
      const [t, c] = connected ? S.ws.stepConnected : S.ws.stepConnect;
      steps[0].t.textContent = t;
      steps[0].c.textContent = connected ? c(ws.extension.browser || S.ws.yourBrowser) : c;
      steps[0].node.classList.toggle("ws-step--done", connected);
      steps[0].disc.replaceChildren(connected ? icon("check") : "1");
      epsHead.hidden = true;
      list.hidden = true;
      list.replaceChildren();
      return;
    }

    const reason = canPlayReason(snap);
    renderMenu();

    // card
    renderPictures(stream);
    domain.textContent = stream.domain;
    renderAge();
    const shownTitle = stream.title || stream.domain;
    title.textContent = shownTitle;
    title.title = shownTitle;
    const line = episodeLine(ws, stream);
    epLine.textContent = line;
    epLine.hidden = line === "";
    card.setAttribute(
      "aria-label",
      stream.season != null && stream.episode != null
        ? S.ws.cardSE(shownTitle, stream.season, stream.episode)
        : stream.episode != null
          ? S.ws.cardE(shownTitle, stream.episode)
          : S.ws.card(shownTitle),
    );

    const chips = [];
    if (stream.server_label) chips.push(el("li", { class: "chip" }, `${S.ws.server} `, el("b", {}, stream.server_label)));
    if (stream.height != null) chips.push(el("li", { class: "chip" }, el("b", {}, `${stream.height}p`)));
    if (stream.audio_label) chips.push(el("li", { class: "chip" }, el("b", {}, stream.audio_label)));
    const subs = subtitlesChip(stream.subtitle_languages, stream.subtitle_count);
    if (subs !== null) {
      chips.push(
        el("li", { class: "chip" }, icon("captions"), el("span", { class: "sr-only" }, S.ws.subtitlesPrefix), el("b", {}, subs.first), subs.rest > 0 ? ` +${subs.rest}` : ""),
      );
    }
    const chipsKey = chips.map((c) => c.textContent).join("|");
    if (facts.dataset.key !== chipsKey) {
      facts.dataset.key = chipsKey;
      facts.replaceChildren(...chips);
    }
    facts.hidden = chips.length === 0;

    // state area
    const phase = ws.phase === "idle" ? "ready" : ws.phase;
    const device = selectedDevice(snap)?.name ?? S.ws.tv;
    resume.hidden = true;
    playBtn.hidden = phase !== "ready";
    status.hidden = !["loading", "playing", "refreshing"].includes(phase);
    notice.hidden = !WAITING.has(phase);
    if (phase === "ready") {
      const action = primaryAction(stream, snap.settings?.resume_on_play !== false);
      playResume = action.resume;
      playText.textContent = action.label;
      setLabel(playBtn, action.label, online());
      if (reason !== null) playBtn.dataset.disabled = "";
      else delete playBtn.dataset.disabled;
      playBtn.title = reason ?? "";
      const at = stream.resume_position;
      if (action.resume) {
        resume.hidden = false;
        const known = stream.duration > 0;
        resumeBar.hidden = !known;
        resume.style.setProperty("--progress", String(known ? Math.min(Math.max(at / stream.duration, 0), 1) : 0));
        resumeCaption.textContent = known ? S.ws.stoppedAtOf(formatTime(at), formatTime(stream.duration)) : S.ws.stoppedAt(formatTime(at));
      }
    } else if (!status.hidden) {
      const mode = phase === "playing" ? playMode(snap) : null;
      badge.hidden = !MODE_UI[mode];
      if (MODE_UI[mode]) {
        const [cls, glyph] = MODE_UI[mode];
        badge.className = `badge ${cls}`;
        setIcon(badge, glyph);
        badge.querySelector(".badge__label").textContent = S.modes[mode][0];
      }
      statusSpin.hidden = phase === "playing";
      statusCancel.hidden = phase !== "refreshing";
      if (phase === "playing") {
        const lead = snap.state === "paused" ? S.ws.pausedOn : snap.state === "buffering" ? S.ws.bufferingOn : S.ws.playingOn;
        const tail = snap.state === "buffering" ? "..." : "";
        statusText.replaceChildren(`${lead} `, el("strong", {}, device), tail);
      } else {
        statusText.textContent = phase === "refreshing" ? S.ws.refreshing : S.ws.loadingOn(device);
      }
    } else {
      const view = noticeView(ws, snap.settings?.web_stream_show_tab !== false);
      notice.classList.toggle("ws-notice--warn", view.tone === "warn");
      notice.setAttribute("role", view.tone === "warn" ? "alert" : "status");
      if (noticeGlyph.dataset.glyph !== String(view.glyph)) {
        noticeGlyph.dataset.glyph = String(view.glyph);
        noticeGlyph.replaceChildren(view.glyph ? icon(view.glyph) : el("span", { class: "spinner", "aria-hidden": "true" }));
      }
      if (noticeTitle.textContent !== view.title) noticeTitle.textContent = view.title;
      noticeBody.textContent = view.body;
      stepList.hidden = !view.steps;
      if (view.steps) renderSteps(ws.switch_step);
    }

    // footer
    const footer = upNextView(ws);
    nextIcon.replaceChildren(icon(footer.kind === "nolist" ? "info" : "skip-forward"));
    nextCaption.hidden = footer.kind !== "next";
    nextLabel.hidden = footer.kind !== "next";
    nextNote.hidden = footer.kind === "next";
    auto.hidden = footer.kind !== "next";
    if (footer.kind === "next") nextLabel.textContent = footer.text;
    else nextNote.textContent = footer.text;
    autoplay.checked = snap.settings?.web_stream_auto_next !== false;

    // episodes
    const episodes = ws.episodes ?? [];
    epsHead.hidden = episodes.length === 0;
    list.hidden = episodes.length === 0;
    epsMeta.textContent = S.ws.episodesMeta(episodes.length, episodes.filter((e) => e.watched).length);
    syncList(
      list,
      episodes.map((ep, i) => [ep, i]),
      ([, i]) => String(i),
      createRow,
      (row, [ep, i]) => updateRow(row, ep, ws, snap, i),
    );
  }

  return { node, render };
}
