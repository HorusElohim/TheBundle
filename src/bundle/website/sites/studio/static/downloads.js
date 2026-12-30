// Everything fetched from YouTube, on the Export page: its files, and what happens to those still under way.

import { play } from "./player.js";
import { cover } from "./tracks.js";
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

function card(one, shows) {
  const button = (text, label, onclick, className = "") => element("button", { type: "button", className, textContent: text, ariaLabel: label, title: label, onclick });
  const name = one.title || `youtu.be/${one.id}`;
  const tools = [];
  if (one.track) tools.push(button("", `Play ${name}`, () => play({ id: one.track, title: one.title, artist: one.artist, source: "file", available: true, duration_s: one.duration_s, cover: one.cover }), "track-play"));
  if (one.track && shows) tools.push(button("Show in Finder", `Show ${name} in the Finder`, () => run(() => api(`${URL}/${one.id}/show`, { method: "POST" })), "link"));
  if (one.state === "failed") tools.push(button("Try again", `Try ${name} again`, () => again(one), "link"));
  tools.push(button("×", active(one) ? `Stop ${name}` : `Take ${name} off the list. Its files stay.`, () => run(async () => draw(await api(`${URL}/${one.id}`, { method: "DELETE" }))), "drop"));
  const title = one.track ? element("a", { href: `/audio/tracks/${one.track}`, textContent: name }) : element("strong", { textContent: name });
  const item = element("li", { className: "download" }, [
    cover(one),
    element("div", { className: "download-main" }, [title, element("small", { textContent: one.artist }), element("small", { className: "says", textContent: SAYS[one.state](one) })]),
    element("div", { className: "download-tools" }, tools),
  ]);
  item.dataset.state = one.state;
  if (active(one)) {
    const bar = element("progress", { max: 1, ariaLabel: `Progress of ${name}` });
    if (one.state === "downloading") bar.value = one.share; // the other steps have no measure
    item.append(bar);
  }
  return item;
}

function draw({ downloads, folder, shows }) {
  const busy = downloads.filter(active).length;
  const done = downloads.filter((one) => one.track).map((one) => `${one.track} ${one.files.length}`);
  list.replaceChildren(...downloads.map((one) => card(one, shows)));
  part("youtube").textContent = busy ? `${plural(busy, "download")} running` : "Downloads";
  part("youtube").hidden = !downloads.length;
  part("youtube-folder").hidden = !downloads.length;
  part("youtube-folder").querySelector("code").textContent = folder;
  if (known && done.some((one) => !known.has(one))) onSong();
  known = new Set(done);
  clearTimeout(timer);
  if (busy) timer = setTimeout(look, 1000);
}

async function run(work) {
  try { await work(); } catch (error) { status(part("youtube-status"), error.message, true); }
}

export const look = () => run(async () => draw(await api(URL)));

const again = (one) => run(async () => draw(await api(URL, { method: "POST", body: JSON.stringify({ links: `https://youtu.be/${one.id}` }) })));

export function start(refresh) {
  onSong = refresh;
  look();
}

part("youtube").addEventListener("click", () => part("youtube-sheet").showModal());
