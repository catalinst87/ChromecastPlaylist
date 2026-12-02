// The tracks sheet (web-ui.md 5.8: audio, subtitles, delay, style; desktop 5.8, 5.8.1) and the
// "Why transcoding?" sheet (5.9; desktop 5.9). The top half is pure helpers (no DOM), tested
// through the page; the sheets render from the store and send commands.

import { currentEntry, playMode } from "./derived.js";
import { MODE_UI, el, icon, setIcon } from "./dom.js";
import { createSheet } from "./playlist.js";
import { S } from "./strings.js";

export const DELAY_DEBOUNCE_MS = 400; // each set_subtitle_delay reloads (8)
export const STYLE_DEBOUNCE_MS = 300;
export const POSITION_DEBOUNCE_MS = 700; // a position change can reload (5.8.1)
export const MAX_DELAY_MS = 600_000;
const DELAY_STEPS = [-1, -0.1, 0.1, 1];
const FIRST_CUSTOM_HEIGHT = 80;
const PREVIEW_PX = 14; // text size at 100 % (desktop 5.8.1)
const INSET_PX = 4;
const WHITE = "#FFFFFFFF";
const YELLOW = "#FFFF00FF";
const BLACK = "#000000FF";
const LAYOUTS = { 1: "1.0", 2: "2.0", 6: "5.1", 8: "7.1" };
const SUB_CODECS = {
  subrip: "SRT",
  srt: "SRT",
  ass: "ASS",
  ssa: "SSA",
  webvtt: "WebVTT",
  vtt: "WebVTT",
  mov_text: "MOV text",
  hdmv_pgs_subtitle: "PGS",
  dvd_subtitle: "VobSub",
  dvb_subtitle: "DVB",
};
// ISO 639-2 bibliographic codes Intl does not know -> 639-1 (core/track_select.py table)
const BIBLIOGRAPHIC = {
  tib: "bo", cze: "cs", wel: "cy", ger: "de", gre: "el", baq: "eu", per: "fa", fre: "fr", arm: "hy", ice: "is",
  geo: "ka", mao: "mi", mac: "mk", may: "ms", bur: "my", dut: "nl", rum: "ro", slo: "sk", alb: "sq", chi: "zh",
};
const UNKNOWN = new Set(["", "und", "zxx", "mul", "mis"]);
const TRANSCODING = new Set(["audio_transcode", "video_transcode"]);
let names = null;

// ---- Pure helpers ------------------------------------------------------------------------------

/** "en" / "eng" / "fre" -> "English" / "French"; unknown or null -> "Unknown language". */
export function languageName(code) {
  if (typeof code !== "string") return S.unknownLanguage;
  const base = code.trim().toLowerCase().replace("_", "-").split("-")[0];
  if (UNKNOWN.has(base)) return S.unknownLanguage;
  try {
    names ??= new Intl.DisplayNames(["en"], { type: "language", fallback: "none" });
    const name = names.of(BIBLIOGRAPHIC[base] ?? base);
    return name && name.toLowerCase() !== base ? name : S.unknownLanguage;
  } catch {
    return S.unknownLanguage; // not a language tag at all
  }
}

/** Language, plus the channel layout for audio: "English 5.1" (button names). */
export function shortLabel(track) {
  const name = languageName(track.language);
  const layout = LAYOUTS[track.channels ?? 0];
  return track.kind === "audio" && layout ? `${name} ${layout}` : name;
}

/** "English - Commentary - 5.1 AC3 (Default, SDH)" (desktop 5.8). */
export function trackLabel(track) {
  const parts = [languageName(track.language)];
  if (track.title) parts.push(track.title);
  const codec = String(track.codec ?? "");
  if (track.kind === "audio") {
    const ch = track.channels;
    const layout = LAYOUTS[ch ?? 0] ?? (ch ? S.channels(ch) : "");
    parts.push(`${layout} ${codec.toUpperCase()}`.trim());
  } else parts.push(SUB_CODECS[codec.toLowerCase()] ?? codec.toUpperCase());
  const markers = Object.entries(S.markers)
    .filter(([flag]) => track[flag] === true)
    .map(([, text]) => text);
  const label = parts.filter((p) => p).join(" - ");
  return markers.length ? `${label} (${markers.join(", ")})` : label;
}

