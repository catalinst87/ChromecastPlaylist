// Library tab (web-ui.md 5.7, 6; api.md 7.3, 7.4): the library roots, the server-side folder
// browser (breadcrumbs, "Filter this folder", Show more), multi-select and the selection bar
// (Play now, Play next, Add to a playlist or a new one). M3U files are picked like files and
// imported by Add. Every file is named by its browse address ({root, path}); the server resolves
// it (core/browse.py) and builds the commands.

import { request, Unreachable } from "./api.js";
import { activePlaylist, continueCandidate, playlistById } from "./derived.js";
import { applyWrite, el, icon, setLabel, syncList } from "./dom.js";
import { formatSize, formatTime } from "./format.js";
import { S } from "./strings.js";

const PAGE = 200; // 5.7: limit per page
const MAX_LIMIT = 1000; // api.md 7.3: the largest limit of one browse
const LONG_PRESS_MS = 400;
const TOUCH_SLOP = 8;
const CLICK_SWALLOW_MS = 500;
const TOAST_WAIT_MS = 30_000;
const DURATION_POLL_MS = 2000; // durations_pending (api.md 7.3): fetch the open folder again
const DURATION_POLLS = 30; // at most this many times per folder (the core probes in the background)
const NEW = "\u0000new"; // the "New playlist" choice of the target select (never a playlist id)
const QUIET = new Set(["position_changed", "volume_changed"]); // frames the Continue card ignores
const KIND_ICON = { dir: "folder", media: "film", playlist: "list-music", other: "film" };

const keyOf = (root, path) => `${root}\u0000${path}`;

/**
 * Pure: the browse addresses to send, from the selection's values ({root, path, folder, index}
 * in selection order). Folders keep the order they were first picked in; inside one folder the
 * items go in listing order (the server's natural order), whatever order they were tapped in.
 */
export function loadOrder(picked) {
  const groups = new Map();
  for (const p of picked) {
    if (!groups.has(p.folder)) groups.set(p.folder, []);
    groups.get(p.folder).push(p);
  }
  return [...groups.values()].flatMap((g) => g.sort((a, b) => a.index - b.index)).map((p) => ({ root: p.root, path: p.path }));
}

/** Pure: why Play now / Play next are off for the picked kinds (null: on); Add takes every kind. */
export function loadReasons(kinds) {
  const filesOnly = kinds.length > 0 && kinds.every((k) => k === "media");
  return { play_now: filesOnly ? null : S.filesOnlyNow, play_next: filesOnly ? null : S.filesOnlyNext, add: null };
}

/** Pure: the playlist name for "New playlist" with loose files: the folder they are in. */
export function newPlaylistName(folderPath, rootName) {
  const parts = folderPath.split("/").filter(Boolean);
  return parts.at(-1) ?? rootName ?? S.newPlaylistOption;
}

/**
 * The Library view. store; send(command, onReply) -> bool; online() -> bool; held() -> bool:
 * Resume is off (reconnecting); toast(text);
 * syncWrites(root); lists: the playlist views (ask(...)); onBar(): the selection
 * bar may have come or gone (barShown()).
 */
