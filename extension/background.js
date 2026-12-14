// ChromecastPlaylist extension service worker: the one connection to the app's loopback listener
// (core/extension_listener.py), pairing, and the state the panel shows. No remote code, no build.
//
// Protocol (JSON text frames, each {"v": 1, "type": ...}):
//   hello {token, enabled}  -> welcome {browser} | error {code, message}  (token "": just probing)
//   pair_request {browser}  -> pair_code {code, expires_s} -> pair_result {token} | error
//   pair_cancel, state {enabled}, ping -> pong, unpair
// The token is a secret: kept in chrome.storage.local, never logged.

import { APP_PORT } from "./config.js";

const URL_WS = `ws://127.0.0.1:${APP_PORT}/ws`;
const PROTOCOL = 1;
const KEEPALIVE_MS = 20000; // a message at least every 30 s keeps this worker alive (Chrome 116+)
const RECONNECT_ALARM = "reconnect";

// What the panel renders. app: "unknown" | "down" | "up".
const state = { app: "unknown", paired: false, online: false, enabled: true, pairing: null, error: null, browser: "" };
const panels = new Set(); // open panel ports
let socket = null; // the paired connection
let pairSocket = null; // a pairing request's connection
let keepalive = null;
let cancelled = false;
let iconOff = null;

function publish() {
  for (const port of panels) port.postMessage({ type: "state", state });
}

function setState(changes) {
  Object.assign(state, changes);
  publish();
  if ("enabled" in changes) void paintIcon();
}

function send(ws, type, fields = {}) {
  if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ v: PROTOCOL, type, ...fields }));
}

function browserName() {
  const brands = (self.navigator.userAgentData?.brands || []).map((b) => b.brand).join(" ");
  if (/Brave/.test(brands) || self.navigator.brave) return "Brave";
  if (/Edge/.test(brands)) return "Edge";
  if (/Google Chrome/.test(brands)) return "Chrome";
  return "Chromium";
}

function open(onMessage, onClose) {
  const ws = new WebSocket(URL_WS);
  let opened = false;
  ws.onopen = () => {
    opened = true;
    setState({ app: "up" });
  };
  ws.onmessage = (event) => {
    let msg;
    try {
      msg = JSON.parse(event.data);
    } catch {
      return;
    }
    onMessage(ws, msg);
  };
  ws.onclose = () => onClose(opened);
  return { ws, sendWhenOpen: (type, fields) => ws.addEventListener("open", () => send(ws, type, fields)) };
}

function startKeepalive(ws) {
  stopKeepalive();
  keepalive = setInterval(() => send(ws, "ping"), KEEPALIVE_MS);
}

function stopKeepalive() {
  if (keepalive !== null) clearInterval(keepalive);
  keepalive = null;
}

async function stored() {
  const { token = "", enabled = true } = await chrome.storage.local.get(["token", "enabled"]);
  return { token, enabled };
}

// Connect with the stored token, or probe whether the app runs when there is none.
async function connect() {
  if (socket || pairSocket) return;
  const { token, enabled } = await stored();
  if (socket || pairSocket) return;
  setState({ paired: Boolean(token), enabled });
  const opened = open(
    onSession,
    (wasOpen) => {
      if (socket?.ws !== opened.ws) return; // replaced or detached meanwhile
      lost(wasOpen);
    },
  );
  socket = opened;
  opened.sendWhenOpen("hello", { token, enabled });
}

// Frames on the paired connection (also the one a pairing turned into).
function onSession(ws, msg) {
  if (msg.type === "welcome") {
    setState({ online: true, error: null });
    startKeepalive(ws);
  } else if (msg.type === "error") {
    if (msg.code === "webstream_not_connected") {
      // revoked or replaced in the app (or a probe without a token): connect again from S1
      void chrome.storage.local.remove("token");
      setState({ paired: false, online: false, error: state.paired ? errorOf(msg) : null });
    } else {
      setState({ error: errorOf(msg) });
    }
  }
}

// The paired (or probing) connection closed. A paired one tries once more at once: the app may
// have restarted; if nothing answers, the panel shows "App not running" and the alarm retries.
function lost(wasOpen) {
  socket = null;
  stopKeepalive();
  const wasOnline = state.online;
  setState({ online: false, app: wasOpen ? state.app : "down" });
  if (wasOnline && state.paired) setTimeout(() => void connect(), 500);
}

