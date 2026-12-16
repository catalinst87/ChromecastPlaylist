// Derived UI states (web-ui.md 5.0, the rules of desktop-ui.md 5.0, 5.7, 5.10 and 9.1), as pure
// functions of the snapshot and of what this tab sent. No DOM, no clock: callers pass `now`.

import { formatTime } from "./format.js";
import { S } from "./strings.js";

export const PLAYING = new Set(["playing", "buffering"]);
const RELOADING = new Set(["loading", "buffering"]);
const SETTLED = new Set(["playing", "paused"]);
export const SWITCH_MAX_MS = 20_000;

/** "none" | "connecting" | "reconnecting" | "unreachable" | "connected" (desktop 5.0). */
export function deviceStatus(snap) {
  if ((snap.devices?.selected ?? null) === null) return "none";
  if (snap.state === "connecting") return snap.plan ? "reconnecting" : "connecting";
  if (snap.state === "disconnected") return "unreachable";
  return "connected";
}

/** Device lost and the retries go on (user decision 2026-11-23, M8.7.1): status line "Device
 * lost", device card "Not reachable". `lost`: this tab holds the device-lost alert. */
export const lostOffline = (snap, lost) => lost && ["connecting", "reconnecting"].includes(deviceStatus(snap));

/** Reconnecting and not released: Play, row play buttons and Resume are off (desktop 6, M8.7.2). */
export const playHeld = (snap, { takeover = false, lost = false } = {}) =>
  deviceStatus(snap) === "reconnecting" && !takeover && !lost;

export const nothingLoaded = (snap) => snap.plan == null;
export const playMode = (snap) => snap.plan?.plan?.mode ?? null;

/** True while the web stream owns playback (FT2.8; desktop ui/player.py). */
export const webSource = (snap) => snap.web_stream?.current_source === "web_stream";

/** Web stream phases that wait for the browser or a refresh (desktop player bar "loaded"). */
export const WEB_WAITING = new Set(["refreshing", "switching", "needs_click", "needs_browser", "needs_tab", "needs_pick"]);

/** The player title: the web stream's (W11 keeps the playing one) or the current item's. */
export function playingTitle(snap) {
  if (webSource(snap)) return snap.web_stream.playing_title || snap.web_stream.stream?.title || null;
  return currentEntry(snap)?.title ?? null;
}

export function currentEntry(snap) {
  const id = snap.queue?.current_item_id ?? null;
  return id === null ? null : (snap.queue.entries.find((e) => e.item_id === id) ?? null);
}

const ON_STATES = new Set(["loading", "buffering", "playing", "paused"]);

/**
 * The Continue card's item (web-ui.md 5.7.1; desktop 5.12, user decision 2026-11-21): the active
 * playlist's remembered item if it has one, else the first playlist in list order that has one.
 * null when nothing is remembered or that item is the one loading, playing or paused now.
 */
export function continueCandidate(snap) {
  const lists = snap.playlists?.playlists ?? [];
  const active = snap.playlists?.active_id ?? null;
  const ordered = [...lists.filter((p) => p.playlist_id === active), ...lists.filter((p) => p.playlist_id !== active)];
  for (const playlist of ordered) {
    if (playlist.remembered_item_id == null) continue;
    const entry = playlist.entries.find((e) => e.item_id === playlist.remembered_item_id);
    if (!entry) continue;
    if (ON_STATES.has(snap.state) && snap.queue?.current_item_id === entry.item_id) return null;
    return { playlist, entry, stoppedAt: playlist.stopped_at ?? 0 };
  }
  return null;
}

export function activePlaylist(snap) {
  const id = snap.playlists?.active_id ?? null;
  return id === null ? null : (snap.playlists.playlists.find((p) => p.playlist_id === id) ?? null);
}

export function selectedDevice(snap) {
  const uuid = snap.devices?.selected ?? null;
  return uuid === null ? null : (snap.devices.available.find((d) => d.uuid === uuid) ?? null);
}

export const DISCOVERY_MS = 10_000;

