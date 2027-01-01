// The Style tree page: the tree, moving around in it, and the songs of the branch or leaf the owner chose.

import { know, like, station } from "./similar.js";
import { bpm, title, trackRow } from "./tracks.js";
import { TRUNK, clusterRadius, layout, path } from "./tree.js";
import { api, element, plural } from "./ui.js";
import { Viewport, shape } from "./viewport.js";

const PAGE = 60;
const page = document.querySelector("[data-styles]");
const part = (name) => page.querySelector(`[data-${name}]`);
const svg = part("tree");
const view = new Viewport(svg);
const [wood, bark, foliage] = [shape("g", { class: "wood" }), shape("g", { class: "names" }), shape("g", { class: "leaves" })];
svg.append(wood, foliage, bark);

let library = new Map();
let found; // the server's answer
let tree; // its geometry
let whole; // the box around all of it
let chosen = null; // a style's id
let song = null; // a song's id
let shown = PAGE;
const drawn = new Map(); // song id: its leaf

const BASIS = { owner: "You placed it", folder: "From the folder you keep it in", title: "Its title says so", release: "Its releases are filed so on Discogs", sound: "Studio heard it", artists: "What its artist usually makes", guess: "A guess: most of your songs at this tempo are" };
const UNSURE = new Set(["artists", "guess"]);
const styleOf = (id) => tree.nodes.get(id);
const within = (id) => (leaf) => leaf.style === id || styleOf(leaf.style).family === id;
const songsOf = (id) => tree.leaves.filter(within(id)).map((leaf) => library.get(leaf.id)).filter(Boolean);
const tempo = ({ tempo: [low, high] }) => (high ? `${low} to ${high} BPM` : "Any tempo");

// Drawing

function draw() {
  tree = layout(found.styles, found.places);
  const nodes = [...tree.nodes.values()];
  const fork = { x: 0, y: 0, angle: 0 };
  wood.replaceChildren(
    shape("path", { d: `M0 ${TRUNK}C-6 ${TRUNK * 0.6} 4 ${TRUNK * 0.3} 0 0`, "stroke-width": 34 }),
    ...nodes.map((node) => {
      const family = node.id === node.family;
      const from = family ? fork : styleOf(node.family);
      const width = family ? 8 + 1.5 * Math.sqrt(node.all) : 2.5 + 0.9 * Math.sqrt(node.count);
      const limb = shape("path", { d: path(from, node), "stroke-width": width });
      limb.dataset.family = node.family;
      limb.classList.toggle("bare", !(node.all ?? node.count));
      return limb;
    }),
  );
  bark.replaceChildren(...nodes.map(nameTag));
  const ids = new Set(tree.leaves.map((leaf) => leaf.id));
  for (const [id, leaf] of drawn) if (!ids.has(id)) { leaf.remove(); drawn.delete(id); }
  for (const { id, place, style, x, y } of tree.leaves) {
    if (!drawn.has(id)) { drawn.set(id, shape("circle", { r: 5.6 })); foliage.append(drawn.get(id)); }
    const leaf = drawn.get(id);
    leaf.dataset.song = id;
    leaf.dataset.family = styleOf(style).family;
    leaf.classList.toggle("ring", UNSURE.has(place.basis));
    leaf.classList.toggle("guess", place.basis === "guess");
    leaf.style.transform = `translate(${x}px, ${y}px)`;
  }
  mark();
}

function nameTag(node) {
  const family = node.id === node.family;
  const reach = Math.max(clusterRadius(node.count), 5) + 16;
  const left = node.angle < 0;
  const text = shape("text", {}, [node.name]);
  if (node.count && !family) text.append(shape("tspan", { dx: 7 }, [String(node.count)]));
  if (family) {
    // A family's name stands beside its limb, level, where no leaf hangs.
    text.setAttribute("transform", `translate(${node.x * 0.72} ${node.y * 0.72 - 12})`);
    text.setAttribute("text-anchor", "middle");
  } else {
    const turn = (node.angle * 180) / Math.PI - 90;
    const [x, y] = [node.x + Math.sin(node.angle) * reach, node.y - Math.cos(node.angle) * reach];
    text.setAttribute("transform", `translate(${x} ${y}) rotate(${left ? turn + 180 : turn})`);
    text.setAttribute("text-anchor", left ? "end" : "start");
  }
  text.setAttribute("dominant-baseline", "central");
  text.dataset.style = node.id;
  text.dataset.family = node.family;
  text.classList.toggle("family", family);
  text.classList.toggle("bare", !(node.all ?? node.count));
  return text;
}

