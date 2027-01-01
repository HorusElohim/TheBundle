// The Radio page: all music as a map of artists, a playlist that grows from the ones clicked, and its way into Spotify.

import { playlistThunder } from "./video-links.js";
import { boxOf, dots, layout } from "./map.js";
import { mark } from "./player.js";
import { keep } from "./selection.js";
import { trackRow, title } from "./tracks.js";
import { api, element, plural, status } from "./ui.js";
import { Viewport, shape } from "./viewport.js";

const page = document.querySelector("[data-radio]");
const part = (name) => page.querySelector(`[data-${name}]`);
const svg = part("map");
const view = new Viewport(svg);
const [wires, circles, names] = [shape("g", { class: "wires" }), shape("g", { class: "circles" }), shape("g", { class: "map-names" })];
svg.append(wires, circles, names);

let found; // the server's answer
let links = [];
let nodes = []; // the artists, placed
let byId = new Map();
let guests = []; // artists of the playlist who are not on the map otherwise
let seeds = [];
let songs = []; // the playlist
let asked = 0;
let lookup = 0;
const branches = new Map();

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
  const people = [...found.artists];
  const indices = new Map(people.map(({ id }, index) => [id, index]));
  const add = (artist) => {
    if (!indices.has(artist.id)) indices.set(artist.id, people.push({ ...artist, songs: [] }) - 1);
    return indices.get(artist.id);
  };
  const edges = new Map();
  const link = (a, b, weight) => edges.set(`${Math.min(a, b)}:${Math.max(a, b)}`, [a, b, weight]);
  for (const [a, b, weight] of found.links) link(a, b, weight);
  for (const { artist, neighbours, weights } of branches.values()) {
    const index = add(artist);
    for (const neighbour of neighbours) link(index, add(neighbour), weights[neighbour.id]);
  }
  for (const id of seeds) if (byId.has(id)) add(byId.get(id));
  links = [...edges.values()];
  nodes = layout(people, links);
  part("surprise").hidden = !nodes.length;
  part("invite").classList.toggle("compact", branches.size > 0);
  if (!found.learning && branches.size) {
    const own = nodes.filter((node) => node.songs.length).length;
    part("summary").textContent = `${plural(own, "library artist")} · ${plural(nodes.length - own, "artist")} to explore`;
  }
  part("view").hidden = !found.started && !nodes.length;
  if (!nodes.length) return;
  byId = new Map(nodes.map((node) => [node.id, node]));
  view.whole = boxOf(nodes, 60, 95);
  part("search").list.replaceChildren(...nodes.map((node) => element("option", { value: node.name })));
  view.show(view.whole);
  invite();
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
  wires.replaceChildren(...links.map(([a, b]) => line(nodes[a], nodes[b], "")), ...(seeds.length ? lit.map((node) => line(nearest(node), node, "beam")) : []));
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
  lookup++;
  status(part("branch-status"), "");
  const guest = guests.find((one) => one.id === id);
  if (guest && !byId.has(id)) { nodes.push(guest); byId.set(id, guest); }
  if (first) seeds = [id];
  else seeds = seeds.includes(id) ? seeds.filter((seed) => seed !== id) : [...seeds, id].slice(-8);
  if (seeds.includes(id) && !byId.get(id).songs.length && !branches.has(id)) {
    asked++;
    expand({ artist: id }, false);
  } else mix(first);
}

