// The state stream client (api.md 8, web-ui.md 5.0 link states): one socket to /api/ws,
// reconnect with backoff 0.5 s doubling to 8 s plus jitter, a fresh snapshot on every connect,
// and a `resync` request when a frame's seq shows a gap. Every collaborator is injectable so
// the class runs against a fake socket in the tests.

import { LINK } from "./store.js";

export const PROTOCOL_VERSION = 1;
export const CLOSE_SESSION_ENDED = 4401;
export const BACKOFF_FIRST_S = 0.5;
export const BACKOFF_MAX_S = 8;

/** Delay before reconnect number `attempt` (0-based): 0.5 * 2^n capped at 8, times 0.75..1.25. */
export function backoffDelay(attempt, random = Math.random) {
  const base = Math.min(BACKOFF_FIRST_S * 2 ** attempt, BACKOFF_MAX_S);
  return base * (0.75 + 0.5 * random());
}

export class LinkClient {
  /**
   * store: Store; url: ws URL; checkSession(): Promise<"ok"|"signed-out">, throws when the
   * server cannot be reached (checked before each connect, so a 401 is told from a network
   * failure, which a refused upgrade cannot show); onSignedOut(code); onProtocolMismatch().
   */
  constructor({
    store,
    url,
    checkSession,
    onSignedOut = () => {},
    onProtocolMismatch = () => location.reload(),
    WebSocketImpl = WebSocket,
    setTimer = (fn, ms) => setTimeout(fn, ms),
    clearTimer = (id) => clearTimeout(id),
    random = Math.random,
  }) {
    Object.assign(this, { store, url, checkSession, onSignedOut, onProtocolMismatch });
    this._WebSocket = WebSocketImpl;
    this._setTimer = setTimer;
    this._clearTimer = clearTimer;
    this._random = random;
    this._socket = null;
    this._timer = null;
    this._attempt = 0;
    this._expectedSeq = null;
    this._running = false;
    this._generation = 0; // a connect started before stop()/retryNow() must not act
    this._reqCount = 0;
    this._pending = new Map(); // req -> onReply(reply) of this connection
  }

  start() {
    if (this._running) return;
    this._running = true;
    this._attempt = 0;
    this.store.setLink(LINK.CONNECTING);
    this._connect();
  }

  stop() {
    this._running = false;
    this._generation += 1;
    this._cancelTimer();
    this._drop();
  }

  /** Reconnect now (Retry now, the browser's `online` event); no-op while connected. */
  retryNow() {
    if (!this._running || this._socket !== null) return;
    this._cancelTimer();
    this._attempt = 0;
    this._connect();
  }

  /**
   * Send one command frame; false (nothing queued for later) unless the link is online.
   * onReply(reply) gets the server's `reply` frame for it (dropped when the socket closes first).
   */
  send(command, onReply) {
    if (this.store.link !== LINK.ONLINE || this._socket === null) return false;
    this._reqCount += 1;
    const req = `c${this._reqCount}`;
    if (onReply) this._pending.set(req, onReply);
    this._socket.send(JSON.stringify({ ...command, v: PROTOCOL_VERSION, req }));
    return true;
  }

  async _connect() {
    const generation = ++this._generation;
    let session;
    try {
      session = await this.checkSession();
    } catch {
      if (generation === this._generation) this._failed();
      return;
    }
    if (generation !== this._generation || !this._running) return;
    if (session === "signed-out") {
      this._signedOut("not_signed_in");
      return;
    }
    const socket = new this._WebSocket(this.url);
    this._socket = socket;
    this._expectedSeq = null;
    this._pending.clear();
    socket.onmessage = (ev) => {
      if (socket === this._socket) this._onFrame(ev.data);
    };
    socket.onclose = (ev) => {
      if (socket !== this._socket) return;
      this._socket = null;
      if (ev.code === CLOSE_SESSION_ENDED) this._signedOut("session_expired");
      else this._failed();
    };
  }

  _onFrame(text) {
    let frame;
    try {
      frame = JSON.parse(text);
    } catch {
      return;
    }
    if (frame === null || typeof frame !== "object") return;
    if (frame.v !== PROTOCOL_VERSION || frame.error?.code === "protocol_version") {
      this.stop();
      this.onProtocolMismatch();
      return;
    }
    if (typeof frame.seq === "number") {
      if (frame.type !== "snapshot" && this._expectedSeq !== null && frame.seq !== this._expectedSeq) {
        this._socket?.send(JSON.stringify({ v: PROTOCOL_VERSION, type: "resync" }));
      }
      this._expectedSeq = frame.seq + 1;
    }
    if (frame.type === "reply") {
      // command answers: results come as events; only a caller that asked gets its reply
      const onReply = this._pending.get(frame.req);
      this._pending.delete(frame.req);
      onReply?.(frame);
      return;
    }
    this.store.applyFrame(frame);
    if (frame.type === "snapshot") {
      this._attempt = 0;
      this.store.setLink(LINK.ONLINE);
    }
  }

  _failed() {
    if (!this._running) return;
    this.store.setLink(LINK.OFFLINE);
    const delay = backoffDelay(this._attempt, this._random);
    this._attempt += 1;
    this._cancelTimer();
    this._timer = this._setTimer(() => {
      this._timer = null;
      this._connect();
    }, delay * 1000);
  }

  _signedOut(code) {
    this.stop();
    this.store.setLink(LINK.SIGNED_OUT);
    this.onSignedOut(code);
  }

  _cancelTimer() {
    if (this._timer !== null) this._clearTimer(this._timer);
    this._timer = null;
  }

  _drop() {
    const socket = this._socket;
    this._socket = null;
    this._pending.clear();
    if (socket !== null) socket.close(1000);
  }
}
