// The page's one store (web-ui.md 5.0): the latest web snapshot, updated the way
// core Snapshot.apply does (a section event replaces its whole section), plus the link state.
// Views render from the store only.

export const SECTION_OF = {
  state_changed: "state",
  position_changed: "progress",
  devices_changed: "devices",
  volume_changed: "volume",
  queue_changed: "queue",
  playlists_changed: "playlists",
  plan_changed: "plan",
  tracks_changed: "tracks",
  settings_changed: "settings",
  thumbnails_changed: "thumbnails",
  power_changed: "power",
  media_changed: "media",
  web_stream_changed: "web_stream",
};

const FRAME_KEYS = new Set(["v", "type", "seq"]);

/** Pure: the snapshot after one server frame (api.md 8.2). Unknown types change nothing. */
export function applyFrame(snapshot, frame) {
  if (frame.type === "snapshot") {
    const next = {};
    for (const [k, v] of Object.entries(frame)) if (!FRAME_KEYS.has(k)) next[k] = v;
    return next;
  }
  const key = SECTION_OF[frame.type];
  if (key === undefined || snapshot === null || !(key in frame)) return snapshot;
  return { ...snapshot, [key]: frame[key] };
}

export const LINK = Object.freeze({
  CONNECTING: "connecting",
  ONLINE: "online",
  OFFLINE: "offline",
  SIGNED_OUT: "signed-out",
});

export class Store {
  constructor() {
    this.snapshot = null; // null until the first snapshot frame
    this.link = LINK.CONNECTING;
    this._listeners = new Set();
  }

  /** listener(change) with change = {kind: "frame", frame} | {kind: "link", link}; returns unsubscribe. */
  subscribe(listener) {
    this._listeners.add(listener);
    return () => this._listeners.delete(listener);
  }

  applyFrame(frame) {
    this.snapshot = applyFrame(this.snapshot, frame);
    this._emit({ kind: "frame", frame });
  }

  setLink(link) {
    if (link === this.link) return;
    this.link = link;
    this._emit({ kind: "link", link });
  }

  _emit(change) {
    for (const listener of [...this._listeners]) {
      try {
        listener(change);
      } catch (err) {
        console.error("store listener failed", err); // one broken view must not stop the rest
      }
    }
  }
}
