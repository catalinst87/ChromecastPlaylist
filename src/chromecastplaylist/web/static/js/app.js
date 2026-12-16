// Bootstrap, router, theme, login and link state of the web remote (M7.11; web-ui.md 4, 5.11,
// 5.12, 6, 7.4), plus the wiring of the player, device card and banners (M7.12; 5.2, 5.6, 9),
// header Search, the skeleton rows while connecting and the keyboard map (M7.19; 4, 6, 8.1),
// the Library tab (M7.14; 5.7), the tracks and "Why transcoding?" sheets, the Settings view and
// the error toasts (M7.15; 5.8-5.11), and the Web stream view (FT2.8).
// Views render from the store; later steps fill them in.

import { onUnauthorized, request, resumeSession, setCsrf, Unreachable } from "./api.js";
import { createBanners } from "./banners.js";
import {
  DISCOVERY_MS,
  SWITCH_MAX_MS,
  deviceStatus,
  errorView,
  nextAlerts,
  nextSwitching,
  playHeld,
  startSwitching,
} from "./derived.js";
import { createDevicePanel, renderDeviceCard } from "./devices.js";
import { applyWrite, el, icon, leaveSheetEntry } from "./dom.js";
import { shortcut } from "./keys.js";
import { createLibrary } from "./library.js";
import { createPlayer } from "./player.js";
import { createLists } from "./playlist.js";
import { createPower } from "./power.js";
import { createSettings } from "./settings.js";
import { S } from "./strings.js";
import { LINK, Store } from "./store.js";
import { createPlanSheet, createTracks } from "./tracks.js";
import { createWebStream } from "./webstream.js";
import { LinkClient, OFFLINE_GRACE_MS } from "./ws.js";

const $ = (id) => document.getElementById(id);
const ROUTE_KEY = "cp.route";
const THEME_KEY = "cp.theme";
const RETRY_BUTTON_AFTER_MS = 10_000;
const SKELETON_ROWS = 3;
const PIN_RE = /^[0-9]{4,12}$/;
const VIEWS = {
  "#/": "playlist",
  "#/queue": "queue",
  "#/library": "library",
  "#/web": "webstream",
  "#/devices": "devices",
  "#/settings": "settings",
};
const TITLES = { playlist: S.playlist, queue: S.queue, library: S.library, webstream: S.webStream, devices: S.devices, settings: S.settings };
const lg = matchMedia("(min-width: 1024px)");

export const store = new Store();
export const link = new LinkClient({
  store,
  url: `${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/api/ws`,
  checkSession: resumeSession,
  onSignedOut: (code) => showLogin(code),
  offlineGraceMs: OFFLINE_GRACE_MS,
});

let signedIn = false;

// ---- Theme (7.4): system by default, the override is per browser ----------------------------

function storedTheme() {
  try {
    const t = localStorage.getItem(THEME_KEY);
    return t === "light" || t === "dark" ? t : "system";
  } catch {
    return "system";
  }
}

export function setTheme(choice) {
  const root = document.documentElement;
  try {
    if (choice === "light" || choice === "dark") localStorage.setItem(THEME_KEY, choice);
    else localStorage.removeItem(THEME_KEY);
  } catch {
    // storage blocked: the choice lasts for this page only
  }
  if (choice === "light" || choice === "dark") root.dataset.theme = choice;
  else delete root.dataset.theme;
  for (const item of document.querySelectorAll("[data-theme-choice]")) {
    item.setAttribute("aria-checked", String(item.dataset.themeChoice === (root.dataset.theme ?? "system")));
  }
}

// ---- Router (4) --------------------------------------------------------------------------------

function wantedRoute() {
  return location.hash in VIEWS ? location.hash : "#/";
}