/** Glyph of a device by cast type (5.2): cast -> monitor, audio and group -> speaker. */
export const deviceIcon = (device) => (device && device.cast_type !== "cast" ? "speaker" : "monitor");

/**
 * The device card (5.2): {name, status, dot, icon, label}. `discovering` is the UI timer rule
 * (no devices yet, or < 10 s since start / since the sheet opened); `knownName` the last name
 * seen for the selected uuid (a device that dropped out of `available` keeps its name); `lost`:
 * the device-lost alert is on (shows "Not reachable", M8.7.1).
 */
export function deviceCard(snap, discovering, knownName = null, lost = false) {
  const status = lostOffline(snap, lost) ? "unreachable" : deviceStatus(snap);
  const device = selectedDevice(snap);
  const name = status === "none" ? S.chooseDevice : (device?.name ?? knownName ?? S.chromecast);
  const n = snap.devices?.available?.length ?? 0;
  const [dot, text] = {
    none: ["dot--hollow", discovering ? S.searching : S.found(n)],
    connecting: ["dot--accent", S.connectingDevice],
    reconnecting: ["dot--warn", S.reconnecting],
    unreachable: ["dot--danger", S.notReachable],
    connected: ["dot--ok", S.connected(device?.model_name ?? S.chromecast)],
  }[status];
  return { status, name, text, dot, icon: deviceIcon(device), label: S.deviceCard(name, text) };
}

/** The second line of a device row in the sheet: "{model} - Available | Connected | ...". */
export function deviceRowLine(snap, device, lost = false) {
  const model = device.model_name ?? S.chromecast;
  if (device.uuid !== snap.devices?.selected) return S.deviceLine(model, S.available);
  const what = {
    connecting: S.connectingDevice,
    reconnecting: S.reconnecting,
    unreachable: S.notReachable,
  }[lostOffline(snap, lost) ? "unreachable" : deviceStatus(snap)]; // follows the card (M8.8.1)
  return what ? S.deviceLine(model, what) : S.connected(model);
}

const trackById = (snap, id) => (id == null ? null : (snap.tracks?.available?.find((t) => t.id === id) ?? null));

/**
 * The reload kind a command starts (desktop 5.0 `switching`, 5.8.1), or null. Seek reloads only
 * when the file is converted; a subtitle switch only from or to a burned-in track; the delay only
 * while a subtitle is on; a style change only when it moves a text subtitle that is on.
 */
export function switchKind(command, snap) {
  if (command.type === "seek") return playMode(snap) && playMode(snap) !== "direct" ? "seek" : null;
  if (command.type === "reload") return "reload";
  if (nothingLoaded(snap)) return null;
  const current = trackById(snap, snap.tracks?.subtitle_id ?? null);
  if (command.type === "select_audio") return "audio";
  if (command.type === "select_subtitle") {
    return current?.needs_burn_in || trackById(snap, command.track_id)?.needs_burn_in ? "subtitles" : null;
  }
  if (command.type === "set_subtitle_delay") return current !== null ? "delay" : null;
  const style = command.type === "update_settings" ? command.subtitle_style : null;
  if (style && current !== null && !current.needs_burn_in) {
    const before = snap.settings?.subtitle_style?.position_percent ?? null;
    return (style.position_percent ?? null) !== before ? "position" : null;
  }
  return null;
}

/** Start tracking a reload this tab asked for; null when the command starts none. */
export function startSwitching(command, snap, now) {
  const kind = switchKind(command, snap);
  if (kind === null) return null;
  return { kind, item: snap.queue?.current_item_id ?? null, since: now, active: false };
}

/**
 * The tracked reload after one frame: active once the state went loading/buffering on the same
 * item; ends at playing/paused, an error, an item change or after 20 s.
 */
export function nextSwitching(sw, snap, frame, now) {
  if (sw === null || now - sw.since > SWITCH_MAX_MS || frame?.type === "error") return null;
  if ((snap.queue?.current_item_id ?? null) !== sw.item) return null;
  if (sw.active) return SETTLED.has(snap.state) ? null : sw;
  return RELOADING.has(snap.state) ? { ...sw, active: true } : sw;
}

