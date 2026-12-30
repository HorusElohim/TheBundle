// Getting songs and videos from YouTube on the Export page: links in, files out, with what happens to each in between.

import { play } from "./player.js";
import { cover } from "./tracks.js";
import { api, element, plural, status } from "./ui.js";

const FORMAT = "studio-youtube-format";
const LINK = /(?:youtube\.com\/|youtu\.be\/)\S+/;
const URL = "/api/audio/downloads";
const page = document.querySelector("[data-export-page]");
const part = (name) => page.querySelector(`[data-${name}]`);
const [sheet, form, list] = [part("youtube-sheet"), part("youtube-form"), part("downloads")];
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
  if (one.state === "failed") tools.push(button("Try again", `Try ${name} again`, () => ask(`https://youtu.be/${one.id}`), "link"));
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
  part("youtube").textContent = busy ? `YouTube: ${plural(busy, "download")}` : "Get from YouTube";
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

const look = () => run(async () => draw(await api(URL)));

const ask = (links) => run(async () => {
  const format = form.elements.format.value;
  draw(await api(URL, { method: "POST", body: JSON.stringify({ links, video: format !== "sound", sound: format !== "video" }) }));
  form.elements.links.value = "";
  status(part("youtube-status"), "");
});

export function start(refresh) {
  onSong = refresh;
  look();
}

form.elements.format.value = localStorage.getItem(FORMAT) ?? "sound";
form.addEventListener("change", () => localStorage.setItem(FORMAT, form.elements.format.value));
form.addEventListener("submit", (event) => { event.preventDefault(); ask(form.elements.links.value); });
part("youtube").addEventListener("click", () => sheet.showModal());

// A link pasted or dropped anywhere on the page opens the section with it.
function take(text) {
  if (!LINK.test(text)) return false;
  form.elements.links.value = text.trim().replace(/\s+/g, " ");
  if (!sheet.open) sheet.showModal();
  part("fetch").focus();
  return true;
}
document.addEventListener("paste", (event) => { if (!event.target.closest("input, textarea") && take(event.clipboardData.getData("text"))) event.preventDefault(); });
page.addEventListener("dragover", (event) => event.preventDefault());
page.addEventListener("drop", (event) => { event.preventDefault(); take(event.dataTransfer.getData("text")); });
