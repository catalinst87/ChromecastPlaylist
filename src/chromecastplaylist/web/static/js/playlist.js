// Playlist and Queue views (web-ui.md 5.3-5.5, 8): the title row with Shuffle and Repeat, the
// playlist switcher, keyed rows in every played state, the row action sheet (Play, Play next,
// Move up/down/top/bottom, Remove) and reorder: the grip with mouse or pen, a long-press on
// touch, Alt+Up/Down on a focused row, and the sheet's Move items. Playlist management (M7.18):
// select mode with its selection bar, the Sort and Remove menus (the More menu below md), the
// Clear and Delete confirms, and New / Rename / Download M3U / Delete in the playlist sheet (the
// title switcher at every width since M11.27). Header Search (M7.19, 4): a client-side title filter over both lists; Delete
// and Up/Down on a focused row (8.1). The row sheet's "Add subtitle file..." uploads a text
// subtitle for the item (M7.14.2, api.md 7.5).

import {
  PLAYING,
  activePlaylist,
  dropCommand,
  errorText,
  metaText,
  moveCommand,
  playNextCommand,
  playlistById,
  rowName,
  rowState,
  seasonEpisode,
  selectionActions,
  upNext,
} from "./derived.js";
import { request } from "./api.js";
import { MODE_UI, applyWrite, el, icon, setDisabled, setIcon, setLabel, syncList } from "./dom.js";
import { formatTime } from "./format.js";
import { S } from "./strings.js";

const LONG_PRESS_MS = 400;
const TOUCH_SLOP = 8;
const MOUSE_SLOP = 6;
const EDGE_PX = 48; // auto-scroll zone at the list's visible edges
const MAX_SCROLL_PX = 14; // per frame
const OUTSIDE_PX = 32; // a drop this far outside the list cancels
const CLICK_SWALLOW_MS = 500;
const REPEAT_NEXT = { off: "all", all: "one", one: "off" };

function modeBadge(mode, cls = "badge") {
  const [kind, glyph] = MODE_UI[mode];
  return el("span", { class: `${cls} ${kind}` }, icon(glyph), el("span", { class: "badge__label" }, S.modes[mode][0]));
}

/**
 * A <dialog> sheet: title, close button, body. Back closes it first (history entry, 4); a sheet
 * opened over another one closes alone (the one under it keeps its own entry).
 */
export function createSheet(id, title, role = null) {
  const heading = el("h2", { id: `${id}-title`, class: "sheet__title", tabindex: "-1" }, title);
  const meta = el("div", { class: "sheet__meta text-secondary" });
  const close = el("button", { class: "icon-btn icon-btn--ghost", type: "button", "aria-label": S.close }, icon("x"));
  const body = el("div", { class: "sheet__body" });
  const dialog = el(
    "dialog",
    { id, class: "sheet mat-sheet", role, "aria-labelledby": heading.id },
    el("div", { class: "sheet__inner" }, el("div", { class: "sheet__head" }, el("div", { class: "sheet__heading" }, heading, meta), close), body),
  );
  document.body.append(dialog);
  let trigger = null;
  close.addEventListener("click", () => dialog.close());
  dialog.addEventListener("click", (ev) => {
    if (ev.target === dialog) dialog.close(); // the backdrop
  });
  dialog.addEventListener("close", () => {
    if (history.state?.sheet === id) history.back();
    if (trigger?.isConnected) trigger.focus();
  });
  window.addEventListener("popstate", () => {
    if (dialog.open && history.state?.sheet !== id) dialog.close();
  });
  dialog.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && dialog.open && !dialog.matches(":modal")) {
      ev.preventDefault(); // a non-modal panel (lg tracks) has no native Esc
      dialog.close();
    }
  });
  return {
    dialog,
    heading,
    meta,
    body,
    /** `modal` false: a non-modal panel (show(), the page stays usable). */
    open(from, modal = true) {
      trigger = from;
      if (dialog.open) return;
      if (modal) dialog.showModal();
      else dialog.show();
      history.pushState({ sheet: id }, "");
      heading.focus(); // 10: focus moves to the title
    },
  };
}

/**
 * "Add subtitle file..." (api.md 7.5): pick(target) opens a file picker (call it inside a click:
 * browsers open pickers for user gestures only), then uploads the file for target.id.
 */
export function createSubtitlePicker({ online, toast }) {
  const input = el("input", { type: "file", accept: ".srt,.ass,.ssa,.vtt,.sub", hidden: "", tabindex: "-1", "aria-hidden": "true" });
  document.body.append(input);
  let target = null; // {id, title} of the item the picker was opened for
  input.addEventListener("change", async () => {
    const file = input.files?.[0];
    const item = target;
    target = null;
    if (!file || item === null || !online()) return;
    const form = new FormData();
    form.append("file", file, file.name);
    let answer = null;
    try {
      answer = await request("POST", `/api/items/${encodeURIComponent(item.id)}/subtitles`, form);
    } catch {
      answer = null; // unreachable
    }
    if (answer?.status === 202) toast(S.subtitleSent(item.title));
    else if (answer?.status !== 401) toast(answer?.data?.error?.message || S.generic);
  });
  return (item) => {
    target = item;
    input.value = "";
    input.click();
  };
}

/**
 * A popover menu (role="menu") on the body, under its trigger (above it when there is no room):
 * arrow keys, Home/End; Esc, Tab, a press outside or a scroll close it. item() adds an entry
 * that closes the menu, then runs with the trigger.
 */
