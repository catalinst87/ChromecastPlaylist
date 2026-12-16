// The keyboard map (web-ui.md 8.1) as a pure function: which action a keydown asks for, or null.
// app.js runs the action. The focused control wins: single letters never fire while typing,
// Space and arrows keep their native meaning on the controls that use them, and Ctrl/Cmd (and
// Alt: Alt+Up/Down belongs to the focused row) are never taken.

const NOT_TEXT = new Set(["checkbox", "radio", "button", "submit", "reset", "range", "color", "file", "image"]);
const OWNS_SPACE = 'button, a[href], summary, input, select, textarea, [role="slider"], [role="tab"], [role="checkbox"], [role^="menuitem"], [role="option"]';
const OWNS_ARROWS = 'input, select, textarea, [role="slider"], [role="tab"], [role="tablist"], [role="menu"], [role="listbox"], [role="radiogroup"]';
const LETTERS = { k: "playPause", m: "mute", n: "next", p: "previous", x: "stop", d: "devices" };
const ROUTES = { 1: "#/", 2: "#/queue", 3: "#/library", 4: "#/web" };

/** True when `el` takes text: letters typed there are text, not shortcuts. */
export function typing(el) {
  if (!el || el.nodeType !== 1) return false;
  if (el.isContentEditable || el.tagName === "TEXTAREA" || el.tagName === "SELECT") return true;
  return el.tagName === "INPUT" && !NOT_TEXT.has(el.type);
}

/**
 * The 8.1 action of a keydown `ev` (key, shiftKey, ctrlKey, metaKey, altKey) with `target`
 * focused (an Element or null): {action, by?, big?, route?} or null. S/Shift+S and A/Shift+A
 * (tracks) are not mapped until the tracks sheet exists (M7.15).
 */
export function shortcut(ev, target) {
  if (ev.ctrlKey || ev.metaKey || ev.altKey || typing(target)) return null;
  const owns = (sel) => target?.closest?.(sel) != null;
  const key = ev.key;
  if (key === "Escape") return { action: "escape" };
  if (key === " " || key === "Spacebar") return owns(OWNS_SPACE) ? null : { action: "playPause" };
  if (key === "ArrowLeft" || key === "ArrowRight") {
    return owns(OWNS_ARROWS) ? null : { action: "seek", by: key === "ArrowRight" ? 1 : -1, big: ev.shiftKey === true };
  }
  if (key === "ArrowUp" || key === "ArrowDown") {
    const by = key === "ArrowUp" ? -1 : 1;
    if (owns(".row-list")) return { action: "focusRow", by }; // in a list: move focus
    return owns(OWNS_ARROWS) ? null : { action: "volume", by: -by };
  }
  if (key === "Delete") return { action: "remove" };
  if (key === "?") return { action: "help" };
  if (key === "/") return { action: "search" };
  if (key in ROUTES) return { action: "route", route: ROUTES[key] };
  if (ev.shiftKey) return null; // Shift+S / Shift+A (M7.15); no other Shift+letter is mapped
  const action = LETTERS[key.length === 1 ? key.toLowerCase() : ""];
  return action ? { action } : null;
}