function render() {
  if (!signedIn) return;
  if (!(location.hash in VIEWS)) {
    location.replace("#/"); // fires hashchange -> render
    return;
  }
  const view = VIEWS[location.hash];
  for (const section of document.querySelectorAll(".view")) {
    section.hidden = section.dataset.view !== view;
  }
  for (const tab of document.querySelectorAll('[role="tab"]')) {
    const selected = tab.getAttribute("aria-controls") === `view-${view}`;
    tab.setAttribute("aria-selected", String(selected));
    const noTab = view === "settings" || view === "devices";
    tab.tabIndex = selected || (noTab && tab.id === "tab-playlist") ? 0 : -1;
  }
  for (const item of document.querySelectorAll(".sidebar__item")) {
    if (item.dataset.route === location.hash) item.setAttribute("aria-current", "page");
    else item.removeAttribute("aria-current");
  }
  renderView($(`view-${view}`), view);
  syncSqueeze();
  live(null);
}

/** The player sheet drops to Mini (not saved) while connecting (6) and while the Library
 * selection bar is up (M7.20.7; the sheet exists below md only, so md and lg do not see it). */
function syncSqueeze() {
  const libraryBar = VIEWS[location.hash] === "library" && library.barShown();
  player.squeeze(signedIn && (store.snapshot === null || libraryBar));
}

function renderView(section, view) {
  try {
    if (view === "library" && store.snapshot !== null) {
      if (section.firstChild !== library.node || section.childNodes.length !== 1) section.replaceChildren(library.node);
      library.show(); // lists the roots again and refreshes the open folder
      syncWrites(section);
      return;
    }
    if (view === "webstream" && store.snapshot !== null) {
      if (section.firstChild !== webStream.node || section.childNodes.length !== 1) section.replaceChildren(webStream.node);
      webStream.render();
      syncWrites(section);
      return;
    }
    if (view === "settings" && store.snapshot !== null) {
      if (section.firstChild !== settingsView.node || section.childNodes.length !== 1) section.replaceChildren(settingsView.node);
      settingsView.show();
      return;
    }
    const list = store.snapshot !== null ? lists.views[view] : undefined;
    if (list) {
      if (section.firstChild !== list.node || section.childNodes.length !== 1) section.replaceChildren(list.node);
      lists.render(view);
      return;
    }
    section.replaceChildren(...viewContent(view));
  } catch (err) {
    console.error("view failed", err);
    section.replaceChildren(failedCard());
  }
  syncWrites();
}

function viewContent(view) {
  const ids = { settings: "settings-title", devices: "devices-title" };
  const heading = el("h2", { id: ids[view] }, TITLES[view]);
  if (store.snapshot === null && (view === "playlist" || view === "queue")) return skeleton();
  if (store.snapshot === null) {
    return [heading, el("p", { class: "view__status text-secondary" }, el("span", { class: "spinner", "aria-hidden": "true" }), S.connecting)];
  }
  if (view === "devices") return [heading, viewPanel.node];
  return [heading, el("p", { class: "card view__placeholder text-secondary" }, S.laterVersion)];
}

/** Connecting (6): three placeholder rows (static under reduced motion), the state in words. */
function skeleton() {
  const rows = Array.from({ length: SKELETON_ROWS }, () =>
    el(
      "li",
      { class: "card card--row skeleton-row" },
      el("span", { class: "skeleton-row__chip" }),
      el("span", { class: "skeleton-row__title" }),
      el("span", { class: "skeleton-row__dur" }),
    ),
  );
  return [el("p", { class: "sr-only", role: "status" }, S.connecting), el("ul", { class: "row-list skeleton", "aria-hidden": "true" }, ...rows)];
}

function failedCard() {
  const button = el("button", { class: "btn", type: "button" }, S.reload);
  button.addEventListener("click", render);
  return el("div", { class: "card banner banner--danger" }, el("span", { class: "banner__text" }, S.panelFailed), button);
}

function onTabKey(ev) {
  const tabs = [...document.querySelectorAll('[role="tab"]')];
  const i = tabs.indexOf(ev.currentTarget);
  const next = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: tabs.length - 1 }[ev.key];
  if (next === undefined) return;
  ev.preventDefault();
  const tab = tabs[(next + tabs.length) % tabs.length];
  tab.focus();
  location.hash = tab.dataset.route;
}

// ---- Login (5.12) ------------------------------------------------------------------------------

let throttleTimer = null;

