// The Export page: a list of songs on its way to rekordbox, step by step or by itself. The server tells every change as a
// typed event over a WebSocket: "run" is everything, "song" and "step" one of them.

import { look, start } from "./downloads.js";
import { syncRows, updateRow } from "./rows.js";
import { lastFile, written } from "./exports.js";
import { cover, finder, keyChip, bpm, trackRow, youtubeLink } from "./tracks.js";
import { play } from "./player.js";
import { api, element, follow, plural, status } from "./ui.js";

const page = document.querySelector("[data-export-page]");
const part = (name) => page.querySelector(`[data-${name}]`);
const form = part("source");
const PIPELINE = "/api/audio/pipeline";
const VIDEO = "studio-get-video";
const LINK = /(?:youtube\.com\/|youtu\.be\/)\S+/;
const STEPS = {
  get: ["Get", "Use your own video links"],
  files: ["Files", "Find each song among your files"],
  beat: ["Beat", "Tempo and beat grid"],
  cues: ["Cues", "Mix in, drop, break, mix out"],
  rekordbox: ["rekordbox", "Write the playlist with cues"],
};
const STATES = { missing: "No file yet", fetching: "On its way", failed: "Not downloaded", found: "File found", beat: "Beat found", cued: "Ready" };

let run = null;
let songs = new Map();
let steps = new Map();
let library = [];
let byId = new Map();
let asked; // the song whose file is being chosen

// The songs

function row(song) {
  const button = (text, label, onclick) => element("button", { type: "button", className: "link", textContent: text, ariaLabel: label, onclick });
  const says = song.says || (song.cues ? `${plural(song.cues, "cue")}${song.rough ? ", check by ear" : ""}` : "");
  const tools = [youtubeLink(song)];
  if (song.track) tools.push(button("Another file", `Choose another file for ${song.title}`, () => choose(song)));
  if (song.state === "missing") {
    tools.push(...Object.entries(song.stores).map(([name, href]) => element("a", { href, target: "_blank", rel: "noopener", textContent: name, ariaLabel: `Find ${song.title} on ${name}` })));
    tools.push(button("I have it", `Choose your file of ${song.title}`, () => choose(song)));
  }
  const track = byId.get(song.track);
  const listen = element("button", { type: "button", className: "track-play", ariaLabel: `Play ${song.title}`, disabled: !track?.available, onclick: () => {
    const queue = [...songs.values()].map((one) => byId.get(one.track)).filter(Boolean);
    play(byId.get(song.track), queue);
  } });
  const name = element(song.track ? "a" : "div", { className: "track-name" }, [element("strong", { textContent: song.title || "…" }), element("small", { textContent: song.artist })]);
  if (song.track) name.href = `/audio/tracks/${encodeURIComponent(song.track)}`;
  const item = element("li", { className: "pipe-song" }, [
    listen, cover(song), name,
    element("span", { className: "pipe-state" }, [element("strong", { textContent: STATES[song.state] }), element("small", { textContent: [says, song.other_length ? "another length than on Spotify" : ""].filter(Boolean).join(" · ") })]),
    ...(song.track ? [keyChip(song), element("span", { className: "track-bpm", textContent: bpm(song.bpm) })] : []),
    element("span", { className: "pipe-tools" }, tools),
  ]);
  item.dataset.song = song.key;
  item.dataset.state = song.state;
  if (song.state === "fetching") item.append(element("progress", { max: 1, ariaLabel: `Progress of ${song.title}` }));
  return item;
}

function songRow(item, song) {
  return updateRow(item, song, row, (node, { share }) => {
    if (!share) return;
    node.querySelector("progress").value = share;
    node.querySelector(".pipe-state strong").textContent = `${Math.floor(share * 100)}%`;
  });
}

function drawSong(song) {
  const known = songs.get(song.key);
  songs.set(song.key, song);
  const item = page.querySelector(`[data-song="${CSS.escape(song.key)}"]`);
  if (item) songRow(item, song);
  if (known?.track !== song.track) learn();
  if ((known?.state === "failed") !== (song.state === "failed")) drawSteps();
  drawMissing();
}

function drawMissing() {
  const missing = [...songs.values()].filter(({ state }) => state === "missing").length;
  part("missing").hidden = !missing;
  part("missing-title").textContent = `${plural(missing, "song")} without a file`;
}

// The steps

const team = ({ workers, busy }) => element("span", { className: "team", title: `${busy} of ${workers} workers busy`, ariaLabel: `${busy} of ${workers} workers busy`, role: "img" }, Array.from({ length: workers }, (_, index) => element("i", { className: index < busy ? "on" : "" })));

function getButton(running) {
  const button = (textContent, onclick) => element("button", { type: "button", textContent, onclick });
  const links = getting.elements.links;
  if (links.value.trim()) return button("Get links", () => getting.requestSubmit());
  if (running) return button("View downloads", () => { look(); part("youtube-sheet").showModal(); });
  if ([...songs.values()].some((song) => song.state === "failed")) {
    return button("Retry failed", () => act(() => api(`${PIPELINE}/steps/get`, { method: "POST" })));
  }
  return button("Add links", () => {
    links.focus();
    getting.scrollIntoView({ block: "center" });
  });
}