export function createLibrary({ store, send, online, held = () => false, toast, syncWrites, lists, onBar = () => {} }) {
  let roots = null; // [{id, name}] once listed
  let where = null; // {root, path} of the open folder; null: the roots list
  let page = null; // {entries, total, truncated} of `where`
  let failure = null; // {code, message} of the last browse
  let loading = false;
  let token = 0; // answers of an older browse are dropped
  let filter = "";
  const picked = new Map(); // keyOf(root, path) -> {root, path, kind, name, folder, index}
  let target = null; // the Add target chosen in the bar; null: a new playlist
  let busy = false; // a load request is on its way
  let creating = null; // {items}: a "New playlist" waits for the create reply with its id
  let pendingToast = null; // {id | null, before: Map id -> count, until}
  let durationTimer = 0;
  let durationPolls = 0;

  // ---- DOM ----

  const heading = el("h2", { class: "list-title" }, S.library);
  // Continue card (5.7.1, M7.20.10): the snapshot's remembered item; no thumbnail slot until M8.2
  const contTitle = el("p", { class: "continue-card__title" });
  const contDetail = el("p", { class: "continue-card__detail text-secondary" });
  const contProgress = el("span", { class: "continue-card__progress", "aria-hidden": "true" });
  const resume = el("button", { class: "btn btn--primary", type: "button", "data-write": "" }, S.resume);
  const contCard = el(
    "div",
    { class: "card continue-card", role: "group", hidden: "" },
    el("div", { class: "continue-card__text" }, contTitle, contDetail, contProgress),
    resume,
  );
  let contItem = null; // the item id Resume plays
  const crumbs = el("ol", { class: "crumbs__list" });
  const crumbNav = el("nav", { class: "crumbs", "aria-label": S.folderPath }, crumbs);
  const filterInput = el("input", {
    id: "lib-filter",
    class: "input",
    type: "search",
    autocomplete: "off",
    spellcheck: "false",
    enterkeyhint: "search",
    placeholder: S.filterFolder,
  });
  // the label is for screen readers; the placeholder shows it (like header Search, M7.19)
  const filterField = el("div", { class: "field lib-filter" }, el("label", { class: "sr-only", for: filterInput.id }, S.filterFolder), filterInput);
  // every file of the loaded (and filtered) page (M7.20.9, designer M7.14 ruling 3)
  const selectAll = el("button", { class: "btn lib-select-all", type: "button" }, S.selectAllFiles);
  const filterRow = el("div", { class: "lib-filter-row" }, filterField, selectAll);
  const rootList = el("ul", { class: "row-list lib-list", role: "list", "aria-label": S.library });
  const list = el("ul", { class: "row-list lib-list", role: "list" });
  const status = el("p", { class: "card list-nomatch text-secondary", role: "status" });
  const more = el("button", { class: "btn lib-more", type: "button" }, S.showMore);
  const truncated = el("p", { class: "caption lib-truncated" }, S.truncatedFolder);
  const spinner = el("p", { class: "view__status text-secondary" }, el("span", { class: "spinner", "aria-hidden": "true" }), S.loading);
  const backButton = el("button", { class: "btn", type: "button" });
  const errorText = el("p", { class: "banner__text" });
  const errorCard = el("div", { class: "card banner banner--danger lib-error", role: "alert" }, errorText, backButton);
  const empty = el(
    "div",
    { class: "card empty-state" },
    icon("folder", "icon empty-state__icon"),
    el("p", { class: "empty-state__title" }, S.noLibraryFolders),
    el("p", { class: "text-secondary" }, S.noLibraryHint),
  );

  const count = el("span", { class: "selection-bar__count", role: "status" });
  const clear = el("button", { class: "icon-btn", type: "button", "aria-label": S.clearSelection }, icon("x"));
  const playNow = el("button", { class: "btn", type: "button", "data-write": "" }, S.playNow);
  const playNext = el("button", { class: "btn", type: "button", "data-write": "" }, S.playNext);
  const addButton = el("button", { class: "btn btn--primary", type: "button", "data-write": "" });
  const targetSelect = el("select", { id: "lib-target", class: "select" });
  const bar = el(
    "div",
    { class: "selection-bar mat-bar lib-bar", hidden: "" },
    el("div", { class: "selection-bar__top" }, count, el("label", { class: "sr-only", for: targetSelect.id }, S.addTarget), targetSelect, clear),
    el("div", { class: "selection-bar__actions" }, playNow, playNext, addButton),
  );

  const node = el("div", { class: "lib-view" }, heading, contCard, crumbNav, filterRow, spinner, errorCard, empty, rootList, list, status, more, truncated, bar);

  // ---- browsing ----

  const rootName = (id) => roots?.find((r) => r.id === id)?.name ?? "";

  async function browse(params) {
    try {
      return await request("GET", `/api/browse?${new URLSearchParams(params)}`);
    } catch (err) {
      return { status: 0, data: { error: { message: err instanceof Unreachable ? S.unreachable : S.generic } } };
    }
  }

  /** The first `want` entries of a folder, in pages of at most 1000 (api.md 7.3 limit). */
  async function browseFirst(root, path, want) {
    let entries = [];
    let pending = false;
    for (;;) {
      const answer = await browse({ root, path, offset: entries.length, limit: Math.min(MAX_LIMIT, want - entries.length) });
      const { status: code, data } = answer;
      if (code !== 200 || !Array.isArray(data?.entries)) return answer;
      entries = [...entries, ...data.entries];
      pending ||= data.durations_pending === true;
      if (entries.length >= want || entries.length >= data.total || data.entries.length === 0) {
        return { status: code, data: { ...data, entries, durations_pending: pending } };
      }
    }
  }

  /** Open a folder (`path` "" is the root itself). */
  async function open(root, path) {
    const my = ++token;
    const moved = where === null || where.root !== root || where.path !== path;
    where = { root, path };
    if (moved) {
      filter = "";
      filterInput.value = "";
      page = null;
      durationPolls = 0;
    }
    // a refresh of the same folder (a new snapshot) keeps what Show more loaded (M7.20.11)
    const want = Math.max(PAGE, page?.entries.length ?? 0);
    loading = true;
    failure = null;
    render();
    const { status: code, data } = await browseFirst(root, path, want);
    if (my !== token) return;
    loading = false;
    if (code === 200 && Array.isArray(data?.entries)) {
      page = { entries: data.entries, total: data.total, truncated: data.truncated };
      awaitDurations(data.durations_pending === true);
    } else if (code !== 401) {
      page = null;
      failure = { code: data?.error?.code ?? null, message: data?.error?.message || S.generic };
    }
    render();
  }

  /**
   * The core is still probing durations of this folder (M7.23.4): fetch what is loaded again
   * a little later, quietly (no spinner), until none is pending or DURATION_POLLS is reached.
   */
  function awaitDurations(pending) {
    clearTimeout(durationTimer);
    if (!pending || durationPolls >= DURATION_POLLS) return;
    durationPolls += 1;
    const my = token;
    durationTimer = setTimeout(async () => {
      if (my !== token || page === null || where === null || loading) return;
      const { status: code, data } = await browseFirst(where.root, where.path, page.entries.length);
      if (my !== token || loading || code !== 200 || !Array.isArray(data?.entries)) return;
      page = { entries: data.entries, total: data.total, truncated: data.truncated };
      render();
      awaitDurations(data.durations_pending === true);
    }, DURATION_POLL_MS);
  }

  async function showMore() {
    if (page === null || where === null || loading) return;
    const my = ++token;
    loading = true;
    render();
    const { status: code, data } = await browse({ root: where.root, path: where.path, offset: page.entries.length, limit: PAGE });
    if (my !== token) return;
    loading = false;
    if (code === 200 && Array.isArray(data?.entries)) {
      page = { entries: [...page.entries, ...data.entries], total: data.total, truncated: data.truncated };
      awaitDurations(data.durations_pending === true);
    } else if (code !== 401) toast(data?.error?.message || S.generic);
    render();
  }

  /** Entering the tab (or a new snapshot): list the roots again, refresh the open folder. */
  async function show() {
    const my = ++token;
    if (roots === null) {
      loading = true;
      render();
    }
    const { status: code, data } = await browse({});
    if (my !== token) return;
    loading = false;
    if (code !== 200 || !Array.isArray(data?.roots)) {
      if (code !== 401) failure = { code: data?.error?.code ?? null, message: data?.error?.message || S.generic };
      render();
      return;
    }
    roots = data.roots;
    if (where !== null && roots.some((r) => r.id === where.root)) open(where.root, where.path);
    else if (roots.length === 1) open(roots[0].id, "");
    else {
      where = null;
      page = null;
      failure = null;
      render();
    }
  }

  function goRoots() {
    token += 1; // an open in flight must not land after this
    where = null;
    page = null;
    failure = null;
    loading = false;
    render();
  }

  // ---- selection and loading ----

  function pick(entry) {
    const index = page.entries.indexOf(entry);
    picked.set(keyOf(where.root, entry.path), { root: where.root, path: entry.path, kind: entry.kind, name: entry.name, folder: keyOf(where.root, where.path), index });
  }

  function toggle(entry) {
    const key = keyOf(where.root, entry.path);
    if (picked.has(key)) picked.delete(key);
    else pick(entry);
    if (picked.size === 0) target = null;
    render();
  }

  /** The loaded entries the filter lets through. */
  function shownEntries() {
    const entries = page?.entries ?? [];
    return filter === "" ? entries : entries.filter((e) => e.name.toLowerCase().includes(filter));
  }

  const unpickedFiles = () => (where === null ? [] : shownEntries().filter((e) => e.kind === "media" && !picked.has(keyOf(where.root, e.path))));

  selectAll.addEventListener("click", () => {
    const files = unpickedFiles();
    if (files.length === 0) return;
    for (const entry of files) pick(entry);
    render();
  });

  function clearPicked() {
    picked.clear();
    target = null;
    render();
  }

  function targetId(snap) {
    if (target !== null && (target === NEW || playlistById(snap, target) !== null)) return target;
    return NEW; // M7.23.3: a new playlist unless one is picked; made only when Add is pressed
  }

  const counts = (snap) => new Map((snap.playlists?.playlists ?? []).map((p) => [p.playlist_id, p.entries.length]));

  async function post(body, toastFor) {
    busy = true;
    render();
    const snap = store.snapshot;
    // set before the request: playlists_changed may come before the HTTP answer
    pendingToast = toastFor === undefined ? pendingToast : { id: toastFor, before: counts(snap), until: Date.now() + TOAST_WAIT_MS };
    let answer = null;
    try {
      answer = await request("POST", "/api/load", body);
    } catch {
      answer = null;
    }
    busy = false;
    if (answer?.status === 202) {
      picked.clear();
      target = null;
    } else {
      if (toastFor !== undefined) pendingToast = null;
      if (answer?.status !== 401) toast(answer?.data?.error?.message || S.generic);
    }
    render();
  }

  function run(action, trigger) {
    const snap = store.snapshot;
    if (snap === null || busy || creating !== null || picked.size === 0) return;
    const items = loadOrder([...picked.values()]);
    if (action === "play_next") {
      post({ action, items });
      return;
    }
    if (action === "play_now") {
      const active = activePlaylist(snap);
      const go = () => post({ action, items, start_index: 0 });
      if (active && active.entries.length > 0) lists.ask(S.replaceConfirm(active.name), S.replaceAndPlay, go, trigger);
      else go();
      return;
    }
    const id = targetId(snap);
    if (id !== NEW) {
      post({ action: "add", items, playlist_id: id }, id);
      return;
    }
    const firstFile = [...picked.values()].find((p) => p.kind === "media");
    if (!firstFile) {
      post({ action: "add", items, playlist_id: null }, null); // each folder / M3U becomes a playlist
      return;
    }
    // loose files need a playlist first (api.md 7.4): create it, then add to the id its reply
    // names (8.3), so another client's playlist made at the same moment is never taken (M7.21.4)
    const [folderRoot, folderPath] = firstFile.folder.split("\u0000");
    const name = newPlaylistName(folderPath, rootName(Number(folderRoot)));
    const mine = { items };
    const ok = send({ type: "create_playlist", name }, (reply) => {
      if (creating === mine) creating = null;
      if (!reply.ok) toast(reply.error?.message || S.generic);
      else if (typeof reply.playlist_id === "string") post({ action: "add", items, playlist_id: reply.playlist_id }, reply.playlist_id);
      // a null id: the core did not create it; its error event says why
      render();
    });
    if (ok) {
      creating = mine;
      render();
    }
  }

  playNow.addEventListener("click", () => playNow.getAttribute("aria-disabled") !== "true" && run("play_now", playNow));
  playNext.addEventListener("click", () => playNext.getAttribute("aria-disabled") !== "true" && run("play_next", playNext));
  addButton.addEventListener("click", () => addButton.getAttribute("aria-disabled") !== "true" && run("add", addButton));
  clear.addEventListener("click", clearPicked);
  targetSelect.addEventListener("change", () => {
    target = targetSelect.value;
    render();
  });

  /** A server frame: the Continue card, a pending create after a reconnect, the "Added {n} items" toast (5.7). */
  function noteFrame(frame) {
    const snap = store.snapshot;
    if (snap !== null && !QUIET.has(frame.type)) renderContinue(snap);
    // a reconnect drops a pending reply (ws.js): do not keep the bar waiting for it
    if (frame.type === "snapshot" && creating !== null) {
      creating = null;
      render();
    }
    if (frame.type !== "playlists_changed" || snap === null) return;
    const all = snap.playlists?.playlists ?? [];
    if (pendingToast !== null) {
      if (Date.now() > pendingToast.until) {
        pendingToast = null;
        return;
      }
      const { id, before } = pendingToast;
      const hit = id !== null ? all.find((p) => p.playlist_id === id) : all.find((p) => !before.has(p.playlist_id));
      const n = hit ? hit.entries.length - (before.get(hit.playlist_id) ?? 0) : 0;
      // shortcut: one toast, for the first change that adds items; a multi-folder import that
      // arrives in several changes counts only the first. Count across changes if users ask.
      if (n > 0) {
        pendingToast = null;
        toast(S.addedItems(n, hit.name));
      }
    }
    if (!bar.hidden) render();
  }

  // ---- rows ----

  let swallowUntil = 0;
  let press = null; // {key, x, y, timer, held}
  let lastPointer = "mouse";

  function entryOf(row) {
    return page?.entries.find((e) => e.path === row.dataset.key) ?? null;
  }

  function createRow(entry) {
    const check = el("input", { class: "row__check", type: "checkbox", tabindex: "-1", "aria-hidden": "true" });
    const name = el("span", { class: "lib-row__name" });
    const detail = el("span", { class: "lib-row__detail caption" });
    const text = el("span", { class: "lib-row__text" }, name, detail);
    const glyph = icon(KIND_ICON[entry.kind] ?? "film", "icon lib-row__icon");
    const body =
      entry.kind === "other"
        ? el("span", { class: "row__body lib-row__body" }, glyph, text)
        : el("button", { class: "row__body lib-row__body", type: "button" }, glyph, text);
    // a folder's visible select toggle (M7.20.8, designer M7.14 ruling 4); tapping the name opens it
    const toggleButton =
      entry.kind === "dir"
        ? el("button", { class: "icon-btn lib-row__pick", type: "button", "aria-pressed": "false" }, el("span", { class: "lib-row__box", "aria-hidden": "true" }, icon("check")))
        : null;
    const row = el("li", { class: "card card--row lib-row", "data-kind": entry.kind }, check, body, ...(toggleButton ? [toggleButton] : []));
    row.refs = { check, name, detail, body, toggleButton };
    return row;
  }

  function updateRow(row, entry) {
    const r = row.refs;
    const on = picked.has(keyOf(where.root, entry.path));
    r.name.textContent = entry.name;
    r.name.title = entry.name;
    // a known duration before the size, joined like the list meta line (M7.23.4)
    const media = entry.duration == null ? formatSize(entry.size) : `${formatTime(entry.duration)} - ${formatSize(entry.size)}`;
    const detail = { dir: "", media, playlist: S.playlistFile, other: S.notAVideo }[entry.kind] ?? "";
    r.detail.textContent = detail;
    r.detail.hidden = detail === "";
    r.check.checked = on;
    row.classList.toggle("row--selected", on);
    row.toggleAttribute("data-picked", on);
    if (entry.kind === "dir") {
      r.body.setAttribute("aria-label", S.folderName(entry.name, on));
      r.body.title = S.folderHint;
      r.toggleButton.setAttribute("aria-label", S.selectFolder(entry.name));
      r.toggleButton.setAttribute("aria-pressed", String(on));
    } else if (entry.kind !== "other") {
      r.body.setAttribute("aria-pressed", String(on));
      r.body.setAttribute("aria-label", detail ? `${entry.name}, ${detail}` : entry.name);
    }
  }

  document.addEventListener(
    "click",
    (ev) => {
      if (performance.now() < swallowUntil && list.contains(ev.target)) {
        ev.stopPropagation();
        ev.preventDefault();
      }
    },
    true,
  );
  list.addEventListener("click", (ev) => {
    const row = ev.target.closest(".lib-row");
    if (row && ev.target.closest(".lib-row__pick")) {
      const folder = entryOf(row);
      if (folder !== null) toggle(folder);
      return;
    }
    const entry = row && ev.target.closest("button.lib-row__body") ? entryOf(row) : null;
    if (entry === null) return;
    if (entry.kind === "dir") open(where.root, entry.path);
    else toggle(entry);
  });
  // a folder is selected by a long-press (touch) or the context menu (right-click, Menu key)
  list.addEventListener("contextmenu", (ev) => {
    const row = ev.target.closest(".lib-row");
    const entry = row ? entryOf(row) : null;
    if (entry?.kind !== "dir") return;
    ev.preventDefault();
    if (lastPointer !== "touch") toggle(entry);
  });
  list.addEventListener("pointerdown", (ev) => {
    lastPointer = ev.pointerType;
    swallowUntil = 0;
    const row = ev.target.closest(".lib-row[data-kind='dir']");
    if (!row || ev.pointerType !== "touch") return;
    clearTimeout(press?.timer);
    press = { key: row.dataset.key, x: ev.clientX, y: ev.clientY, pointerId: ev.pointerId, timer: 0 };
    press.timer = setTimeout(() => {
      const entry = entryOf(row);
      press = null;
      if (entry === null) return;
      swallowUntil = performance.now() + CLICK_SWALLOW_MS;
      navigator.vibrate?.(10);
      toggle(entry);
    }, LONG_PRESS_MS);
  });
  const cancelPress = (ev) => {
    if (press === null || ev.pointerId !== press.pointerId) return;
    if (ev.type === "pointermove" && Math.hypot(ev.clientX - press.x, ev.clientY - press.y) <= TOUCH_SLOP) return;
    clearTimeout(press.timer);
    press = null;
  };
  for (const type of ["pointermove", "pointerup", "pointercancel"]) list.addEventListener(type, cancelPress);

  filterInput.addEventListener("input", () => {
    filter = filterInput.value.trim().toLowerCase();
    render();
  });
  more.addEventListener("click", showMore);
  backButton.addEventListener("click", () => {
    if (where !== null) open(where.root, "");
  });

  // ---- render ----

  function renderCrumbs() {
    const items = [];
    if (roots !== null && roots.length > 1) items.push([S.library, where === null ? null : goRoots]);
    if (where !== null) {
      items.push([rootName(where.root), () => open(where.root, "")]);
      const parts = where.path.split("/").filter(Boolean);
      parts.forEach((part, i) => {
        const path = parts.slice(0, i + 1).join("/");
        items.push([part, () => open(where.root, path)]);
      });
    }
    crumbs.replaceChildren(
      ...items.map(([text, go], i) => {
        const last = i === items.length - 1;
        const button = el("button", { class: "crumb", type: "button", ...(last ? { "aria-current": "page" } : {}) }, text);
        if (go && !last) button.addEventListener("click", go);
        return el("li", { class: "crumbs__item" }, button);
      }),
    );
    crumbNav.hidden = items.length === 0;
    if (crumbs.lastElementChild) crumbs.lastElementChild.scrollIntoView?.({ block: "nearest", inline: "end" });
  }

  function renderRoots() {
    syncList(
      rootList,
      roots ?? [],
      (r) => String(r.id),
      (r) => {
        const body = el("button", { class: "row__body lib-row__body", type: "button" }, icon("folder", "icon lib-row__icon"), el("span", { class: "lib-row__name" }, r.name));
        body.addEventListener("click", () => open(r.id, ""));
        return el("li", { class: "card card--row lib-row", "data-kind": "root" }, body);
      },
      (row, r) => {
        row.querySelector(".lib-row__name").textContent = r.name;
      },
    );
  }

  function renderBar(snap) {
    bar.hidden = picked.size === 0;
    if (bar.hidden) return;
    count.textContent = S.selectedCount(picked.size);
    const reasons = loadReasons([...picked.values()].map((p) => p.kind));
    const pls = snap?.playlists?.playlists ?? [];
    const id = snap ? targetId(snap) : NEW;
    const options = [...pls.map((p) => [p.playlist_id, p.name]), [NEW, S.newPlaylistOption]];
    targetSelect.replaceChildren(...options.map(([value, text]) => el("option", { value }, text)));
    targetSelect.value = id;
    // the text never names the target, so it cannot overflow (M7.23.2); the name does
    const name = id === NEW ? S.newPlaylistOption.toLowerCase() : (playlistById(snap, id)?.name ?? "");
    addButton.textContent = S.addTarget;
    addButton.dataset.label = S.addTo(name); // applyWrite below sets it as the name
    const waiting = busy || creating !== null;
    for (const [button, reason] of [
      [playNow, reasons.play_now],
      [playNext, reasons.play_next],
      [addButton, reasons.add],
    ]) {
      // aria-disabled, not disabled: focus stays on the button (5.4 bar rule)
      if (reason !== null || waiting) button.dataset.disabled = "";
      else delete button.dataset.disabled;
      button.title = reason ?? "";
      applyWrite(button, online());
    }
  }

  function render() {
    const snap = store.snapshot;
    const atRoots = where === null;
    const noRoots = roots !== null && roots.length === 0;
    empty.hidden = !noRoots;
    spinner.hidden = !loading || (page !== null && !atRoots);
    errorCard.hidden = failure === null;
    if (failure !== null) {
      errorText.textContent = failure.message;
      backButton.hidden = where === null || where.path === "";
      backButton.textContent = where ? S.backTo(rootName(where.root)) : "";
    }
    renderCrumbs();
    filterRow.hidden = atRoots || page === null;
    renderContinue(snap);
    rootList.hidden = !atRoots || noRoots || roots === null || failure !== null;
    if (atRoots) {
      renderRoots();
      list.hidden = true;
      status.hidden = true;
      more.hidden = true;
      truncated.hidden = true;
    } else {
      const entries = page?.entries ?? [];
      const shown = shownEntries();
      const hasFiles = shown.some((e) => e.kind === "media");
      selectAll.hidden = !hasFiles;
      const allPicked = hasFiles && unpickedFiles().length === 0;
      // aria-disabled, not disabled: focus stays on the button after it picked everything
      if (allPicked) selectAll.setAttribute("aria-disabled", "true");
      else selectAll.removeAttribute("aria-disabled");
      selectAll.title = allPicked ? S.allFilesSelected : "";
      list.setAttribute("aria-label", where.path.split("/").filter(Boolean).at(-1) ?? rootName(where.root));
      const focused = list.contains(document.activeElement) ? document.activeElement : null;
      syncList(list, page === null ? [] : shown, (e) => e.path, createRow, updateRow);
      if (focused?.isConnected && document.activeElement !== focused) focused.focus();
      list.hidden = page === null || shown.length === 0;
      const noneHere = page !== null && page.total === 0;
      const noMatch = page !== null && entries.length > 0 && shown.length === 0;
      status.hidden = !(noneHere || noMatch);
      status.textContent = noneHere ? S.noVideos : noMatch ? S.noNameMatches(filterInput.value.trim()) : "";
      more.hidden = page === null || entries.length >= page.total;
      more.disabled = loading;
      truncated.hidden = page === null || !page.truncated || !more.hidden;
    }
    renderBar(snap);
    syncWrites(node);
    onBar();
  }

  // ---- Continue card ----

  function renderContinue(snap) {
    const c = snap === null ? null : continueCandidate(snap);
    contCard.hidden = c === null;
    contItem = c?.entry.item_id ?? null;
    if (c === null) return;
    const resumeOn = snap.settings?.resume_on_play !== false;
    const duration = c.entry.duration;
    contTitle.textContent = c.entry.title;
    contTitle.title = c.entry.title;
    contDetail.textContent = c.entry.missing
      ? S.continueMissing
      : !resumeOn
        ? S.resumeOff
        : duration
          ? S.stoppedAtOf(formatTime(c.stoppedAt), formatTime(duration), c.playlist.name)
          : S.stoppedAt(formatTime(c.stoppedAt), c.playlist.name);
    const share = resumeOn && duration > 0 ? Math.min(c.stoppedAt / duration, 1) : 0;
    contProgress.style.setProperty("--progress", String(share));
    contCard.setAttribute("aria-label", S.continueTitle(c.entry.title));
    if (c.entry.missing || held()) resume.dataset.disabled = "";
    else delete resume.dataset.disabled;
    resume.title = c.entry.missing ? S.continueMissing : "";
    setLabel(resume, S.resumeTitle(c.entry.title), online());
  }

  resume.addEventListener("click", () => {
    if (resume.getAttribute("aria-disabled") === "true" || contItem === null) return;
    send({ type: "play_item", item_id: contItem, resume: true });
  });

  return { node, show, render, noteFrame, barShown: () => !bar.hidden };
}