function showLogin(code) {
  if (signedIn || location.hash !== "#/login") {
    try {
      sessionStorage.setItem(ROUTE_KEY, wantedRoute());
    } catch {
      // no storage: return to #/
    }
  }
  const wasShell = !$("shell").hidden || $("login").hidden;
  signedIn = false;
  link.stop();
  store.setLink(LINK.SIGNED_OUT);
  closeMenu(false);
  power.reset();
  closeSearch(false);
  $("shell").hidden = true;
  $("login").hidden = false;
  // a later, vaguer 401 (the link's own session check) must not hide the expired notice
  if (code === "session_expired") $("login-notice").hidden = false;
  else if (wasShell) $("login-notice").hidden = true;
  if (location.hash !== "#/login") location.replace("#/login");
  for (const dialog of document.querySelectorAll("dialog[open]")) dialog.close();
  setLoginBusy(false);
  $("pin").focus();
}

function enterShell() {
  signedIn = true;
  clearThrottle();
  $("login").hidden = true;
  $("shell").hidden = false;
  $("pin").value = "";
  $("login-error").textContent = "";
  let route = "#/";
  try {
    route = sessionStorage.getItem(ROUTE_KEY) ?? "#/";
    sessionStorage.removeItem(ROUTE_KEY);
  } catch {
    // no storage
  }
  if (location.hash === "#/login" || !(location.hash in VIEWS)) location.replace(route in VIEWS ? route : "#/");
  alerts = { takeover: null, lost: null };
  switching = null;
  watchDiscovery();
  link.start();
  render();
}

function setLoginBusy(busy) {
  $("pin").readOnly = busy;
  $("sign-in-label").textContent = busy ? S.signingIn : S.signIn;
  document.querySelector(".login__spinner").hidden = !busy;
  updateSignInEnabled(busy);
}

function updateSignInEnabled(busy = false) {
  $("sign-in").disabled = busy || throttleTimer !== null || !PIN_RE.test($("pin").value);
}

function clearThrottle() {
  if (throttleTimer !== null) clearInterval(throttleTimer);
  throttleTimer = null;
}

function startThrottle(seconds) {
  clearThrottle();
  let left = Math.max(1, Math.ceil(seconds));
  const error = $("login-error");
  error.textContent = S.throttled(left);
  throttleTimer = setInterval(() => {
    left -= 1;
    if (left > 0) {
      error.textContent = S.throttled(left);
      return;
    }
    clearThrottle();
    error.textContent = "";
    updateSignInEnabled();
  }, 1000);
  updateSignInEnabled();
}

async function submitLogin(ev) {
  ev.preventDefault();
  const pin = $("pin").value;
  if (!PIN_RE.test(pin) || $("sign-in").disabled) return;
  const error = $("login-error");
  error.textContent = "";
  setLoginBusy(true);
  let answer;
  try {
    answer = await request("POST", "/api/login", { pin });
  } catch (err) {
    setLoginBusy(false);
    error.textContent = err instanceof Unreachable ? S.unreachable : S.generic;
    return;
  }
  const { status, data } = answer;
  if (status === 200 && typeof data?.csrf_token === "string") {
    setCsrf(data.csrf_token);
    enterShell();
    return;
  }
  setLoginBusy(false);
  const code = data?.error?.code;
  if (code === "pin_wrong") {
    $("pin").value = "";
    error.textContent = data.error.message ?? S.generic; // the core's pin_wrong sentence
    updateSignInEnabled();
    $("pin").focus();
  } else if (code === "login_throttled") {
    startThrottle(data.error.retry_after_s ?? 1);
  } else {
    error.textContent = data?.error?.message ?? S.generic;
  }
}

// Visible text Show/Hide, name "Show PIN"/"Hide PIN", no aria-pressed (5.12, designer D5).
function togglePinShown() {
  const button = $("pin-show");
  const shown = $("pin").type === "password";
  button.textContent = shown ? S.hide : S.show;
  button.setAttribute("aria-label", shown ? S.hidePin : S.showPin);
  $("pin").type = shown ? "text" : "password";
}

// ---- Overflow menu -----------------------------------------------------------------------------

function menuItems() {
  return [...$("more-menu").querySelectorAll(".menu__item")].filter((item) => item.checkVisibility() && !item.disabled); // .only-narrow / .only-wide
}