function drawSteps() {
  const byHand = [...steps.values()].some(({ step, state }) => step !== "get" && state === "running");
  const get = getButton(steps.get("get")?.state === "running");
  syncRows(part("steps"), Object.keys(STEPS), (key) => key, (node, key) => {
    const step = steps.get(key) ?? { state: "idle", done: 0, total: 0, workers: 0, busy: 0 };
    const action = key === "get" ? get.textContent : byHand;
    return updateRow(node, { ...step, action }, () => buildStep(key, step, get, byHand));
  });
}

function buildStep(key, { state, done, total, workers, busy }, get, byHand) {
  const [name, what] = STEPS[key];
  const go = key === "get" ? get : element("button", {
    type: "button", textContent: state === "running" ? "Working…" : done ? "Run again" : "Run",
    ariaLabel: `Run ${name}`, disabled: !total || state === "running" || byHand,
    onclick: () => act(() => api(`${PIPELINE}/steps/${key}`, { method: "POST" })),
  });
  const item = element("li", { className: "pipe-step" }, [
    element("span", { className: "pipe-dot", ariaHidden: "true" }),
    element("strong", { textContent: name }), element("small", { textContent: what }),
    element("span", { className: "pipe-count" }, [total ? `${done} of ${total}` : "", ...(workers ? [team({ workers, busy })] : [])]),
    element("progress", { max: Math.max(1, total), value: done, ariaLabel: `${name}: ${done} of ${total}` }), go,
  ]);
  item.dataset.state = state;
  return item;
}

function drawRun(event) {
  const wrote = JSON.stringify(run?.written) !== JSON.stringify(event.written);
  run = event;
  songs = new Map(event.songs.map((song) => [song.key, song]));
  steps = new Map(event.steps.map((step) => [step.step, step]));
  part("run-name").textContent = event.name || "Nothing on its way yet";
  part("clear").hidden = !event.source;
  part("auto").checked = event.auto;
  part("run-problem").hidden = !event.problem;
  part("run-problem").textContent = event.problem ?? "";
  part("made").hidden = !event.written;
  if (event.written && wrote) {
    part("made-title").textContent = `${event.written.path.split("/").pop()} is ready for rekordbox. How to import it`;
    part("written-run").replaceChildren(...written(event.written, event.written.file));
  }
  syncRows(part("songs"), event.songs, (song) => song.key, songRow);
  drawSteps();
  drawMissing();
  learn();
}

const HEAR = {
  run: drawRun,
  song: ({ song }) => drawSong(song),
  step: ({ step }) => { steps.set(step.step, step); drawSteps(); },
};
follow("/ws/pipeline", (event) => HEAR[event.type](event), { onOpen: () => status(part("get-status"), ""), onClose: () => status(part("get-status"), "Studio does not answer. Trying again…", true) });

// What the owner asks for

async function act(work, where = "get-status") {
  try { status(part(where), ""); await work(); return true; } catch (error) { status(part(where), error.message, true); return false; }
}

const getting = part("get-form");
async function get() {
  const { links, video } = getting.elements;
  const asked = links.value;
  if (!asked.trim()) { links.focus(); return; }
  links.value = ""; // free for the next ones at once
  drawSteps();
  const taken = await act(() => api(`${PIPELINE}/get`, { method: "POST", body: JSON.stringify({ links: asked, video: video.checked, file: form.elements.file.value.trim() || "rekordbox" }) }));
  if (!taken && !links.value) { links.value = asked; drawSteps(); }
  look();
}
getting.elements.video.checked = localStorage.getItem(VIDEO) !== "no";
getting.elements.video.addEventListener("change", ({ target }) => localStorage.setItem(VIDEO, target.checked ? "yes" : "no"));
getting.addEventListener("submit", (event) => { event.preventDefault(); get(); });
getting.elements.links.addEventListener("input", drawSteps);
getting.elements.links.addEventListener("keydown", (event) => { if (event.key === "Enter" && !event.shiftKey) { event.preventDefault(); get(); } });

// A link pasted or dropped anywhere on the page lands in the field.
function take(text) {
  if (!LINK.test(text)) return false;
  getting.elements.links.value = `${getting.elements.links.value} ${text}`.trim().replace(/\s+/g, " ");
  drawSteps();
  part("get").focus();
  return true;
}
document.addEventListener("paste", (event) => { if (!event.target.closest("input, textarea") && take(event.clipboardData.getData("text"))) event.preventDefault(); });
page.addEventListener("dragover", (event) => event.preventDefault());
page.addEventListener("drop", (event) => { event.preventDefault(); take(event.dataTransfer.getData("text")); });

