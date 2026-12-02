// Device card and device panel (web-ui.md 5.2). The panel is built once per container (the
// sheet below lg, the #/devices view at lg) and updated in place, keyed by uuid / host, so a
// devices_changed tick never drops focus or what the user is typing.

import { deviceCard, deviceIcon, deviceRowLine } from "./derived.js";
import { el, icon, setIcon, setLabel, syncList } from "./dom.js";
import { S } from "./strings.js";

/** Update the header device card (#device-card) from the snapshot. */
export function renderDeviceCard(card, snap, discovering, knownName, online, lost = false) {
  const view = deviceCard(snap, discovering, knownName, lost);
  card.querySelector(".device-card__name").textContent = view.name;
  card.querySelector(".device-card__status-text").textContent = view.text;
  card.querySelector(".dot").className = `dot ${view.dot}`;
  setIcon(card.querySelector(".device-card__icon"), view.icon);
  setLabel(card, view.label, online);
  card.dataset.status = view.status;
  return view;
}

let panelCount = 0;

/**
 * The panel: device rows, Searching / empty line, Disconnect, add by IP, added addresses.
 * send(command, onReply) -> bool.
 */
export function createDevicePanel({ send }) {
  const id = ++panelCount;
  const list = el("ul", { class: "device-list", role: "list" });
  const searching = el("p", { class: "device-panel__line text-secondary" }, el("span", { class: "spinner", "aria-hidden": "true" }), S.searching);
  const empty = el("p", { class: "device-panel__line text-secondary" }, S.noDevices);
  const disconnect = el("button", { class: "btn", type: "button", "data-write": "" }, S.disconnect);
  disconnect.addEventListener("click", () => send({ type: "select_device", uuid: null }));

  const input = el("input", {
    id: `ip-${id}`,
    class: "input",
    type: "text",
    inputmode: "decimal",
    autocomplete: "off",
    spellcheck: "false",
    placeholder: S.ipPlaceholder,
    "aria-describedby": `ip-error-${id}`,
  });
  const error = el("p", { id: `ip-error-${id}`, class: "field__error" });
  const addButton = el("button", { class: "btn", type: "submit", "data-write": "" }, S.add);
  const form = el(
    "form",
    { class: "device-panel__add", novalidate: "" },
    el("h3", {}, S.addByIp),
    el(
      "div",
      { class: "field" },
      el("label", { class: "field__label", for: input.id }, S.ipLabel),
      el("div", { class: "device-panel__add-row" }, input, addButton),
      error,
    ),
  );
  form.addEventListener("submit", (ev) => {
    ev.preventDefault();
    const host = input.value.trim();
    if (host === "" || addButton.getAttribute("aria-disabled") === "true") return;
    const sent = send({ type: "add_manual_device", host }, (reply) => {
      if (reply.ok) {
        if (input.value.trim() === host) input.value = "";
        showFieldError(null);
      } else showFieldError(reply.error?.message ?? S.generic);
    });
    if (sent) showFieldError(null);
  });
  input.addEventListener("input", () => showFieldError(null));

  const manualList = el("ul", { class: "device-list", role: "list" });
  const manual = el("div", { class: "device-panel__manual" }, el("h3", {}, S.added), manualList);

  const node = el("div", { class: "device-panel" }, list, searching, empty, disconnect, form, manual);

  function showFieldError(text) {
    error.textContent = text ?? "";
    if (text) input.setAttribute("aria-invalid", "true");
    else input.removeAttribute("aria-invalid");
  }

  function createRow(device) {
    const name = el("span", { class: "device-row__name" });
    const line = el("span", { class: "device-row__line text-secondary" });
    const use = el("button", { class: "btn btn--primary", type: "button", "data-write": "" }, S.useDevice);
    use.addEventListener("click", () => {
      if (use.getAttribute("aria-disabled") !== "true") send({ type: "select_device", uuid: device.uuid });
    });
    const inUse = el("span", { class: "device-row__in-use" }, S.inUse);
    const selectId = `profile-${id}-${device.uuid}`;
    const select = el("select", { id: selectId, class: "select", "data-write": "" });
    select.addEventListener("change", () =>
      send({ type: "set_profile_override", uuid: device.uuid, profile_id: select.value || null }),
    );
    const row = el(
      "li",
      { class: "card device-row" },
      icon("monitor", "icon icon--lg device-row__icon"),
      el("span", { class: "device-row__text" }, name, line),
      use,
      inUse,
      el("label", { class: "device-row__profile field__label", for: selectId }, S.profile),
      select,
    );
    row.refs = { name, line, use, inUse, select };
    return row;
  }

  function updateRow(row, device, snap, online, lost) {
    const { name, line, use, inUse, select } = row.refs;
    name.textContent = device.name;
    line.textContent = deviceRowLine(snap, device, lost);
    setIcon(row, deviceIcon(device));
    const selected = device.uuid === snap.devices.selected;
    use.hidden = selected;
    inUse.hidden = !selected;
    setLabel(use, `${S.useDevice}: ${device.name}`, online);
    setLabel(select, `${S.profile}, ${device.name}`, online);
    const options = [["", S.auto], ...snap.devices.profiles.map((p) => [p.id, p.name])];
    const have = [...select.options].map((o) => `${o.value}\n${o.text}`).join("\n");
    if (have !== options.map(([v, t]) => `${v}\n${t}`).join("\n")) {
      select.replaceChildren(...options.map(([v, t]) => el("option", { value: v }, t)));
    }
    const wanted = device.profile_override ?? "";
    const match = [...select.options].find((o) => o.value.toLowerCase() === wanted.toLowerCase());
    select.value = match ? match.value : "";
  }

  function createManual(entry) {
    const host = el("span", { class: "mono device-row__host" });
    const found = el("span", { class: "text-secondary" });
    const remove = el("button", { class: "btn", type: "button", "data-write": "" }, S.remove);
    remove.addEventListener("click", () => {
      if (remove.getAttribute("aria-disabled") !== "true") send({ type: "remove_manual_device", host: entry.host });
    });
    const row = el("li", { class: "card device-row device-row--manual" }, el("span", { class: "device-row__text" }, host, found), remove);
    row.refs = { host, found, remove };
    return row;
  }

  function updateManual(row, entry, snap, online) {
    const { host, found, remove } = row.refs;
    host.textContent = entry.host;
    const device = snap.devices.available.find((d) => d.uuid === entry.uuid);
    found.textContent = device ? S.foundName(device.name) : S.notAnswering;
    setLabel(remove, S.removeHost(entry.host), online);
  }

  function render(snap, discovering, online, lost = false) {
    const devices = snap.devices;
    syncList(list, devices.available, (d) => d.uuid, createRow, (row, d) => updateRow(row, d, snap, online, lost));
    searching.hidden = !discovering;
    empty.hidden = discovering || devices.available.length > 0;
    disconnect.hidden = devices.selected === null;
    syncList(manualList, devices.manual, (m) => m.host, createManual, (row, m) => updateManual(row, m, snap, online));
    manual.hidden = devices.manual.length === 0;
  }

  return { node, render, showFieldError };
}