function openMenu() {
  power.closePopover(false);
  $("more-menu").hidden = false;
  $("more-btn").setAttribute("aria-expanded", "true");
  menuItems()[0]?.focus();
}

function closeMenu(returnFocus = true) {
  if ($("more-menu").hidden) return;
  $("more-menu").hidden = true;
  $("more-btn").setAttribute("aria-expanded", "false");
  if (returnFocus) $("more-btn").focus();
}

function onMenuKey(ev) {
  const items = menuItems();
  const i = items.indexOf(document.activeElement);
  const next = { ArrowDown: i + 1, ArrowUp: i - 1, Home: 0, End: items.length - 1 }[ev.key];
  if (ev.key === "Escape") {
    ev.preventDefault();
    closeMenu();
  } else if (ev.key === "Tab") {
    closeMenu(false);
  } else if (next !== undefined) {
    ev.preventDefault();
    items[(next + items.length) % items.length].focus();
  }
}

async function signOut() {
  closeMenu(false);
  link.stop(); // first: the server closes this session's sockets with 4401 on logout
  try {
    await request("POST", "/api/logout");
  } catch {
    // unreachable: the session ends with the listener anyway
  }
  setCsrf(null);
  showLogin("not_signed_in");
}

// ---- Search (4) and the keyboard map (8.1) ------------------------------------------------------

const searching = () => !$("search-row").hidden;

function openSearch() {
  if (!signedIn) return;
  closeMenu(false);
  power.closePopover(false);
  $("search-row").hidden = false;
  $("shell").toggleAttribute("data-search", true);
  $("search-btn").setAttribute("aria-expanded", "true");
  $("search").focus();
}

/** Esc or the x: the header comes back and every row shows again. */
function closeSearch(returnFocus = true) {
  if (!searching()) return;
  $("search").value = "";
  lists.setQuery("");
  $("search-row").hidden = true;
  $("shell").removeAttribute("data-search");
  $("search-btn").setAttribute("aria-expanded", "false");
  renderLists();
  if (returnFocus) ($("search-btn").checkVisibility() ? $("search-btn") : $("more-btn")).focus();
}

function renderLists() {
  const view = VIEWS[location.hash];
  if (signedIn && store.snapshot !== null && (view === "playlist" || view === "queue")) lists.render(view);
}

let keysTrigger = null; // focus returns here when the shortcuts sheet closes

function openKeys(trigger) {
  const sheet = $("keys-sheet");
  if (sheet.open) return;
  keysTrigger = trigger;
  sheet.showModal();
  history.pushState({ sheet: "keys" }, ""); // Back closes the sheet first (4)
  $("keys-sheet-title").focus();
}

/** Steps the seek or volume slider as its own arrow key would (its step, debounce and checks). */
function stepSlider(id, key, shiftKey) {
  $(id).dispatchEvent(new KeyboardEvent("keydown", { key, shiftKey, cancelable: true }));
}

function onShortcut(ev) {
  if (!signedIn || ev.defaultPrevented || ev.isComposing) return;
  // a modal layer (sheet, dialog, expanded player) or an open menu owns the keyboard
  // (the lg tracks panel is a non-modal dialog: the page and its keys stay usable)
  if (document.querySelector('dialog:modal, [aria-modal="true"]') || !$("more-menu").hidden || power.isOpen()) return;
  if (document.querySelector(".list-menu:not([hidden])")) return;
  const target = document.activeElement === document.body ? null : document.activeElement;
  const hit = shortcut(ev, target);
  if (hit === null) return;
  const click = (id) => $(id).click(); // the button's own disabled and offline checks apply
  const run = {
    playPause: () => click("p-play"),
    seek: () => stepSlider("seek", hit.by > 0 ? "ArrowRight" : "ArrowLeft", hit.big),
    volume: () => stepSlider("volume", hit.by > 0 ? "ArrowUp" : "ArrowDown", false),
    focusRow: () => lists.focusRow(target, hit.by),
    mute: () => click("p-mute"),
    next: () => click("p-next"),
    previous: () => click("p-prev"),
    stop: () => click("p-stop"),
    remove: () => lists.removeKey(target),
    search: openSearch,
    route: () => (location.hash = hit.route),
    devices: openDevices,
    help: () => openKeys(target),
    escape: () => {
      if (!searching()) return false;
      closeSearch();
    },
  }[hit.action];
  if (run && run() !== false) ev.preventDefault();
}