function errorOf(msg) {
  return { code: String(msg.code), message: String(msg.message || "") };
}

function pair() {
  if (pairSocket) return;
  cancelled = false;
  setState({ error: null });
  const opened = open(
    (ws, msg) => {
      if (socket?.ws === ws) {
        onSession(ws, msg);
      } else if (msg.type === "pair_code") {
        setState({ pairing: { code: String(msg.code), expiresAt: Date.now() + msg.expires_s * 1000 } });
      } else if (msg.type === "pair_result") {
        void chrome.storage.local.set({ token: String(msg.token) });
        detach()?.close();
        socket = opened; // this connection is the paired one now
        pairSocket = null;
        setState({ paired: true, online: true, pairing: null, error: null });
        send(ws, "state", { enabled: state.enabled });
        startKeepalive(ws);
      } else if (msg.type === "error") {
        setState({ pairing: null, error: cancelled ? null : errorOf(msg) });
      }
    },
    (wasOpen) => {
      if (pairSocket?.ws === opened.ws) {
        pairSocket = null;
        stopKeepalive();
        setState({ pairing: null, app: wasOpen ? state.app : "down" });
      } else if (socket?.ws === opened.ws) {
        lost(true);
      }
    },
  );
  pairSocket = opened;
  opened.sendWhenOpen("pair_request", { browser: browserName() });
  startKeepalive(opened.ws);
}

function cancelPairing() {
  cancelled = true;
  if (pairSocket) send(pairSocket.ws, "pair_cancel");
  setState({ pairing: null });
}

// Forget the current connection without reacting to its last frames (its close, its error).
function detach() {
  const ws = socket?.ws;
  socket = null;
  if (ws) ws.onmessage = null;
  return ws;
}

async function disconnect() {
  send(detach(), "unpair");
  stopKeepalive();
  await chrome.storage.local.remove("token");
  setState({ paired: false, online: false, error: null });
}

async function setEnabled(enabled) {
  await chrome.storage.local.set({ enabled });
  if (socket) send(socket.ws, "state", { enabled });
  setState({ enabled });
}

// Greyscale toolbar icon while off (design 3.1).
async function paintIcon() {
  if (state.enabled) {
    await chrome.action.setIcon({ path: { 16: "icons/app-16.png", 32: "icons/app-32.png" } });
    return;
  }
  if (iconOff === null) {
    iconOff = {};
    for (const size of [16, 32]) {
      const blob = await (await fetch(chrome.runtime.getURL(`icons/app-${size}.png`))).blob();
      const canvas = new OffscreenCanvas(size, size);
      const ctx = canvas.getContext("2d");
      ctx.drawImage(await createImageBitmap(blob), 0, 0, size, size);
      const image = ctx.getImageData(0, 0, size, size);
      const px = image.data;
      for (let i = 0; i < px.length; i += 4) {
        const grey = Math.round(0.299 * px[i] + 0.587 * px[i + 1] + 0.114 * px[i + 2]);
        px[i] = px[i + 1] = px[i + 2] = grey;
      }
      iconOff[size] = image;
    }
  }
  await chrome.action.setIcon({ imageData: iconOff });
}

chrome.runtime.onConnect.addListener((port) => {
  if (port.name !== "panel" || port.sender?.id !== chrome.runtime.id) return;
  panels.add(port);
  port.postMessage({ type: "state", state });
  port.onDisconnect.addListener(() => panels.delete(port));
  port.onMessage.addListener((msg) => {
    switch (msg?.cmd) {
      case "retry":
        if (!state.online) void connect();
        break;
      case "connect":
        pair();
        break;
      case "cancel":
        cancelPairing();
        break;
      case "disconnect":
        void disconnect().then(() => connect());
        break;
      case "enabled":
        void setEnabled(Boolean(msg.value));
        break;
    }
  });
  void connect();
});

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === RECONNECT_ALARM && !state.online) void connect();
});

state.browser = browserName();
chrome.alarms.create(RECONNECT_ALARM, { periodInMinutes: 0.5 });
void stored().then(({ enabled }) => {
  state.enabled = enabled;
  return paintIcon();
});
void connect();
