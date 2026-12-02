// Pointer and keyboard logic of the seek and volume sliders (web-ui.md 5.6). The look is base.css
// `.slider`, driven by --value (0..1) on the CSSOM (CSP: no style attributes).
//
// Mouse and pen drag at once. Touch drags after a horizontal move > 8 px, so a vertical swipe
// still scrolls (touch-action: pan-y); a drag that wanders > 120 px away vertically cancels and
// sends nothing. A tap jumps there. While pressed (or while keys are pending) outside updates
// are ignored, so the thumb never jumps back.

const TOUCH_SLOP = 8;
const CANCEL_DY = 120;

export class Slider {
  /**
   * node: the role="slider" element (holds .slider__fill/.slider__thumb). Options: max, keyStep,
   * bigStep, keyDelay (ms after the last key before commit; 0 commits each key), onInput(value)
   * while dragging, onCommit(value) on release / key commit, valueText(value), onShow(value) each
   * time the shown value changes (drag, keys, outside updates), onHover(value | null) for a mouse
   * or pen moving over it unpressed (null: it left, or the slider is blocked).
   */
  constructor(node, { max = 1, keyStep, bigStep, keyDelay = 0, onInput = () => {}, onCommit, valueText, onShow = () => {}, onHover = () => {} }) {
    Object.assign(this, { node, max, keyStep, bigStep, keyDelay, onInput, onCommit, valueText, onShow, onHover });
    this.value = 0;
    this.disabled = false;
    this._press = null; // {id, x, y, dragging, touch}
    this._keyTimer = null;
    this._keyValue = null;
    node.addEventListener("pointerdown", (ev) => this._down(ev));
    node.addEventListener("pointermove", (ev) => this._move(ev));
    node.addEventListener("pointerleave", () => this.onHover(null));
    node.addEventListener("pointerup", (ev) => this._up(ev));
    node.addEventListener("pointercancel", () => this._cancel());
    node.addEventListener("lostpointercapture", () => this._cancel());
    node.addEventListener("keydown", (ev) => this._key(ev));
  }

  /** True while the user holds the thumb or keys wait for their commit. */
  get busy() {
    return this._press?.dragging === true || this._keyValue !== null;
  }

  /** True while a keyboard change waits for its commit. */
  get keysPending() {
    return this._keyValue !== null;
  }

  /** True while a touch press drags the thumb. */
  get touchDragging() {
    return this._press?.touch === true && this._press.dragging;
  }

  /** An outside update (store); ignored while busy. */
  set(value, max = this.max) {
    this.max = max;
    if (!this.busy) this._show(value);
  }

  /** null enables; a reason disables (data-disabled; applyWrite turns it into aria-disabled). */
  setDisabled(reason) {
    this.disabled = reason !== null;
    this.node.toggleAttribute("data-disabled", this.disabled);
    if (this.disabled) {
      this._cancel();
      this._dropKeys();
    }
    this.node.title = reason ?? "";
  }

  _show(value) {
    const v = Math.min(Math.max(Number.isFinite(value) ? value : 0, 0), this.max > 0 ? this.max : 0);
    this.value = v;
    this.node.style.setProperty("--value", String(this.max > 0 ? v / this.max : 0));
    this.node.setAttribute("aria-valuemax", String(Math.round(this.max)));
    this.node.setAttribute("aria-valuenow", String(Math.round(v)));
    if (this.valueText) this.node.setAttribute("aria-valuetext", this.valueText(v));
    this.onShow(v);
  }

  _at(ev) {
    const box = this.node.getBoundingClientRect();
    return box.width > 0 ? ((ev.clientX - box.left) / box.width) * this.max : 0;
  }

  _blocked() {
    // offline (aria-disabled by syncWrites) or disabled for a reason
    return this.disabled || this.node.getAttribute("aria-disabled") === "true";
  }

  _down(ev) {
    if (this._blocked() || this._press !== null || (ev.pointerType === "mouse" && ev.button !== 0)) return;
    const touch = ev.pointerType === "touch";
    this._press = { id: ev.pointerId, x: ev.clientX, y: ev.clientY, dragging: !touch, touch, start: this.value };
    try {
      this.node.setPointerCapture(ev.pointerId);
    } catch {
      // no active pointer with that id (synthetic events): moves still reach the node
    }
    if (!touch) this._drag(ev);
  }

  _drag(ev) {
    this.node.dataset.dragging = "";
    this._show(this._at(ev));
    this.onInput(this.value);
  }

  _move(ev) {
    const p = this._press;
    if (p === null && (ev.pointerType === "mouse" || ev.pointerType === "pen")) {
      const v = this._at(ev);
      this.onHover(this._blocked() || this.max <= 0 ? null : Math.min(Math.max(v, 0), this.max));
      return;
    }
    if (p === null || ev.pointerId !== p.id) return;
    if (!p.dragging) {
      if (Math.abs(ev.clientX - p.x) <= TOUCH_SLOP) return;
      p.dragging = true;
    }
    if (Math.abs(ev.clientY - p.y) > CANCEL_DY) {
      this._cancel();
      return;
    }
    this._drag(ev);
  }

  _up(ev) {
    const p = this._press;
    if (p === null || ev.pointerId !== p.id) return;
    this._press = null;
    delete this.node.dataset.dragging;
    if (!p.dragging) this._show(this._at(ev)); // a tap jumps there
    this.onCommit(this.value);
  }

  _cancel() {
    const p = this._press;
    if (p === null) return;
    this._press = null;
    delete this.node.dataset.dragging;
    if (p.dragging) this._show(p.start);
  }

  _key(ev) {
    if (this._blocked()) return;
    const base = this._keyValue ?? this.value;
    const step = ev.shiftKey ? this.bigStep : this.keyStep;
    const next = {
      ArrowRight: base + step,
      ArrowUp: base + step,
      ArrowLeft: base - step,
      ArrowDown: base - step,
      PageUp: base + this.bigStep,
      PageDown: base - this.bigStep,
      Home: 0,
      End: this.max,
    }[ev.key];
    if (next === undefined) return;
    ev.preventDefault();
    if (this.keyDelay > 0) this._keyValue = next; // pending already while onShow runs
    this._show(next);
    if (this.keyDelay <= 0) {
      this.onCommit(this.value);
      return;
    }
    this._keyValue = this.value;
    clearTimeout(this._keyTimer);
    this._keyTimer = setTimeout(() => {
      const value = this._keyValue;
      this._dropKeys();
      this.onCommit(value);
    }, this.keyDelay);
  }

  _dropKeys() {
    clearTimeout(this._keyTimer);
    this._keyTimer = null;
    this._keyValue = null;
  }
}