/** Takeover / device lost (desktop 5.0): set by their error, cleared by a load, play or Stop. */
export function nextAlerts(alerts, { frame = null, snap = null, sent = null } = {}) {
  if (sent?.type === "stop") return { takeover: null, lost: null };
  if (frame?.type === "error") {
    const message = errorText(frame);
    if (frame.code === "cast_taken_over") return { takeover: message, lost: null };
    if (frame.code === "cast_device_lost") return { takeover: null, lost: message };
  }
  if (frame?.type === "state_changed" && (snap?.state === "loading" || snap?.state === "playing")) {
    return { takeover: null, lost: null };
  }
  return alerts;
}

/** The status line under the player title (desktop 5.7, first match; web 6 "Finished"). */
export function statusLine(snap, switching = null, lost = false) {
  if (webSource(snap)) {
    const ws = snap.web_stream;
    if (ws.phase === "refreshing") return S.ws.switchingStatus;
    if (ws.phase === "switching") {
      return ws.target_episode != null ? S.ws.loadingEpisodeStatus(ws.target_episode) : S.ws.loadingNextStatus;
    }
    if (WEB_WAITING.has(ws.phase)) return S.ws.waitingStatus;
  }
  if (switching?.active && S.switching[switching.kind]) return S.switching[switching.kind];
  if (snap.state === "loading" || (switching?.active && switching.kind === "reload")) return S.loading;
  if (snap.state === "buffering") return S.buffering;
  if (lostOffline(snap, lost)) return S.deviceLost;
  if (deviceStatus(snap) === "reconnecting") return S.reconnecting;
  if (nothingLoaded(snap)) return deviceStatus(snap) === "none" ? S.noDeviceHint : "";
  if (snap.state === "finished") return S.finished;
  return null; // the caller shows "{position} / {duration}"
}

/**
 * Which player controls are disabled and why (5.6 disabled rules; desktop 6 for reconnecting and
 * device lost). Each value is null (enabled) or the reason (may be ""). `playing` already
 * includes the optimistic flip.
 */
export function playerControls(snap, { takeover = false, lost = false, switching = null, playing = null } = {}) {
  const status = deviceStatus(snap);
  const device = status === "none" || status === "unreachable" ? S.chooseDeviceFirst : null;
  const nothing = nothingLoaded(snap);
  const web = webSource(snap);
  const playable = web ? snap.web_stream.stream != null || !nothing : (snap.queue?.entries?.length ?? 0) > 0;
  const noEpisodes = web && (snap.web_stream.episodes?.length ?? 0) === 0 ? "" : null;
  const isPlaying = playing ?? PLAYING.has(snap.state);
  const released = takeover || lost; // transport except Play
  const reconnecting = status === "reconnecting" && !released ? "" : null; // all transport
  const busy = switching?.active ? "" : null;
  const duration = snap.progress?.duration ?? null;
  const transport = device ?? (released ? "" : reconnecting);
  return {
    playing: isPlaying,
    playLabel: takeover ? S.takeBack : isPlaying ? S.pause : S.play,
    play: device ?? reconnecting ?? (playable ? null : ""),
    stop: transport ?? (nothing ? "" : null),
    next: transport ?? noEpisodes, // web stream: episodes (design 4.5)
    previous: transport ?? noEpisodes,
    shuffle: transport ?? (web ? S.notForWebStreams : activePlaylist(snap) === null ? "" : null),
    repeat: transport ?? (web ? S.notForWebStreams : activePlaylist(snap) === null ? "" : null),
    seek: transport ?? (nothing || duration === null || duration <= 0 ? "" : null) ?? busy,
    volume: device ?? ((snap.volume?.level ?? null) === null ? "" : null),
    tracks: device ?? busy, // the Subtitles and Audio buttons (5.6)
  };
}

// ---- Playlist and Queue (5.4, 5.5; ports of ui/playlist.py and ui/queue.py helpers) ---------