function createMenu(label) {
  const node = el("div", { class: "menu mat-popover list-menu", role: "menu", "aria-label": label, hidden: "" });
  document.body.append(node);
  let trigger = null;
  let openedAt = null; // the page scroll position when it opened
  const items = () => [...node.querySelectorAll(".menu__item")];
  function close(focus = true) {
    if (node.hidden) return;
    node.hidden = true;
    trigger?.setAttribute("aria-expanded", "false");
    if (focus && trigger?.isConnected) trigger.focus();
  }
  function open(from) {
    trigger = from;
    openedAt = [scrollX, scrollY];
    node.hidden = false;
    from.setAttribute("aria-expanded", "true");
    const r = from.getBoundingClientRect();
    const up = innerHeight - r.bottom < node.offsetHeight + 8 && r.top > innerHeight - r.bottom;
    node.toggleAttribute("data-up", up);
    node.style.setProperty("--menu-y", `${Math.round(up ? innerHeight - r.top + 4 : r.bottom + 4)}px`);
    node.style.setProperty("--menu-room", `${Math.round(up ? r.top - 8 : innerHeight - r.bottom - 8)}px`);
    node.style.setProperty("--menu-right", `${Math.round(Math.max(innerWidth - r.right, 8))}px`);
    items()[0]?.focus();
  }
  node.addEventListener("keydown", (ev) => {
    const all = items();
    const i = all.indexOf(document.activeElement);
    const next = { ArrowDown: i + 1, ArrowUp: i - 1, Home: 0, End: all.length - 1 }[ev.key];
    if (ev.key === "Escape") {
      ev.preventDefault();
      ev.stopPropagation(); // a menu over a sheet closes alone
      close();
    } else if (ev.key === "Tab") close(false);
    else if (next !== undefined && all.length > 0) {
      ev.preventDefault();
      all[(next + all.length) % all.length].focus();
    }
  });
  document.addEventListener("pointerdown", (ev) => {
    if (!node.hidden && !node.contains(ev.target) && !trigger?.contains(ev.target)) close(false);
  });
  window.addEventListener(
    "scroll",
    (ev) => {
      if (node.hidden || node.contains(ev.target)) return;
      // a page scroll event can arrive after the open for a scroll made before it (scroll
      // events fire at the next frame): only a page that moved since the open closes it
      const still = ev.target === document && scrollX === openedAt[0] && scrollY === openedAt[1];
      if (!still) close(false);
    },
    true,
  );
  return {
    node,
    close,
    toggle(from) {
      if (!node.hidden && trigger === from) close();
      else open(from);
    },
    /** A menu entry; `tag` "a" makes a link (the M3U download). */
    item(text, run, tag = "button", parent = node, glyph = null) {
      const children = glyph ? [icon(glyph), text] : [text];
      const entry = el(tag, { class: "menu__item", role: "menuitem", ...(tag === "button" ? { type: "button" } : {}) }, ...children);
      entry.addEventListener("click", (ev) => {
        if (entry.getAttribute("aria-disabled") === "true") {
          ev.preventDefault();
          return;
        }
        const from = trigger;
        close();
        run?.(from);
      });
      parent.append(entry);
      return entry;
    },
  };
}

const exportUrl = (id) => `/api/playlists/${encodeURIComponent(id)}/export.m3u`;

/** A link that is off: no href, aria-disabled (an <a> has no disabled state). */
function setLink(link, href) {
  if (href === null) {
    link.removeAttribute("href");
    link.setAttribute("aria-disabled", "true");
  } else {
    link.href = href;
    link.removeAttribute("aria-disabled");
  }
}

/**
 * The Playlist and Queue views. send(command) -> bool; online() -> bool; held() -> bool: row
 * play buttons are off (reconnecting); toast(text); syncWrites(root) applies the offline rule
 * to data-write controls.
 */
