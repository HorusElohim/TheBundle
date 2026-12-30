// Audio shortcuts are local to the current page. The same bindings build the guide.
import { element } from "./ui.js";

const page = document.querySelector("main");
const head = page.querySelector(".page-head");
const help = element("dialog", { className: "shortcuts", ariaLabel: "Keyboard shortcuts" });
const actions = new Map();
const controls = element("div", { className: "audio-tools" });
const keyButton = (textContent, onclick) => element("button", { type: "button", textContent, onclick });
const guide = keyButton("?", showKeys);
const screen = keyButton("", fullscreen);
const note = element("span", { className: "hint", role: "status" });
guide.title = guide.ariaLabel = "Keyboard shortcuts";
guide.setAttribute("aria-keyshortcuts", "?");
screen.setAttribute("aria-keyshortcuts", "F");
controls.append(guide, screen);
(head.querySelector(":scope > .actions") ?? head).append(controls);
document.body.append(help);

const holding = new Map();
document.addEventListener("keyup", ({ key }) => {
  holding.get(key.toLowerCase())?.();
  holding.delete(key.toLowerCase());
});
window.addEventListener("blur", () => {
  for (const release of holding.values()) release();
  holding.clear();
});

export function shortcut(key, label, run, release) {
  actions.set(key, { label, run, release });
}

function showKeys() {
  const close = keyButton("Close", () => help.close());
  const keys = { " ": "Space", arrowup: "↑", arrowdown: "↓", arrowleft: "←", arrowright: "→" };
  const rows = [...actions].map(([key, { label }]) => element("li", {}, [
    element("span", { textContent: label }), element("kbd", { textContent: keys[key] ?? key.toUpperCase() }),
  ]));
  help.replaceChildren(element("div", { className: "block-head" }, [element("h2", { textContent: "Keyboard shortcuts" }), close]),
    element("ul", {}, rows), element("p", { className: "hint", textContent: "Shortcuts pause while you type. Esc closes this guide." }));
  help.showModal();
}

function updateScreen() {
  const full = Boolean(document.fullscreenElement) || document.body.classList.contains("focus-mode");
  document.body.classList.toggle("immersive", full);
  screen.title = screen.ariaLabel = full ? "Exit fullscreen" : "Enter fullscreen";
  screen.setAttribute("aria-pressed", String(full));
  if (!full) note.remove();
}

async function fullscreen() {
  try {
    if (document.fullscreenElement) await document.exitFullscreen();
    else if (document.body.classList.contains("focus-mode")) document.body.classList.remove("focus-mode");
    else await document.documentElement.requestFullscreen();
  } catch {
    if (document.fullscreenElement) return;
    document.body.classList.add("focus-mode");
    note.textContent = "Fullscreen unavailable. Focus mode · Esc to leave";
    controls.before(note);
  }
  updateScreen();
}
document.addEventListener("fullscreenchange", updateScreen);
updateScreen();
shortcut("f", "Toggle fullscreen", fullscreen);
shortcut("?", "Keyboard shortcuts", showKeys);

if (page.querySelector('input[type="search"], textarea[name="links"]')) shortcut("/", "Focus search or links", () => {
  const field = [...page.querySelectorAll('input[type="search"], textarea[name="links"]')].find((node) => node.getClientRects().length);
  if (field) { field.focus(); field.select(); }
  else if (page.matches("[data-discover]")) {
    page.querySelector('[data-mode="songs"]').click();
    page.querySelector("[data-find]").focus();
  }
});
for (const [i, button] of page.querySelectorAll(".stations [data-mode]").entries()) shortcut(String(i + 1), button.textContent, () => button.click());
if (!page.matches("[data-practice], [data-track], [data-device], [data-devices]")) {
  shortcut(" ", "Play or pause local audio", () => document.querySelector(".dock-play")?.click());
  shortcut("[", "Previous song in player", () => document.querySelector(".dock-skip.previous")?.click());
  shortcut("]", "Next song in player", () => document.querySelector(".dock-skip:not(.previous)")?.click());
}

document.addEventListener("keydown", (event) => {
  const { target, key } = event;
  if (event.defaultPrevented || event.isComposing || event.altKey || event.metaKey || event.ctrlKey) return;
  if (document.querySelector("dialog[open]")) return;
  if (key === "Escape" && document.body.classList.contains("focus-mode")) return fullscreen();
  if (target.isContentEditable || target.closest("input, textarea, select, [role=textbox]")) return;
  if (key === " " && target.closest("button, a, summary, [role=button], audio, video")) return;
  const action = actions.get(key.toLowerCase());
  if (!action) return;
  event.preventDefault();
  if (event.repeat) return;
  if (action.release) holding.set(key.toLowerCase(), action.release);
  action.run();
});
