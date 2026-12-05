// Computer shutdown controls (web-ui.md 5.13, shutdown-m11.21-final.md 3 & 5):
// header #power-btn, #power-popover, #more-menu Computer section, #power-armed-banner,
// #power-countdown-dialog, #power-confirm-dialog, and milestone screen-reader announcements.

import { leaveSheetEntry } from "./dom.js";
import { S } from "./strings.js";

const $ = (id) => document.getElementById(id);
const DEFAULT_COUNTDOWN_S = 30;
const MILESTONES = new Set([20, 10, 5]);

/**
 * store; send(command) -> bool; syncWrites(root); closeMore(returnFocus).
 */
export function createPower({ store, send, syncWrites, closeMore }) {
  const btn = $("power-btn");
  const popover = $("power-popover");
  const popoverTitle = $("power-popover-title");
  const unavailBox = $("power-popover-unavailable");
  const unavailText = $("power-popover-unavailable-text");
  const afterRow = $("power-after-row");
  const afterSwitch = $("power-after-switch");
  const nowBtn = $("power-now-btn");
  const moreHint = $("more-power-hint");
  const moreAfter = $("more-power-after");
  const moreNow = $("more-power-now");
  const armedBanner = $("power-armed-banner");
  const disarmBtn = $("power-disarm");
  const countdownDialog = $("power-countdown-dialog");
  const countdownNum = $("power-countdown-num");
  const countdownBar = $("power-countdown-bar");
  const countdownCancel = $("power-countdown-cancel");
  const confirmDialog = $("power-confirm-dialog");
  const confirmCancel = $("power-confirm-cancel");
  const confirmOk = $("power-confirm-ok");
  const liveRegion = $("power-live");

  // Populate unavailable copy from strings.js (never duplicated in index.html).
  unavailText.textContent = S.powerUnavailable;
  moreHint.textContent = S.powerUnavailable;

  let confirmTrigger = null;
  let wasCountdown = false;
  let lastRem = null;
  let countdownTotal = DEFAULT_COUNTDOWN_S;
  let cancelSent = false;
  const announced = new Set();

  function announce(text) {
    liveRegion.textContent = text;
  }

  function closePopover(returnFocus = true) {
    if (popover.hidden) return;
    popover.hidden = true;
    btn.setAttribute("aria-expanded", "false");
    delete btn.dataset.open;
    if (returnFocus && btn.isConnected) btn.focus();
  }

  function openPopover() {
    closeMore(false);
    popover.hidden = false;
    btn.setAttribute("aria-expanded", "true");
    btn.dataset.open = "true";
    syncWrites(popover);
    if (!afterSwitch.disabled) afterSwitch.focus();
    else popoverTitle.focus();
  }

  function openConfirm(trigger) {
    if (confirmDialog.open) return;
    closePopover(false);
    closeMore(false);
    confirmTrigger = trigger;
    syncWrites(confirmDialog);
    confirmDialog.setAttribute("aria-modal", "true");
    confirmDialog.showModal();
    history.pushState({ sheet: "power-confirm" }, "");
    confirmCancel.focus();
  }

  function render() {
    const power = store.snapshot?.power ?? {
      can_shutdown: false,
      shutdown_after_current: false,
      countdown_remaining_s: null,
    };
    const can = power.can_shutdown === true;
    const armed = power.shutdown_after_current === true;
    const rem = typeof power.countdown_remaining_s === "number" ? power.countdown_remaining_s : null;

    // Header button state (always clickable/focusable to inspect state or explanation)
    if (!can) {
      btn.dataset.unavailable = "true";
      delete btn.dataset.armed;
      btn.setAttribute("aria-label", S.computerPowerUnavailable);
    } else if (armed) {
      btn.dataset.armed = "true";
      delete btn.dataset.unavailable;
      btn.setAttribute("aria-label", S.computerPowerArmed);
    } else {
      delete btn.dataset.armed;
      delete btn.dataset.unavailable;
      btn.setAttribute("aria-label", S.computerPower);
    }

    // Popover controls
    unavailBox.hidden = can;
    if (!can) {
      afterRow.dataset.disabled = "true";
      afterRow.setAttribute("aria-disabled", "true");
    } else {
      delete afterRow.dataset.disabled;
      afterRow.removeAttribute("aria-disabled");
    }
    afterSwitch.disabled = !can;
    if (!can) afterSwitch.dataset.disabled = "";
    else delete afterSwitch.dataset.disabled;
    afterSwitch.checked = armed;
    nowBtn.disabled = !can;
    if (!can) nowBtn.dataset.disabled = "";
    else delete nowBtn.dataset.disabled;
    syncWrites(popover);

    // More menu Computer section (100% synced with popover)
    moreHint.hidden = can;
    moreAfter.disabled = !can;
    if (!can) moreAfter.dataset.disabled = "";
    else delete moreAfter.dataset.disabled;
    moreAfter.setAttribute("aria-checked", String(armed));
    moreNow.disabled = !can;
    if (!can) moreNow.dataset.disabled = "";
    else delete moreNow.dataset.disabled;
    syncWrites(moreAfter.parentElement);

    // Armed slim bar (superseded if countdown is active)
    armedBanner.hidden = !(armed && rem === null);
    syncWrites(armedBanner);

    // 30 s countdown modal & milestone live announcements
    if (rem !== null) {
      countdownTotal = Math.max(DEFAULT_COUNTDOWN_S, countdownTotal, rem);
      countdownNum.textContent = S.countdownSeconds(rem);
      countdownBar.setAttribute("aria-valuemax", String(countdownTotal));
      countdownBar.setAttribute("aria-valuenow", String(rem));
      const frac = Math.min(Math.max(rem / countdownTotal, 0), 1);
      countdownBar.style.setProperty("--progress", String(frac));
      syncWrites(countdownDialog);
      if (!countdownDialog.open) {
        closePopover(false);
        closeMore(false);
        if (confirmDialog.open) confirmDialog.close();
        countdownDialog.setAttribute("aria-modal", "true");
        countdownDialog.showModal();
        countdownCancel.focus();
      }
      if (!wasCountdown) {
        wasCountdown = true;
        announced.clear();
        lastRem = rem;
        if (rem === DEFAULT_COUNTDOWN_S) announce(S.liveCountdownStart);
        else {
          announced.add(rem);
          announce(S.liveCountdownAt(rem));
        }
      } else if (rem !== lastRem) {
        lastRem = rem;
        if (MILESTONES.has(rem) && !announced.has(rem)) {
          announced.add(rem);
          announce(S.liveCountdownAt(rem));
        }
      }
    } else {
      if (countdownDialog.open) countdownDialog.close();
      if (wasCountdown) {
        const cancelled = cancelSent || (lastRem !== null && lastRem > 0);
        wasCountdown = false;
        lastRem = null;
        countdownTotal = DEFAULT_COUNTDOWN_S;
        cancelSent = false;
        announced.clear();
        if (cancelled) announce(S.liveShutdownCancelled);
      }
    }
  }

  function reset() {
    closePopover(false);
    if (confirmDialog.open) confirmDialog.close();
    if (countdownDialog.open) countdownDialog.close();
    wasCountdown = false;
    lastRem = null;
    countdownTotal = DEFAULT_COUNTDOWN_S;
    cancelSent = false;
    announced.clear();
    liveRegion.textContent = "";
  }

  // ---- Wiring ----

  btn.addEventListener("click", () => (popover.hidden ? openPopover() : closePopover()));
  document.addEventListener("pointerdown", (ev) => {
    if (!popover.hidden && !ev.target.closest("#power-popover, #power-btn")) closePopover(false);
  });
  document.addEventListener("keydown", (ev) => {
    if (!popover.hidden && ev.key === "Escape") {
      ev.preventDefault();
      closePopover(true);
    }
  });

  afterSwitch.addEventListener("change", () => {
    if (afterSwitch.disabled || afterSwitch.getAttribute("aria-disabled") === "true") {
      render();
      return;
    }
    if (!send({ type: "set_shutdown_after_current", enabled: afterSwitch.checked })) render();
  });

  nowBtn.addEventListener("click", () => {
    if (nowBtn.disabled || nowBtn.getAttribute("aria-disabled") === "true") return;
    openConfirm(btn);
  });

  moreAfter.addEventListener("click", () => {
    if (moreAfter.disabled || moreAfter.getAttribute("aria-disabled") === "true") return;
    const armed = store.snapshot?.power?.shutdown_after_current === true;
    send({ type: "set_shutdown_after_current", enabled: !armed });
    closeMore(true);
  });

  moreNow.addEventListener("click", () => {
    if (moreNow.disabled || moreNow.getAttribute("aria-disabled") === "true") return;
    openConfirm($("more-btn"));
  });

  disarmBtn.addEventListener("click", () => {
    if (disarmBtn.getAttribute("aria-disabled") === "true") return;
    send({ type: "set_shutdown_after_current", enabled: false });
  });

  countdownCancel.addEventListener("click", () => {
    if (countdownCancel.getAttribute("aria-disabled") === "true") return;
    cancelSent = true;
    send({ type: "cancel_pending_shutdown" });
  });

  // Safety: Esc inside countdown never passively hides; it dispatches cancel_pending_shutdown.
  countdownDialog.addEventListener("cancel", (ev) => {
    ev.preventDefault();
    if (countdownCancel.getAttribute("aria-disabled") !== "true") {
      cancelSent = true;
      send({ type: "cancel_pending_shutdown" });
    }
  });

  countdownDialog.addEventListener("close", () => {
    countdownDialog.removeAttribute("aria-modal");
  });

  confirmCancel.addEventListener("click", () => confirmDialog.close());
  confirmDialog.addEventListener("click", (ev) => {
    if (ev.target === confirmDialog) confirmDialog.close();
  });
  confirmOk.addEventListener("click", () => {
    if (confirmOk.getAttribute("aria-disabled") === "true") return;
    send({ type: "power_off_now" });
    confirmDialog.close();
  });
  confirmDialog.addEventListener("close", () => {
    confirmDialog.removeAttribute("aria-modal");
    leaveSheetEntry("power-confirm");
    if (confirmTrigger?.isConnected) confirmTrigger.focus();
    confirmTrigger = null;
  });
  window.addEventListener("popstate", () => {
    if (confirmDialog.open && history.state?.sheet !== "power-confirm") confirmDialog.close();
  });

  return {
    render,
    closePopover,
    reset,
    isOpen: () => !popover.hidden,
  };
}