// ---- Link state (5.11, 6) ------------------------------------------------------------------------

let retryTimer = null;
let wasOffline = false;

function onLink(state) {
  $("shell").dataset.link = state;
  const offline = state === LINK.OFFLINE;
  $("link-banner").hidden = !offline;
  if (offline && retryTimer === null && $("retry-now").hidden) {
    retryTimer = setTimeout(() => {
      retryTimer = null;
      if (store.link === LINK.OFFLINE) $("retry-now").hidden = false;
    }, RETRY_BUTTON_AFTER_MS);
  }
  if (!offline) {
    clearTimeout(retryTimer);
    retryTimer = null;
    $("retry-now").hidden = true;
  }
  if (state === LINK.ONLINE && wasOffline) toast(S.backOnline, 2000);
  if (offline) wasOffline = true;
  else if (state !== LINK.CONNECTING) wasOffline = false;
  syncWrites();
}

/** Write controls (data-write) are aria-disabled, with the reason in their name, unless online. */
export function syncWrites(root = document) {
  const online = store.link === LINK.ONLINE;
  for (const control of root.querySelectorAll("[data-write]")) applyWrite(control, online);
}

export function toast(text, ms = 4000, role = "status") {
  const node = el("div", { class: "toast", role }, text);
  $("toasts").append(node);
  if (ms > 0) setTimeout(() => node.remove(), ms);
  return node;
}

/** An error toast (5.11): role alert, stays until dismissed; a newer one replaces it. */
export function errorToast(text) {
  document.querySelector(".toast--error")?.remove();
  const close = el("button", { class: "icon-btn icon-btn--ghost toast__close", type: "button", "aria-label": S.dismiss }, icon("x"));
  const node = el("div", { class: "toast toast--error", role: "alert" }, icon("triangle-alert", "icon toast__icon"), el("span", { class: "toast__text" }, text), close);
  close.addEventListener("click", () => node.remove());
  $("toasts").append(node);
  return node;
}

// ---- Player, devices, banners (M7.12) ----------------------------------------------------------

let alerts = { takeover: null, lost: null }; // takeover / device lost texts (desktop 5.0)
let switching = null; // the reload this tab asked for (derived.js startSwitching)
let discoveryUntil = 0;
const knownNames = new Map(); // uuid -> last name seen: an unreachable device keeps its name

/** Send one command over the link; false while offline (nothing is queued, 5.11). */
export function send(command, onReply) {
  if (!link.send(command, onReply)) return false;
  alerts = nextAlerts(alerts, { sent: command });
  const started = startSwitching(command, store.snapshot, Date.now());
  if (started !== null) {
    switching = started;
    setTimeout(() => {
      switching = nextSwitching(switching, store.snapshot, null, Date.now());
      live(null);
    }, SWITCH_MAX_MS + 10);
  }
  live(null);
  return true;
}

const online = () => store.link === LINK.ONLINE;
const held = () =>
  store.snapshot !== null && playHeld(store.snapshot, { takeover: alerts.takeover !== null, lost: alerts.lost !== null });
const planSheet = createPlanSheet({ store });
const player = createPlayer({
  root: $("player"),
  store,
  send,
  context: () => ({ takeover: alerts.takeover, lost: alerts.lost, switching }),
  openTracks: (at, trigger) => tracks.open(at, trigger),
});
const sheetPanel = createDevicePanel({ send });
const viewPanel = createDevicePanel({ send });
$("device-sheet-body").append(sheetPanel.node);
const banners = createBanners({ slot: $("banner-slot"), send, openDevices, syncWrites });
const lists = createLists({ store, send, online, held, toast, syncWrites, openPlan: (trigger) => planSheet.open(trigger) });
const library = createLibrary({ store, send, online, held, toast, syncWrites, lists, onBar: () => syncSqueeze() });
const tracks = createTracks({
  store,
  send,
  online,
  syncWrites,
  switching: () => switching,
  hasDevice: () => store.snapshot !== null && deviceStatus(store.snapshot) !== "none",
  pickSubtitle: lists.pickSubtitle,
});
const settingsView = createSettings({
  store,
  send,
  syncWrites,
  setTheme,
  signOut,
  openStyle: (trigger) => tracks.open("style", trigger),
});
const webStream = createWebStream({ store, send, online, held });
const power = createPower({ store, send, syncWrites, closeMore: closeMenu });
const QUIET = new Set(["position_changed", "volume_changed"]); // frames the lists do not show