export function createLists({ store, send, online, held = () => false, toast, syncWrites, openPlan }) {
  const errors = new Map(); // item_id -> last error text (row alert, 5.5)
  let shownId = null; // the playlist the Playlist tab shows (a view-only choice, 4)
  let selecting = false; // select mode of the Playlist tab (5.4)
  const selected = new Set(); // its selected item ids
  let query = ""; // the header Search filter, lower case ("" shows every row)

  /**
   * What a view shows: {kind, playlist, entries, visible, playlistId, rowPlaylist, reorder}.
   * `visible` is `entries` through the Search filter: rows, Move up/down and drops use it, so a
   * move lands next to a row the user can see; Clear, Move to top/bottom and the meta line use
   * every entry.
   */
  function context(kind, snap) {
    let ctx;
    if (kind === "queue") {
      const pl = activePlaylist(snap);
      ctx = {
        kind,
        playlist: pl,
        entries: snap.queue?.entries ?? [],
        playlistId: pl?.playlist_id ?? null,
        rowPlaylist: null,
        reorder: pl?.shuffle ? S.shuffleOffOrder : null,
      };
    } else {
      const all = snap.playlists?.playlists ?? [];
      const pl = playlistById(snap, shownId) ?? activePlaylist(snap) ?? all[0] ?? null;
      ctx = { kind, playlist: pl, entries: pl?.entries ?? [], playlistId: pl?.playlist_id ?? null, rowPlaylist: pl, reorder: null };
    }
    ctx.visible = query === "" ? ctx.entries : ctx.entries.filter((e) => String(e.title ?? "").toLowerCase().includes(query));
    return ctx;
  }

  // ---- Row action sheet (5.5) ---------------------------------------------------------------

  const rowSheet = createSheet("row-sheet", "");
  rowSheet.body.classList.add("row-sheet__items");
  let sheetTarget = null; // {kind, id}
  rowSheet.dialog.addEventListener("close", () => (sheetTarget = null));

  const ACTIONS = [
    ["play", S.play, "play", ""],
    ["next", S.playNext, "list-plus", ""],
    ["up", S.moveUp, "arrow-up", ""],
    ["down", S.moveDown, "arrow-down", ""],
    ["top", S.moveTop, "arrow-up-to-line", ""],
    ["bottom", S.moveBottom, "arrow-down-to-line", ""],
    ["remove", S.remove, "trash-2", " menu__item--danger"],
  ];
  const actionButtons = new Map(
    ACTIONS.map(([key, text, glyph, cls]) => {
      const reason = el("span", { class: "caption menu__reason" });
      const button = el(
        "button",
        { class: `menu__item${cls}`, type: "button", "data-write": "" },
        icon(glyph),
        el("span", { class: "menu__text" }, el("span", {}, text), reason),
      );
      button.refs = { reason };
      button.addEventListener("click", () => runAction(key, button));
      rowSheet.body.append(button);
      return [key, button];
    }),
  );

  // "Add subtitle file..." (api.md 7.5): a file picker, then the upload route for the item
  const pickSubtitle = createSubtitlePicker({ online, toast });
  const subtitleButton = el(
    "button",
    { class: "menu__item", type: "button", "data-write": "" },
    icon("captions"),
    el("span", { class: "menu__text" }, el("span", {}, S.addSubtitle)),
  );
  rowSheet.body.insertBefore(subtitleButton, actionButtons.get("remove"));
  subtitleButton.addEventListener("click", () => {
    const entry = sheetEntry();
    if (entry === null || subtitleButton.getAttribute("aria-disabled") === "true") return;
    pickSubtitle({ id: entry.item_id, title: entry.title });
    rowSheet.dialog.close();
  });
  // "Why transcoding?" (5.9): the current row only (the plan is the current item's)
  const whyButton = el(
    "button",
    { class: "menu__item", type: "button", "aria-haspopup": "dialog" },
    icon("cpu"),
    el("span", { class: "menu__text" }, el("span", {}, S.whyTranscoding)),
  );
  rowSheet.body.append(whyButton);
  whyButton.addEventListener("click", () => openPlan(whyButton)); // over the row sheet, which stays

  function sheetEntry() {
    const snap = store.snapshot;
    if (sheetTarget === null || snap === null) return null;
    return context(sheetTarget.kind, snap).entries.find((e) => e.item_id === sheetTarget.id) ?? null;
  }

  /** {command, reason} of one action for the sheet's item, from the store now. */
  function actionFor(key, snap, ctx, id) {
    const order = (key === "top" || key === "bottom" ? ctx.entries : ctx.visible).map((e) => e.item_id);
    if (key === "play") {
      if (held()) return { command: null, reason: S.reconnecting }; // as the row chip (M8.8.2)
      return { command: { type: "play_item", item_id: id }, reason: null };
    }
    if (key === "remove") return { command: { type: "remove_items", item_ids: [id], playlist_id: ctx.playlistId }, reason: null };
    if (key === "next") return playNextCommand(snap, ctx.playlistId, [id]);
    if (ctx.reorder !== null) return { command: null, reason: ctx.reorder };
    const command = moveCommand(order, [id], key, ctx.playlistId);
    return { command, reason: command ? null : key === "up" || key === "top" ? S.alreadyFirst : S.alreadyLast };
  }

  function renderSheet() {
    const snap = store.snapshot;
    if (sheetTarget === null || snap === null) return;
    const ctx = context(sheetTarget.kind, snap);
    const entry = ctx.entries.find((e) => e.item_id === sheetTarget.id);
    if (!entry) {
      rowSheet.dialog.close(); // the item went away
      return;
    }
    rowSheet.heading.textContent = entry.title;
    const row = rowState(snap, entry, ctx.rowPlaylist, errors.get(entry.item_id) ?? null);
    const meta = [el("span", { class: "num" }, formatTime(entry.duration))];
    if (row.mode && MODE_UI[row.mode]) meta.push(modeBadge(row.mode));
    if (entry.audio_language) meta.push(el("span", { class: "chip" }, `A ${entry.audio_language.toUpperCase()}`));
    if (entry.subtitle_language) meta.push(el("span", { class: "chip" }, `S ${entry.subtitle_language.toUpperCase()}`));
    rowSheet.meta.replaceChildren(...meta);
    whyButton.hidden = !row.current || snap.plan == null;
    for (const [key, button] of actionButtons) {
      const { command, reason } = actionFor(key, snap, ctx, entry.item_id);
      button.disabled = command === null; // stays listed, the reason as its second line (5.5)
      button.refs.reason.textContent = reason ?? "";
    }
    syncWrites(rowSheet.dialog);
  }

  function runAction(key, button) {
    const snap = store.snapshot;
    if (sheetTarget === null || snap === null || button.getAttribute("aria-disabled") === "true") return;
    const ctx = context(sheetTarget.kind, snap);
    const entry = ctx.entries.find((e) => e.item_id === sheetTarget.id);
    const { command } = entry ? actionFor(key, snap, ctx, entry.item_id) : { command: null };
    if (command === null || !send(command)) return;
    if (key === "remove") toast(S.removed(entry.title));
    rowSheet.dialog.close();
  }

  function openRowSheet(kind, id, trigger) {
    sheetTarget = { kind, id };
    renderSheet();
    if (sheetTarget !== null) rowSheet.open(trigger);
  }

  // ---- Confirm dialog (Clear playlist, Delete playlist; desktop 9.2) --------------------------

  const confirmSheet = createSheet("confirm-sheet", "", "alertdialog");
  confirmSheet.dialog.classList.add("confirm");
  confirmSheet.body.classList.add("confirm__actions");
  const confirmOk = el("button", { class: "btn btn--danger", type: "button", "data-write": "" });
  const confirmCancel = el("button", { class: "btn", type: "button" }, S.cancel);
  confirmSheet.body.append(confirmOk, confirmCancel);
  let confirmRun = null;
  confirmOk.addEventListener("click", () => {
    if (confirmOk.getAttribute("aria-disabled") === "true" || confirmRun === null) return;
    confirmRun();
    confirmSheet.dialog.close();
  });
  confirmCancel.addEventListener("click", () => confirmSheet.dialog.close());
  confirmSheet.dialog.addEventListener("close", () => (confirmRun = null));

  function ask(question, okText, run, trigger) {
    confirmSheet.heading.textContent = question;
    confirmOk.textContent = okText;
    setLabel(confirmOk, okText, online());
    confirmRun = run;
    syncWrites(confirmSheet.dialog);
    confirmSheet.open(trigger);
  }

  // ---- Sort and Remove menus of the shown playlist (5.4): buttons from md, More below --------

  const shown = () => {
    const snap = store.snapshot;
    const ctx = snap === null ? null : context("playlist", snap);
    return ctx?.playlist ? ctx : null;
  };
  const SORTS = [
    ["title", S.byTitle, "arrow-down-a-z"],
    ["path", S.byPath, "folder"],
    ["duration", S.byDuration, "timer"],
  ];

  function askClear(trigger) {
    const ctx = shown();
    if (ctx === null || ctx.entries.length === 0) return;
    const ids = ctx.entries.map((e) => e.item_id);
    const id = ctx.playlistId;
    ask(S.clearConfirm(ids.length, ctx.playlist.name), S.removeAll, () => {
      const now = new Set(playlistById(store.snapshot, id)?.entries.map((e) => e.item_id) ?? []);
      const left = ids.filter((i) => now.has(i)); // the items the question counted
      if (left.length > 0) send({ type: "remove_items", item_ids: left, playlist_id: id });
    }, trigger);
  }

  function listMenu(label, { sort, remove }) {
    const menu = createMenu(label);
    const playlistCommand = (command) => () => {
      const ctx = shown();
      if (ctx !== null) send({ ...command, playlist_id: ctx.playlistId });
    };
    if (sort) {
      let parent = menu.node;
      if (remove) {
        const heading = el("p", { id: "more-sort-label", class: "caption menu__label" }, S.sort);
        parent = el("div", { role: "group", "aria-labelledby": heading.id }, heading);
        menu.node.append(parent);
      }
      for (const [key, text, glyph] of SORTS) menu.item(text, playlistCommand({ type: "sort_playlist", key }), "button", parent, glyph);
      menu.item(S.dedupe, playlistCommand({ type: "dedupe_playlist" }), "button", parent, "list-checks");
    }
    if (sort && remove) menu.node.append(el("hr", { class: "separator", "aria-hidden": "true" }));
    if (remove) {
      menu.item(S.removeWatched, playlistCommand({ type: "remove_watched" }), "button", menu.node, "check");
      menu.item(S.clearPlaylist, askClear, "button", menu.node, "trash-2").classList.add("menu__item--danger");
    }
    for (const item of menu.node.querySelectorAll(".menu__item")) item.setAttribute("data-write", "");
    const toggle = menu.toggle;
    menu.toggle = (from) => {
      syncWrites(menu.node);
      toggle(from);
    };
    return menu;
  }

  const menus = {
    more: listMenu(S.more, { sort: true, remove: true }),
    sort: listMenu(S.sort, { sort: true, remove: false }),
    remove: listMenu(S.remove, { sort: false, remove: true }),
  };

  // ---- Playlist switcher (5.4): the title opens this sheet at every width (M11.27) ------------

  const switcher = createSheet("playlist-sheet", S.playlists);
  switcher.body.classList.add("playlist-sheet__body");
  const switcherList = el("div", { class: "playlist-choices" });
  // New / Rename open the name field under the buttons; a refused name keeps it open (5.4)
  const newButton = el("button", { class: "btn", type: "button" }, icon("plus"), S.newPlaylist);
  const renameButton = el("button", { class: "btn", type: "button" }, icon("pencil"), S.rename);
  const downloadLink = el("a", { class: "btn", download: "" }, icon("download"), S.downloadM3u);
  const deleteButton = el("button", { class: "btn btn--danger", type: "button" }, icon("trash-2"), S.deletePlaylist);
  const nameInput = el("input", {
    id: "playlist-name",
    class: "input",
    type: "text",
    maxlength: "200",
    autocomplete: "off",
    enterkeyhint: "done",
    "aria-describedby": "playlist-name-error",
  });
  const nameError = el("p", { id: "playlist-name-error", class: "field__error", role: "alert" });
  const saveButton = el("button", { class: "btn btn--primary", type: "submit", "data-write": "" }, S.save);
  const cancelButton = el("button", { class: "btn", type: "button" }, S.cancel);
  const nameForm = el(
    "form",
    { class: "field playlist-form", hidden: "" },
    el("label", { class: "field__label", for: nameInput.id }, S.playlistName),
    nameInput,
    nameError,
    el("div", { class: "playlist-form__actions" }, saveButton, cancelButton),
  );
  switcher.body.append(
    switcherList,
    el("div", { class: "playlist-manage" }, newButton, renameButton, downloadLink, deleteButton),
    nameForm,
  );
  let editing = null; // {mode: "new" | "rename", id, from}
  let adopt = null; // the id the create reply named: shown once the snapshot has it (M7.21.4)

  function choose(id) {
    shownId = id;
    selecting = false;
    if (switcher.dialog.open) switcher.dialog.close();
    views.playlist.render();
  }

  function openSwitcher(trigger) {
    const snap = store.snapshot;
    if (snap === null) return;
    renderSwitcher(snap);
    switcher.open(trigger);
  }

  function showNameError(text) {
    nameError.textContent = text;
    if (text) nameInput.setAttribute("aria-invalid", "true");
    else nameInput.removeAttribute("aria-invalid");
  }

  function syncSave() {
    saveButton.disabled = nameInput.value.trim() === "";
  }

  function startEdit(mode, id, from) {
    const pl = id === null ? null : playlistById(store.snapshot, id);
    if (mode === "rename" && pl === null) return;
    editing = { mode, id, from };
    nameForm.hidden = false;
    nameInput.value = pl && mode === "rename" ? pl.name : "";
    showNameError("");
    syncSave();
    syncWrites(nameForm);
    nameInput.focus();
    if (mode === "rename") nameInput.select();
  }

  function endEdit(focus = true) {
    if (editing === null) return;
    const from = editing.from;
    editing = null;
    nameForm.hidden = true;
    showNameError("");
    if (focus && switcher.dialog.open) (switcher.dialog.contains(from) ? from : switcher.heading).focus();
  }

  nameInput.addEventListener("input", () => {
    syncSave();
    showNameError("");
  });
  cancelButton.addEventListener("click", () => endEdit());
  switcher.dialog.addEventListener("close", () => endEdit(false));
  nameForm.addEventListener("submit", (ev) => {
    ev.preventDefault();
    const name = nameInput.value.trim();
    const edit = editing;
    if (edit === null || name === "" || saveButton.getAttribute("aria-disabled") === "true") return;
    const command =
      edit.mode === "new" ? { type: "create_playlist", name } : { type: "rename_playlist", playlist_id: edit.id, name };
    send(command, (reply) => {
      if (reply.ok) {
        if (editing === edit) endEdit();
        if (edit.mode === "new" && typeof reply.playlist_id === "string") {
          adopt = reply.playlist_id; // only the playlist this create made, never another client's
          views.playlist.render(); // the snapshot may have it already (the core replies after)
        }
        return;
      }
      if (editing === edit) showNameError(reply.error?.message || S.generic);
    });
  });

  function askDelete(id, trigger) {
    const pl = playlistById(store.snapshot, id);
    if (pl === null) return;
    ask(S.deleteConfirm(pl.name), S.deletePlaylist, () => send({ type: "delete_playlist", playlist_id: id }), trigger);
  }

  newButton.addEventListener("click", () => startEdit("new", null, newButton));
  renameButton.addEventListener("click", () => {
    const ctx = shown();
    if (ctx !== null) startEdit("rename", ctx.playlistId, renameButton);
  });
  deleteButton.addEventListener("click", () => {
    const ctx = shown();
    if (ctx !== null) askDelete(ctx.playlistId, deleteButton);
  });

  /** The created playlist becomes the shown one once PlaylistsChanged brings it. */
  function adoptNew(snap) {
    if (adopt === null || playlistById(snap, adopt) === null) return;
    shownId = adopt;
    adopt = null;
  }

  function renderSwitcher(snap) {
    adoptNew(snap);
    const pl = context("playlist", snap).playlist;
    renderChoices(switcherList, snap, pl?.playlist_id ?? null);
    const none = pl === null ? "" : null;
    setDisabled(renameButton, none);
    setDisabled(deleteButton, none);
    renameButton.setAttribute("aria-label", pl ? S.forPlaylist(S.rename, pl.name) : S.rename);
    deleteButton.setAttribute("aria-label", pl ? S.forPlaylist(S.deletePlaylist, pl.name) : S.deletePlaylist);
    downloadLink.setAttribute("aria-label", pl ? S.forPlaylist(S.downloadM3u, pl.name) : S.downloadM3u);
    setLink(downloadLink, pl ? exportUrl(pl.playlist_id) : null);
    if (editing?.mode === "rename" && playlistById(snap, editing.id) === null) endEdit(); // it went away
    syncWrites(switcher.dialog);
  }

  function renderChoices(container, snap, shownPl) {
    syncList(
      container,
      snap.playlists?.playlists ?? [],
      (p) => p.playlist_id,
      (p) => {
        const name = el("span", { class: "truncate" });
        const playing = el("span", { class: "playlist-choice__playing caption" }, icon("volume-2", "icon icon--sm"), S.playingNow);
        const button = el("button", { class: "menu__item playlist-choice", type: "button" }, icon("list-music"), name, playing);
        button.refs = { name, playing };
        button.addEventListener("click", () => choose(p.playlist_id));
        return button;
      },
      (button, p) => {
        button.refs.name.textContent = p.name;
        button.refs.playing.hidden = p.playlist_id !== snap.playlists.active_id;
        button.setAttribute("aria-pressed", String(p.playlist_id === shownPl));
      },
    );
  }

  // ---- One list view ---------------------------------------------------------------------------

  function createListView(kind) {
    const title = el("span", { class: "truncate" });
    const titleButton = el(
      "button",
      { class: "list-title__btn", type: "button", "aria-haspopup": "dialog" },
      title,
      icon("chevron-down"),
    );
    titleButton.addEventListener("click", () => openSwitcher(titleButton));
    const heading = el("h2", { class: "list-title" }, kind === "queue" ? S.queue : titleButton);
    const square = (label, glyph, cls = "", attrs = {}) =>
      el("button", { class: `icon-btn icon-btn--square ${cls}`.trim(), type: "button", "aria-label": label, ...attrs }, icon(glyph));
    const popup = { "aria-haspopup": "menu", "aria-expanded": "false" };
    const selectButton = square(S.select, "list-checks", "", { "aria-pressed": "false" });
    const sortButton = square(S.sort, "arrow-up-down", "only-wide", popup);
    const removeButton = square(S.remove, "trash-2", "only-wide", popup);
    const moreButton = square(S.more, "ellipsis", "only-base", popup);
    sortButton.addEventListener("click", () => menus.sort.toggle(sortButton));
    removeButton.addEventListener("click", () => menus.remove.toggle(removeButton));
    moreButton.addEventListener("click", () => menus.more.toggle(moreButton));
    const listTools = kind === "queue" ? [] : [sortButton, selectButton, removeButton, moreButton];

    // select mode (5.4): the selection bar replaces the title row; rows toggle instead of play
    const count = el("span", { class: "selection-bar__count", role: "status" });
    const done = el("button", { class: "btn", type: "button" }, S.done);
    const barButtons = Object.fromEntries(
      [
        ["next", S.playNext],
        ["up", S.moveUp],
        ["down", S.moveDown],
        ["remove", S.remove],
      ].map(([key, text]) => [key, el("button", { class: "btn", type: "button", "data-write": "" }, text)]),
    );
    const selectionBar = el(
      "div",
      { class: "selection-bar mat-bar", hidden: "" },
      el("div", { class: "selection-bar__top" }, count, done),
      el("div", { class: "selection-bar__actions" }, ...Object.values(barButtons)),
    );
    const barActions = () => selectionActions(store.snapshot, ctx.visible, ctx.playlistId, [...selected]);
    for (const [key, button] of Object.entries(barButtons)) {
      button.addEventListener("click", () => {
        if (button.getAttribute("aria-disabled") === "true" || ctx === null) return;
        const { command } = barActions()[key];
        if (command === null || !send(command)) return;
        if (key === "remove") {
          selected.clear();
          render();
        }
      });
    }
    selectButton.addEventListener("click", () => {
      if (selectButton.disabled) return;
      selecting = true;
      selected.clear();
      render();
      done.focus(); // the Select button went away with the title row
    });
    function leaveSelect() {
      selecting = false;
      render();
      if (!selectButton.disabled) selectButton.focus();
    }
    done.addEventListener("click", leaveSelect);
    const shuffle = el(
      "button",
      { class: "icon-btn icon-btn--square", type: "button", "aria-label": S.shuffle, "aria-pressed": "false", "data-write": "" },
      icon("shuffle"),
    );
    const repeat = el(
      "button",
      { class: "icon-btn icon-btn--square", type: "button", "aria-label": S.repeat.off, "data-mode": "off", "data-write": "" },
      icon("repeat"),
    );
    shuffle.addEventListener("click", () => {
      const ctx = context(kind, store.snapshot);
      if (ctx.playlist && shuffle.getAttribute("aria-disabled") !== "true") {
        send({ type: "set_shuffle", enabled: !ctx.playlist.shuffle, playlist_id: ctx.playlistId });
      }
    });
    repeat.addEventListener("click", () => {
      const ctx = context(kind, store.snapshot);
      if (ctx.playlist && repeat.getAttribute("aria-disabled") !== "true") {
        send({ type: "set_repeat", mode: REPEAT_NEXT[ctx.playlist.repeat] ?? "off", playlist_id: ctx.playlistId });
      }
    });
    const meta = el("p", { class: "list-meta text-secondary" }); // in the head, beside the actions (M7.22.1)
    const next = el("p", { class: "list-meta text-secondary truncate" });
    const list = el("ul", { class: "row-list", role: "list", "aria-label": kind === "queue" ? S.queue : S.playlist });
    const openLibrary = el("button", { class: "btn", type: "button" }, S.openLibrary);
    openLibrary.addEventListener("click", () => (location.hash = "#/library"));
    const noMatch = el("p", { class: "card list-nomatch text-secondary", role: "status" });
    const found = el("p", { class: "sr-only", role: "status" }); // the match count while searching (M7.20.4)
    const empty = el(
      "div",
      { class: "card empty-state" },
      icon("list-music", "icon empty-state__icon"),
      el("p", { class: "empty-state__title" }, kind === "queue" ? S.emptyQueue : S.emptyPlaylist),
      el("p", { class: "text-secondary" }, kind === "queue" ? S.emptyQueueHint : S.emptyPlaylistHint),
      ...(kind === "queue" ? [] : [openLibrary]),
    );
    const node = el(
      "div",
      { class: `list-view list-view--${kind}` },
      el("div", { class: "list-head" }, heading, meta, el("div", { class: "list-actions" }, shuffle, repeat, ...listTools)),
      ...(kind === "queue" ? [] : [selectionBar]),
      ...(kind === "queue" ? [next] : []),
      list,
      noMatch,
      found,
      empty,
    );
    let ctx = null; // the context of the last render (the rows show it)
    let pending = false; // a render waits for the drag to end
    const head = node.querySelector(".list-head");
    if (kind === "playlist") {
      node.addEventListener("keydown", (ev) => {
        if (ev.key !== "Escape" || !selecting || ev.defaultPrevented) return;
        ev.preventDefault(); // 8.1: Esc closes the top layer only (a search stays)
        leaveSelect();
      });
    }

    // ---- rows ----

    function createRow() {
      // select mode: a checkbox in the grip's place; the row body button carries aria-pressed
      const check = el("input", { class: "row__check", type: "checkbox", tabindex: "-1", "aria-hidden": "true" });
      const grip = icon("grip-vertical", "icon row__grip");
      const face = el("span", { class: "play-chip__face" }, icon("play"));
      const ring = el("span", { class: "spinner play-chip__ring", "aria-hidden": "true" });
      const mark = el("span", { class: "play-chip__mark", "aria-hidden": "true" }, icon("history"));
      const chip = el("button", { class: "play-chip", type: "button", "data-write": "" }, face, ring, mark);
      const titleText = el("span", { class: "row__title" });
      const flag = el("span", { class: "row__flag" }, icon("triangle-alert", "icon row__alert")); // alert only (M7.22.2)
      const body = el("button", { class: "row__body", type: "button", "data-write": "" }, titleText, flag);
      // a button on the current row only ("Mode: {mode}, why?", 5.9); else hidden from AT
      const badge = el("button", { class: "badge", type: "button", tabindex: "-1", "aria-hidden": "true" }, icon("zap"), el("span", { class: "badge__label" }));
      const audio = el("span", { class: "chip row__chip", "aria-hidden": "true" });
      const subs = el("span", { class: "chip row__chip", "aria-hidden": "true" });
      const duration = el("span", { class: "row__dur num", "aria-hidden": "true" });
      const watched = el("span", { class: "row__watched", "aria-hidden": "true" }, icon("check"));
      const ep = el("span", { class: "chip row__ep num", "aria-hidden": "true", hidden: "" }); // phones only (5.5.1)
      // line 2 of a narrow row (M7.22.3): duration, mode badge, watched disc, S/E pill, track chips
      const meta = el("span", { class: "row__meta" }, duration, badge, watched, ep, audio, subs);
      const more = el("button", { class: "icon-btn icon-btn--ghost row__more", type: "button", "aria-haspopup": "dialog" }, icon("ellipsis"));
      const progress = el("span", { class: "row-progress", "aria-hidden": "true" });
      const row = el("li", { class: "card card--row row" }, check, grip, chip, body, meta, more, progress);
      row.refs = { check, chip, ring, mark, titleText, flag, body, badge, audio, subs, duration, watched, ep, more, progress };
      return row;
    }

    function updateRow(row, entry, snap) {
      const r = row.refs;
      const st = rowState(snap, entry, ctx.rowPlaylist, errors.get(entry.item_id) ?? null);
      const on = online();
      row.classList.toggle("card--current", st.current);
      row.classList.toggle("row--watched", entry.watched === true);
      row.classList.toggle("row--fixed", ctx.reorder !== null);
      row.toggleAttribute("data-current", st.current);
      r.chip.toggleAttribute("data-current", st.current);
      setIcon(r.chip, st.current && st.playing ? "pause" : "play");
      if (held()) r.chip.dataset.disabled = "";
      else delete r.chip.dataset.disabled;
      r.ring.hidden = !st.loading;
      r.mark.hidden = !st.lastPlayed;
      const watched = entry.watched ? `, ${S.watched}` : "";
      setLabel(r.chip, (st.current && st.playing ? S.pauseTitle(entry.title) : S.playTitle(entry.title)) + watched, on);
      r.chip.title = st.lastPlayed ? (st.stoppedAt === null ? S.lastPlayedTitleBare : S.lastPlayedTitle(formatTime(st.stoppedAt))) : "";
      r.titleText.textContent = entry.title;
      r.titleText.title = entry.title;
      setLabel(r.body, rowName(entry, st), on);
      r.flag.hidden = !st.alert;
      r.watched.hidden = entry.watched !== true;
      const ui = MODE_UI[st.mode];
      r.badge.hidden = !ui;
      if (ui) {
        r.badge.className = `badge ${ui[0]}`;
        setIcon(r.badge, ui[1]);
        r.badge.querySelector(".badge__label").textContent = S.modes[st.mode][0];
      }
      const why = Boolean(ui) && st.current && snap.plan != null;
      r.badge.tabIndex = why ? 0 : -1;
      if (why) {
        r.badge.removeAttribute("aria-hidden");
        r.badge.setAttribute("aria-label", S.modeWhy(S.modes[st.mode][0]));
        r.badge.setAttribute("aria-haspopup", "dialog");
      } else {
        r.badge.setAttribute("aria-hidden", "true");
        r.badge.removeAttribute("aria-label");
        r.badge.removeAttribute("aria-haspopup");
      }
      r.audio.hidden = !entry.audio_language;
      r.audio.textContent = entry.audio_language ? `A ${entry.audio_language.toUpperCase()}` : "";
      r.subs.hidden = !entry.subtitle_language;
      r.subs.textContent = entry.subtitle_language ? `S ${entry.subtitle_language.toUpperCase()}` : "";
      r.duration.textContent = formatTime(entry.duration);
      const se = seasonEpisode(entry.title);
      r.ep.hidden = se === null;
      r.ep.textContent = se === null ? "" : S.seasonEpisode(se.season, se.episode);
      r.more.setAttribute("aria-label", S.moreFor(entry.title));
      r.progress.hidden = st.fraction <= 0;
      r.progress.style.setProperty("--progress", String(st.fraction));
      const picking = kind === "playlist" && selecting;
      const picked = picking && selected.has(entry.item_id);
      row.classList.toggle("row--selected", picked);
      r.check.checked = picked;
      if (picking) r.body.setAttribute("aria-pressed", String(picked));
      else r.body.removeAttribute("aria-pressed");
    }

    function render() {
      const snap = store.snapshot;
      if (snap === null) return;
      if (press?.lifted) {
        pending = true;
        return;
      }
      pending = false;
      if (kind === "playlist") adoptNew(snap);
      ctx = context(kind, snap);
      if (snap.state === "playing" && snap.queue?.current_item_id) errors.delete(snap.queue.current_item_id);
      const pl = ctx.playlist;
      const none = ctx.entries.length === 0 || pl === null ? "" : null;
      if (kind === "playlist") {
        title.textContent = pl?.name ?? S.playlist;
        titleButton.setAttribute("aria-label", S.choosePlaylist(pl?.name ?? S.playlist));
        titleButton.title = pl?.name ?? S.playlist;
        if (switcher.dialog.open) renderSwitcher(snap);
        for (const button of [selectButton, sortButton, removeButton, moreButton]) setDisabled(button, none);
        if (none !== null) {
          for (const menu of Object.values(menus)) menu.close(false);
        }
        renderSelection();
      }
      setDisabled(shuffle, none);
      shuffle.setAttribute("aria-pressed", String(pl?.shuffle === true));
      const mode = pl?.repeat ?? "off";
      setDisabled(repeat, none);
      repeat.dataset.mode = mode;
      setLabel(repeat, S.repeat[mode] ?? S.repeat.off, online());
      setIcon(repeat, mode === "one" ? "repeat-1" : "repeat");
      const filtered = query !== "" && ctx.entries.length > 0;
      meta.textContent = metaText(ctx.entries, kind === "queue" && pl?.shuffle === true, filtered ? ctx.visible.length : null);
      // no match: the noMatch card speaks; same text: no assignment, so nothing is announced again
      const heard = filtered && ctx.visible.length > 0 ? S.shownOf(ctx.visible.length, ctx.entries.length) : "";
      if (found.textContent !== heard) found.textContent = heard;
      if (kind === "queue") {
        const up = upNext(ctx.entries, snap.queue?.current_item_id ?? null, pl?.repeat ?? "off");
        next.textContent = up ? S.upNext(up.title) : "";
        next.hidden = up === null || ctx.entries.length === 0;
      }
      list.toggleAttribute("data-selecting", kind === "playlist" && selecting);
      const focused = list.contains(document.activeElement) ? document.activeElement : null;
      syncList(list, ctx.visible, (e) => e.item_id, createRow, (row, e) => updateRow(row, e, snap));
      if (focused?.isConnected && document.activeElement !== focused) focused.focus(); // a move re-inserts the row
      list.hidden = ctx.visible.length === 0;
      empty.hidden = ctx.entries.length > 0;
      noMatch.hidden = ctx.entries.length === 0 || ctx.visible.length > 0;
      noMatch.textContent = noMatch.hidden ? "" : S.noMatches(query);
      syncWrites(node);
    }

    /** Select mode's part of a render: prune the selection, swap the title row and the bar. */
    function renderSelection() {
      if (ctx.entries.length === 0) selecting = false;
      const ids = new Set(ctx.visible.map((e) => e.item_id)); // a hidden row is never acted on
      for (const id of selected) if (!selecting || !ids.has(id)) selected.delete(id);
      const barFocused = selectionBar.contains(document.activeElement);
      head.hidden = selecting;
      selectionBar.hidden = !selecting;
      selectButton.setAttribute("aria-pressed", String(selecting));
      if (barFocused && !selecting && !selectButton.disabled) selectButton.focus();
      if (!selecting) return;
      count.textContent = S.selectedCount(selected.size);
      const actions = barActions();
      for (const [key, button] of Object.entries(barButtons)) {
        // aria-disabled, not disabled: a focused Move up stays focused at the top (5.11 rule)
        const { reason } = actions[key];
        if (actions[key].command === null) button.dataset.disabled = "";
        else delete button.dataset.disabled;
        button.title = actions[key].command === null ? (reason ?? "") : "";
        applyWrite(button, online());
      }
    }

    // ---- clicks, context menu, keys ----

    // the click that ends a long-press or a drag is not a tap; on the document, since the sheet
    // a long-press opens lies under the finger by the time the click comes
    let swallowUntil = 0;
    document.addEventListener(
      "click",
      (ev) => {
        if (performance.now() < swallowUntil) {
          ev.stopPropagation();
          ev.preventDefault();
        }
      },
      true,
    );
    document.addEventListener("pointerdown", () => (swallowUntil = 0), true); // a new press clicks for real
    list.addEventListener("click", (ev) => {
      const button = ev.target.closest("button");
      const row = ev.target.closest(".row");
      if (!button || !row || button.getAttribute("aria-disabled") === "true") return;
      const id = row.dataset.key;
      const snap = store.snapshot;
      if (button === row.refs.more) openRowSheet(kind, id, button);
      else if (button === row.refs.chip) {
        const entry = ctx.entries.find((e) => e.item_id === id);
        const st = entry ? rowState(snap, entry, ctx.rowPlaylist) : null;
        if (st?.current) send({ type: PLAYING.has(snap.state) ? "pause" : "play" });
        else send({ type: "play_item", item_id: id });
      } else if (button === row.refs.badge) {
        if (button.tabIndex === 0) openPlan(button); // the current row's badge (5.9)
      } else if (button === row.refs.body) {
        if (kind === "playlist" && selecting) {
          if (selected.has(id)) selected.delete(id);
          else selected.add(id);
          render();
        } else if (!held()) send({ type: "play_item", item_id: id }); // held: wait for the device (M8.8.2)
      }
    });
    list.addEventListener("contextmenu", (ev) => {
      const row = ev.target.closest(".row");
      if (!row) return;
      ev.preventDefault(); // touch: the long-press below owns the gesture
      if (lastPointer !== "touch") openRowSheet(kind, row.dataset.key, row.refs.more);
    });
    list.addEventListener("keydown", (ev) => {
      const where = { ArrowUp: "up", ArrowDown: "down" }[ev.key];
      const row = ev.target.closest(".row");
      if (!ev.altKey || !where || !row || ev.ctrlKey || ev.metaKey) return;
      ev.preventDefault();
      if (ctx.reorder !== null || !online()) return;
      const order = ctx.visible.map((e) => e.item_id);
      const command = moveCommand(order, [row.dataset.key], where, ctx.playlistId);
      if (command) send(command);
    });

    // ---- drag (8: long-press on touch, the grip with mouse or pen) ----

    let press = null; // {id, row, pointerId, touch, x, y, lastX, lastY, timer, lifted, moved, ...}
    let lastPointer = "mouse";

    const canReorder = () => ctx !== null && ctx.reorder === null && online() && !(kind === "playlist" && selecting);

    function scrollZone() {
      const main = list.closest(".app-main");
      if (main && getComputedStyle(main).overflowY === "auto") {
        const r = main.getBoundingClientRect();
        return { el: main, top: r.top, bottom: r.bottom };
      }
      const header = document.querySelector(".app-header")?.getBoundingClientRect().bottom ?? 0;
      const player = document.getElementById("player");
      const fixed = player && getComputedStyle(player).position === "fixed";
      const bottom = fixed ? player.getBoundingClientRect().top : innerHeight;
      return { el: document.scrollingElement, top: Math.max(header, 0), bottom };
    }

    function marks() {
      for (const r of list.querySelectorAll("[data-drop]")) r.removeAttribute("data-drop");
    }

    /** Where the lifted row would land: {row index in ctx order, or null when outside}. */
    function dropTarget() {
      const box = list.getBoundingClientRect();
      const out =
        press.lastY < box.top - OUTSIDE_PX ||
        press.lastY > box.bottom + OUTSIDE_PX ||
        press.lastX < box.left - OUTSIDE_PX ||
        press.lastX > box.right + OUTSIDE_PX;
      if (out) return null;
      const others = [...list.children].filter((r) => r !== press.row);
      const before = others.find((r) => {
        const b = r.getBoundingClientRect();
        return press.lastY < b.top + b.height / 2;
      });
      const order = ctx.visible.map((e) => e.item_id);
      return { node: before ?? others.at(-1) ?? null, end: !before, index: before ? order.indexOf(before.dataset.key) : order.length };
    }

    function follow() {
      const zone = scrollZone();
      const dy = press.lastY - press.y + (zone.el.scrollTop - press.scroll0);
      press.row.style.setProperty("--drag-y", `${dy}px`);
      marks();
      const target = dropTarget();
      if (target?.node) target.node.dataset.drop = target.end ? "after" : "before";
    }

    function autoScroll() {
      if (!press?.lifted) return;
      const zone = scrollZone();
      const up = zone.top + EDGE_PX - press.lastY;
      const down = press.lastY - (zone.bottom - EDGE_PX);
      const step = up > 0 ? -Math.min(up, EDGE_PX) : down > 0 ? Math.min(down, EDGE_PX) : 0;
      if (step !== 0) {
        zone.el.scrollTop += Math.round((step / EDGE_PX) * MAX_SCROLL_PX);
        follow();
      }
      press.frame = requestAnimationFrame(autoScroll);
    }

    function onEsc(ev) {
      if (ev.key !== "Escape") return;
      ev.preventDefault();
      ev.stopPropagation();
      end();
    }

    function lift() {
      press.lifted = true;
      press.scroll0 = scrollZone().el.scrollTop;
      press.row.toggleAttribute("data-lifted", true);
      list.toggleAttribute("data-dragging", true);
      if (press.touch) navigator.vibrate?.(10);
      document.addEventListener("keydown", onEsc, true);
      press.frame = requestAnimationFrame(autoScroll);
    }

    function end() {
      if (press === null) return;
      clearTimeout(press.timer);
      cancelAnimationFrame(press.frame);
      press.row.removeAttribute("data-lifted");
      press.row.style.removeProperty("--drag-y");
      list.removeAttribute("data-dragging");
      marks();
      document.removeEventListener("keydown", onEsc, true);
      if (list.hasPointerCapture?.(press.pointerId)) list.releasePointerCapture(press.pointerId);
      press = null;
      if (pending) render();
    }

    list.addEventListener("pointerdown", (ev) => {
      lastPointer = ev.pointerType;
      if (press !== null) {
        if (ev.pointerId !== press.pointerId) end(); // a second finger cancels
        return;
      }
      const row = ev.target.closest(".row");
      const touch = ev.pointerType === "touch";
      if (!row || (!touch && (ev.button !== 0 || !ev.target.closest(".row__grip")))) return;
      press = { id: row.dataset.key, row, pointerId: ev.pointerId, touch, x: ev.clientX, y: ev.clientY, lastX: ev.clientX, lastY: ev.clientY, lifted: false, moved: false, timer: null, frame: 0 };
      if (touch) {
        press.timer = setTimeout(() => {
          press.timer = null;
          press.held = true;
          if (canReorder()) lift();
        }, LONG_PRESS_MS);
      } else {
        ev.preventDefault(); // no text selection while dragging the grip
        list.setPointerCapture(ev.pointerId);
      }
    });

    list.addEventListener("pointermove", (ev) => {
      if (press === null || ev.pointerId !== press.pointerId) return;
      press.lastX = ev.clientX;
      press.lastY = ev.clientY;
      const dist = Math.hypot(ev.clientX - press.x, ev.clientY - press.y);
      if (!press.lifted) {
        if (press.touch && !press.held && dist > TOUCH_SLOP) end(); // a scroll, not a long-press
        else if (!press.touch && dist > MOUSE_SLOP && canReorder()) lift();
        if (!press?.lifted) return;
      }
      if (dist > TOUCH_SLOP) press.moved = true;
      follow();
    });

    list.addEventListener("pointerup", (ev) => {
      if (press === null || ev.pointerId !== press.pointerId) return;
      const { id, held, lifted, moved } = press;
      if (lifted) follow();
      const target = lifted && moved ? dropTarget() : null;
      const order = ctx.visible.map((e) => e.item_id);
      const playlistId = ctx.playlistId;
      end();
      if (held || lifted) swallowUntil = performance.now() + CLICK_SWALLOW_MS;
      if (held && !moved) {
        openRowSheet(kind, id, list.querySelector(`[data-key="${CSS.escape(id)}"] .row__more`));
        return;
      }
      if (target === null) return;
      const still = context(kind, store.snapshot).entries.some((e) => e.item_id === id);
      const command = still ? dropCommand(order, [id], target.index, playlistId) : null;
      if (command) send(command);
    });
    list.addEventListener("pointercancel", (ev) => {
      if (press !== null && ev.pointerId === press.pointerId) end();
    });
    list.addEventListener("lostpointercapture", (ev) => {
      if (press !== null && !press.touch && ev.pointerId === press.pointerId) end();
    });
    // a lifted row owns the finger: no scrolling while it moves (non-passive on purpose)
    list.addEventListener(
      "touchmove",
      (ev) => {
        if (press?.lifted) ev.preventDefault();
      },
      { passive: false },
    );

    /** Delete (8.1): the selection in select mode, else the focused row. True when handled. */
    function removeKey(target) {
      if (kind === "playlist" && selecting) {
        barButtons.remove.click(); // its own checks: nothing selected, offline
        return true;
      }
      const row = target?.closest?.(".row");
      const entry = row && list.contains(row) ? ctx?.entries.find((e) => e.item_id === row.dataset.key) : null;
      if (!entry) return false;
      if (!online()) return true;
      const near = row.nextElementSibling ?? row.previousElementSibling;
      if (send({ type: "remove_items", item_ids: [entry.item_id], playlist_id: ctx.playlistId })) {
        toast(S.removed(entry.title)); // like the sheet's Remove
        near?.refs.body.focus();
      }
      return true;
    }

    /** Up/Down in the list (8.1): the same part of the row above or below gets focus. */
    function focusRow(target, by) {
      const row = target?.closest?.(".row");
      if (!row || !list.contains(row)) return false;
      const to = [...list.children][[...list.children].indexOf(row) + by];
      const part = ["chip", "more"].find((k) => row.refs[k].contains(target)) ?? "body";
      to?.refs[part].focus();
      return true;
    }

    /** A position tick (M7.22.4): only the current row's line moves; its name waits for a render. */
    function tickProgress() {
      const snap = store.snapshot;
      const id = snap?.queue?.current_item_id;
      if (ctx === null || !id || press?.lifted) return;
      const row = [...list.children].find((n) => n.dataset.key === id);
      const entry = ctx.visible.find((e) => e.item_id === id);
      if (!row || !entry) return;
      const st = rowState(snap, entry, ctx.rowPlaylist, null);
      row.refs.progress.hidden = st.fraction <= 0;
      row.refs.progress.style.setProperty("--progress", String(st.fraction));
    }

    return { node, render, tickProgress, list, removeKey, focusRow };
  }

  const views = { playlist: createListView("playlist"), queue: createListView("queue") };

  const viewOf = (target) => Object.values(views).find((v) => v.node.contains(target)) ?? null;

  return {
    views,
    /** The confirm sheet (desktop 9.2): ask(question, okText, run, trigger). */
    ask,
    /** "Add subtitle file..." for {id, title} (call inside a click). */
    pickSubtitle,
    /** The header Search filter (4): rows whose title holds `text`, any case; "" shows all. */
    setQuery(text) {
      query = String(text).trim().toLowerCase();
    },
    /** Delete on a focused row or in select mode (8.1); true when a list took the key. */
    removeKey: (target) => viewOf(target)?.removeKey(target) ?? false,
    /** Up/Down on a focused row (8.1); true when a list took the key. */
    focusRow: (target, by) => viewOf(target)?.focusRow(target, by) ?? false,
    /** Render the view `kind` and the open sheets from the store. */
    render(kind) {
      views[kind]?.render();
      if (sheetTarget !== null) renderSheet();
      if (switcher.dialog.open && store.snapshot) renderSwitcher(store.snapshot);
    },
    /** A position_changed frame: move the current row's progress line in view `kind`. */
    tickProgress(kind) {
      views[kind]?.tickProgress();
    },
    /** An error frame about an item: the row shows the alert and the text in its name (5.5). */
    noteError(frame) {
      if (typeof frame.item_id === "string" && frame.item_id !== "") errors.set(frame.item_id, errorText(frame));
    },
  };
}