export const playlistById = (snap, id) => snap.playlists?.playlists?.find((p) => p.playlist_id === id) ?? null;

/** Sum of the known durations: "4h 26m", under an hour "26m 10s"; "+" when some are unknown. */
export function totalText(entries) {
  const known = entries.map((e) => e.duration).filter((d) => typeof d === "number" && Number.isFinite(d));
  if (known.length === 0) return "";
  const t = Math.floor(known.reduce((a, b) => a + b, 0));
  const [h, m, s] = [Math.floor(t / 3600), Math.floor((t % 3600) / 60), t % 60];
  const pad = (n) => String(n).padStart(2, "0");
  return (h ? `${h}h ${pad(m)}m` : `${m}m ${pad(s)}s`) + (known.length < entries.length ? "+" : "");
}

/** "12 items - 4h 26m" (+ " - shuffled"); "0 items". While a search filters the list (`shown`
 * rows of them): "{shown} of {n} items", without the duration (M7.20.4). */
export function metaText(entries, shuffled = false, shown = null) {
  const head = shown === null ? S.items(entries.length) : S.shownOf(shown, entries.length);
  const total = shown === null ? totalText(entries) : "";
  return [head, total, shuffled ? S.shuffled : ""].filter((x) => x).join(" - ");
}

/** What plays after `current` in play order; missing files are passed over (desktop M6.12.7). */
export function upNext(entries, current, repeat) {
  const at = entries.findIndex((e) => e.item_id === current);
  if (at < 0) return entries.find((e) => !e.missing) ?? null;
  if (repeat === "one") return entries[at];
  const after = entries.slice(at + 1).concat(repeat === "all" ? entries.slice(0, at + 1) : []);
  return after.find((e) => !e.missing) ?? null;
}

/**
 * move_items for `ids` dropped before the row at index `row` of `order` (order.length: the
 * end); null when the block would stay where it is.
 */
export function dropCommand(order, ids, row, playlistId) {
  const moved = new Set(ids);
  const before = order.slice(Math.max(row, 0)).find((i) => !moved.has(i)) ?? null;
  const rest = order.filter((i) => !moved.has(i));
  const at = before === null ? rest.length : rest.indexOf(before);
  const after = [...rest.slice(0, at), ...ids, ...rest.slice(at)];
  if (after.every((id, i) => id === order[i])) return null;
  return { type: "move_items", item_ids: [...ids], before, playlist_id: playlistId };
}

/** Move up / down / top / bottom (5.5) as a move_items, or null when it is not possible. */
export function moveCommand(order, ids, where, playlistId) {
  const rows = order.map((id, i) => (ids.includes(id) ? i : -1)).filter((i) => i >= 0);
  if (rows.length === 0) return null;
  const sorted = rows.map((i) => order[i]);
  const row = { up: rows[0] - 1, down: rows.at(-1) + 2, top: 0, bottom: order.length }[where];
  return row < 0 ? null : dropCommand(order, sorted, row, playlistId);
}

/**
 * Play next (5.5, desktop 13 N3): move `ids` right after the current item, only for the active
 * playlist with shuffle off. {command, reason}: one of them is null.
 */
export function playNextCommand(snap, playlistId, ids) {
  const pl = playlistById(snap, playlistId);
  if (pl === null || playlistId !== snap.playlists.active_id) return { command: null, reason: S.notActiveNext };
  if (pl.shuffle) return { command: null, reason: S.shuffleOffNext };
  const current = snap.queue?.current_item_id ?? null;
  const moving = ids.filter((i) => i !== current);
  if (moving.length === 0) return { command: null, reason: S.alreadyPlaying };
  const order = pl.entries.map((e) => e.item_id);
  const row = order.includes(current) ? order.indexOf(current) + 1 : 0;
  const command = dropCommand(order, moving, row, playlistId);
  return { command, reason: command ? null : S.alreadyNext };
}

/**
 * The selection bar's actions (5.4) for the selected `ids` of the shown playlist (`entries` in
 * manual order): {next, up, down, remove}, each {command, reason}. Nothing selected: all off
 * with the reason "".
 */