function discovering() {
  const snap = store.snapshot;
  return snap === null || snap.devices.available.length === 0 || Date.now() < discoveryUntil;
}

/** The 10 s "Searching..." window (desktop 5.0), from now; re-render when it ends. */
function watchDiscovery() {
  discoveryUntil = Date.now() + DISCOVERY_MS;
  setTimeout(() => live(null), DISCOVERY_MS + 10);
}

function devicesShown() {
  return $("device-sheet").open || (signedIn && VIEWS[location.hash] === "devices");
}

function openDevices() {
  if (lg.matches) {
    location.hash = "#/devices";
    return;
  }
  if ($("device-sheet").open) return;
  watchDiscovery();
  $("device-sheet").showModal();
  history.pushState({ sheet: "devices" }, ""); // Back closes the sheet first (4)
  live(null);
}

function onSheetClosed() {
  leaveSheetEntry("devices");
  $("device-card").focus();
}

/** Render everything that follows the live state (not the routed views). */
function live(frame) {
  const snap = store.snapshot;
  if (snap === null || !signedIn) return;
  const online = store.link === LINK.ONLINE;
  player.update(frame);
  const uuid = snap.devices.selected;
  const disc = discovering();
  const card = renderDeviceCard($("device-card"), snap, disc, knownNames.get(uuid) ?? null, online, alerts.lost !== null);
  $("device-discovering").hidden = !disc;
  const warn = ["none", "unreachable", "reconnecting"].includes(card.status);
  $("sidebar-device-dot").hidden = !warn;
  $("sidebar-device-note").hidden = !warn;
  if ($("device-sheet").open) {
    sheetPanel.render(snap, disc, online, alerts.lost !== null);
    syncWrites($("device-sheet"));
  }
  if (VIEWS[location.hash] === "devices") {
    viewPanel.render(snap, disc, online, alerts.lost !== null);
    syncWrites(viewPanel.node);
  }
  const count = snap.queue?.entries?.length ?? 0;
  $("tab-queue-count").textContent = count > 0 ? String(count) : "";
  const view = VIEWS[location.hash];
  if (view === "playlist" || view === "queue") {
    if (!QUIET.has(frame?.type)) lists.render(view);
    else if (frame?.type === "position_changed") lists.tickProgress(view); // M7.22.4
  }
  if (!QUIET.has(frame?.type)) {
    if (view === "settings") settingsView.render();
    if (view === "webstream") {
      webStream.render();
      syncWrites(webStream.node);
    }
    tracks.render();
    planSheet.render();
  }
  $("why-item").hidden = snap.plan == null;
  const reconnecting = deviceStatus(snap) === "reconnecting" ? card.name : null;
  banners.render({ alerts, reconnectingTo: reconnecting });
  power.render();
}

function onFrame(frame) {
  const snap = store.snapshot;
  if (snap === null) return;
  for (const d of snap.devices.available) knownNames.set(d.uuid, d.name);
  alerts = nextAlerts(alerts, { frame, snap });
  switching = nextSwitching(switching, snap, frame, Date.now());
  library.noteFrame(frame);
  if (frame.type === "error") {
    lists.noteError(frame);
    showError(frame);
  }
  live(frame);
}

function showError(frame) {
  if (frame.code === "cast_taken_over" || frame.code === "cast_device_lost") return; // banners via alerts
  const view = errorView(frame);
  if (frame.code === "manual_host_invalid" && devicesShown()) {
    ($("device-sheet").open ? sheetPanel : viewPanel).showFieldError(view.text);
  } else if (view.kind === "toast") errorToast(view.text);
  else if (view.kind === "note") toast(view.text, 4000);
  else banners.showError(view, store.snapshot.devices.selected);
}

// ---- Wiring ------------------------------------------------------------------------------------

