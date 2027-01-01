// Song mix on Radio: search for songs, see what is like them gathered around, and make a playlist
// of it for Spotify and rekordbox.

import { playlistThunder } from "./video-links.js";
import { layout } from "./cluster.js";
import { draft, keep } from "./selection.js";
import { boxOf } from "./map.js";
import { mark } from "./player.js";
import { finder, trackHue, trackRow, title } from "./tracks.js";
import { api, element, plural, status } from "./ui.js";
import { Viewport, shape } from "./viewport.js";

const MOST = 8; // songs picked at once
const page = document.querySelector("[data-styles]");
const part = (name) => page.querySelector(`[data-${name}]`);
const svg = part("cluster");
const view = new Viewport(svg);
const [wires, circles, names] = [shape("g", { class: "wires" }), shape("g", { class: "cluster-songs" }), shape("g", { class: "map-names" })];
svg.append(wires, circles, names);

let library = new Map();
let seeds = []; // the picked songs
let songs = []; // those like them
let nodes = [];
let lit = null; // the key of the song pointed at or clicked
let asked = 0;
let searched = 0;

const keyOf = (song) => song.track ?? song.spotify_id;
const asSeed = (track) => ({ track: track.id || null, spotify_id: track.spotify_id ?? null, title: title(track), artist: track.artist ?? "", duration_s: track.duration_s ?? 0 });
const forServer = ({ track, spotify_id: id, title: name, artist, duration_s: seconds }) => ({ track, spotify_id: track ? null : id, title: name, artist, duration_s: seconds });
const playlist = () => [...seeds, ...songs];
const forPlayer = (song) => ({ ...library.get(song.track), ...song, id: song.track, available: library.get(song.track)?.available ?? false });

export function know(tracks) {
  library = tracks;
  updateSource();
}
function starters() {
  return draft.tracks.filter((track) => track.title && track.source !== "edit" && (library.has(track.id) || track.spotify_id))
    .map((track) => library.get(track.id) ?? { ...track, id: null });
}
function updateSource() { part("from-selection").disabled = !starters().length; }
document.addEventListener("selection-updated", updateSource);
part("from-selection").onclick = () => station(starters());

// Searching

function offer(track, where) {
  return trackRow(track, { variant: "suggestion", playButton: true, note: where, action: () => add(asSeed(track)) });
}

async function search() {
  const words = part("find").value.trim();
  const mine = ++searched;
  const results = part("results");
  const picked = new Set(seeds.map(keyOf));
  const free = (track) => !picked.has(track.id) && !picked.has(track.spotify_id);
  const own = words.length > 1 ? [...library.values()].filter(finder(words)).filter(free).slice(0, 6) : [];
  results.replaceChildren(...own.map((track) => offer(track, track.source === "spotify" ? "Yours, on Spotify" : "Your file")));
  results.hidden = !own.length;
  if (words.length < 3) return;
  await new Promise((done) => { setTimeout(done, 350); }); // until the owner stops typing
  if (mine !== searched) return;
  try {
    const mineToo = new Set([...library.values()].map((track) => track.spotify_id));
    const found = (await api(`/api/audio/search?${new URLSearchParams({ words })}`)).filter((track) => free(track) && !mineToo.has(track.spotify_id));
    if (mine !== searched) return;
    results.append(...found.slice(0, 6).map((track) => offer(track, "New, on Spotify")));
    if (!results.children.length) results.append(element("li", { className: "hint", textContent: "No song found." }));
    results.hidden = false;
  } catch (error) { if (mine === searched) status(part("like-status"), error.message, true); }
}

part("find").addEventListener("input", search);
part("find-form").addEventListener("submit", (event) => { event.preventDefault(); part("results").querySelector(".track-name")?.click(); });
part("find").addEventListener("keydown", (event) => { if (event.key === "Escape") part("results").hidden = true; });
document.addEventListener("click", ({ target }) => { if (!part("find-form").contains(target)) part("results").hidden = true; });

