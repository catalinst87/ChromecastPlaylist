// The drop-down panel (design FT2.2 sections 3.2-3.4, 3.6). It renders the service worker's state
// and sends it the user's commands over one port; it keeps no state of its own.
//
// States in this build (highest first): Off (A4), App not running (S4), Confirm in the app (S2),
// Connect (S1), Connecting, Ready (S3). The stream states (E1-E3, A1-A3) come with later steps.

const port = chrome.runtime.connect({ name: "panel" });
const $ = (id) => document.getElementById(id);
const RETRY_MS = 5000; // while the panel is open and the app does not answer (design S4)
let current = null;
let confirming = false; // the Disconnect confirmation replaces the card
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
    else el.setAttribute(key, value);
  }
  el.append(...children.filter((c) => c !== null && c !== undefined));
  return el;
}

function button(label, onclick, { primary = false, id } = {}) {
  const attrs = { class: `btn btn--block${primary ? " btn--primary" : ""}`, type: "button", onclick };
  if (id) attrs.id = id;
  return h("button", attrs, label);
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

function errorLine(state) {
  return state.error ? h("p", { class: "hero__error", role: "alert" }, state.error.message) : null;
}

function spaced(code) {
  return `${code.slice(0, 3)} ${code.slice(3)}`;
}

// The one card for the state, its header status (dot class, word) and the button to focus.
function view(state) {
  if (!state.enabled) {
    return {
      dot: "dot--hollow",
      word: "Off",
      card: centred(
        tile("power", "tile--muted"),
        "Send to app is off",
        "No buttons on videos, and the app can't load the next episode.",
        button("Turn on", () => send({ cmd: "enabled", value: true }), { primary: true, id: "primary" }),
      ),
    };
  }
  if (state.app === "unknown") return { dot: "dot--hollow", word: "", card: null };
  if (state.app === "down") {
    return {
      dot: "dot--warn",
      word: "App not running",
      card: centred(
        tile("wifi-off", "tile--muted"),
        "Start ChromecastPlaylist",
        "The app must be running on this computer. This panel connects as soon as it starts.",
        button("Try again", () => send({ cmd: "retry" }), { id: "primary" }),
      ),
    };
  }
  if (state.pairing) {
    const code = state.pairing.code;
    return {
      dot: "dot--warn",
      word: "Waiting for the app",
      card: centred(
        h("span", { class: "spinner", "aria-hidden": "true" }),
        "Allow this browser in the app",
        `ChromecastPlaylist asks you to allow ${state.browser}. Check that it shows this code:`,
        h("p", { class: "code", id: "code", "aria-label": `Code ${code.split("").join(" ")}` }, spaced(code)),
        button("Cancel", () => send({ cmd: "cancel" }), { id: "primary" }),
      ),
    };
  }
  if (!state.paired) {
    return {
      dot: "dot--hollow",
      word: "Not connected",
      card: centred(
        tile("cast"),
        "Connect to ChromecastPlaylist",
        "Send videos you play in this browser to your TV, through the app on this computer.",
        button("Connect", () => send({ cmd: "connect" }), { primary: true, id: "primary" }),
        errorLine(state),
        h("p", { class: "hero__alt" }, "Nothing leaves this computer."),
      ),
    };
  }
  if (!state.online && state.error) {
    return {
      dot: "dot--warn",
      word: "Not connected",
      card: centred(
        tile("triangle-alert", "tile--muted"),
        "Can't connect to the app",
        "",
        errorLine(state),
        button("Try again", () => send({ cmd: "retry" }), { id: "primary" }),
      ),
    };
  }
  if (!state.online) {
    return {
      dot: "dot--warn",
      word: "Connecting...",
      card: centred(h("span", { class: "spinner", "aria-hidden": "true" }), "Connecting to the app", ""),
    };
  }
  return {
    dot: "dot--ok",
    word: "Connected",
    card: h(
      "div",
      { class: "hero" },
      h(
        "div",
        { class: "hero__top" },
        h("span", { class: "tile tile--ok" }, svgIcon("check")),
        h(
          "div",
          {},
          h("p", { class: "hero__title" }, "Ready"),
          h("p", { class: "hero__text" }, "Play a video on any site, then press Send to app on the video."),
        ),
      ),
    ),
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

function render(state) {
  const changed = !current || JSON.stringify(current) !== JSON.stringify(state);
  current = state;
  if (!state.paired) confirming = false;
  const { dot, word, card } = view(state);
  $("status-dot").className = `dot ${dot}`;
  $("status-text").textContent = word;
  $("enabled").checked = state.enabled;
  $("more").hidden = !state.paired;
  if (!state.paired) closeMenu(false);
  const body = $("body");
  const focusWasInBody = body.contains(document.activeElement);
  if (changed || confirming) body.replaceChildren(...[confirming ? confirmCard() : card].filter(Boolean));
  if ((autoFocus && state.app !== "unknown") || focusWasInBody) {
    ($("primary") ?? $("enabled")).focus();
    autoFocus = false;
  }
  clearInterval(retry);
  retry = state.app === "down" ? setInterval(() => send({ cmd: "retry" }), RETRY_MS) : null;
}

function send(msg) {
  port.postMessage(msg);
}

function setConfirming(on) {
  confirming = on;
  render(current);
  if (!on) $("more").focus();
}

function disconnect() {
  confirming = false;
  send({ cmd: "disconnect" });
}

function openMenu() {
  $("menu").hidden = false;
  $("more").setAttribute("aria-expanded", "true");
  $("menu-disconnect").focus();
}

function closeMenu(refocus = true) {
  if ($("menu").hidden) return;
  $("menu").hidden = true;
  $("more").setAttribute("aria-expanded", "false");
  if (refocus) $("more").focus();
}

$("enabled").addEventListener("change", (event) => send({ cmd: "enabled", value: event.target.checked }));
$("more").addEventListener("click", () => ($("menu").hidden ? openMenu() : closeMenu()));
$("menu-disconnect").addEventListener("click", () => {
  closeMenu(false);
  setConfirming(true);
  $("primary")?.focus();
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && !$("menu").hidden) {
    event.preventDefault();
    closeMenu();
  }
});
document.addEventListener("click", (event) => {
  if (!$("menu").hidden && !$("menu").contains(event.target) && !$("more").contains(event.target)) closeMenu(false);
});
port.onMessage.addListener((msg) => {
  if (msg?.type === "state") render(msg.state);
});
