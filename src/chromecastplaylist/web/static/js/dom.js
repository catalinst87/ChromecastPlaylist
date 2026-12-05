// Small DOM helpers shared by the views. No state of their own.

import { S } from "./strings.js";

const SPRITE = "/static/icons.svg#i-";

export function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) if (v !== undefined && v !== null) node.setAttribute(k, v);
  node.append(...children);
  return node;
}

const SVG_NS = "http://www.w3.org/2000/svg";

/** <svg class="icon"><use href="...#i-name"/></svg>, hidden from assistive tech. */
export function icon(name, cls = "icon") {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("class", cls);
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS(SVG_NS, "use");
  use.setAttribute("href", SPRITE + name);
  svg.append(use);
  return svg;
}

/** Point the first <use> under `node` at another sprite icon. */
export function setIcon(node, name) {
  const use = node.querySelector("use");
  if (use && use.getAttribute("href") !== SPRITE + name) use.setAttribute("href", SPRITE + name);
}

/**
 * A write control (data-write, web-ui.md 5.11): aria-disabled while offline (stays focusable,
 * its name gets the offline suffix) or while it is disabled for a reason (data-disabled).
 */
export function applyWrite(control, online) {
  if (control.dataset.label === undefined) {
    control.dataset.label = control.getAttribute("aria-label") ?? control.textContent.trim();
  }
  if (!online || control.dataset.disabled !== undefined) control.setAttribute("aria-disabled", "true");
  else control.removeAttribute("aria-disabled");
  control.setAttribute("aria-label", control.dataset.label + (online ? "" : S.offlineSuffix));
}

/** Change a control's accessible name, keeping the offline suffix of write controls. */
export function setLabel(control, text, online) {
  if (!control.hasAttribute("data-write")) {
    control.setAttribute("aria-label", text);
    return;
  }
  control.dataset.label = text;
  applyWrite(control, online);
}

/** Disable a button for a reason (null enables it); the reason shows as its tooltip. */
export function setDisabled(control, reason) {
  control.disabled = reason !== null;
  control.title = reason ?? "";
}

/** Keep `container`'s children in the order of `items`, reusing the node of each key. */
export function syncList(container, items, key, create, update) {
  const old = new Map([...container.children].map((n) => [n.dataset.key, n]));
  const nodes = items.map((item) => {
    const k = key(item);
    let node = old.get(k);
    old.delete(k);
    if (!node) {
      node = create(item);
      node.dataset.key = k;
    }
    update(node, item);
    return node;
  });
  for (const node of old.values()) node.remove();
  const same = nodes.length === container.children.length && nodes.every((n, i) => container.children[i] === n);
  if (!same) container.append(...nodes); // moves only when the order changed
}

/** Mode badge look (5.5, 5.6): [class, icon] per PlayMode. */
export const MODE_UI = {
  direct: ["badge--direct", "zap"],
  remux: ["badge--remux", "package"],
  audio_transcode: ["badge--audio", "audio-lines"],
  video_transcode: ["badge--transcode", "cpu"],
};

/**
 * Drop the history entry a sheet pushed when it opened (Back closes the sheet first, web-ui.md 4).
 * history.back() lands later; a route change made before it lands (for example a tap on a tab or
 * a typed URL right after the close) is undone by that back, so it is set again once the back has
 * landed on the entry under the sheet.
 */
export function leaveSheetEntry(id) {
  if (history.state?.sheet !== id) return;
  const under = location.hash;
  let lost = null;
  const onPop = () => {
    if (location.hash !== under) {
      lost = location.hash;
      return;
    }
    window.removeEventListener("popstate", onPop);
    if (lost !== null) location.hash = lost;
  };
  window.addEventListener("popstate", onPop);
  history.back();
}