function drawSource() {
  const none = !form.elements.playlist.options.length;
  part("from-spotify").hidden = none;
  part("no-spotify").hidden = !none;
  part("go").disabled = !form.elements.playlist.value;
}
form.elements.playlist.addEventListener("change", drawSource);
form.elements.file.value = lastFile();
form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const { playlist, file } = form.elements;
  if (!playlist.value) return;
  const body = { playlist: playlist.value, name: playlist.selectedOptions[0].dataset.name.slice(0, 100), file: file.value.trim(), auto: part("auto").checked };
  part("go").disabled = true;
  status(part("source-status"), "Reading the playlist…");
  if (await act(() => api(PIPELINE, { method: "POST", body: JSON.stringify(body) }), "source-status")) part("source-card").open = false;
  drawSource();
});
part("clear").addEventListener("click", () => act(() => api(PIPELINE, { method: "DELETE" })));
part("auto").addEventListener("change", ({ target }) => act(() => api(`${PIPELINE}/auto`, { method: "PUT", body: JSON.stringify({ auto: target.checked }) })));
part("folder").addEventListener("click", () => act(() => api("/api/audio/folder", { method: "POST" })));

// Which file a song is

function drawFiles() {
  const found = library.filter((track) => track.source === "file").filter(finder(part("file-search").value)).slice(0, 40);
  part("file-list").replaceChildren(...found.map((track) => trackRow(track, { action: () => decide(track.id) })));
}

function choose(song) {
  asked = song;
  part("file-title").textContent = song.title;
  part("file-search").value = "";
  part("file-none").hidden = !song.track;
  drawFiles();
  part("file-sheet").showModal();
}

function decide(track) {
  part("file-sheet").close();
  act(() => api(`${PIPELINE}/songs/${encodeURIComponent(asked.key)}`, { method: "PUT", body: JSON.stringify({ track }) }));
}
part("file-search").addEventListener("input", drawFiles);
part("file-none").addEventListener("click", () => decide(null));

// The library, for playing and choosing, and any other music to export

let learning;
function learn() {
  clearTimeout(learning);
  learning = setTimeout(() => load().catch(() => {}), 400);
}

async function load() {
  const { tracks, spotify, rekordbox } = await api("/api/audio");
  library = tracks;
  byId = new Map(tracks.map((track) => [track.id, track]));
  part("problem").hidden = rekordbox.connected;
  part("problem").textContent = rekordbox.connected ? "" : `${rekordbox.problem} Open Studio on the computer where you use rekordbox.`;
  if (!form.elements.playlist.options.length) {
    const option = ({ id, name, total }) => { const node = element("option", { value: id, textContent: total == null ? name : `${name} (${total})` }); node.dataset.name = name; return node; };
    form.elements.playlist.replaceChildren(...(spotify.connected ? spotify.playlists ?? [] : []).map(option));
    const selected = new URLSearchParams(location.search).get("playlist");
    if (selected) {
      part("source-card").open = true;
      form.elements.playlist.value = selected;
      if (!form.elements.playlist.value) status(part("source-status"), "Playlist unavailable. Choose a playlist or reconnect Spotify.", true);
      else part("source-card").scrollIntoView({ block: "center" });
    }
    drawSource();
  }
  for (const item of part("songs").children) {
    const song = songs.get(item.dataset.song);
    if (!song.track) continue;
    item.querySelector(".track-play").disabled = !byId.get(song.track)?.available;
  }
  drawExport().catch(() => {});
}

// Exporting any other music

const KINDS = { prepared: "Everything", studio: "Made in Studio", rekordbox: "In rekordbox", folder: "Your folders" };
const chosen = () => [...part("lists").querySelectorAll(":checked")].map((box) => box.value);

let drawn;

async function drawExport() {
  const lists = await api("/api/audio/export");
  if (JSON.stringify(lists) === drawn) return; // the owner may be choosing
  drawn = JSON.stringify(lists);
  const kept = new Set(chosen());
  const choice = ({ id, name, files }) => element("label", { className: "choice" }, [element("input", { type: "checkbox", value: id, checked: kept.has(id) }), element("span", { textContent: name }), element("small", { textContent: plural(files, "file") })]);
  part("lists").replaceChildren(...Object.entries(KINDS).map(([kind, label]) => [label, lists.filter((list) => list.kind === kind)]).filter(([, some]) => some.length)
    .map(([label, some]) => element("fieldset", {}, [element("legend", { textContent: label }), ...some.map(choice)])));
  part("export").hidden = !lists.length;
  part("write").disabled = !chosen().length;
}

part("export-form").elements.file.value = lastFile();
part("lists").addEventListener("change", () => { part("write").disabled = !chosen().length; });
part("export-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const file = part("export-form").elements.file.value.trim();
  part("write").disabled = true;
  part("written").replaceChildren();
  status(part("export-status"), "Writing the file…");
  try {
    part("written").replaceChildren(...written(await api("/api/audio/export", { method: "POST", body: JSON.stringify({ playlists: chosen(), file }) }), file));
    status(part("export-status"), "");
  } catch (error) { status(part("export-status"), error.message, true); }
  part("write").disabled = !chosen().length;
});

part("export").addEventListener("click", () => part("export-sheet").showModal());

start(load);
load().catch((error) => { part("problem").hidden = false; part("problem").textContent = error.message; });