function wire() {
  setTheme(storedTheme());
  $("login-form").addEventListener("submit", submitLogin);
  $("pin").addEventListener("input", () => updateSignInEnabled($("pin").readOnly));
  $("pin-show").addEventListener("click", togglePinShown);
  $("more-btn").addEventListener("click", () => ($("more-menu").hidden ? openMenu() : closeMenu()));
  $("more-menu").addEventListener("keydown", onMenuKey);
  document.addEventListener("pointerdown", (ev) => {
    if (!$("more-menu").hidden && !ev.target.closest("#more-menu, #more-btn")) closeMenu(false);
  });
  for (const item of document.querySelectorAll("[data-theme-choice]")) {
    item.addEventListener("click", () => setTheme(item.dataset.themeChoice));
  }
  for (const item of document.querySelectorAll("[data-go]")) {
    item.addEventListener("click", () => {
      closeMenu(false);
      location.hash = item.dataset.go;
    });
  }
  $("sign-out").addEventListener("click", signOut);
  $("why-item").addEventListener("click", () => {
    closeMenu(false);
    planSheet.open($("more-btn"));
  });
  $("search-btn").addEventListener("click", openSearch);
  $("search-item").addEventListener("click", openSearch);
  $("search-close").addEventListener("click", () => closeSearch());
  $("search").addEventListener("input", () => {
    lists.setQuery($("search").value);
    renderLists();
  });
  $("search").addEventListener("keydown", (ev) => {
    if (ev.isComposing || ev.key !== "Escape") return; // Esc in IME cancels the composition only
    ev.preventDefault(); // not the native clear: Esc closes the search (4)
    closeSearch();
  });
  $("keys-btn").addEventListener("click", () => {
    closeMenu(false);
    openKeys($("more-btn"));
  });
  $("keys-sheet-close").addEventListener("click", () => $("keys-sheet").close());
  $("keys-sheet").addEventListener("click", (ev) => {
    if (ev.target === $("keys-sheet")) $("keys-sheet").close(); // the backdrop
  });
  $("keys-sheet").addEventListener("close", () => {
    leaveSheetEntry("keys");
    if (keysTrigger?.isConnected) keysTrigger.focus();
    keysTrigger = null;
  });
  document.addEventListener("keydown", onShortcut);
  for (const tab of document.querySelectorAll('[role="tab"]')) {
    tab.addEventListener("click", () => (location.hash = tab.dataset.route));
    tab.addEventListener("keydown", onTabKey);
  }
  $("retry-now").addEventListener("click", () => link.retryNow());
  window.addEventListener("online", () => link.wake());
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden") link.pause();
    else link.wake();
  });
  window.addEventListener("pageshow", (ev) => {
    if (ev.persisted) link.wake();
  });
  window.addEventListener("hashchange", () => {
    if (signedIn) render();
    else if (location.hash !== "#/login") showLogin();
  });
  onUnauthorized((code) => showLogin(code));
  $("device-card").addEventListener("click", openDevices);
  $("device-sheet-close").addEventListener("click", () => $("device-sheet").close());
  $("device-sheet").addEventListener("click", (ev) => {
    if (ev.target === $("device-sheet")) $("device-sheet").close(); // the backdrop
  });
  $("device-sheet").addEventListener("close", onSheetClosed);
  window.addEventListener("popstate", () => {
    if ($("device-sheet").open) $("device-sheet").close();
    if ($("keys-sheet").open) $("keys-sheet").close();
  });
  $("p-queue").addEventListener("click", () => (location.hash = "#/queue"));
  lg.addEventListener("change", () => {
    if (lg.matches && $("device-sheet").open) {
      $("device-sheet").close();
      location.hash = "#/devices";
    }
  });
  store.subscribe((change) => {
    if (change.kind === "link") {
      onLink(change.link);
      live(null);
    } else {
      if (change.frame.type === "snapshot") render();
      onFrame(change.frame);
    }
  });
}

async function boot() {
  wire();
  let session;
  try {
    session = await resumeSession();
  } catch {
    showLogin();
    $("login-error").textContent = S.unreachable;
    return;
  }
  if (session === "ok") enterShell();
  else showLogin();
}

boot();
