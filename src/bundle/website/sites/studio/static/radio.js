// The Radio page: all music as a map of artists, a playlist that grows from the ones clicked, and its way into Spotify.

import { boxOf, dots, layout } from "./map.js";
import { mark, play, playable } from "./player.js";
import { bpm, cover, title } from "./tracks.js";
import { api, element, plural, status } from "./ui.js";
import { Viewport, shape } from "./viewport.js";

const DRAFT = "studio-radio"; // the playlist kept while the owner is on Spotify's sign-in page
const page = document.querySelector("[data-radio]");
const part = (name) => page.querySelector(`[data-${name}]`);
const svg = part("map");
const view = new Viewport(svg);
const [wires, circles, names] = [shape("g", { class: "wires" }), shape("g", { class: "circles" }), shape("g", { class: "map-names" })];
svg.append(wires, circles, names);

let found; // the server's answer
let nodes = []; // the artists, placed
let byId = new Map();
let guests = []; // artists of the playlist who are not on the map otherwise
let seeds = [];
let songs = []; // the playlist
let named = false; // the owner wrote a name
let asked = 0;

const length = (seconds) => { const minutes = Math.round(seconds / 60); return minutes < 60 ? `${minutes} min` : `${Math.floor(minutes / 60)} h ${minutes % 60} min`; };
const songOf = (key) => found.songs[key];
const fail = (error) => { part("problem").hidden = false; part("problem").textContent = error.message; };

// Both maps and the song mix stay mounted. Loading a view never opts into a lookup.
const stations = document.querySelector("[data-discover]");
const modes = [...stations.querySelectorAll("[data-mode]")];
let styles;
let artists;
function tune(mode) {
  for (const button of modes) button.setAttribute("aria-pressed", String(button.dataset.mode === mode));
  for (const panel of stations.querySelectorAll("[data-panel]")) panel.hidden = panel.dataset.panel !== mode;
  stations.querySelector("[data-styles]").hidden = mode === "artists";
  if (mode === "artists") artists ??= load().catch(fail);
  else styles ??= import("./styles.js").catch((error) => {
    const notice = stations.querySelector("[data-styles] [data-problem]");
    notice.hidden = false;
    notice.textContent = error.message;
  });
}
for (const button of modes) button.onclick = () => {
  history.replaceState(null, "", `/audio/radio#${button.dataset.mode}`);
  tune(button.dataset.mode);
};

// The map

function draw() {
  nodes = layout(found.artists, found.links);
  byId = new Map(nodes.map((node) => [node.id, node]));
  view.whole = boxOf(nodes, 60, 95);
  part("search").list.replaceChildren(...nodes.map((node) => element("option", { value: node.name })));
  view.show(view.whole);
  paint();
}

function circle(node) {
  const group = shape("g", { class: node.songs.length ? "artist" : "artist new", tabindex: 0, role: "button", "aria-label": node.songs.length ? `${node.name}, ${plural(node.songs.length, "song")}` : `${node.name}, new to you`, transform: `translate(${node.x} ${node.y})` });
  group.style.setProperty("--color", node.color);
  group.dataset.artist = node.id;
  group.append(shape("circle", { r: node.r }));
  dots(node.songs.length).forEach(({ x, y }, index) => {
    const dot = shape("circle", { class: "song", cx: x, cy: y, r: 5.4 });
    dot.dataset.song = node.songs[index];
    group.append(dot);
  });
  return group;
}

// Artists the playlist brings in stand around the seed that brought them.
function invite() {
  const strangers = [...new Map(songs.filter((song) => !byId.has(song.near)).map((song) => [song.near, song.artist.split(", ")[0]]))];
  guests = strangers.map(([id, name], index) => {
    const host = byId.get(seeds[index % seeds.length]);
    const angle = index * 2.4;
    const away = host.r + 40 + 24 * Math.sqrt(index);
    return { id, name, songs: [], r: 9, color: host.color, x: host.x + Math.cos(angle) * away, y: host.y + Math.sin(angle) * away };
  });
}

