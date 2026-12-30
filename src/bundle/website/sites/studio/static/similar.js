// Song mix on Radio: search for songs, see what is like them gathered around, and make a playlist
// of it for Spotify and rekordbox.

import { layout } from "./cluster.js";
import { lastFile, written } from "./exports.js";
import { boxOf } from "./map.js";
import { mark, play, playable } from "./player.js";
import { bpm, cover, finder, keyChip, title } from "./tracks.js";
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
let styles = new Map();
let seeds = []; // the picked songs
let songs = []; // those like them
let nodes = [];
let lit = null; // the key of the song pointed at or clicked
let named = false;
let asked = 0;
let searched = 0;

const keyOf = (song) => song.track ?? song.spotify_id;
const asSeed = (track) => ({ track: track.id || null, spotify_id: track.spotify_id ?? null, title: title(track), artist: track.artist ?? "", duration_s: track.duration_s ?? 0 });
const forServer = ({ track, spotify_id: id, title: name, artist, duration_s: seconds }) => ({ track, spotify_id: track ? null : id, title: name, artist, duration_s: seconds });
const playlist = () => [...seeds, ...songs];
const familyOf = (song) => (song.style ? styles.get(song.style).parent ?? song.style : null);
const forPlayer = (song) => ({ ...library.get(song.track), ...song, id: song.track, available: library.get(song.track)?.available ?? false });

export function know(tracks, tree) {
  library = tracks;
  styles = new Map(tree.map((style) => [style.id, style]));
}

// Searching

function offer(track, where) {
  return element("li", {}, [element("button", { type: "button", onclick: () => add(asSeed(track)) }, [
    cover(track),
    element("span", { className: "track-name" }, [element("strong", { textContent: title(track) }), element("small", { textContent: track.artist ?? "" })]),
    element("small", { textContent: where }),
  ])]);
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
part("find-form").addEventListener("submit", (event) => { event.preventDefault(); part("results").querySelector("button")?.click(); });
part("find").addEventListener("keydown", (event) => { if (event.key === "Escape") part("results").hidden = true; });
document.addEventListener("click", ({ target }) => { if (!part("find-form").contains(target)) part("results").hidden = true; });

// The picked songs

export function add(seed) {
  part("find").value = "";
  part("results").hidden = true;
  searched += 1;
  if (seeds.some((song) => keyOf(song) === keyOf(seed))) return;
  seeds = [...seeds, seed].slice(-MOST);
  gather();
}

export function station(tracks, name) {
  document.querySelector('[data-mode="songs"]').click();
  part("find").value = "";
  part("results").hidden = true;
  searched++;
  seeds = tracks.slice(0, MOST).map(asSeed);
  named = Boolean(name);
  if (named) part("crate").elements.name.value = name;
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
  if (!named) part("crate").elements.name.value = `Like ${seeds.map((song) => song.title).join(" + ")}`.slice(0, 100);
}

async function gather() {
  const mine = ++asked;
  drawSeeds();
  if (!seeds.length) { songs = []; nodes = []; named = false; status(part("like-status"), ""); return; }
  part("like").setAttribute("aria-busy", "true");
  part("create").disabled = true;
  part("made").replaceChildren();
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
    wire.style.strokeOpacity = 0.06 + 0.3 * close ** 3;
    return wire;
  })));
  circles.replaceChildren(...nodes.map((node) => {
    const { song } = node;
    const dot = shape("circle", { cx: node.x, cy: node.y, r: node.r, tabindex: 0, role: "button", "aria-label": `${song.title}, ${song.artist}${song.track ? "" : ", new to you"}` });
    dot.dataset.song = keyOf(song);
    if (familyOf(song)) dot.dataset.family = familyOf(song);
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
  const item = element("li", {}, [
    element("button", { type: "button", className: "track-play", ariaLabel: `Play ${song.title}`, disabled: !playable(track), onclick: () => play(track, playlist().map(forPlayer)) }),
    cover(track),
    element("span", { className: "track-name" }, [element("strong", { textContent: song.title }), element("small", { textContent: song.artist }), element("small", { className: "why", textContent: picked ? "You picked this" : song.note.replace(/^Like /, seeds.length > 1 ? "Like " : "").replace(seeds.length > 1 ? "" : /^[^]*?: /, "") })]),
    element("span", { className: "facts" }, song.track ? [keyChip(song), element("small", { textContent: bpm(song.bpm) })] : [element("span", { className: "fresh", textContent: "New" })]),
    element("span", { className: "tools" }, [...(picked ? [] : [button("+", `Find songs like ${song.title} too`, () => add(song))]),
    button("×", `Leave out ${song.title}`, () => { if (picked) { remove(key); return; } songs = songs.filter((other) => other !== song); draw(); })]),
  ]);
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
  part("create").disabled = !all.length;
  if (lit) light(lit);
  mark();
}

function result({ spotify, rekordbox, problem }, file) {
  const lines = [];
  if (spotify) lines.push(element("p", {}, [`${plural(spotify.songs, "song")} in your Spotify${spotify.missing ? `, ${spotify.missing} not found there` : ""}. rekordbox shows the playlist under Spotify. `, element("a", { href: spotify.url, target: "_blank", rel: "noopener", textContent: "Open it" })]));
  if (rekordbox) lines.push(...written(rekordbox, file));
  if (problem) lines.push(element("p", { className: "failed", textContent: problem }));
  part("made").replaceChildren(...lines);
}

part("crate").addEventListener("submit", async (event) => {
  event.preventDefault();
  const [name, file] = ["name", "file"].map((field) => part("crate").elements[field].value.trim());
  if (!name || !playlist().length) return;
  part("create").disabled = true;
  status(part("like-status"), "Making your playlist…");
  try {
    const about = `Songs like ${seeds.map((song) => `${song.title} by ${song.artist}`).join(", ")}. Made with TheBundle Studio.`.slice(0, 300);
    const chosen = playlist().map((song) => ({ track: song.track, spotify_id: song.spotify_id, title: song.title, artist: song.artist, duration_s: song.duration_s, note: (song.note || "Picked in Studio").slice(0, 300) }));
    result(await api("/api/audio/crates", { method: "POST", body: JSON.stringify({ name, file, about, songs: chosen }) }), file);
    status(part("like-status"), "");
  } catch (error) { status(part("like-status"), error.message, true); }
  part("create").disabled = false;
});
part("crate").elements.file.value = lastFile();
part("crate").elements.name.addEventListener("input", ({ target }) => { named = Boolean(target.value.trim()); });
part("fresh").addEventListener("change", gather);
part("amount").addEventListener("change", gather);
part("again").addEventListener("click", gather);
part("back").addEventListener("click", () => { seeds = []; gather(); });