export function selectionActions(snap, entries, playlistId, ids) {
  const order = entries.map((e) => e.item_id);
  const chosen = order.filter((id) => ids.includes(id));
  if (chosen.length === 0) {
    const off = { command: null, reason: "" };
    return { next: off, up: off, down: off, remove: off };
  }
  const move = (where, reason) => {
    const command = moveCommand(order, chosen, where, playlistId);
    return { command, reason: command ? null : reason };
  };
  return {
    next: playNextCommand(snap, playlistId, chosen),
    up: move("up", S.alreadyFirst),
    down: move("down", S.alreadyLast),
    remove: { command: { type: "remove_items", item_ids: chosen, playlist_id: playlistId }, reason: null },
  };
}

/** 0..1 of the in-progress line (absent: 0); watched rows have none. */
export function resumeFraction(entry) {
  if (entry.watched || !entry.resume_position || !entry.duration) return 0;
  return Math.min(Math.max(entry.resume_position / entry.duration, 0), 1);
}

const LIVE = new Set(["loading", "buffering", "playing", "paused"]);
const TICKING = new Set(["buffering", "playing", "paused"]);

/** The current row's line follows the live position (M7.22.4): the core refreshes the rows'
 * resume_position only at pause, stop, seek and finish. Null when the live position does not apply. */
function liveFraction(snap, current) {
  const p = snap.progress;
  if (!current || !TICKING.has(snap.state) || !p || !(p.duration > 0) || !Number.isFinite(p.position)) return null;
  return Math.min(Math.max(p.position / p.duration, 0), 1);
}

/**
 * One row's derived look (5.5). `playlist` is the shown playlist (null in Queue: the active one
 * is used); `error` the last error text for this item or null.
 */
export function rowState(snap, entry, playlist, error = null) {
  const active = playlist === null || playlist.playlist_id === snap.playlists?.active_id;
  const pl = playlist ?? activePlaylist(snap);
  const current = active && entry.item_id === (snap.queue?.current_item_id ?? null);
  const mode = (current ? playMode(snap) : null) ?? entry.mode ?? null;
  const remembered = pl !== null && entry.item_id === pl.remembered_item_id;
  const lastPlayed = remembered && !(current && LIVE.has(snap.state));
  const stoppedAt = pl?.stopped_at ?? entry.resume_position ?? null;
  const fraction = liveFraction(snap, current) ?? resumeFraction(entry);
  return {
    current,
    playing: current && PLAYING.has(snap.state),
    loading: current && snap.state === "loading",
    mode,
    lastPlayed,
    stoppedAt: lastPlayed ? stoppedAt : null,
    fraction,
    alert: entry.missing ? S.fileNotFound : error,
  };
}

// web-ui.md 5.5.1 (M11.26.1): "S01E02", "s1e2", "S01.E02", "S01 - E02", "Season 1 Episode 2", ...
const SXE = /(?<![\p{L}\p{N}])s(\d{1,2})[\s._-]{0,3}ep?(\d{1,3})(?!\d)/iu;
const SEASON_EPISODE = /(?<![\p{L}\p{N}])season[\s._-]{0,3}(\d{1,2})[\s._-]{0,3}(?:episode|ep)[\s._-]{0,3}(\d{1,3})(?!\d)/iu;

/** Season and episode found in a row title, `{season, episode}` (numbers) or null; the
 * left-most match of the two forms wins (a multi-episode name gives its first episode). */
export function seasonEpisode(title) {
  const hits = [SXE.exec(title ?? ""), SEASON_EPISODE.exec(title ?? "")].filter(Boolean);
  if (hits.length === 0) return null;
  const m = hits.reduce((a, b) => (b.index < a.index ? b : a));
  return { season: Number(m[1]), episode: Number(m[2]) };
}

