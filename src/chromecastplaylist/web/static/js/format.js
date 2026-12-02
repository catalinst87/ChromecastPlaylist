// Times for the player (web-ui.md 5.6): "m:ss" / "h:mm:ss" on screen, words for screen readers.

function parts(seconds) {
  const t = Math.floor(seconds);
  return [Math.floor(t / 3600), Math.floor((t % 3600) / 60), t % 60];
}

const known = (s) => typeof s === "number" && Number.isFinite(s) && s >= 0;

/** 261 -> "4:21", 3725 -> "1:02:05"; unknown -> "--:--". */
export function formatTime(seconds) {
  if (!known(seconds)) return "--:--";
  const [h, m, s] = parts(seconds);
  const ss = String(s).padStart(2, "0");
  return h > 0 ? `${h}:${String(m).padStart(2, "0")}:${ss}` : `${m}:${ss}`;
}

const unit = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

/** 261 -> "4 minutes 21 seconds"; 0 -> "0 seconds". */
export function spokenTime(seconds) {
  if (!known(seconds)) return "unknown";
  const [h, m, s] = parts(seconds);
  const out = [];
  if (h) out.push(unit(h, "hour"));
  if (m) out.push(unit(m, "minute"));
  if (s || out.length === 0) out.push(unit(s, "second"));
  return out.join(" ");
}

/** Bytes on screen (5.7 file detail): 999 -> "999 B", 1536 -> "1.5 KB", 734003200 -> "700 MB". */
export function formatSize(bytes) {
  if (typeof bytes !== "number" || !Number.isFinite(bytes) || bytes < 0) return "";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let n = bytes;
  let i = 0;
  while (n >= 1024 && i < units.length - 1) {
    n /= 1024;
    i += 1;
  }
  const shown = i === 0 || n >= 10 ? String(Math.round(n)) : n.toFixed(1);
  return `${shown} ${units[i]}`;
}

/** aria-valuetext of the seek bar: "4 minutes 21 seconds of 12 minutes 14 seconds". */
export function seekValueText(position, duration) {
  return known(duration) ? `${spokenTime(position)} of ${spokenTime(duration)}` : spokenTime(position);
}