export const tracksOf = (state, kind) => (state?.available ?? []).filter((t) => t.kind === kind);

export function selectedTrack(state, kind) {
  const id = kind === "audio" ? state?.audio_id : state?.subtitle_id;
  return tracksOf(state, kind).find((t) => t.id === id) ?? null;
}

/** The accent dot "(changed)" (5.6): the chosen track is not the file's default one. */
export function nonDefault(state, kind) {
  const track = selectedTrack(state, kind);
  return track !== null && !track.default;
}

/** Seconds with a sign and one decimal: "+0.0", "-1.5". */
export const delayText = (ms) => `${ms < 0 ? "-" : "+"}${(Math.abs(ms) / 1000).toFixed(1)}`;

/** Step button text: "-1 s", "+0.1 s". */
export const stepText = (step) => `${step < 0 ? "-" : "+"}${Math.abs(step)} s`;

/** The delay field's text -> ms (rounded to 100 ms, clamped to +/-600 s), or null when unreadable. */
export function parseDelay(text) {
  const t = String(text).trim().replace(",", ".").replace(/\s*s$/i, "").replace(/^\+/, "");
  if (!/^-?(\d+\.?\d*|\.\d+)$/.test(t)) return null;
  const ms = Math.round(Number(t) * 10) * 100;
  return Math.min(Math.max(ms, -MAX_DELAY_MS), MAX_DELAY_MS);
}

/** Alpha byte -> opacity 0-100 in 5 % steps; percent -> alpha byte (50 % is 0x80). */
export const opacityPercent = (alpha) => Math.round((alpha * 100) / 255 / 5) * 5;
export const alphaByte = (percent) => Math.round((percent * 255) / 100);
const alphaOf = (colour) => parseInt(String(colour).slice(7, 9) || "FF", 16);
const hex2 = (n) => n.toString(16).toUpperCase().padStart(2, "0");

/** The preview's accessible description (desktop 5.8.1). */
export function describeStyle(s) {
  const pick = (table, value) => (table.find(([v]) => v === value) ?? table[0])[1];
  const position = s.position_percent == null ? S.tvDefault : S.percentFromTop(s.position_percent);
  return S.describeStyle(
    pick(S.families, s.font_family ?? ""),
    pick(S.fontStyles, s.font_style),
    S.colourNames[s.foreground_color] ?? S.customColour,
    pick(S.edges, s.edge_type),
    opacityPercent(alphaOf(s.background_color)),
    position,
  );
}

/**
 * The position caption (desktop 5.8.1 table, first match): switch is the active reload kind or
 * null; hasDevice; tracks the TrackState.
 */
export function positionCaption(switchKind, hasDevice, tracks) {
  const C = S.positionCaptions;
  if (switchKind === "position") return C.moving;
  if (switchKind) return C.wait;
  if (!hasDevice) return C.noDevice;
  const sub = selectedTrack(tracks, "subtitle");
  if (sub === null) return C.off;
  return sub.needs_burn_in ? C.burned : C.text;
}

/** The sheet title by mode (5.9): "Why transcoding?" or "Why it plays directly". */
export const planTitle = (mode) => (mode && !TRANSCODING.has(mode) ? S.whyDirect : S.whyTranscoding);

const codecText = (v) => (v === "copy" ? S.unchanged : String(v ?? "").toUpperCase());

// ---- Tracks sheet (5.8) -----------------------------------------------------------------------

/**
 * store; send(command) -> bool; online(); syncWrites(root); switching() -> the tracked reload
 * or null; hasDevice(); pickSubtitle({id, title}) opens the upload picker.
 */