function paint() {
  const everyone = [...nodes, ...guests];
  const playing = new Set(songs.map((song) => song.near));
  const chosen = new Set(songs.map((song) => song.track));
  circles.replaceChildren(...everyone.map(circle));
  svg.classList.toggle("playing", seeds.length > 0);
  for (const group of circles.children) {
    const { artist } = group.dataset;
    group.classList.toggle("seed", seeds.includes(artist));
    group.classList.toggle("lit", playing.has(artist) || seeds.includes(artist));
    group.setAttribute("aria-pressed", String(seeds.includes(artist)));
    for (const dot of group.querySelectorAll(".song")) dot.classList.toggle("in", chosen.has(dot.dataset.song));
  }
  const line = (from, to, css) => {
    const wire = shape("line", { x1: from.x, y1: from.y, x2: to.x, y2: to.y, class: css });
    wire.style.setProperty("--color", to.color);
    if (css) wire.setAttribute("pathLength", 1);
    return wire;
  };
  const lit = everyone.filter((node) => playing.has(node.id) && !seeds.includes(node.id));
  const nearest = (node) => seeds.map((id) => byId.get(id)).sort((a, b) => Math.hypot(a.x - node.x, a.y - node.y) - Math.hypot(b.x - node.x, b.y - node.y))[0];
  wires.replaceChildren(...found.links.map(([a, b]) => line(nodes[a], nodes[b], "")), ...(seeds.length ? lit.map((node) => line(nearest(node), node, "beam")) : []));
  label();
  mark();
}

// Names keep their size on the screen; where two would touch, the more important one stays.
function label() {
  if (!view.box) return;
  const unit = 1 / (svg.getScreenCTM()?.a || 1);
  const size = 12.5 * unit;
  const playing = new Set(songs.map((song) => song.near));
  const weight = (node) => (seeds.includes(node.id) ? 1000 : 0) + (playing.has(node.id) ? 100 : 0) + node.songs.length;
  const taken = [];
  const shown = [...nodes, ...guests].sort((a, b) => weight(b) - weight(a)).filter((node) => {
    const [width, height] = [node.name.length * size * 0.56, size * 1.15];
    const box = { left: node.x - width / 2, right: node.x + width / 2, top: node.y + node.r + 2 * unit, bottom: node.y + node.r + 2 * unit + height };
    const { x, y, width: across, height: down } = view.box;
    if (box.right < x || box.left > x + across || box.bottom < y || box.top > y + down) return false;
    if (taken.some((other) => box.left < other.right && box.right > other.left && box.top < other.bottom && box.bottom > other.top)) return false;
    taken.push(box);
    return true;
  });
  names.replaceChildren(...shown.map((node) => {
    const text = shape("text", { x: node.x, y: node.y + node.r + 2 * unit + size, "font-size": size, "stroke-width": 3 * unit }, [node.name]);
    text.classList.toggle("lit", seeds.includes(node.id) || playing.has(node.id));
    text.classList.toggle("new", !node.songs.length);
    text.dataset.artist = node.id;
    return text;
  }));
}
let frame;
function scheduleLabel() {
  if (frame) return;
  frame = requestAnimationFrame(() => {
    frame = null;
    if (svg.clientWidth) label();
  });
}
view.onchange = scheduleLabel;
new ResizeObserver(scheduleLabel).observe(svg);

// What the pointer is on: a circle wins over a name lying on it, and a little beside it counts too.
function under({ clientX, clientY, target }) {
  const matrix = svg.getScreenCTM();
  const at = new DOMPoint(clientX, clientY).matrixTransform(matrix.inverse());
  const off = (node) => Math.hypot(node.x - at.x, node.y - at.y) - node.r;
  const nearest = [...nodes, ...guests].reduce((best, node) => (!best || off(node) < off(best) ? node : best), null);
  if (!nearest || off(nearest) > 4 / matrix.a) return { artist: target.closest?.("[data-artist]")?.dataset.artist };
  const spots = dots(nearest.songs.length).map(({ x, y }) => Math.hypot(nearest.x + x - at.x, nearest.y + y - at.y));
  const closest = spots.indexOf(Math.min(...spots));
  return { artist: nearest.id, song: spots.length > 1 && spots[closest] < 7 ? nearest.songs[closest] : undefined };
}

svg.addEventListener("click", (event) => {
  const { artist, song } = under(event);
  if (!view.dragged && artist) toggle(artist, song);
});
svg.addEventListener("keydown", (event) => {
  const id = event.target.dataset.artist;
  if (!id || (event.key !== "Enter" && event.key !== " ")) return;
  event.preventDefault();
  toggle(id);
  circles.querySelector(`[data-artist="${CSS.escape(id)}"]`)?.focus();
});

const tip = part("tip");
svg.addEventListener("pointermove", (event) => {
  const { artist, song: key } = under(event);
  const node = artist && (byId.get(artist) ?? guests.find((guest) => guest.id === artist));
  tip.hidden = !node;
  svg.classList.toggle("over", Boolean(node));
  if (!node) return;
  const song = songOf(key);
  tip.replaceChildren(...(song ? [element("strong", { textContent: title(song) }), element("span", { textContent: song.artist ?? "" }), element("small", { textContent: `${bpm(song.bpm)} BPM · Click to start with this song` })]
    : [element("strong", { textContent: node.name }), element("span", { textContent: node.songs.length ? node.songs.slice(0, 4).map((key) => title(songOf(key))).join(", ") + (node.songs.length > 4 ? "…" : "") : "New to you" }), element("small", { textContent: seeds.includes(node.id) ? "Click to take out" : seeds.length ? "Click to blend in" : "Click to start a playlist" })]));
  const frame = svg.parentElement.getBoundingClientRect();
  tip.style.left = `${Math.min(event.clientX - frame.left + 14, frame.width - tip.offsetWidth - 4)}px`;
  tip.style.top = `${event.clientY - frame.top + 16}px`;
});
svg.addEventListener("pointerleave", () => { tip.hidden = true; });

