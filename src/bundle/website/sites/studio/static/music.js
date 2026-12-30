// The Music page: the library, what still needs cues, the way back to rekordbox, and Spotify's names.

import { start } from "./downloads.js";
import { lastFile, written } from "./exports.js";
import { finder, title, trackRow } from "./tracks.js";
import { api, element, plural, status } from "./ui.js";

const PAGE = 60;
const AHEAD = 1200; // pixels below the screen kept filled
const LAYOUT = "studio-music-layout";
const page = document.querySelector("[data-music]");
const part = (name) => page.querySelector(`[data-${name}]`);
let tracks = [];
let list = []; // the songs that match, in order
let filter = "all";
let playlist = null; // the open Spotify playlist's tracks, in its order
let waits = 0;
let listening;

const FILTERS = {
  all: () => true,
  available: (track) => track.available,
  bare: (track) => track.source === "file" && track.cues === 0,
  spotify: (track) => track.source === "spotify",
  edit: (track) => track.source === "edit",
};
const wheel = (track) => (track.camelot ? parseInt(track.camelot, 10) * 2 + track.camelot.endsWith("B") : 99);
const SORTS = {
  plays: (a, b) => b.plays - a.plays || title(a).localeCompare(title(b)),
  title: (a, b) => title(a).localeCompare(title(b)),
  bpm: (a, b) => (a.bpm ?? 999) - (b.bpm ?? 999),
  key: (a, b) => wheel(a) - wheel(b) || (a.bpm ?? 0) - (b.bpm ?? 0),
};

const note = (track) => {
  if (track.source === "spotify") return track.id ? "" : "Not in rekordbox yet ·";
  const cues = track.cues ? plural(track.cues, "cue") : "No cues";
  if (track.available) return track.estimated && track.bpm ? `${cues} · tempo found by Studio` : cues;
  return `${cues} · ${track.drive ? `on ${track.drive}` : "file not found"}`;
};

function draw() {
  const found = (playlist ?? tracks).filter(FILTERS[filter]).filter(finder(part("search").value));
  if (!playlist) found.sort(SORTS[part("sort").value]);
  part("sort").disabled = Boolean(playlist);
  list = found;
  part("tracks").replaceChildren();
  part("empty").hidden = found.length > 0;
  grow();
}

// The next rows, whenever the end of the list comes near.
function grow() {
  const from = part("tracks").children.length;
  part("tracks").append(...list.slice(from, from + PAGE).map((track) => trackRow(track, { note: note(track), queue: () => list })));
  if (part("tracks").children.length < list.length && part("more").getBoundingClientRect().top < innerHeight + AHEAD) requestAnimationFrame(grow);
}
new IntersectionObserver(([end]) => { if (end.isIntersecting) grow(); }, { rootMargin: `${AHEAD}px` }).observe(part("more"));

function lay(layout) {
  localStorage.setItem(LAYOUT, layout);
  part("tracks").classList.toggle("covers", layout === "covers");
  for (const button of part("layout").children) button.setAttribute("aria-pressed", String(button.value === layout));
  grow();
}

function drawPrep({ to_prepare: waiting, prepared }) {
  part("prep").hidden = !waiting;
  part("prep").textContent = `Prepare ${plural(waiting, "track")}`;
  page.querySelector("#prep-title").textContent = waiting ? `${plural(waiting, "track")} without cues` : `${plural(prepared, "track")} ready for rekordbox`;
  part("prep-text").textContent = waiting
    ? "Studio can place them from rekordbox's own phrases: mix in, drop, break, second drop and mix out. Tracks that already have cues are left alone."
    : "Export them, then import the file in rekordbox. Your library changes only when you import.";
  part("prepare").hidden = !waiting;
  part("prepare").classList.toggle("primary", waiting > 0);
}

function drawSpotify({ connected, problem, client_id: clientId, reads_playlists: allowed, makes_playlists: makes, playlists = [] }) {
  const own = tracks.filter(FILTERS.spotify);
  part("spotify").hidden = !own.length && !connected;
  part("spotify").textContent = problem ? "Spotify needs you" : connected ? "Spotify" : "Connect Spotify";
  part("spotify").classList.toggle("attention", Boolean(problem));
  part("spotify-form").hidden = connected;
  if (clientId) part("spotify-form").elements.client_id.value = clientId;
  part("disconnect").hidden = !connected;
  part("allow").hidden = !connected || allowed === undefined || (allowed && makes);
  part("allow").textContent = allowed ? "Allow new playlists" : "Allow playlists";
  part("spotify-title").textContent = connected ? "Spotify is connected" : "Connect your Spotify";
  const state = allowed === undefined ? "Studio was updated after it started. Restart it to see your playlists."
    : allowed ? "Choose a playlist in the list below. You can listen here; to mix these tracks, load them in rekordbox."
      : "Your tracks have their names. One more click lets Studio read your playlists and Liked Songs, and make new ones from the Radio page.";
  part("spotify-text").textContent = connected ? state
    : `Bring in your playlists and Liked Songs, and the artists of the ${plural(own.length, "Spotify track")} you use in rekordbox. You do this once.`;
  status(part("spotify-status"), problem ?? "", Boolean(problem));
  part("playlist-field").hidden = !playlists.length;
  const chosen = part("playlist").value;
  part("playlist").replaceChildren(element("option", { value: "", textContent: "All my music" }), ...playlists.map(({ id, name, total }) => element("option", { value: id, textContent: total == null ? name : `${name} (${total})` })));
  part("playlist").value = chosen;
  // Names and playlists arrive while the page is open.
  const waiting = own.some((track) => track.title == null) || (allowed && !playlists.length);
  if (!problem && waits < 30 && waiting) { waits += 1; setTimeout(load, 2000); }
}

