// The player (web-ui.md 5.6): one DOM element (#player in index.html) in three containers chosen
// by CSS: a bottom sheet with detents below md, the docked now-playing card at md, the player
// bar at lg. Renders from the store; every control sends one command.

import { WEB_WAITING, activePlaylist, frameRect, playerControls, playingTitle, playMode, selectedDevice, statusLine, webSource } from "./derived.js";
import { MODE_UI, applyWrite, setDisabled, setIcon, setLabel } from "./dom.js";
import { formatTime, seekValueText } from "./format.js";
import { Slider } from "./slider.js";
import { S } from "./strings.js";
import { LINK } from "./store.js";
import { trackButtons } from "./tracks.js";

const HOLD_MS = 3000; // a released seek value stays this long at most (5.6 seek rules)
const OPTIMISTIC_MS = 5000;
const VOLUME_EVERY_MS = 100;
const DETENT_KEY = "cp.detent";
const NEXT_DETENT = { mini: "peek", peek: "expanded", expanded: "peek" };
const DETENTS = ["mini", "peek", "expanded"];
const SWIPE_PX = 32;
const REPEAT_NEXT = { off: "all", all: "one", one: "off" };
const PREVIEW_GAP_PX = 8; // above the seek bar, and inside the viewport edges
const PREVIEW_LINGER_MS = 600; // after a keyboard seek is sent

/**
 * send(command) -> bool sends one command; context() -> {takeover, lost, switching} from the app;
 * openTracks(section, trigger) opens the tracks sheet; now() is the clock (injectable for tests).
 */