// The picked songs

export function add(seed) {
  part("find").value = "";
  part("results").hidden = true;
  searched += 1;
  if (seeds.some((song) => keyOf(song) === keyOf(seed))) return;
  keep([forPlayer(seed)]);
  seeds = [...seeds, seed].slice(-MOST);
  gather();
}

export function station(tracks, name) {
  document.querySelector('[data-mode="songs"]').click();
  part("find").value = "";
  part("results").hidden = true;
  searched++;
  seeds = tracks.slice(0, MOST).map(asSeed);
  keep(tracks.slice(0, MOST), name);
  gather();
  document.querySelector(".stations").scrollIntoView({ block: "nearest" });
}

export const like = (track) => station([track]);

function remove(key) {
  seeds = seeds.filter((song) => keyOf(song) !== key);
  gather();
}

function drawSeeds() {
  part("picked").replaceChildren(...seeds.map((song) => element("li", {}, [element("button", { type: "button", textContent: `${song.title} ×`, ariaLabel: `Take out ${song.title}`, onclick: () => remove(keyOf(song)) })])));
  part("like").hidden = !seeds.length;
}

async function gather() {
  const mine = ++asked;
  drawSeeds();
  if (!seeds.length) { songs = []; nodes = []; status(part("like-status"), ""); return; }
  part("like").setAttribute("aria-busy", "true");
  part("add-mix").disabled = thunder.disabled = true;
  status(part("like-status"), "Gathering similar songs…");
  try {
    const found = await api("/api/audio/similar", { method: "POST", body: JSON.stringify({ songs: seeds.map(forServer), count: Number(part("amount").value), new: part("fresh").valueAsNumber / 100 }) });
    if (mine !== asked) return; // the owner picked on meanwhile
    seeds = found.picked;
    songs = found.songs;
    lit = null;
    drawSeeds();
    draw();
    view.fly(view.whole);
    status(part("like-status"), found.problem ?? (songs.length ? "" : "Nothing like it was found."), Boolean(found.problem));
  } catch (error) { if (mine === asked) status(part("like-status"), error.message, true); } finally { if (mine === asked) part("like").removeAttribute("aria-busy"); }
}

// The cluster

function draw() {
  nodes = layout(seeds, songs);
  view.whole = boxOf(nodes, 55, 95);
  if (!view.box) view.show(view.whole);
  const hubs = nodes.filter((node) => node.hub);
  wires.replaceChildren(...nodes.filter((node) => !node.hub).flatMap((node) => hubs.map((hub, index) => [hub, node.song.close[index]]).filter(([, close], index) => index === node.at || close > 0.75).map(([hub, close]) => {
    const wire = shape("line", { x1: hub.x, y1: hub.y, x2: node.x, y2: node.y, "stroke-width": 0.6 + 2.2 * close });
    wire.style.stroke = `hsl(${trackHue(node.song)} 86% 68%)`;
    wire.style.strokeOpacity = 0.18 + 0.4 * close ** 3;
    return wire;
  })));
  circles.replaceChildren(...nodes.map((node) => {
    const { song } = node;
    const dot = shape("circle", { cx: node.x, cy: node.y, r: node.r, tabindex: 0, role: "button", "aria-label": `${song.title}, ${song.artist}${song.track ? "" : ", new to you"}` });
    dot.dataset.song = keyOf(song);
    dot.style.setProperty("--family", `hsl(${trackHue(song)} 86% 68%)`);
    dot.append(shape("title", {}, [[song.title, song.artist, song.camelot, song.bpm ? `${Math.round(song.bpm)} BPM` : ""].filter(Boolean).join(" · ")]));
    dot.classList.toggle("hub", Boolean(node.hub));
    if (!node.hub) { // songs fly out from the one they are like
      dot.style.setProperty("--from-x", `${hubs[node.at].x - node.x}px`);
      dot.style.setProperty("--from-y", `${hubs[node.at].y - node.y}px`);
    }
    dot.classList.toggle("new", !song.track);
    return dot;
  }));
  label();
  drawSongs();
}