/** The row's accessible name (10): the parts that apply, in screen order. */
export function rowName(entry, row) {
  const parts = [entry.title];
  if (entry.watched) parts.push(S.watched);
  if (row.fraction > 0) parts.push(S.percentWatched(Math.round(row.fraction * 100)));
  if (row.mode && S.modes[row.mode]) parts.push(S.modes[row.mode][0]);
  if (entry.audio_language) parts.push(S.audioLang(entry.audio_language.toUpperCase()));
  if (entry.subtitle_language) parts.push(S.subtitleLang(entry.subtitle_language.toUpperCase()));
  parts.push(formatTime(entry.duration));
  if (row.current) parts.push(S.playingWord);
  if (row.lastPlayed) parts.push(row.stoppedAt === null ? S.lastPlayed : S.lastPlayedAt(formatTime(row.stoppedAt)));
  if (row.alert) parts.push(row.alert);
  return parts.join(", ");
}

// ---- Errors (web-ui.md 9, desktop 9.1) ---------------------------------------------------------

/** The text to show for an error frame: the server's text, the generic one when it sent none. */
export function errorText(frame) {
  const message = frame?.message;
  return typeof message === "string" && message.trim() !== "" ? message : S.generic;
}

const MEDIA = /^(media_not_found|media_unreadable|probe_.*|no_media_streams|transcode_bad_input)$/;
const NETWORK = /^(cast_connect_failed|cast_timeout|cast_not_connected|device_not_found|no_route_to_device|network_error)$/;
const RETRY_RELOAD = /^(transcode_.*|cast_command_failed|cast_error|cast_playback_failed)$/;
// desktop 9.1 "Dismiss" only: a toast that stays until dismissed (5.11), not a banner
const TOAST = /^(nothing_loaded|audio_track_invalid|subtitle_.*)$/;
const WEB_RETRY = /^webstream_(expired|relay_failed|no_video)$/; // "Try again" (design 4.7)
const DESKTOP_SETTING = /^(ffmpeg_.*|no_free_port|port_range_invalid|interface_override_invalid|local_address_invalid)$/;

/**
 * How one error frame shows: {kind: "toast" | "banner", text, hint, code, actions}; actions are
 * names the banner maps to commands: "remove-item", "reload", "reselect", "choose-device".
 */
export function errorView(frame) {
  const code = typeof frame?.code === "string" && frame.code !== "" ? frame.code : "internal_error";
  const text = errorText(frame);
  const itemId = typeof frame?.item_id === "string" ? frame.item_id : null;
  const view = { kind: "banner", code, text, hint: null, actions: [], itemId };
  if (code === "webstream_no_next") view.kind = "note"; // a 4 s toast (design 4.7, W10)
  else if (TOAST.test(code)) view.kind = "toast";
  else if (WEB_RETRY.test(code)) view.actions.push("play-web-stream");
  else if (MEDIA.test(code)) {
    if (frame.skipped === true) view.hint = S.hintSkipped;
    if (itemId !== null) view.actions.push("remove-item");
  } else if (code === "transcode_disk_full") {
    view.hint = S.hintDiskFull;
    view.actions.push("reload");
  } else if (RETRY_RELOAD.test(code)) view.actions.push("reload");
  else if (NETWORK.test(code)) {
    view.hint = S.hintNetwork;
    view.actions.push("reselect", "choose-device");
  } else if (DESKTOP_SETTING.test(code)) view.hint = S.hintDesktop;
  else if (code.startsWith("store_")) view.hint = S.hintStore;
  return view;
}

/**
 * The seek-preview cell for media time `t` (seek-preview-m8.2.md 2.1): [sheet, x, y] in sheet
 * pixels, or null when the sprite is not ready. Same rule as core thumbnails.frame_rect.
 */
export function frameRect(info, t) {
  if (!info || info.status !== "ready" || !(info.count > 0) || !(info.interval_s > 0) || !Number.isFinite(t)) return null;
  const i = Math.min(Math.max(Math.round(t / info.interval_s), 0), info.count - 1);
  const per = info.columns * info.rows;
  const cell = i % per;
  return [Math.floor(i / per), (cell % info.columns) * info.frame_width, Math.floor(cell / info.columns) * info.frame_height];
}