export function createPlayer({ root, store, send, context, openTracks, now = () => Date.now() }) {
  const q = (sel) => root.querySelector(sel);
  const shell = root.closest(".shell");
  const md = matchMedia("(min-width: 700px)");
  const nodes = {
    title: q("#player-title"),
    status: q("#player-status"),
    device: q("#player-device"),
    badge: q("#player-badge"),
    badgeLabel: q("#player-badge .badge__label"),
    line: q(".player__line"),
    handle: q("#player-handle"),
    expand: q("#p-expand"),
    play: q("#p-play"),
    ring: q("#p-play .spinner"),
    stop: q("#p-stop"),
    next: q("#p-next"),
    previous: q("#p-prev"),
    shuffle: q("#p-shuffle"),
    repeat: q("#p-repeat"),
    mute: q("#p-mute"),
    subtitles: q("#p-subtitles"),
    audio: q("#p-audio"),
  };
  let hold = null; // {value, until}: the released seek value, shown until the device catches up
  let optimistic = null; // {playing, until}: Play/Pause flipped before the state confirms it
  let lastVolumeSend = -Infinity;
  let controls = null;
  const online = () => store.link === LINK.ONLINE;

  const seek = new Slider(q("#seek"), {
    keyStep: 10,
    bigStep: 60,
    keyDelay: 250,
    valueText: (v) => seekValueText(v, store.snapshot?.progress?.duration ?? null),
    onInput: (v) => showPreview(v, "drag"),
    onHover: (v) => (v === null ? hidePreview() : showPreview(v, "hover")),
    onShow: (v) => {
      if (seek?.keysPending) showPreview(v, "keys");
      else if (previewMode === "drag" && !seek.busy) hidePreview(); // the drag was cancelled
    },
    onCommit: (v) => {
      if (previewMode === "keys") lingerPreview();
      else hidePreview(); // a drag ends; a tap never showed it
      if (!send({ type: "seek", position: Math.round(v * 1000) / 1000 })) return update();
      hold = { value: v, until: now() + HOLD_MS };
      setTimeout(update, HOLD_MS + 10);
      update();
    },
  });

  const volumeLevel = q(".player__volume-level");
  const volume = new Slider(q("#volume"), {
    max: 100,
    keyStep: 5,
    bigStep: 10,
    valueText: (v) => S.volumeText(Math.round(v)),
    onShow: (v) => (volumeLevel.textContent = `${Math.round(v)}%`), // the readout (M7.22.5)
    onInput: (v) => {
      if (now() - lastVolumeSend < VOLUME_EVERY_MS) return;
      lastVolumeSend = now();
      send({ type: "set_volume", level: Math.round(v) / 100 });
    },
    onCommit: (v) => {
      lastVolumeSend = now();
      send({ type: "set_volume", level: Math.round(v) / 100 });
    },
  });

  // ---- Seek preview (seek-preview-m8.2.md 5) ---------------------------------------------------

  const preview = { root: shell.querySelector("#seek-preview") };
  preview.frame = preview.root.querySelector(".seek-preview__frame");
  preview.time = preview.root.querySelector(".seek-preview__time");
  let sprite = null; // {info, images}: the current item's sheets, each once its decode() resolved
  let lingerTimer = null;
  let previewMode = null; // null (hidden), "hover", "drag", "keys"

  /** Preload the sheets of a ready sprite, sheet 0 first; nothing is requested on hover. */
  function loadSprite(info) {
    const ready = info?.status === "ready" && info.key ? info : null;
    if ((sprite?.info.key ?? null) === (ready?.key ?? null)) return;
    sprite = ready ? { info: ready, images: [] } : null;
    if (sprite === null) return;
    const mine = sprite;
    (async () => {
      for (let n = 0; n < ready.sheets; n++) {
        const img = new Image();
        img.src = `/api/thumbnails/${ready.key}/${n}.jpg`;
        try {
          await img.decode();
        } catch {
          return; // a sheet that does not load: time only from here on
        }
        if (sprite !== mine) return;
        mine.images[n] = img;
      }
    })();
  }

  function hidePreview() {
    clearTimeout(lingerTimer);
    previewMode = null;
    preview.root.hidden = true;
  }

  function lingerPreview() {
    clearTimeout(lingerTimer);
    lingerTimer = setTimeout(hidePreview, PREVIEW_LINGER_MS);
  }

  /** Show time (and frame) for value `v` over its x on the bar; `mode`: what shows it. */
  function showPreview(v, mode) {
    const duration = store.snapshot?.progress?.duration;
    if (!(duration > 0) || seek.disabled) return hidePreview();
    clearTimeout(lingerTimer);
    previewMode = mode;
    const lift = mode === "drag" && seek.touchDragging; // the box clears the finger
    const rect = sprite ? frameRect(sprite.info, v) : null;
    const img = rect ? sprite.images[rect[0]] : undefined;
    const style = preview.root.style;
    if (img) {
      style.setProperty("--sheet", `url("${img.src}")`);
      style.setProperty("--fx", String(rect[1]));
      style.setProperty("--fy", String(rect[2]));
    }
    preview.frame.hidden = !img;
    preview.root.classList.toggle("seek-preview--time", !img);
    preview.time.textContent = formatTime(v);
    preview.root.hidden = false;
    const bar = seek.node.getBoundingClientRect();
    const css = getComputedStyle(preview.root);
    const safeLeft = parseFloat(css.getPropertyValue("--safe-left")) || 0;
    const safeRight = parseFloat(css.getPropertyValue("--safe-right")) || 0;
    const half = preview.root.offsetWidth / 2;
    const at = bar.left + bar.width * Math.min(Math.max(v / duration, 0), 1);
    const min = PREVIEW_GAP_PX + safeLeft + half;
    const max = innerWidth - PREVIEW_GAP_PX - safeRight - half;
    const x = max < min ? innerWidth / 2 : Math.min(Math.max(at, min), max);
    const rem = parseFloat(getComputedStyle(document.documentElement).fontSize) || 16;
    const liftPx = lift ? (parseFloat(css.getPropertyValue("--preview-lift")) || 1.5) * rem : 0;
    style.setProperty("--x", String(Math.round(x)));
    style.setProperty("--y", String(Math.round(bar.top - PREVIEW_GAP_PX - liftPx)));
  }

  seek.node.addEventListener("pointercancel", hidePreview);
  seek.node.addEventListener("blur", () => previewMode === "keys" && hidePreview());
  addEventListener("scroll", hidePreview, { capture: true, passive: true });

  // ---- Commands --------------------------------------------------------------------------------

  const on = (node, handler) =>
    node.addEventListener("click", () => {
      if (!node.disabled && node.getAttribute("aria-disabled") !== "true") handler();
    });

  on(nodes.play, () => {
    const cmd = controls.playing && !context().takeover ? { type: "pause" } : { type: "play" };
    if (!send(cmd)) return;
    optimistic = { playing: cmd.type === "play", until: now() + OPTIMISTIC_MS };
    setTimeout(update, OPTIMISTIC_MS + 10);
    update();
  });
  on(nodes.stop, () => send({ type: "stop" }));
  on(nodes.next, () => send({ type: "next" }));
  on(nodes.previous, () => send({ type: "previous" }));
  on(nodes.shuffle, () => {
    const pl = activePlaylist(store.snapshot);
    if (pl) send({ type: "set_shuffle", enabled: !pl.shuffle, playlist_id: null });
  });
  on(nodes.repeat, () => {
    const pl = activePlaylist(store.snapshot);
    if (pl) send({ type: "set_repeat", mode: REPEAT_NEXT[pl.repeat] ?? "off", playlist_id: null });
  });
  on(nodes.mute, () => send({ type: "set_muted", muted: !store.snapshot.volume.muted }));
  on(nodes.subtitles, () => openTracks("subtitles", nodes.subtitles));
  on(nodes.audio, () => openTracks("audio", nodes.audio));

  // ---- Detents (phone sheet only) --------------------------------------------------------------

  function storedDetent() {
    try {
      const d = localStorage.getItem(DETENT_KEY);
      return d === "mini" || d === "peek" ? d : null;
    } catch {
      return null;
    }
  }

  function initialDetent() {
    if (innerHeight < 500) return "mini"; // landscape phone
    return storedDetent() ?? (innerHeight < 720 ? "mini" : "peek");
  }

  let chosen = "peek"; // the user's detent
  let squeezed = false; // shown at Mini for now, without changing `chosen` (squeeze below)
  let squeezeWanted = false;

  /** The user's choice: kept (except Expanded) and shown; it ends a squeeze. */
  function setDetent(detent) {
    chosen = detent;
    squeezed = false;
    if (detent !== "expanded") {
      try {
        localStorage.setItem(DETENT_KEY, detent);
      } catch {
        // storage blocked: the choice lasts for this page only
      }
    }
    showDetent();
  }

  /**
   * Show the sheet at Mini while `on` (connecting, web-ui.md 6; the Library selection bar on a
   * phone, M7.20.7) without saving it. It starts when `on` turns true and ends when it turns
   * false or the user picks a detent; Expanded is left alone.
   */
  function squeeze(on) {
    if (on && !squeezeWanted) squeezed = true;
    if (!on) squeezed = false;
    squeezeWanted = on;
    showDetent();
  }

  function showDetent() {
    const detent = squeezed && chosen !== "expanded" ? "mini" : chosen;
    if (root.dataset.detent === detent && shell.dataset.player === detent) return;
    root.dataset.detent = detent;
    shell.dataset.player = detent;
    nodes.handle.setAttribute("aria-label", S.playerSize(S.detents[detent]));
    const expanded = detent === "expanded";
    nodes.expand.setAttribute("aria-label", expanded ? S.collapsePlayer : S.expandPlayer);
    nodes.expand.setAttribute("aria-expanded", String(expanded));
    setIcon(nodes.expand, expanded ? "chevron-down" : "chevron-up");
    setModal(expanded && !md.matches);
  }

  // Expanded is modal (8): the rest of the shell is inert, Esc returns to Peek.
  function setModal(modal) {
    for (const child of shell.children) if (child !== root) child.inert = modal;
    if (modal) {
      root.setAttribute("role", "dialog");
      root.setAttribute("aria-modal", "true");
    } else {
      root.removeAttribute("role");
      root.removeAttribute("aria-modal");
    }
  }

  // Handle: a tap cycles Mini -> Peek -> Expanded -> Peek; a swipe (> 32 px) or Up/Down steps
  // one detent. shortcut: the sheet snaps on release and does not follow the finger; add a
  // live drag with velocity snapping if the review asks for it.
  const steps = (detent, by) => DETENTS[Math.min(2, Math.max(0, DETENTS.indexOf(detent) + by))];
  let swipe = null;
  let swiped = false;
  nodes.handle.addEventListener("pointerdown", (ev) => {
    swipe = { id: ev.pointerId, y: ev.clientY };
    try {
      nodes.handle.setPointerCapture(ev.pointerId);
    } catch {
      // synthetic pointer: nothing to capture
    }
  });
  nodes.handle.addEventListener("pointerup", (ev) => {
    if (swipe === null || swipe.id !== ev.pointerId) return;
    const dy = ev.clientY - swipe.y;
    swipe = null;
    swiped = Math.abs(dy) > SWIPE_PX;
    if (swiped) setDetent(steps(root.dataset.detent, dy < 0 ? 1 : -1));
  });
  nodes.handle.addEventListener("pointercancel", () => (swipe = null));
  nodes.handle.addEventListener("click", () => {
    if (swiped) swiped = false; // the click that ends a swipe
    else setDetent(NEXT_DETENT[root.dataset.detent] ?? "peek");
  });
  nodes.handle.addEventListener("keydown", (ev) => {
    const by = { ArrowUp: 1, ArrowDown: -1 }[ev.key];
    if (by === undefined) return;
    ev.preventDefault();
    setDetent(steps(root.dataset.detent, by));
  });
  nodes.expand.addEventListener("click", () =>
    setDetent(root.dataset.detent === "expanded" ? "peek" : "expanded"),
  );
  root.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && root.dataset.detent === "expanded" && !md.matches) {
      ev.preventDefault();
      setDetent("peek");
      nodes.handle.focus();
    }
  });
  md.addEventListener("change", () => setModal(root.dataset.detent === "expanded" && !md.matches));
  // the list and the toasts keep clear of the sheet (11: --sheet-h from a ResizeObserver)
  new ResizeObserver(([entry]) => {
    const h = Math.ceil(entry.borderBoxSize?.[0]?.blockSize ?? root.offsetHeight);
    document.documentElement.style.setProperty("--sheet-h", `${h}px`); // the toasts sit outside the shell
  }).observe(root);
  setDetent(initialDetent());

  // ---- Render ----------------------------------------------------------------------------------

  /** Render from the store; `frame` is the frame that caused it (null: a timer or local change). */
  function update(frame = null) {
    const snap = store.snapshot;
    if (snap === null) return;
    const t = now();
    if (frame?.type === "state_changed" || frame?.type === "error" || frame?.type === "snapshot") optimistic = null;
    if (optimistic && t >= optimistic.until) optimistic = null;
    if (hold && (t >= hold.until || (frame?.type === "position_changed" && snap.state !== "loading"))) hold = null;

    const { takeover, lost, switching } = context();
    const released = { takeover: takeover !== null, lost: lost !== null };
    controls = playerControls(snap, { ...released, switching, playing: optimistic?.playing ?? null });
    const c = controls;
    const title = playingTitle(snap);
    const loaded = snap.plan != null;
    const shown = loaded || (webSource(snap) && WEB_WAITING.has(snap.web_stream.phase));
    nodes.title.textContent = shown && title ? title : S.nothingPlaying;
    nodes.title.title = nodes.title.textContent;

    const progress = snap.progress ?? { position: 0, duration: null };
    const position = hold?.value ?? progress.position;
    const duration = progress.duration;
    const line = statusLine(snap, switching, released.lost);
    nodes.status.textContent = line ?? `${formatTime(position)} / ${formatTime(duration)}`;

    seek.setDisabled(c.seek);
    seek.set(position, duration && duration > 0 ? duration : 0);
    loadSprite(snap.thumbnails);
    if (c.seek !== null || !online()) hidePreview();
    seek.node.toggleAttribute("data-switching", switching?.active === true);
    const known = duration && duration > 0;
    const bs = progress.buffered_start;
    const be = progress.buffered_end;
    const buffered = known && bs !== null && be !== null && be > bs;
    seek.node.style.setProperty("--buf-start", String(buffered ? Math.max(0, bs / duration) : 0));
    seek.node.style.setProperty("--buf-end", String(buffered ? Math.min(1, be / duration) : 0));
    nodes.line.style.setProperty("--value", String(known ? Math.min(1, position / duration) : 0));

    setDisabled(nodes.play, c.play);
    setLabel(nodes.play, c.playLabel, online());
    setIcon(nodes.play, c.playing && !takeover ? "pause" : "play");
    nodes.ring.hidden = snap.state !== "buffering";
    setDisabled(nodes.stop, c.stop);
    setDisabled(nodes.next, c.next);
    setDisabled(nodes.previous, c.previous);

    const pl = activePlaylist(snap);
    setDisabled(nodes.shuffle, c.shuffle);
    nodes.shuffle.setAttribute("aria-pressed", String(pl?.shuffle === true));
    const repeat = pl?.repeat ?? "off";
    setDisabled(nodes.repeat, c.repeat);
    nodes.repeat.dataset.mode = repeat;
    setLabel(nodes.repeat, S.repeat[repeat] ?? S.repeat.off, online());
    setIcon(nodes.repeat, repeat === "one" ? "repeat-1" : "repeat");

    const vol = snap.volume ?? { level: null, muted: false };
    volume.setDisabled(c.volume);
    volume.set(vol.level === null ? 0 : vol.level * 100, 100);
    setDisabled(nodes.mute, c.volume);
    setLabel(nodes.mute, vol.muted ? S.unmute : S.mute, online());
    setIcon(nodes.mute, vol.muted ? "volume-x" : (vol.level ?? 1) < 0.5 ? "volume-1" : "volume-2");

    const tb = trackButtons(snap, c.tracks);
    for (const kind of ["subtitles", "audio"]) {
      setDisabled(nodes[kind], tb[kind].reason);
      nodes[kind].setAttribute("aria-label", tb[kind].name);
      nodes[kind].querySelector(".player__changed").hidden = !tb[kind].dot;
    }

    const device = selectedDevice(snap);
    nodes.device.textContent = device?.name ?? "";
    const mode = loaded ? playMode(snap) : null;
    nodes.badge.hidden = !MODE_UI[mode];
    if (MODE_UI[mode]) {
      const [cls, glyph] = MODE_UI[mode];
      const [label, tip] = S.modes[mode];
      nodes.badge.className = `badge ${cls}`;
      setIcon(nodes.badge, glyph);
      nodes.badgeLabel.textContent = label;
      nodes.badge.title = tip;
    }
    for (const control of root.querySelectorAll("[data-write]")) applyWrite(control, online());
  }

  return { update, setDetent, squeeze };
}