// The playlist

function toggle(id, first) {
  const guest = guests.find((one) => one.id === id);
  if (guest && !byId.has(id)) { nodes.push(guest); byId.set(id, guest); }
  if (first) seeds = [id];
  else seeds = seeds.includes(id) ? seeds.filter((seed) => seed !== id) : [...seeds, id].slice(-8);
  mix(first);
}

async function mix(first) {
  const mine = ++asked;
  part("mix").hidden = !seeds.length;
  part("empty-mix").hidden = seeds.length > 0;
  part("seeds").replaceChildren(...seeds.map((id) => element("li", {}, [element("button", { type: "button", textContent: `${byId.get(id).name} ×`, ariaLabel: `Take out ${byId.get(id).name}`, onclick: () => toggle(id) })])));
  if (!named) part("make").elements.name.value = `${seeds.map((id) => byId.get(id).name).join(" + ")} radio`.slice(0, 100);
  if (!seeds.length) { songs = []; guests = []; part("jump").hidden = true; paint(); return; }
  paint();
  part("submit").disabled = true;
  part("songs").setAttribute("aria-busy", "true");
  status(part("mix-status"), "Finding songs that fit…");
  try {
    const answer = await api("/api/audio/radio/mix", { method: "POST", body: JSON.stringify({ artists: seeds, new: part("new").valueAsNumber / 100, count: Number(part("count").value), first: first ?? null }) });
    if (mine !== asked) return; // clicked on meanwhile
    songs = answer.songs;
    invite();
    drawSongs();
    status(part("mix-status"), answer.problem ?? (songs.length > part("count").value / 2 ? "" : songs.length ? "Little is known around here, so the list is short. Blend in an artist from the map." : "None of these songs are on Spotify. Try an artist nearby."), Boolean(answer.problem));
  } catch (error) { if (mine === asked) status(part("mix-status"), error.message, true); } finally { if (mine === asked) part("songs").removeAttribute("aria-busy"); }
}

// From the file when it is here, else in Spotify's player.
const forPlayer = (song) => ({ ...songOf(song.track), ...song, id: song.track });

function drawSongs() {
  const fresh = songs.filter((song) => song.new).length;
  part("songs").replaceChildren(...songs.map((song) => {
    const track = forPlayer(song);
    const listen = element("button", { type: "button", className: "track-play", ariaLabel: `Play ${song.title}`, disabled: !playable(track), onclick: () => play(track, songs.map(forPlayer)) });
    const drop = element("button", { type: "button", className: "drop", textContent: "×", ariaLabel: `Leave out ${song.title}`, onclick: () => { songs = songs.filter((other) => other !== song); drawSongs(); } });
    const row = element("li", {}, [listen, cover(track), element("span", { className: "track-name" }, [element("strong", { textContent: song.title }), element("small", { textContent: song.artist })]), element("span", { className: "fresh", textContent: song.new ? "New" : "" }), drop]);
    row.dataset.song = song.track ?? song.spotify_id;
    row.onpointerenter = () => point(song.near, true);
    row.onpointerleave = () => point(song.near, false);
    return row;
  }));
  part("jump").hidden = !songs.length;
  part("jump").textContent = `See the ${plural(songs.length, "song")}`;
  part("submit").disabled = !songs.length;
  part("submit").textContent = found.spotify.makes_playlists ? "Create in Spotify" : "Allow in Spotify, then create";
  part("songs").dataset.facts = `${plural(songs.length, "song")}, ${fresh} new to you, ${length(songs.reduce((sum, song) => sum + song.duration_s, 0))}`;
  paint();
}

const point = (id, on) => circles.querySelector(`[data-artist="${CSS.escape(id)}"]`)?.classList.toggle("pointed", on);

