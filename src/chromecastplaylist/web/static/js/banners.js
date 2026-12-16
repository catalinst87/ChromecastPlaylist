// The one banner under the header (web-ui.md 5.11, desktop 5.10 and 9.1): takeover, device
// lost, reconnecting to the device, or the latest error. The text of an error is always the
// server's (`message` of the error frame); the code shows only under Details.

import { el, icon } from "./dom.js";
import { S } from "./strings.js";

/**
 * slot: the container; send(command) -> bool; openDevices(); syncWrites(root).
 * render({alerts, reconnectingTo}) after any change; showError(view) for an errorView().
 */
export function createBanners({ slot, send, openDevices, syncWrites }) {
  let error = null; // the errorView on show, until dismissed or replaced
  let errorSeq = 0;
  let dismissedAlerts = null; // the alerts object whose banner the user closed
  let shownKey = null;
  let last = { alerts: { takeover: null, lost: null }, reconnectingTo: null };

  function button(text, onClick, write = true) {
    const b = el("button", { class: "btn", type: "button", "data-write": write ? "" : undefined }, text);
    b.addEventListener("click", () => {
      if (b.getAttribute("aria-disabled") !== "true") onClick();
    });
    return b;
  }

  function dismissButton(onClick) {
    const b = el("button", { class: "icon-btn icon-btn--ghost banner__close", type: "button", "aria-label": S.dismiss }, icon("x"));
    b.addEventListener("click", onClick);
    return b;
  }

  function banner(tone, glyph, role, message, extra, actions, onDismiss) {
    const text = el("div", { class: "banner__text" }, el("p", { class: "banner__msg" }, message), ...extra);
    const node = el(
      "div",
      { class: `banner banner--${tone} app-banner`, role },
      glyph === "spinner" ? el("span", { class: "spinner", "aria-hidden": "true" }) : icon(glyph),
      text,
    );
    if (actions.length) node.append(el("div", { class: "banner__actions" }, ...actions));
    if (onDismiss) node.append(dismissButton(onDismiss));
    const msg = node.querySelector(".banner__msg");
    msg.addEventListener("click", () => msg.toggleAttribute("data-expanded")); // 3 lines, then all
    return node;
  }

  function details(code) {
    const codeText = el("span", { class: "mono" }, S.errorCode(code));
    const copy = el("button", { class: "btn btn--link", type: "button" }, S.copy);
    copy.addEventListener("click", async () => {
      if (window.isSecureContext && navigator.clipboard) {
        try {
          await navigator.clipboard.writeText(code);
          copy.textContent = S.copied;
          setTimeout(() => (copy.textContent = S.copy), 2000);
          return;
        } catch {
          // fall through to selecting the text
        }
      }
      getSelection().selectAllChildren(codeText); // plain http: the user copies by hand
      copy.textContent = S.holdToCopy;
    });
    return el("details", { class: "details" }, el("summary", {}, S.details), el("p", { class: "details__body" }, codeText, copy));
  }

  function errorBanner(view) {
    const actions = [];
    for (const action of view.actions) {
      if (action === "reload") actions.push(button(S.retry, () => send({ type: "reload" })));
      if (action === "remove-item")
        actions.push(button(S.removeItem, () => send({ type: "remove_items", item_ids: [view.itemId], playlist_id: null })));
      if (action === "reselect" && view.selected)
        actions.push(button(S.retry, () => send({ type: "select_device", uuid: view.selected })));
      if (action === "play-web-stream") actions.push(button(S.tryAgain, () => send({ type: "play_web_stream", resume: true })));
      if (action === "choose-device") actions.push(button(S.chooseDevice, openDevices, false));
    }
    const extra = [];
    if (view.hint) extra.push(el("p", { class: "banner__hint caption" }, view.hint));
    extra.push(details(view.code));
    return banner("danger", "triangle-alert", "alert", view.text, extra, actions, () => {
      error = null;
      render(last);
    });
  }

  function render(state) {
    last = state;
    const { alerts, reconnectingTo } = state;
    const closeAlert = () => {
      dismissedAlerts = alerts;
      render(last);
    };
    let key = null;
    let make = null;
    if (alerts.takeover && alerts !== dismissedAlerts) {
      key = "takeover";
      make = () => banner("warn", "cast", "alert", alerts.takeover, [], [button(S.takeBack, () => send({ type: "play" }))], closeAlert);
    } else if (alerts.lost && alerts !== dismissedAlerts) {
      key = "lost";
      make = () =>
        banner(
          "danger",
          "wifi-off",
          "alert",
          alerts.lost,
          [],
          [button(S.playAgain, () => send({ type: "play" })), button(S.chooseDevice, openDevices, false)],
          closeAlert,
        );
    } else if (reconnectingTo !== null) {
      key = `reconnecting:${reconnectingTo}`;
      make = () =>
        banner("warn", "spinner", "status", S.lostConnection(reconnectingTo), [], [
          button(S.disconnect, () => send({ type: "select_device", uuid: null })),
        ]);
    } else if (error !== null) {
      key = `error:${error.seq}`;
      make = () => errorBanner(error);
    }
    if (key !== shownKey) {
      shownKey = key;
      slot.replaceChildren(...(make ? [make()] : []));
    }
    syncWrites(slot);
  }

  /** Show an errorView (replaces an older error); `selected` is the device uuid for Retry. */
  function showError(view, selected) {
    error = { ...view, selected, seq: ++errorSeq };
    render(last);
  }

  return { render, showError };
}