function mark() {
  const family = chosen && styleOf(chosen).family;
  svg.classList.toggle("focused", Boolean(chosen));
  for (const node of svg.querySelectorAll("[data-family]")) node.classList.toggle("near", node.dataset.family === family);
  for (const leaf of tree.leaves) drawn.get(leaf.id).classList.toggle("lit", leaf.id === song || (Boolean(chosen) && chosen !== family && leaf.style === chosen));
  for (const text of bark.children) text.classList.toggle("lit", text.dataset.style === chosen);
  const families = [...tree.nodes.values()].filter((node) => node.id === node.family);
  part("branches").replaceChildren(...[{ id: null, name: "Whole tree", all: tree.leaves.length }, ...families].map((node) => {
    const button = element("button", { type: "button", ariaPressed: String(node.id === family), onclick: () => choose(node.id) }, [node.name, element("small", { textContent: String(node.all) })]);
    if (node.id) button.dataset.family = node.id;
    return button;
  }));
}

// Moving around

const padded = ({ x, y, width, height }, by) => ({ x: x - by, y: y - by, width: width + 2 * by, height: height + 2 * by });

// Names reach past their styles by about this much, whichever way they are turned.
const NAME = 175;
function boxOf(family) {
  const nodes = [...tree.nodes.values()].filter((node) => !family || node.family === family);
  const points = nodes.flatMap((node) => {
    const reach = node.id === node.family ? 60 : clusterRadius(node.count) + NAME;
    return [{ x: node.x, y: node.y }, { x: node.x + Math.sin(node.angle) * reach, y: node.y - Math.cos(node.angle) * reach }];
  });
  if (!family) points.push({ x: 0, y: TRUNK });
  else for (const side of [-110, 110]) points.push({ x: styleOf(family).x * 0.72 + side, y: styleOf(family).y * 0.72 });
  const [xs, ys] = [points.map((point) => point.x), points.map((point) => point.y)];
  const [x, y] = [Math.min(...xs), Math.min(...ys)];
  return padded({ x, y, width: Math.max(...xs) - x, height: Math.max(...ys) - y }, 30);
}

svg.addEventListener("click", ({ target }) => {
  if (view.dragged) return;
  const { song: id, style, family } = target.closest("[data-song], [data-style], [data-family]")?.dataset ?? {};
  if (id) choose(found.places[id].styles[0][0], id);
  else if (style ?? family) choose(style ?? family);
});

const tip = part("tip");
svg.addEventListener("pointermove", (event) => {
  const track = library.get(event.target.dataset?.song);
  tip.hidden = !track;
  if (!track) return;
  const styles = found.places[track.id].styles.map(([id, share]) => `${styleOf(id).name} ${Math.round(share * 100)}%`).join(", ");
  tip.replaceChildren(element("strong", { textContent: title(track) }), element("span", { textContent: track.artist ?? "" }), element("small", { textContent: `${bpm(track.bpm)} BPM · ${styles}` }));
  const frame = svg.getBoundingClientRect();
  const x = event.clientX - frame.left;
  tip.style.left = `${Math.min(x + 14, frame.width - tip.offsetWidth - 4)}px`;
  tip.style.top = `${event.clientY - frame.top + 16}px`;
});
svg.addEventListener("pointerleave", () => { tip.hidden = true; });

// The chosen branch

function choose(style, id = null) {
  const family = style && styleOf(style).family;
  const before = chosen && styleOf(chosen).family;
  [chosen, song] = [style, id];
  mark();
  drawBranch();
  if (family !== before) view.fly(family ? boxOf(family) : whole);
}

function picker(track) {
  const place = found.places[track.id];
  const select = element("select", { ariaLabel: `Style of ${title(track)}` }, [
    element("option", { value: "", textContent: place ? "Move to…" : "Choose a style…" }),
    ...(place?.basis === "owner" ? [element("option", { value: "auto", textContent: "What Studio finds" })] : []),
    ...[...tree.nodes.values()].filter((node) => node.id === node.family).map((family) => element("optgroup", { label: family.name }, [...tree.nodes.values()].filter((node) => node.family === family.id && node.id !== "beyond-electronic").sort((a, b) => (b.id === family.id) - (a.id === family.id)).map((node) => element("option", { value: node.id, textContent: node.name })))),
  ]);
  select.addEventListener("change", async () => {
    try {
      const style = select.value === "auto" ? null : select.value;
      found = await api(`/api/audio/tracks/${encodeURIComponent(track.id)}/style`, { method: "PUT", body: JSON.stringify({ style }) });
      refresh();
      const now = found.places[track.id]?.styles[0][0] ?? null;
      if (place) choose(now, now && track.id);
    } catch (error) { fail(error); }
  });
  return select;
}

