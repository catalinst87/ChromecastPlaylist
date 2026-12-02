// The Settings view (web-ui.md 5.10; desktop 5.13.4): only the fields a LAN client may change
// (api.md 7.7 allow-list), the remote's own theme, and read-only facts. Each control sends one
// update_settings on change (text fields on blur or Enter); a refused value shows the server's
// text under its field. Stacked sections with a chip row on phones, tabs from md.

import { request } from "./api.js";
import { el, icon } from "./dom.js";
import { S } from "./strings.js";

/** "en, fre" / "en fre" -> ["en", "fre"] (the core checks the codes). */
export const parseLanguages = (text) =>
  String(text)
    .split(/[\s,;]+/)
    .filter((x) => x !== "");

/**
 * store; send(command, onReply) -> bool; syncWrites(root); setTheme(choice); signOut();
 * openStyle(trigger) opens the tracks sheet at Style.
 */
export function createSettings({ store, send, syncWrites, setTheme, signOut, openStyle }) {
  const md = matchMedia("(min-width: 700px)");
  let tab = "playback";
  const errors = new Map(); // field -> error text from a refused change

  // ---- controls
  const errorLine = (key) => el("p", { id: `set-${key}-error`, class: "field__error", role: "alert" });
  function switchRow(key, label) {
    // aria-label too: the offline rule (applyWrite) builds the name from it
    const input = el("input", { id: `set-${key}`, class: "switch", type: "checkbox", role: "switch", "aria-label": label, "data-write": "" });
    input.addEventListener("change", () => {
      if (input.getAttribute("aria-disabled") === "true") return render(); // offline: back as it was
      change(key, input.checked);
    });
    return { key, input, node: el("div", { class: "field" }, el("label", { class: "settings__switch" }, el("span", {}, label), input), errorLine(key)) };
  }
  function selectRow(key, label, options) {
    const input = el("select", { id: `set-${key}`, class: "select", "aria-label": label, "data-write": "" }, ...options.map(([v, t]) => el("option", { value: v }, t)));
    input.addEventListener("change", () => {
      if (input.getAttribute("aria-disabled") === "true") return render();
      change(key, input.value);
    });
    return { key, input, node: el("div", { class: "field" }, el("label", { class: "field__label", for: input.id }, label), input, errorLine(key)) };
  }
  function textRow(key, label) {
    const input = el("input", {
      id: `set-${key}`, class: "input", type: "text", autocomplete: "off", spellcheck: "false",
      "aria-describedby": `set-${key}-hint set-${key}-error`, "aria-label": label, "data-write": "",
    });
    const commit = () => {
      if (input.getAttribute("aria-disabled") === "true") return render();
      const value = parseLanguages(input.value);
      const now = store.snapshot?.settings?.[key] ?? [];
      if (value.join(",") !== now.join(",") || errors.has(key)) change(key, value);
    };
    input.addEventListener("change", commit); // blur, and Enter in every browser
    input.addEventListener("beforeinput", (ev) => {
      if (input.getAttribute("aria-disabled") === "true") ev.preventDefault();
    });
    const node = el(
      "div",
      { class: "field" },
      el("label", { class: "field__label", for: input.id }, label),
      input,
      el("p", { id: `set-${key}-hint`, class: "field__hint" }, S.languagesHint),
      errorLine(key),
    );
    return { key, input, node, text: true };
  }

  const rows = [
    switchRow("resume_on_play", S.resumeOnPlay),
    switchRow("connect_last_device", S.connectLast),
    selectRow("on_quit", S.onQuit, S.onQuitOptions),
    selectRow("video_quality", S.videoQuality, S.qualityOptions),
    switchRow("subtitles_enabled", S.showSubtitles),
    textRow("audio_languages", S.audioLanguages),
    textRow("subtitle_languages", S.subtitleLanguages),
  ];
  const byKey = Object.fromEntries(rows.map((r) => [r.key, r]));

  function change(key, value) {
    const ok = send({ type: "update_settings", [key]: value }, (reply) => {
      if (reply.ok) errors.delete(key);
      else errors.set(reply.error?.field && byKey[reply.error.field] ? reply.error.field : key, reply.error?.message || S.generic);
      render();
      if (!reply.ok) byKey[key]?.node.scrollIntoView({ block: "nearest" });
    });
    if (!ok) render();
  }

  const styleButton = el("button", { class: "btn", type: "button", "aria-haspopup": "dialog" }, S.subtitleStyle);
  styleButton.addEventListener("click", () => openStyle(styleButton));

  const themeGroup = el("div", { class: "settings__radios", role: "radiogroup", "aria-labelledby": "set-theme-h" });
  for (const [value, text] of [["system", S.themeSystem], ["light", S.themeLight], ["dark", S.themeDark]]) {
    const input = el("input", { type: "radio", name: "set-theme", value });
    input.addEventListener("change", () => {
      setTheme(value);
      render();
    });
    themeGroup.append(el("label", { class: "settings__radio" }, input, el("span", {}, text)));
  }

  const roots = el("ul", { class: "settings__roots", role: "list" });
  const signOutButton = el("button", { class: "btn btn--danger settings__signout", type: "button" }, S.signOut);
  signOutButton.addEventListener("click", () => signOut());

  const aboutVersion = el("p", { class: "settings__about-version text-secondary" }, S.aboutLicense);
  const githubLink = el(
    "a",
    {
      class: "settings__about-link",
      href: S.githubUrl,
      target: "_blank",
      rel: "noopener noreferrer",
    },
    S.viewOnGithub,
  );
  const aboutIcon = el("img", {
    class: "settings__about-icon",
    src: "/static/icons/app-192.png",
    alt: "",
    width: "64",
    height: "64",
  });

  // ---- sections and the index (chips on phones, tabs from md)
  const h3 = (id, text) => el("h3", { id, class: "settings__h" }, text);
  const sections = {
    playback: el(
      "section",
      { id: "set-playback", class: "card settings__section", "aria-labelledby": "set-playback-h" },
      h3("set-playback-h", S.playback),
      ...rows.slice(0, 4).map((r) => r.node),
      h3("set-subs-h", S.subtitlesAudio),
      ...rows.slice(4).map((r) => r.node),
      styleButton,
    ),
    appearance: el(
      "section",
      { id: "set-appearance", class: "card settings__section", "aria-labelledby": "set-appearance-h" },
      h3("set-appearance-h", S.appearance),
      el("p", { id: "set-theme-h", class: "field__label" }, S.theme),
      themeGroup,
    ),
    remote: el(
      "section",
      { id: "set-remote", class: "card settings__section", "aria-labelledby": "set-remote-h" },
      h3("set-remote-h", S.remoteSession),
      el("p", { class: "field__label" }, S.libraryFolders),
      roots,
      signOutButton,
    ),
    about: el(
      "section",
      { id: "set-about", class: "card settings__section settings__about", "aria-labelledby": "set-about-h" },
      h3("set-about-h", S.about),
      el(
        "div",
        { class: "settings__about-body" },
        aboutIcon,
        el(
          "div",
          { class: "settings__about-copy" },
          el("p", { class: "settings__about-name" }, S.brand),
          el("p", { class: "settings__about-desc text-secondary" }, S.aboutDescription),
        ),
      ),
      el("div", { class: "settings__about-meta" }, aboutVersion, githubLink),
    ),
  };
  const index = el("div", { class: "settings__index", "aria-label": S.settingsSections });
  const chips = Object.entries({
    playback: S.playback,
    appearance: S.appearance,
    remote: S.remoteSession,
    about: S.about,
  }).map(([key, text]) => {
    const chip = el("button", { id: `set-tab-${key}`, class: "btn btn--pill settings__chip", type: "button", "aria-controls": sections[key].id }, text);
    chip.addEventListener("click", () => {
      tab = key;
      layout();
      if (md.matches) chip.focus();
      else sections[key].scrollIntoView({ block: "start" });
    });
    chip.addEventListener("keydown", (ev) => {
      if (!md.matches) return;
      const keys = Object.keys(sections);
      const i = keys.indexOf(key);
      const to = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: keys.length - 1 }[ev.key];
      if (to === undefined) return;
      ev.preventDefault();
      chips[(to + keys.length) % keys.length].click();
    });
    return chip;
  });
  index.append(...chips);
  const node = el(
    "div",
    { class: "settings" },
    el("h2", { id: "settings-title" }, S.settings),
    index,
    ...Object.values(sections),
    el("p", { class: "caption settings__footer" }, S.desktopOnly),
  );

  /** Tabs from md (one section shows), a chip row that scrolls on phones. */
  function layout() {
    const tabs = md.matches;
    if (tabs) index.setAttribute("role", "tablist");
    else index.removeAttribute("role");
    node.toggleAttribute("data-tabs", tabs);
    chips.forEach((chip, i) => {
      const key = Object.keys(sections)[i];
      const on = key === tab;
      if (tabs) {
        chip.setAttribute("role", "tab");
        chip.setAttribute("aria-selected", String(on));
        chip.tabIndex = on ? 0 : -1;
        sections[key].setAttribute("role", "tabpanel");
        sections[key].setAttribute("aria-labelledby", chip.id);
      } else {
        chip.removeAttribute("role");
        chip.removeAttribute("aria-selected");
        chip.tabIndex = 0;
        sections[key].removeAttribute("role");
        sections[key].setAttribute("aria-labelledby", `${sections[key].id}-h`);
      }
      sections[key].hidden = tabs && !on;
    });
  }
  md.addEventListener("change", layout);

  function render() {
    const settings = store.snapshot?.settings;
    if (!settings) return;
    for (const row of rows) {
      const value = settings[row.key];
      if (row.text) {
        if (document.activeElement !== row.input) row.input.value = (value ?? []).join(", ");
      } else if (row.input.type === "checkbox") row.input.checked = value === true;
      else row.input.value = value ?? "";
      const error = errors.get(row.key) ?? "";
      row.node.querySelector(".field__error").textContent = error;
      if (error) row.input.setAttribute("aria-invalid", "true");
      else row.input.removeAttribute("aria-invalid");
    }
    const theme = document.documentElement.dataset.theme ?? "system";
    for (const input of themeGroup.querySelectorAll("input")) input.checked = input.value === theme;
    syncWrites(node);
  }

  /** Library folder names and the version (read once per visit to the view). */
  async function loadFacts() {
    const [browseRes, infoRes] = await Promise.allSettled([
      request("GET", "/api/browse"),
      request("GET", "/api/settings"),
    ]);
    if (browseRes.status === "fulfilled" && browseRes.value.status === 200) {
      const names = (browseRes.value.data?.roots ?? []).map((r) => r.name);
      roots.replaceChildren(
        ...(names.length
          ? names.map((n) =>
              el(
                "li",
                { class: "settings__root" },
                icon("folder", "icon icon--sm settings__root-icon"),
                el("span", { class: "settings__root-name" }, n),
              ),
            )
          : [el("li", { class: "text-secondary" }, S.noLibraryFolders)]),
      );
    } else if (!roots.children.length) {
      roots.replaceChildren(el("li", { class: "text-secondary" }, S.noLibraryFolders));
    }
    if (infoRes.status === "fulfilled" && infoRes.value.status === 200) {
      const v = infoRes.value.data?.version;
      aboutVersion.textContent =
        typeof v === "string" && v.trim() ? S.aboutVersion(v.trim()) : S.aboutLicense;
    }
  }

  return {
    node,
    render,
    /** Entering the view: lay out, fill from the store, read the facts. */
    show() {
      layout();
      render();
      loadFacts();
    },
  };
}