async function mix(first) {
  const mine = ++asked;
  part("mix").hidden = !seeds.length;
  part("empty-mix").hidden = seeds.length > 0;
  part("seeds").replaceChildren(...seeds.map((id) => {
    const name = byId.get(id).name;
    return element("li", {}, [
      element("button", { type: "button", textContent: `${name} ×`, ariaLabel: `Take out ${name}`, onclick: () => toggle(id) }),
      element("button", { type: "button", className: "expand", textContent: "Expand", ariaLabel: `Expand ${name}`, onclick: () => expand({ artist: id }, false) }),
    ]);
  }));
  if (!seeds.length) { songs = []; guests = []; part("jump").hidden = true; paint(); return; }
  paint();
  part("add-radio").disabled = thunder.disabled = true;
  part("songs").setAttribute("aria-busy", "true");
  status(part("mix-status"), "Finding songs that fit…");
  try {
    const settings = { artists: seeds, new: music.valueAsNumber / 100, new_artists: newcomers.valueAsNumber / 100,
      count: Number(part("count").value), first: first ?? null };
    const answer = await api("/api/audio/radio/mix", { method: "POST", body: JSON.stringify(settings) });
    if (mine !== asked) return; // clicked on meanwhile
    songs = answer.songs;
    invite();
    drawSongs();
    const short = songs.length ? "Short mix. Blend in another artist for more songs." : "No matches with these settings. Try Explore or choose another artist.";
    status(part("mix-status"), answer.problem ?? (songs.length < Number(part("count").value) ? short : ""), Boolean(answer.problem));
  } catch (error) {
    if (mine === asked) {
      songs = []; guests = [];
      drawSongs();
      status(part("mix-status"), error.message, true);
    }
  } finally { if (mine === asked) part("songs").removeAttribute("aria-busy"); }
}

// From the file when it is here, else in Spotify's player.
const forPlayer = (song) => ({ ...songOf(song.track), ...song, id: songOf(song.track)?.id || null });

function drawSongs() {
  const fresh = songs.filter((song) => song.new).length;
  const discoveries = new Set(songs.filter((song) => song.new_artist).map((song) => song.near)).size;
  part("songs").replaceChildren(...songs.map((song) => {
    const track = forPlayer(song);
    const drop = element("button", { type: "button", className: "drop", textContent: "×", ariaLabel: `Dismiss ${song.title}`, onclick: () => { songs = songs.filter((other) => other !== song); drawSongs(); } });
    const row = trackRow(track, { variant: "suggestion", note: song.new_artist ? "New artist" : song.new ? "New song" : "", tools: [drop], queue: () => songs.map(forPlayer) });
    row.onpointerenter = () => point(song.near, true);
    row.onpointerleave = () => point(song.near, false);
    return row;
  }));
  part("jump").hidden = !songs.length;
  part("jump").textContent = `See the ${plural(songs.length, "song")}`;
  part("add-radio").disabled = thunder.disabled = !songs.length;
  part("songs").dataset.facts = `${plural(songs.length, "song")}, ${fresh} new · ${plural(discoveries, "new artist")} · ${length(songs.reduce((sum, song) => sum + song.duration_s, 0))}`;
  paint();
}

const point = (id, on) => circles.querySelector(`[data-artist="${CSS.escape(id)}"]`)?.classList.toggle("pointed", on);