async function openPlaylist() {
  const { value } = part("playlist");
  status(part("playlist-status"), value ? "Reading the playlist from Spotify…" : "");
  try {
    playlist = value ? await api(`/api/audio/spotify/playlists/${encodeURIComponent(value)}`) : null;
    const ready = playlist?.filter((track) => track.bpm).length;
    status(part("playlist-status"), playlist ? `${ready} of ${plural(playlist.length, "track")} have their tempo and key from rekordbox. Load the others there once to get theirs.` : "");
  } catch (error) { status(part("playlist-status"), error.message, true); }
  draw();
}

async function load() {
  const library = await api("/api/audio");
  tracks = library.tracks;
  part("problem").hidden = library.rekordbox.connected;
  part("problem").textContent = library.rekordbox.connected ? "" : `${library.rekordbox.problem} Open Studio on the computer where you use rekordbox.`;
  part("summary").textContent = tracks.length ? `${plural(tracks.length, "track")}, ${tracks.filter((track) => track.available).length} on this computer now${library.listening ? `. Finding the beat of ${plural(library.listening, "song")}…` : ""}` : "";
  clearTimeout(listening);
  if (library.listening) listening = setTimeout(load, 5000);
  drawPrep(library);
  drawExport().catch((error) => { part("export").hidden = false; status(part("export-status"), `${error.message} If Studio was just updated, restart it.`, true); });
  drawSpotify(library.spotify);
  draw();
}

async function run(button, work) {
  button.disabled = true;
  try { await work(); } catch (error) { status(part("prep-status"), error.message, true); } finally { button.disabled = false; }
}

part("search").addEventListener("input", draw);
part("sort").addEventListener("change", draw);
part("playlist").addEventListener("change", openPlaylist);
part("copy").addEventListener("click", async () => { await navigator.clipboard.writeText(part("redirect").textContent); part("copy").textContent = "Copied"; });
part("layout").addEventListener("click", ({ target }) => { if (target.value) lay(target.value); });
lay(localStorage.getItem(LAYOUT) ?? "list");
for (const name of ["spotify", "prep", "export"]) part(name).addEventListener("click", () => part(`${name}-sheet`).showModal());
document.addEventListener("keydown", (event) => {
  if (event.key !== "/" || event.target.closest("input, textarea, select, dialog")) return;
  event.preventDefault();
  part("search").focus();
});
part("filter").addEventListener("click", ({ target }) => {
  if (!target.value) return;
  filter = target.value;
  for (const button of part("filter").children) button.setAttribute("aria-pressed", String(button === target));
  draw();
});
part("prepare").addEventListener("click", () => run(part("prepare"), async () => {
  status(part("prep-status"), "Reading the phrases of every track…");
  const { prepared } = await api("/api/audio/prepare", { method: "POST" });
  await load();
  status(part("prep-status"), prepared ? `Cues placed in ${plural(prepared, "track")}. Open any of them to adjust.` : "rekordbox found no phrases in the remaining tracks, so their cues are yours to set.");
}));

// The export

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
    await load();
  } catch (error) { status(part("export-status"), error.message, true); }
  part("write").disabled = !chosen().length;
});

async function signIn() {
  try {
    const { url } = await api("/api/audio/spotify", { method: "POST", body: JSON.stringify({ client_id: part("spotify-form").elements.client_id.value }) });
    location.href = url;
  } catch (error) { status(part("spotify-status"), error.message, true); }
}
part("spotify-form").addEventListener("submit", (event) => { event.preventDefault(); signIn(); });
part("allow").addEventListener("click", signIn);
part("disconnect").addEventListener("click", async () => { await api("/api/audio/spotify", { method: "DELETE" }); await load(); });

start(load);
load().catch((error) => { part("problem").hidden = false; part("problem").textContent = error.message; });