part("make").addEventListener("submit", async (event) => {
  event.preventDefault();
  const name = part("make").elements.name.value.trim();
  if (!name || !songs.length) return;
  part("submit").disabled = true;
  try {
    if (!found.spotify.makes_playlists) {
      sessionStorage.setItem(DRAFT, JSON.stringify({ seeds, songs, name, blend: part("new").value, count: part("count").value }));
      const { url } = await api("/api/audio/spotify", { method: "POST", body: JSON.stringify({ page: "/audio/radio" }) });
      location.href = url;
      return;
    }
    status(part("mix-status"), "Creating your playlist…");
    const { url } = await api("/api/audio/radio/playlist", { method: "POST", body: JSON.stringify({ name, tracks: songs.map((song) => song.spotify_id) }) });
    status(part("mix-status"), `“${name}” is in your Spotify. `);
    part("mix-status").append(element("a", { href: url, target: "_blank", rel: "noopener", textContent: "Open it in Spotify" }));
  } catch (error) { status(part("mix-status"), error.message, true); }
  part("submit").disabled = false;
});

part("make").elements.name.addEventListener("input", ({ target }) => { named = Boolean(target.value.trim()); });
part("shuffle").addEventListener("click", () => mix());
part("clear").addEventListener("click", () => { seeds = []; named = false; mix(); view.fly(view.whole); });
part("new").addEventListener("change", () => mix());
part("count").addEventListener("change", () => mix());
part("surprise").addEventListener("click", () => {
  const known = nodes.filter((node) => node.songs.length && found.links.some(([a, b]) => nodes[a] === node || nodes[b] === node));
  const node = known[Math.floor(Math.random() * known.length)];
  toggle(node.id);
  visit(node);
});
part("whole").addEventListener("click", () => view.fly(view.whole));
for (const button of page.querySelectorAll("[data-zoom]")) button.addEventListener("click", () => view.zoom(Number(button.dataset.zoom)));

function visit(node) {
  const width = Math.min(view.whole.width, 620);
  const height = (width * view.whole.height) / view.whole.width;
  view.fly({ x: node.x - width / 2, y: node.y - height / 2, width, height });
}

part("search").addEventListener("change", ({ target }) => {
  const wanted = target.value.trim().toLowerCase();
  if (!wanted) return;
  const holds = (node) => node.songs.find((key) => title(songOf(key)).toLowerCase().includes(wanted));
  const node = nodes.find((one) => one.name.toLowerCase() === wanted) ?? nodes.find((one) => one.name.toLowerCase().includes(wanted)) ?? nodes.find(holds);
  target.setCustomValidity(node ? "" : "Not in your music, and not near it.");
  target.reportValidity();
  if (!node) return;
  visit(node);
  target.value = "";
  if (!seeds.includes(node.id)) toggle(node.id, node.name.toLowerCase().includes(wanted) ? undefined : holds(node));
});
part("search").addEventListener("input", ({ target }) => target.setCustomValidity(""));

function restore() {
  const draft = JSON.parse(sessionStorage.getItem(DRAFT) ?? "null");
  sessionStorage.removeItem(DRAFT);
  if (!draft || !draft.seeds.every((id) => byId.has(id))) return;
  ({ seeds, songs } = draft);
  named = true;
  part("make").elements.name.value = draft.name;
  part("new").value = draft.blend;
  part("count").value = draft.count;
  part("mix").hidden = false;
  part("empty-mix").hidden = true;
  part("seeds").replaceChildren(...seeds.map((id) => element("li", {}, [element("button", { type: "button", textContent: `${byId.get(id).name} ×`, onclick: () => toggle(id) })])));
  invite();
  drawSongs();
  status(part("mix-status"), found.spotify.makes_playlists ? "Spotify is ready. Create your playlist." : found.spotify.problem ?? "Spotify did not allow it yet.", !found.spotify.makes_playlists);
}

async function load() {
  const before = nodes.length;
  found = await api("/api/audio/radio");
  const own = found.artists.filter((artist) => artist.songs.length).length;
  part("invite").hidden = found.started || found.learning;
  part("view").hidden = !found.started;
  part("problem").hidden = !found.problem;
  part("problem").textContent = found.problem ?? "";
  part("summary").textContent = found.learning ? "Finding out who is played with whom. The map grows while you watch…"
    : found.started ? `${plural(Object.keys(found.songs).length, "song")} by ${plural(own, "artist")}, and ${found.artists.length - own} more to discover` : "Playlists that start from the music you love";
  if (found.started && !seeds.length) draw();
  if (found.learning) setTimeout(() => load().catch(fail), 4000);
  else if (!before) restore();
}

part("start").addEventListener("click", async () => {
  part("start").disabled = true;
  try { await api("/api/audio/radio", { method: "POST" }); await load(); } catch (error) { fail(error); } finally { part("start").disabled = false; }
});

const initial = location.pathname === "/audio/styles" ? "styles" : location.hash.slice(1);
tune(modes.find((button) => button.dataset.mode === initial)?.dataset.mode ?? "artists");