const playlistTracks = () => songs.map(forPlayer);
const thunder = playlistThunder(playlistTracks);
part("add-radio").after(thunder);
part("add-radio").onclick = () => keep(playlistTracks(), `${seeds.map((id) => byId.get(id).name).join(" + ")} radio`);
part("shuffle").addEventListener("click", () => mix());
part("clear").addEventListener("click", () => {
  lookup++;
  status(part("branch-status"), "");
  seeds = [];
  mix();
  view.fly(view.whole);
});
const music = part("new"), newcomers = part("new-artists");
const presets = page.querySelectorAll("[data-preset]");
function balance() {
  newcomers.disabled = !music.valueAsNumber;
  for (const button of presets) button.setAttribute("aria-pressed", String([music, newcomers].every((field) => field.value === button.dataset.preset)));
  part("balance").textContent = newcomers.disabled ? "Library songs only." : `${music.value}% new music · ${newcomers.value}% of it by artists outside your library.`;
}
function preset(value) {
  music.value = newcomers.value = value;
  balance();
}
for (const button of presets) button.onclick = () => { preset(button.dataset.preset); mix(); };
for (const field of [music, newcomers].filter(Boolean)) {
  field.oninput = balance;
  field.onchange = () => mix();
}
if (newcomers) balance();
part("count").addEventListener("change", () => mix());
part("surprise").addEventListener("click", () => {
  const current = new Set(seeds);
  const nearby = new Set(current);
  for (const [a, b] of links) {
    if (current.has(nodes[a].id)) nearby.add(nodes[b].id);
    if (current.has(nodes[b].id)) nearby.add(nodes[a].id);
  }
  const other = nodes.filter((node) => !current.has(node.id) && node.ties);
  const distant = other.filter((node) => !nearby.has(node.id));
  const choices = distant.length ? distant : other.length ? other : nodes.filter((node) => !current.has(node.id));
  if (!choices.length) return status(part("branch-status"), "Search for another artist to grow this map.");
  const node = choices[Math.floor(Math.random() * choices.length)];
  preset(50);
  seeds = [];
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

async function expand(body, start) {
  const mine = ++lookup;
  const message = part("branch-status");
  status(message, "Looking for artists played together…");
  try {
    const branch = await api("/api/audio/radio/expand", { method: "POST", body: JSON.stringify(body) });
    if (lookup !== mine) return;
    const { artist, neighbours } = branch;
    branches.set(artist.id, branch);
    if (body.artist && body.artist !== artist.id) seeds = [...new Set(seeds.map((id) => id === body.artist ? artist.id : id))];
    if (start) {
      seeds = [artist.id];
      part("search").value = "";
      if (!music.valueAsNumber) preset(50);
    }
    draw();
    const messageText = neighbours.length ? `${artist.name} · ${plural(neighbours.length, "related artist")} on the map.` : `No related artists found for ${artist.name}.`;
    status(message, branch.problem || messageText);
    visit(byId.get(artist.id));
    mix();
  } catch (error) {
    if (lookup !== mine) return;
    status(message, error.message, true);
    if (!start) mix();
  }
}

part("artist-search")?.addEventListener("submit", async (event) => {
  event.preventDefault();
  const name = part("search").value.trim();
  if (!name) return;
  await artists;
  if (!found?.artist_discovery) return fail(new Error("Restart Studio and reload this page to enable artist discovery."));
  const wanted = name.toLowerCase();
  const artist = nodes.find((one) => one.name.toLowerCase() === wanted);
  const holds = (node) => node.songs.find((key) => title(songOf(key)).toLowerCase() === wanted);
  const node = artist ?? nodes.find(holds);
  if (!node) return expand({ name }, true);
  visit(node);
  part("search").value = "";
  if (!seeds.includes(node.id)) toggle(node.id, artist ? undefined : holds(node));
});

async function load() {
  found = await api("/api/audio/radio");
  if (!found.artist_discovery || !newcomers) {
    part("search").disabled = true;
    throw new Error("Restart Studio and reload this page to enable artist discovery.");
  }
  const own = found.artists.filter((artist) => artist.songs.length).length;
  part("invite").hidden = found.started || found.learning;
  part("view").hidden = !found.started && !branches.size;
  part("problem").hidden = !found.problem;
  part("problem").textContent = found.problem ?? "";
  part("summary").textContent = found.learning ? "Finding out who is played with whom. The map grows while you watch…"
    : found.started ? `${plural(Object.keys(found.songs).length, "song")} by ${plural(own, "artist")}, and ${found.artists.length - own} more to discover` : "Playlists that start from the music you love";
  if (found.started && (!seeds.length || !found.learning)) draw();
  if (found.learning) setTimeout(() => load().catch(fail), 4000);
}

part("start").addEventListener("click", async () => {
  part("start").disabled = true;
  try { await api("/api/audio/radio", { method: "POST" }); await load(); } catch (error) { fail(error); } finally { part("start").disabled = false; }
});

const initial = location.pathname === "/audio/styles" ? "styles" : location.hash.slice(1);
tune(modes.find((button) => button.dataset.mode === initial)?.dataset.mode ?? "artists");
