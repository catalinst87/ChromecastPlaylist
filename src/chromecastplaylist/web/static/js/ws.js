// The state stream client (api.md 8, web-ui.md 5.0 link states): one socket to /api/ws,
// reconnect with backoff 0.5 s doubling to 8 s plus jitter, a fresh snapshot on every connect,
// and a `resync` request when a frame's seq shows a gap. Every collaborator is injectable so
// the class runs against a fake socket in the tests.

import { LINK } from "./store.js";

export const PROTOCOL_VERSION = 1;
export const CLOSE_SESSION_ENDED = 4401;
export const BACKOFF_FIRST_S = 0.5;
export const BACKOFF_MAX_S = 8;
export const OFFLINE_GRACE_MS = 1200;
export const PROBE_TIMEOUT_MS = 2500;

/** Delay before reconnect number `attempt` (0-based): 0.5 * 2^n capped at 8, times 0.75..1.25. */
export function backoffDelay(attempt, random = Math.random) {
  const base = Math.min(BACKOFF_FIRST_S * 2 ** attempt, BACKOFF_MAX_S);
  return base * (0.75 + 0.5 * random());
}

export class LinkClient {
  /**
   * store: Store; url: ws URL; checkSession(signal): Promise<"ok"|"signed-out">, throws when the
   * server cannot be reached (checked before each connect, so a 401 is told from a network
   * failure, which a refused upgrade cannot show); onSignedOut(code); onProtocolMismatch();
   * isHidden(): bool; offlineGraceMs: delay before showing LINK.OFFLINE after leaving ONLINE;
   * probeTimeoutMs: reply deadline for wake liveness `resync` probes.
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
    isHidden = () => typeof document !== "undefined" && document.visibilityState === "hidden",
    offlineGraceMs = 0,
    probeTimeoutMs = PROBE_TIMEOUT_MS,
  }) {
    Object.assign(this, { store, url, checkSession, onSignedOut, onProtocolMismatch });
    this._WebSocket = WebSocketImpl;
    this._setTimer = setTimer;
    this._clearTimer = clearTimer;
    this._random = random;
    this._isHidden = isHidden;
    this._offlineGraceMs = offlineGraceMs;
    this._probeTimeoutMs = probeTimeoutMs;
    this._socket = null;
    this._gotSnapshot = false;
    this._timer = null;
    this._graceTimer = null;
    this._probeTimer = null;
    this._probeReq = null;
    this._sessionAbort = null;
    this._paused = false;
    this._attempt = 0;
    this._expectedSeq = null;
    this._running = false;
    this._generation = 0; // a connect started before stop()/retryNow()/wake() must not act
    this._reqCount = 0;
    this._pending = new Map(); // req -> onReply(reply) of this connection
  }

  start() {
    if (this._running) return;
    this._running = true;
    this._paused = false;
    this._attempt = 0;
    this.store.setLink(LINK.CONNECTING);
    if (this._isHidden()) {
      this._paused = true;
      return;
    }
    this._connect();
  }

  stop() {
    this._running = false;
    this._paused = false;
    this._generation += 1;
    this._cancelTimer();
    this._cancelGrace();
    this._cancelProbe();
    this._abortSession();
    this._drop();
  }

  /** True when the link is online and the current socket is open and resynced. */
  isConnected() {
    return this.store.link === LINK.ONLINE && this._socketOpen();
  }

  /** Pause background reconnect/grace/probe timers while the document is hidden. */
  pause() {
    if (!this._running) return;
    if (this._timer !== null) {
      this._cancelTimer();
      this._paused = true;
    }
    this._cancelGrace();
    this._cancelProbe();
    if (!this._socketOpen()) this._paused = true;
  }

  /**
   * Handle visibility return or pageshow: if disconnected or still connecting, tear down any stale
   * attempt and reconnect immediately (0 ms delay, attempt reset); if a socket still appears open,
   * verify liveness with a `resync` probe and recover immediately on send error or timeout.
   */
  wake() {
    if (!this._running || this._isHidden()) return;
    if (this._socketOpen()) {
      this._probeLiveness();
      return;
    }
    this._paused = false;
    this._cancelTimer();
    this._cancelProbe();
    this._abortSession();
    this._drop();
    this._attempt = 0;
    this._enterOfflineOrGrace();
    this._connect();
  }

  /** Reconnect now (Retry now button); no-op while connected or hidden. */
  retryNow() {
    if (!this._running || this._socketOpen() || this._isHidden()) return;
    this._paused = false;
    this._cancelTimer();
    this._cancelProbe();
    this._abortSession();
    this._drop();
    this._attempt = 0;
    this._connect();
  }

  /**
   * Send one command frame; false (nothing queued for later) unless a live socket is open.
   * onReply(reply) gets the server's `reply` frame for it (dropped when the socket closes first).
   */
  send(command, onReply) {
    if (!this.isConnected()) return false;
    this._reqCount += 1;
    const req = `c${this._reqCount}`;
    if (onReply) this._pending.set(req, onReply);
    try {
      this._socket.send(JSON.stringify({ ...command, v: PROTOCOL_VERSION, req }));
    } catch {
      this._pending.delete(req);
      this._recoverDeadSocket();
      return false;
    }
    return true;
  }