export function createTracks({ store, send, online, syncWrites, switching, hasDevice, pickSubtitle }) {
  const sheet = createSheet("tracks-sheet", S.tracksTitle);
  sheet.dialog.classList.add("tracks-sheet");
  sheet.body.classList.add("tracks");
  const lg = matchMedia("(min-width: 1024px)");
  const field = (label, control, id) => el("div", { class: "field" }, el("label", { class: "field__label", for: id }, label), control);
  const caption = (text = "") => el("p", { class: "caption tracks__caption" }, text);
  const section = (title, id, ...children) =>
    el("section", { class: "tracks__section", "aria-labelledby": `${id}-h` }, el("h3", { id: `${id}-h`, class: "tracks__h" }, title), ...children);

  // ---- audio and subtitles: radio rows; arrows move focus, Space/Enter/click choose (each
  // choice can reload, so arrows must not send one per key)
  const audioGroup = el("div", { class: "tracks__group", role: "radiogroup", "aria-label": S.audioTrack });
  const subGroup = el("div", { class: "tracks__group", role: "radiogroup", "aria-label": S.subtitles });
  const audioNote = caption();
  const subNote = caption();
  const addSub = el("button", { class: "btn tracks__add", type: "button", "data-write": "" }, S.addSubtitle);
  addSub.addEventListener("click", () => {
    const entry = currentEntry(store.snapshot ?? {});
    if (entry && addSub.getAttribute("aria-disabled") !== "true") pickSubtitle({ id: entry.item_id, title: entry.title });
  });
  for (const group of [audioGroup, subGroup]) {
    group.addEventListener("keydown", (ev) => {
      const radios = [...group.querySelectorAll('[role="radio"]')];
      const i = radios.indexOf(document.activeElement);
      const to = { ArrowDown: i + 1, ArrowRight: i + 1, ArrowUp: i - 1, ArrowLeft: i - 1, Home: 0, End: radios.length - 1 }[ev.key];
      if (i < 0 || to === undefined) return;
      ev.preventDefault();
      radios[(to + radios.length) % radios.length].focus();
    });
  }

  function choose(command) {
    const snap = store.snapshot;
    if (snap === null) return;
    const now = command.type === "select_audio" ? snap.tracks.audio_id : snap.tracks.subtitle_id;
    if ((command.track_id ?? null) !== (now ?? null)) send(command);
  }

  function radioRow(group, key, label, note, checked, disabled, command) {
    let row = group.querySelector(`[data-key="${CSS.escape(key)}"]`);
    if (!row) {
      row = el("button", { class: "tracks__radio", type: "button", role: "radio", "data-key": key, "data-write": "" }, icon("check", "icon tracks__check"), el("span", { class: "tracks__label" }), el("span", { class: "caption tracks__note" }));
      row.addEventListener("click", () => {
        if (row.getAttribute("aria-disabled") !== "true") choose(row.cmd);
      });
    }
    row.cmd = command; // not .command: buttons have a "command" attribute (invokers)
    row.querySelector(".tracks__label").textContent = label;
    row.querySelector(".tracks__note").textContent = note;
    row.setAttribute("aria-checked", String(checked));
    row.toggleAttribute("data-disabled", disabled);
    row.title = disabled && switching()?.active ? S.positionCaptions.wait : "";
    return row;
  }

  function renderGroup(group, rows) {
    const nodes = rows.map((r) => radioRow(group, ...r));
    group.replaceChildren(...nodes);
    const focusable = nodes.find((n) => n.getAttribute("aria-checked") === "true") ?? nodes[0];
    for (const n of nodes) n.tabIndex = n === focusable ? 0 : -1; // roving tab stop
  }

  // ---- delay
  const delayInput = el("input", {
    id: "delay-input", class: "input tracks__delay-input num", type: "text", inputmode: "decimal",
    autocomplete: "off", "aria-label": S.delayInput, "data-write": "",
  });
  const stepButtons = DELAY_STEPS.map((step) => {
    const b = el("button", { class: "btn tracks__step num", type: "button", "aria-label": S.delayStep(stepText(step)), "data-write": "" }, Math.abs(step) < 1 ? stepText(step).slice(0, -2) : stepText(step)); // [-1 s] [-0.1] ... (5.8)
    b.addEventListener("click", () => {
      if (b.getAttribute("aria-disabled") !== "true") setDelay(delayMs + Math.round(step * 1000));
    });
    return b;
  });
  const resetButton = el("button", { class: "btn tracks__reset", type: "button", "data-write": "" }, S.resetDelay);
  resetButton.addEventListener("click", () => {
    if (resetButton.getAttribute("aria-disabled") !== "true") setDelay(0);
  });
  const delayCaption = caption();
  let delayMs = 0;
  let delayTimer = null;
  let shownDelay = null; // the core value last seen ("item:ms")
  function setDelay(ms) {
    // every caller goes through here: while the field is off (switching, subtitles off,
    // offline) a value that got in anyway (a script, autofill) is put back, never sent (M7.20.12)
    if (delayInput.getAttribute("aria-disabled") === "true") {
      delayInput.value = `${delayText(delayMs)} s`;
      return;
    }
    delayMs = Math.min(Math.max(ms, -MAX_DELAY_MS), MAX_DELAY_MS);
    delayInput.value = `${delayText(delayMs)} s`;
    clearTimeout(delayTimer);
    delayTimer = setTimeout(sendDelay, DELAY_DEBOUNCE_MS);
  }
  function sendDelay() {
    clearTimeout(delayTimer);
    delayTimer = null;
    const tracks = store.snapshot?.tracks;
    if (tracks?.subtitle_id != null && delayMs !== tracks.subtitle_delay_ms) send({ type: "set_subtitle_delay", delay_ms: delayMs });
  }
  delayInput.addEventListener("change", () => {
    if (delayInput.getAttribute("aria-disabled") === "true") {
      delayInput.value = `${delayText(delayMs)} s`; // a value that got in while off goes (M7.20.12)
      return render();
    }
    const ms = parseDelay(delayInput.value);
    if (ms === null) delayInput.value = `${delayText(delayMs)} s`; // unreadable: the old value back
    else setDelay(ms);
  });
  delayInput.addEventListener("beforeinput", (ev) => {
    if (delayInput.getAttribute("aria-disabled") === "true") ev.preventDefault();
  });

  // ---- style
  const preview = el("div", { class: "style-preview", role: "img", "aria-label": S.preview });
  const previewText = el("span", { class: "style-preview__text" }, el("span", { class: "style-preview__line" }, S.sample));
  preview.append(previewText);
  const range = (id, min, max, step, label) =>
    el("input", { id, class: "range", type: "range", min, max, step, "aria-label": label, "data-write": "" });
  const select = (id, options, label) =>
    el("select", { id, class: "select", "aria-label": label, "data-write": "" }, ...options.map(([v, t]) => el("option", { value: v }, t)));
  const swatch = (text, value) => el("button", { class: "btn swatch-btn", type: "button", "aria-pressed": "false", "data-value": value, "data-write": "" }, text);
  const colour = (id, label) => el("input", { id, class: "swatch", type: "color", "aria-label": label, "data-write": "" });
  const value = () => el("output", { class: "tracks__value num" });

  const sizeRange = range("style-size", 50, 300, 10, S.size);
  const sizeValue = value();
  const fontSelect = select("style-font", S.families, S.font);
  const fontStyleSelect = select("style-font-style", S.fontStyles, S.fontStyle);
  const textWhite = swatch(S.white, WHITE);
  const textYellow = swatch(S.yellow, YELLOW);
  const textCustom = colour("style-text-custom", S.customText);
  const edgeSelect = select("style-edge", S.edges, S.edge);
  const edgeBlack = swatch(S.black, BLACK);
  const edgeCustom = colour("style-edge-custom", S.customEdge);
  const bgColour = colour("style-bg", S.backgroundColour(S.rgbNames["#000000"]));
  const bgRange = range("style-bg-opacity", 0, 100, 5, S.backgroundOpacity);
  const bgValue = value();
  const positionSelect = select("style-position", [["tv", S.tvDefault], ["custom", S.customHeight]], S.position);
  const heightRange = range("style-height", 0, 90, 5, S.height);
  const heightValue = value();
  const styleCaption = caption();
  const positionCaptionNode = caption();
  positionCaptionNode.setAttribute("role", "status");

  let coreStyle = null; // the last style the core sent
  let local = null; // the style the controls show
  let styleTimer = null;
  let shownStyle = null; // the core style last seen (JSON)
  let lastHeight = FIRST_CUSTOM_HEIGHT;

  const rgb = (c) => String(c).slice(0, 7).toUpperCase();
  const fromControls = (colours = {}) => ({
    font_scale: Math.min(Math.max(Math.round(Number(sizeRange.value) / 10) / 10, 0.5), 3),
    foreground_color: colours.foreground_color ?? local.foreground_color,
    edge_type: edgeSelect.value,
    edge_color: colours.edge_color ?? local.edge_color,
    font_family: fontSelect.value === "" ? null : fontSelect.value,
    font_style: fontStyleSelect.value,
    background_color: `${colours.background_rgb ?? rgb(local.background_color)}${hex2(alphaByte(Number(bgRange.value)))}`,
    position_percent: positionSelect.value === "custom" ? Number(heightRange.value) : null,
  });

  function styleChanged(colours = {}) {
    if (local === null) return;
    local = fromControls(colours);
    if (local.position_percent !== null) lastHeight = local.position_percent;
    showStyle();
    const moved = local.position_percent !== (coreStyle?.position_percent ?? null);
    clearTimeout(styleTimer);
    styleTimer = setTimeout(sendStyle, moved ? POSITION_DEBOUNCE_MS : STYLE_DEBOUNCE_MS);
  }
  function sendStyle() {
    clearTimeout(styleTimer);
    styleTimer = null;
    if (local !== null) send({ type: "update_settings", subtitle_style: { ...local } });
  }
  const blocked = (node) => node.getAttribute("aria-disabled") === "true";
  for (const node of [sizeRange, bgRange]) node.addEventListener("input", () => (blocked(node) ? showStyle() : styleChanged()));
  for (const node of [fontSelect, fontStyleSelect, edgeSelect, positionSelect]) {
    node.addEventListener("change", () => {
      if (blocked(node)) return showStyle();
      if (node === positionSelect && node.value === "custom") heightRange.value = String(lastHeight);
      styleChanged();
    });
  }
  // Height: the preview follows the thumb; it is sent on release (change), then debounced
  heightRange.addEventListener("input", () => {
    if (blocked(heightRange)) return showStyle();
    heightValue.textContent = S.percent(heightRange.value);
    renderPreview({ ...local, position_percent: Number(heightRange.value) });
  });
  heightRange.addEventListener("change", () => (blocked(heightRange) ? showStyle() : styleChanged()));
  for (const [button, key] of [[textWhite, "foreground_color"], [textYellow, "foreground_color"], [edgeBlack, "edge_color"]]) {
    button.addEventListener("click", () => {
      if (!blocked(button)) styleChanged({ [key]: button.dataset.value });
    });
  }
  for (const [input, key] of [[textCustom, "foreground_color"], [edgeCustom, "edge_color"], [bgColour, "background_rgb"]]) {
    input.addEventListener("click", (ev) => {
      if (blocked(input)) ev.preventDefault(); // no picker while offline or disabled
    });
    input.addEventListener("input", () => {
      if (blocked(input)) return showStyle();
      const picked = input.value.toUpperCase();
      styleChanged({ [key]: key === "background_rgb" ? picked : `${picked}FF` });
    });
  }

  function renderPreview(s) {
    const n = Math.max(Math.round(PREVIEW_PX * s.font_scale), 1);
    preview.style.setProperty("--sub-size", `${n}px`);
    preview.style.setProperty("--sub-fg", s.foreground_color);
    preview.style.setProperty("--sub-edge", s.edge_color);
    preview.style.setProperty("--sub-bg", s.background_color);
    preview.dataset.family = s.font_family ?? "TV";
    preview.dataset.fontStyle = s.font_style;
    preview.dataset.edge = s.edge_type;
    // place: TV default ends 8 % above the bottom; NN % starts at NN %, clamped inside (4 px)
    const frame = preview.clientHeight;
    const block = previewText.offsetHeight;
    let top = s.position_percent == null ? frame * 0.92 - block : (frame * s.position_percent) / 100;
    if (frame > 0) top = Math.min(Math.max(top, INSET_PX), frame - INSET_PX - block);
    preview.style.setProperty("--sub-top", frame > 0 ? `${Math.round(top)}px` : s.position_percent == null ? "auto" : `${s.position_percent}%`);
    preview.setAttribute("aria-label", `${S.preview}: ${describeStyle(s)}`);
  }

  function showStyle() {
    const s = local;
    sizeRange.value = String(Math.round(s.font_scale * 100));
    sizeValue.textContent = S.percent(sizeRange.value);
    sizeRange.setAttribute("aria-valuetext", S.percentText(sizeRange.value));
    fontSelect.value = s.font_family ?? "";
    fontStyleSelect.value = s.font_style;
    edgeSelect.value = s.edge_type;
    textWhite.setAttribute("aria-pressed", String(s.foreground_color === WHITE));
    textYellow.setAttribute("aria-pressed", String(s.foreground_color === YELLOW));
    textCustom.value = rgb(s.foreground_color).toLowerCase();
    textCustom.toggleAttribute("data-picked", s.foreground_color !== WHITE && s.foreground_color !== YELLOW);
    edgeBlack.setAttribute("aria-pressed", String(s.edge_color === BLACK));
    edgeCustom.value = rgb(s.edge_color).toLowerCase();
    edgeCustom.toggleAttribute("data-picked", s.edge_color !== BLACK);
    const opacity = opacityPercent(alphaOf(s.background_color));
    bgRange.value = String(opacity);
    bgValue.textContent = S.percent(opacity);
    bgRange.setAttribute("aria-valuetext", S.percentText(opacity));
    bgColour.value = rgb(s.background_color).toLowerCase();
    bgColour.dataset.label = S.backgroundColour(S.rgbNames[rgb(s.background_color)] ?? S.custom);
    positionSelect.value = s.position_percent == null ? "tv" : "custom";
    heightRange.value = String(s.position_percent ?? lastHeight);
    heightValue.textContent = S.percent(heightRange.value);
    heightRange.setAttribute("aria-valuetext", S.percentFromTop(heightRange.value));
    renderPreview(s);
    renderControls();
  }

  /** Enabled states and captions (5.8.1 live vs reload): reasons as data-disabled + title. */
  function renderControls() {
    const snap = store.snapshot;
    if (snap === null) return;
    const sw = switching()?.active ? switching().kind : null;
    const tracks = snap.tracks;
    const on = tracks.subtitle_id != null;
    const reason = (node, why) => {
      node.toggleAttribute("data-disabled", why !== null);
      node.title = why ?? "";
    };
    for (const node of [delayInput, resetButton, ...stepButtons]) reason(node, !on ? S.delayOff : sw ? S.positionCaptions.wait : null);
    delayCaption.textContent = on ? S.delayCaption : S.delayOff;
    reason(positionSelect, sw ? S.positionCaptions.wait : null);
    reason(heightRange, sw ? S.positionCaptions.wait : positionSelect.value === "custom" ? null : S.chooseCustom);
    reason(bgColour, Number(bgRange.value) > 0 ? null : S.raiseOpacity);
    positionCaptionNode.textContent = positionCaption(sw, hasDevice(), tracks);
    styleCaption.textContent = hasDevice() ? S.styleCaption : S.styleCaptionNoDevice;
    syncWrites(sheet.dialog);
  }

  const swatchRow = (...nodes) => el("div", { class: "tracks__swatches" }, ...nodes);
  const labelled = (id, label, ...nodes) =>
    el("div", { class: "field" }, el("span", { class: "field__label", id }, label), el("div", { class: "tracks__row", role: "group", "aria-labelledby": id }, ...nodes));
  const audioSection = section(S.audio, "tracks-audio", audioGroup, audioNote);
  const subSection = section(S.subtitles, "tracks-subs", subGroup, subNote, addSub);
  const delaySection = section(
    S.delay,
    "tracks-delay",
    el("div", { class: "tracks__delay" }, stepButtons[0], stepButtons[1], delayInput, stepButtons[2], stepButtons[3], resetButton),
    delayCaption,
  );
  const styleSection = section(
    S.style,
    "tracks-style",
    preview,
    el("p", { class: "caption tracks__preview-caption" }, S.previewCaption),
    field(S.size, el("div", { class: "tracks__row" }, sizeRange, sizeValue), "style-size"),
    el("div", { class: "tracks__pair" }, field(S.font, fontSelect, "style-font"), field(S.fontStyle, fontStyleSelect, "style-font-style")),
    labelled("style-text-h", S.textColour, swatchRow(textWhite, textYellow, textCustom)),
    field(S.edge, edgeSelect, "style-edge"),
    labelled("style-edge-h", S.edgeColour, swatchRow(edgeBlack, edgeCustom)),
    labelled("style-bg-h", S.background, bgColour, bgRange, bgValue),
    field(S.positionLabel, positionSelect, "style-position"),
    labelled("style-height-h", S.heightLabel, el("span", { class: "caption" }, S.top), heightRange, el("span", { class: "caption" }, S.bottom), heightValue),
    styleCaption,
    positionCaptionNode,
  );
  sheet.body.append(audioSection, subSection, delaySection, styleSection);
  const sections = { audio: audioSection, subtitles: subSection, delay: delaySection, style: styleSection };

  // closing sends a pending change at once instead of dropping it (desktop 5.8.1)
  sheet.dialog.addEventListener("close", () => {
    if (delayTimer !== null) sendDelay();
    if (styleTimer !== null) sendStyle();
  });

  function render() {
    const snap = store.snapshot;
    if (snap === null) return;
    const sw = switching()?.active ? switching().kind : null;
    sheet.meta.textContent = sw ? (S.switching[sw] ?? S.switchingTitle) : "";
    sheet.meta.setAttribute("role", "status");
    const tracks = snap.tracks;
    const loaded = snap.plan != null;
    const audio = tracksOf(tracks, "audio");
    const subs = tracksOf(tracks, "subtitle");
    const busy = sw !== null;
    renderGroup(
      audioGroup,
      audio.map((t) => [t.id, trackLabel(t), "", t.id === tracks.audio_id, busy || audio.length < 2, { type: "select_audio", track_id: t.id }]),
    );
    audioNote.textContent = !loaded ? S.nothingPlaying : audio.length === 0 ? S.noAudio : "";
    renderGroup(subGroup, [
      ...(loaded ? [["off", S.off, "", tracks.subtitle_id == null, busy, { type: "select_subtitle", track_id: null }]] : []),
      ...subs.map((t) => [t.id, trackLabel(t), t.needs_burn_in ? S.burnNote : "", t.id === tracks.subtitle_id, busy, { type: "select_subtitle", track_id: t.id }]),
    ]);
    subNote.textContent = !loaded ? S.nothingPlaying : subs.length === 0 ? S.noSubtitles : "";
    addSub.hidden = currentEntry(snap) === null;
    // a new core value (or a new item) replaces the shown one, unless the user's change is pending
    const coreDelay = `${currentEntry(snap)?.item_id}:${tracks.subtitle_delay_ms ?? 0}`;
    if (delayTimer === null && coreDelay !== shownDelay) {
      delayMs = tracks.subtitle_delay_ms ?? 0;
      delayInput.value = `${delayText(delayMs)} s`;
    }
    shownDelay = coreDelay;
    if (tracks.subtitle_id == null && delayTimer !== null) {
      clearTimeout(delayTimer); // nothing to apply it to
      delayTimer = null;
    }
    coreStyle = snap.settings?.subtitle_style ?? null;
    const core = JSON.stringify(coreStyle);
    if (styleTimer === null && coreStyle !== null && (core !== shownStyle || local === null)) {
      local = { ...coreStyle }; // only a new core style; never over a pending local change
      showStyle();
    } else renderControls();
    shownStyle = core;
  }

  return {
    dialog: sheet.dialog,
    render() {
      if (sheet.dialog.open) render();
    },
    /** Open at a section ("audio", "subtitles", "style"); non-modal side panel at lg (5.8). */
    open(at, trigger) {
      if (!sheet.dialog.open) shownStyle = shownDelay = null; // opening shows the core's values
      render();
      sheet.open(trigger, !lg.matches);
      if (local !== null) renderPreview(local); // measured now that it is laid out
      const target = sections[at];
      if (target && at !== "audio") target.scrollIntoView({ block: "start" });
      else sheet.dialog.scrollTop = 0;
    },
  };
}

