// Everything fetched from YouTube, on the Export page: its files, and what happens to those still under way.

import { play } from "./player.js";
import { cover, flashButton, time } from "./tracks.js";
import { api, element, plural, status } from "./ui.js";

const URL = "/api/audio/downloads";
const page = document.querySelector("[data-export-page]");
const part = (name) => page.querySelector(`[data-${name}]`);
const list = part("downloads");
const active = ({ state }) => state !== "done" && state !== "failed";
const percent = (share) => `${Math.floor(share * 100)}%`;
const SAYS = {
  waiting: () => "Waiting for its turn",
  looking: () => "Looking it up…",
  downloading: ({ share, height }) => `Downloading${height ? ` ${height}p` : ""} · ${percent(share)}`,
  converting: () => "Writing the files…",
  done: ({ files }) => (files.length ? files.map((file) => file.split(".").pop().toUpperCase()).join(" + ") : "The file was moved or deleted"),
  failed: ({ problem }) => problem,
};

let known = null; // the finished ones, to notice a new one
let onSong = () => {};
let timer;
let revision = 0;

// Keep artwork, controls and keyboard focus mounted when only the percentage changes.
export function updateRow(item, data, build, progress) {
  const { share, ...details } = data;
  const signature = JSON.stringify(details);
  if (item?.signature !== signature) {
    const next = build(data);
    next.signature = signature;
    if (item) item.replaceWith(next);
    item = next;
  }
  if (share != null && item.share !== share) {
    item.share = share;
    progress(item, data);
  }
  return item;
}

export function syncRows(list, entries, key, update) {
  const rows = new Map(Array.from(list.children, (node) => [node.dataset.key, node]));
  for (const [index, entry] of entries.entries()) {
    const id = key(entry);
    const item = update(rows.get(id), entry);
    rows.delete(id);
    if (item.dataset.key !== id) item.dataset.key = id;
    if (list.children[index] !== item) list.insertBefore(item, list.children[index] ?? null);
  }
  for (const stale of rows.values()) stale.remove();
}

function progress(item, one) {
  if (one.state !== "downloading") return;
  item.querySelector("progress").value = one.share;
  item.querySelector(".says").textContent = SAYS.downloading(one);
}

function card(one, shows) {
  const button = (text, label, onclick, className = "") => element("button", { type: "button", className, textContent: text, ariaLabel: label, title: label, onclick });
  const name = one.title || `youtu.be/${one.id}`;
  const tools = [flashButton(`Copy YouTube link for ${name}`, name, `https://www.youtube.com/watch?v=${one.id}`)];
  if (one.track) tools.push(button("", `Play ${name}`, () => play({ id: one.track, title: one.title, artist: one.artist, source: "file", available: true, duration_s: one.duration_s, cover: one.cover }), "track-play"));
  if (one.track && shows) tools.push(button("Show in Finder", `Show ${name} in the Finder`, () => run(() => api(`${URL}/${one.id}/show`, { method: "POST" })), "link"));
  if (one.state === "failed") tools.push(button("Try again", `Try ${name} again`, () => again(one), "link"));
  tools.push(button("×", active(one) ? `Stop ${name}` : `Take ${name} off the list. Its files stay.`, () => run(async () => draw(await api(`${URL}/${one.id}`, { method: "DELETE" }))), "drop"));
  const title = one.track ? element("a", { href: `/audio/tracks/${one.track}`, textContent: name }) : element("strong", { textContent: name });
  const by = [one.artist, one.duration_s ? time(one.duration_s) : ""].filter(Boolean).join(" · ");
  const item = element("li", { className: "download" }, [
    cover(one),
    element("div", { className: "download-main" }, [title, element("small", { textContent: by }), element("small", { className: "says", textContent: SAYS[one.state](one) })]),
    element("div", { className: "download-tools" }, tools),
  ]);
  item.dataset.state = one.state;
  if (active(one)) {
    const bar = element("progress", { max: 1, ariaLabel: `Progress of ${name}` });
    item.append(bar);
  }
  return item;
}

function draw({ downloads, folder, shows }) {
  revision++;
  const busy = downloads.filter(active).length;
  const done = downloads.filter((one) => one.track).map((one) => `${one.track} ${one.files.length}`);
  syncRows(list, downloads, (one) => one.id, (item, one) => updateRow(item, one, (entry) => card(entry, shows), progress));
  const failed = downloads.filter((one) => one.state === "failed").length;
  const stats = { all: downloads.length, active: busy, ready: downloads.length - busy - failed, failed };
  for (const filter of filters.children) {
    const count = String(stats[filter.value]);
    if (filter.lastElementChild.textContent !== count) filter.lastElementChild.textContent = count;
  }
  filterList();
  const label = busy ? `${plural(busy, "download")} running` : "Downloads";
  if (part("youtube").textContent !== label) part("youtube").textContent = label;
  part("youtube").hidden = !downloads.length;
  part("youtube-folder").hidden = !downloads.length;
  const path = part("youtube-folder").querySelector("code");
  if (path.textContent !== folder) path.textContent = folder;
  if (known && done.some((one) => !known.has(one))) onSong();
  known = new Set(done);
  clearTimeout(timer);
  if (busy) timer = setTimeout(look, 1000);
}

async function run(work) {
  try { await work(); } catch (error) { status(part("youtube-status"), error.message, true); }
}

export const look = () => run(async () => {
  const request = ++revision;
  const data = await api(URL);
  if (request === revision) draw(data);
});

const filters = part("download-filters");
function filterList() {
  const filter = filters.querySelector('[aria-pressed="true"]').value;
  let visible = 0;
  for (const item of list.children) {
    const state = item.dataset.state;
    const group = state === "done" ? "ready" : state === "failed" ? "failed" : "active";
    const show = filter === "all" || filter === group;
    if (item.hidden === show) item.hidden = !show;
    if (show) visible++;
  }
  part("download-empty").hidden = visible > 0;
}
filters.addEventListener("click", ({ target }) => {
  const choice = target.closest("button");
  if (!choice) return;
  for (const filter of filters.children) filter.setAttribute("aria-pressed", String(filter === choice));
  filterList();
});

const again = (one) => run(async () => draw(await api(URL, { method: "POST", body: JSON.stringify({ links: `https://youtu.be/${one.id}` }) })));

export function start(refresh) {
  onSong = refresh;
  look();
}

part("youtube").addEventListener("click", () => part("youtube-sheet").showModal());