  async _connect() {
    const generation = ++this._generation;
    this._abortSession();
    const abort = typeof AbortController !== "undefined" ? new AbortController() : null;
    this._sessionAbort = abort;
    let session;
    try {
      session = await this.checkSession(abort?.signal);
    } catch {
      if (generation === this._generation) {
        this._sessionAbort = null;
        this._failed();
      }
      return;
    }
    if (generation !== this._generation || !this._running) return;
    this._sessionAbort = null;
    if (session === "signed-out") {
      this._signedOut("not_signed_in");
      return;
    }
    if (this._isHidden()) {
      this._paused = true;
      return;
    }
    const socket = new this._WebSocket(this.url);
    this._socket = socket;
    this._gotSnapshot = false;
    this._expectedSeq = null;
    this._pending.clear();
    socket.onmessage = (ev) => {
      if (socket === this._socket) this._onFrame(ev.data);
    };
    socket.onclose = (ev) => {
      if (socket !== this._socket) return;
      const wasProbing = this._probeTimer !== null;
      this._socket = null;
      this._gotSnapshot = false;
      this._pending.clear();
      this._cancelProbe();
      if (ev.code === CLOSE_SESSION_ENDED) this._signedOut("session_expired");
      else if (wasProbing && !this._isHidden()) this._recoverDeadSocket();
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
        try {
          this._socket?.send(JSON.stringify({ v: PROTOCOL_VERSION, type: "resync" }));
        } catch {
          // onclose or the next wake handles a broken transport
        }
      }
      this._expectedSeq = frame.seq + 1;
    }
    if (frame.type === "reply") {
      if (this._probeReq !== null && frame.req === this._probeReq) this._cancelProbe();
      // command answers: results come as events; only a caller that asked gets its reply
      const onReply = this._pending.get(frame.req);
      this._pending.delete(frame.req);
      onReply?.(frame);
      return;
    }
    this.store.applyFrame(frame);
    if (frame.type === "snapshot") {
      this._gotSnapshot = true;
      this._attempt = 0;
      this._paused = false;
      this._cancelGrace();
      this._cancelProbe();
      this.store.setLink(LINK.ONLINE);
    }
  }

  _failed() {
    if (!this._running) return;
    this._cancelProbe();
    if (this._isHidden()) {
      this._cancelTimer();
      this._cancelGrace();
      this._paused = true;
      if (this._offlineGraceMs === 0) this.store.setLink(LINK.OFFLINE);
      return;
    }
    this._enterOfflineOrGrace(true);
    const delay = backoffDelay(this._attempt, this._random);
    this._attempt += 1;
    this._cancelTimer();
    this._timer = this._setTimer(() => {
      this._timer = null;
      this._connect();
    }, delay * 1000);
  }

  _enterOfflineOrGrace(fromFailure = false) {
    if (this.store.link === LINK.OFFLINE || this.store.link === LINK.SIGNED_OUT) return;
    if (this.store.link === LINK.CONNECTING) {
      if (fromFailure) this.store.setLink(LINK.OFFLINE);
      return;
    }
    if (this._offlineGraceMs > 0) {
      if (this._graceTimer === null) {
        this._graceTimer = this._setTimer(() => {
          this._graceTimer = null;
          if (this._running && !this._isHidden() && !this._socketOpen()) {
            this.store.setLink(LINK.OFFLINE);
          }
        }, this._offlineGraceMs);
      }
      return;
    }
    this.store.setLink(LINK.OFFLINE);
  }

  _probeLiveness() {
    if (this._probeTimer !== null || !this._socketOpen()) return;
    this._reqCount += 1;
    const req = `c${this._reqCount}`;
    this._probeReq = req;
    try {
      this._socket.send(JSON.stringify({ v: PROTOCOL_VERSION, type: "resync", req }));
    } catch {
      this._recoverDeadSocket();
      return;
    }
    this._probeTimer = this._setTimer(() => {
      this._probeTimer = null;
      this._probeReq = null;
      this._recoverDeadSocket();
    }, this._probeTimeoutMs);
  }

  _recoverDeadSocket() {
    if (!this._running) return;
    this._cancelProbe();
    this._cancelTimer();
    this._drop();
    if (this._isHidden()) {
      this._paused = true;
      if (this._offlineGraceMs === 0) this.store.setLink(LINK.OFFLINE);
      return;
    }
    this._paused = false;
    this._attempt = 0;
    this._enterOfflineOrGrace();
    this._connect();
  }

  _socketOpen() {
    return (
      this._socket !== null &&
      this._gotSnapshot &&
      (this._socket.readyState === undefined || this._socket.readyState === 1)
    );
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

  _cancelGrace() {
    if (this._graceTimer !== null) this._clearTimer(this._graceTimer);
    this._graceTimer = null;
  }

  _cancelProbe() {
    if (this._probeTimer !== null) this._clearTimer(this._probeTimer);
    this._probeTimer = null;
    this._probeReq = null;
  }

  _abortSession() {
    if (this._sessionAbort !== null) {
      const abort = this._sessionAbort;
      this._sessionAbort = null;
      abort.abort();
    }
  }

  _drop() {
    const socket = this._socket;
    this._socket = null;
    this._gotSnapshot = false;
    this._pending.clear();
    if (socket !== null) {
      try {
        socket.close(1000);
      } catch {
        // already closed or broken transport
      }
    }
  }
}