// ---- Player buttons (5.6 secondary row) --------------------------------------------------------

/** Name, dot and disabled reason of the Subtitles and Audio buttons. */
export function trackButtons(snap, reason) {
  const tracks = snap.tracks ?? { available: [] };
  const sub = selectedTrack(tracks, "subtitle");
  const audio = selectedTrack(tracks, "audio");
  const loaded = snap.plan != null;
  const off = reason ?? (loaded ? null : "");
  return {
    subtitles: {
      name: S.subtitlesName(sub ? shortLabel(sub) : S.off) + (nonDefault(tracks, "subtitle") ? S.changed : ""),
      dot: nonDefault(tracks, "subtitle"),
      reason: off,
    },
    audio: {
      name: (audio ? S.audioName(shortLabel(audio)) : S.audio) + (nonDefault(tracks, "audio") ? S.changed : ""),
      dot: nonDefault(tracks, "audio"),
      reason: off,
    },
  };
}

// ---- "Why transcoding?" sheet (5.9) ------------------------------------------------------------

export function createPlanSheet({ store }) {
  const sheet = createSheet("plan-sheet", S.whyTranscoding);
  sheet.body.classList.add("plan");
  const badge = el("span", { class: "badge" }, icon("zap"), el("span", { class: "sr-only" }, "Mode: "), el("span", { class: "badge__label" }));
  const summary = el("p", { class: "plan__summary" });
  const reasons = el("ul", { class: "plan__reasons" });
  const facts = el("ul", { class: "plan__facts text-secondary" });
  const command = el("pre", { class: "mono plan__command", tabindex: "0", "aria-label": S.ffmpegCommand });
  const copy = el("button", { class: "btn", type: "button", "aria-label": S.copyCommand }, S.copy);
  const noCommand = el("p", { class: "text-secondary" }, S.noProcess);
  const details = el(
    "details",
    { class: "details plan__details" },
    el("summary", {}, S.details),
    facts,
    el("p", { class: "field__label" }, S.ffmpegCommand),
    command,
    noCommand,
    copy,
  );
  sheet.body.append(el("div", { class: "plan__head" }, badge), summary, reasons, details);
  let copyTimer = null;
  copy.addEventListener("click", async () => {
    clearTimeout(copyTimer);
    if (window.isSecureContext && navigator.clipboard) {
      try {
        await navigator.clipboard.writeText(command.textContent);
        copy.textContent = S.copied;
        copyTimer = setTimeout(() => (copy.textContent = S.copy), 2000);
        return;
      } catch {
        // fall through to selecting the text
      }
    }
    getSelection().selectAllChildren(command); // plain http: the user copies by hand
    copy.textContent = S.holdToCopy;
  });

  function render() {
    const snap = store.snapshot;
    if (snap === null) return;
    const info = snap.plan;
    const mode = playMode(snap);
    sheet.heading.textContent = planTitle(info ? mode : null);
    badge.hidden = !MODE_UI[mode];
    details.hidden = info == null;
    if (info == null) {
      summary.textContent = S.nothingPlaying;
      reasons.replaceChildren();
      return;
    }
    if (MODE_UI[mode]) {
      badge.className = `badge ${MODE_UI[mode][0]}`;
      setIcon(badge, MODE_UI[mode][1]);
      badge.querySelector(".badge__label").textContent = S.modes[mode][0];
    }
    summary.textContent = S.summaries[mode] ?? "";
    const list = info.reasons?.length ? info.reasons : [S.noConversion];
    reasons.replaceChildren(...list.map((r) => el("li", {}, r)));
    const plan = info.plan;
    facts.replaceChildren(
      el("li", {}, S.container(plan.container)),
      el("li", {}, S.videoCodec(codecText(plan.video_codec))),
      el("li", {}, S.audioCodec(codecText(plan.audio_codec))),
    );
    const has = typeof info.command === "string" && info.command !== "";
    if (command.textContent !== (info.command ?? "")) {
      command.textContent = info.command ?? "";
      copy.textContent = S.copy;
    }
    command.hidden = !has;
    copy.hidden = !has;
    noCommand.hidden = has;
  }

  return {
    dialog: sheet.dialog,
    render() {
      if (sheet.dialog.open) render();
    },
    open(trigger) {
      render();
      sheet.open(trigger);
    },
  };
}