// Names keep their size on the screen; where two would touch, the closer song's stays.
function label() {
  if (!view.box) return;
  const unit = 1 / (svg.getScreenCTM()?.a || 1);
  const size = 12 * unit;
  const taken = [];
  const short = (text) => (text.length > 24 ? `${text.slice(0, 23)}…` : text);
  const shown = nodes.filter((node) => {
    const lines = [short(node.song.title), short(node.song.artist)];
    const width = Math.max(...lines.map((line) => line.length)) * size * 0.54;
    const box = { left: node.x - width / 2, right: node.x + width / 2, top: node.y + node.r, bottom: node.y + node.r + size * 2.5 };
    if (taken.some((other) => box.left < other.right && box.right > other.left && box.top < other.bottom && box.bottom > other.top)) return false;
    taken.push(box);
    return true;
  });
  names.replaceChildren(...shown.map((node) => {
    const [x, y] = [node.x, node.y + node.r + size * 1.1];
    const text = shape("text", { x, y, "font-size": size, "stroke-width": 3 * unit }, [short(node.song.title), shape("tspan", { x, dy: size * 1.1 }, [short(node.song.artist)])]);
    text.dataset.song = keyOf(node.song);
    return text;
  }));
}
view.onchange = label;
new ResizeObserver(label).observe(svg);

function light(key, scroll = false) {
  lit = key;
  for (const dot of circles.children) dot.classList.toggle("lit", dot.dataset.song === key);
  for (const row of part("songs").children) {
    row.classList.toggle("lit", row.dataset.song === key);
    if (scroll && row.dataset.song === key) row.scrollIntoView({ block: "nearest" });
  }
}

svg.addEventListener("click", ({ target }) => { if (!view.dragged && target.dataset.song) light(target.dataset.song, true); });
svg.addEventListener("keydown", (event) => {
  if (!event.target.dataset.song || (event.key !== "Enter" && event.key !== " ")) return;
  event.preventDefault();
  light(event.target.dataset.song, true);
});

// The playlist

function row(song) {
  const key = keyOf(song);
  const picked = seeds.includes(song);
  const track = forPlayer(song);
  const button = (text, label, onclick) => element("button", { type: "button", className: "drop", textContent: text, ariaLabel: label, title: label, onclick });
  const tools = [button("×", `Dismiss ${song.title}`, () => {
    if (picked) return remove(key);
    songs = songs.filter((other) => other !== song);
    draw();
  })];
  if (!picked) tools.unshift(button("↗", `Find songs like ${song.title} too`, () => add(song)));
  const item = trackRow(track, { variant: "suggestion", note: picked ? "You picked this" : song.note,
    tools, queue: () => playlist().map(forPlayer) });
  item.dataset.song = key;
  item.addEventListener("pointerenter", () => light(key));
  return item;
}

function drawSongs() {
  const all = playlist();
  const files = all.filter((song) => song.track && library.get(song.track)?.source !== "spotify").length;
  part("songs").replaceChildren(...all.map(row));
  part("songs").dataset.facts = `${plural(all.length, "song")}: ${songs.filter((song) => !song.track).length} new to you, ${files} of your files`;
  part("jump").textContent = `See the ${plural(all.length, "song")}`;
  part("add-mix").disabled = thunder.disabled = !all.length;
  if (lit) light(lit);
  mark();
}

const playlistTracks = () => playlist().map(forPlayer);
const thunder = playlistThunder(playlistTracks);
part("add-mix").after(thunder);
part("add-mix").onclick = () => keep(playlistTracks());
part("fresh").addEventListener("change", gather);
part("amount").addEventListener("change", gather);
part("again").addEventListener("click", gather);
part("back").addEventListener("click", () => { seeds = []; gather(); });