function drawBranch() {
  const panel = part("branch");
  panel.hidden = !chosen;
  part("view").classList.toggle("open", Boolean(chosen));
  if (!chosen) return;
  const node = styleOf(chosen);
  const songs = songsOf(chosen).sort((a, b) => (b.id === song) - (a.id === song) || (a.bpm ?? 999) - (b.bpm ?? 999));
  const picked = song && library.get(song);
  const children = [...tree.nodes.values()].filter((other) => other.family === node.id && other.id !== node.id);
  panel.replaceChildren(
    element("div", { className: "block-head" }, [element("h2", { textContent: node.name }), element("button", { type: "button", textContent: node.id === node.family ? "Whole tree" : `All ${styleOf(node.family).name}`, onclick: () => choose(node.id === node.family ? null : node.family) })]),
    element("p", { className: "hint", textContent: [node.about, `${tempo(node)}.`].filter(Boolean).join(" ") }),
    ...(songs.length && !picked ? [element("div", { className: "actions" }, [
      element("button", { type: "button", className: "primary", textContent: `Start ${node.name} radio`,
        onclick: () => station(songs, `${node.name} radio`) }),
      element("small", { className: "hint", textContent: "Use up to eight songs. Titles and artists go to ListenBrainz." }),
    ])] : []),
    ...(picked ? [element("div", { className: "picked" }, [
      element("strong", { textContent: title(picked) }),
      ...found.places[song].styles.map(([id, share]) => { const bar = element("div", { className: "share" }, [element("span", { textContent: styleOf(id).name }), element("i"), element("small", { textContent: `${Math.round(share * 100)}%` })]); bar.style.setProperty("--share", share); bar.dataset.family = styleOf(id).family; return bar; }),
      element("p", { className: "hint", textContent: `${BASIS[found.places[song].basis]}.` }), element("div", { className: "actions" }, [element("button", { type: "button", className: "primary", textContent: "Find similar songs", onclick: () => like(picked) }), picker(picked)]),
    ])] : []),
    ...(children.length && !picked ? [element("div", { className: "twigs" }, children.map((child) => element("button", { type: "button", className: child.count ? "" : "bare", onclick: () => choose(child.id) }, [child.name, element("small", { textContent: String(child.count) })])))] : []),
    songs.length ? element("ul", { className: "track-list narrow" }, songs.map((track) => { const row = trackRow(track, { queue: () => songs }); row.classList.toggle("chosen", track.id === song); return row; }))
      : element("p", { className: "hint", textContent: "None of your songs are here yet: a style to discover." }),
  );
}

function drawUnplaced() {
  const songs = found.songs.filter((id) => !found.places[id]).map((id) => library.get(id)).filter(Boolean).sort((a, b) => b.plays - a.plays);
  part("unplaced").hidden = !songs.length || found.growing || !found.grown;
  page.querySelector("#unplaced-title").textContent = `${plural(songs.length, "song")} without a place`;
  part("unplaced-tracks").replaceChildren(...songs.slice(0, shown).map((track) => { const row = trackRow(track, { queue: () => songs }); row.querySelector(".track-note").replaceChildren(picker(track)); return row; }));
  part("more").hidden = songs.length <= shown;
}

function summary() {
  const { names, files, artists } = found.waiting;
  const parts = [`${tree.leaves.length} of ${plural(found.songs.length, "song")} on the tree`];
  if (found.growing) parts.push([names && `finding the names of ${plural(names, "file")}`, files && `listening to ${plural(files, "more song")}`, artists && `looking up ${plural(artists, "artist")}`].filter(Boolean).join(", ") || "finishing");
  for (const [drive, count] of Object.entries(found.away)) parts.push(`${count} more to hear once the drive ${drive} is plugged in`);
  part("summary").textContent = parts.join(" · ");
}

function refresh() {
  draw();
  const first = !whole;
  whole = boxOf(null);
  view.whole = whole;
  if (first) view.show(whole);
  else if (!chosen && !view.dragged) view.fly(whole);
  if (!part("invite").dataset.ready) {
    part("invite").open = !Object.keys(found.places).length;
    part("invite").dataset.ready = "true";
  }
  part("invite").hidden = found.grown || found.growing;
  part("problem").hidden = !found.problem;
  part("problem").textContent = found.problem ?? "";
  summary();
  drawUnplaced();
}

const fail = (error) => { part("problem").hidden = false; part("problem").textContent = error.message; };

async function load() {
  found = await api("/api/audio/styles");
  know(library);
  refresh();
  if (found.growing) setTimeout(() => load().catch(fail), 2500);
  else drawBranch();
}

part("grow").addEventListener("click", async () => {
  part("grow").disabled = true;
  try { await api("/api/audio/styles", { method: "POST" }); await load(); } catch (error) { fail(error); } finally { part("grow").disabled = false; }
});
part("more").addEventListener("click", () => { shown += PAGE; drawUnplaced(); });

try {
  library = new Map((await api("/api/audio")).tracks.map((track) => [track.id, track]));
  await load();
} catch (error) { fail(error); }
