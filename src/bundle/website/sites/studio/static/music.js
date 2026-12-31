// The Music page: the library, the decks its songs load on, what still needs cues, the way back to rekordbox, and
// Spotify's names.

import { playlistThunder } from "./video-links.js";
import { shortcut } from "./audio-keys.js";
import { crate, deckButtons, loadDecks } from "./booth.js";
import { syncRows, updateRow } from "./rows.js";
import { forgetSpotify, keep } from "./selection.js";
import { finder, forPractice, keyOf, title, trackRow } from "./tracks.js";
import { api, day, element, plural, status } from "./ui.js";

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
let wanted = new URLSearchParams(location.search); // songs another page asked to load, by deck

const FILTERS = {
  all: () => true,
  available: (track) => track.available,
  bare: (track) => track.source === "file" && track.cues === 0,
  spotify: (track) => Boolean(track.spotify_id),
  edit: (track) => track.source === "edit",
};
const wheel = (track) => (track.camelot ? parseInt(track.camelot, 10) * 2 + track.camelot.endsWith("B") : 99);
const SORTS = {
  plays: (a, b) => b.plays - a.plays || title(a).localeCompare(title(b)),
  played_at: (a, b) => (b.played_at ?? "").localeCompare(a.played_at ?? "") || SORTS.plays(a, b),
  title: (a, b) => title(a).localeCompare(title(b)),
  bpm: (a, b) => (a.bpm ?? 999) - (b.bpm ?? 999),
  key: (a, b) => wheel(a) - wheel(b) || (a.bpm ?? 0) - (b.bpm ?? 0),
};

const note = (track) => {
  if (!playlist && part("sort").value === "played_at" && track.played_at) return `Last played: ${day(track.played_at)}`;
  if (track.local?.drive) return `Plug in ${track.local.drive}`;
  if (track.source === "spotify" && playlist) return "No local file";
  if (track.source === "spotify") return track.id ? "" : "Not in rekordbox yet";
  const cues = track.cues ? plural(track.cues, "cue") : "No cues";
  if (track.available) return track.estimated && track.bpm ? `${cues} · tempo found by Studio` : cues;
  return cues;
};

function draw() {
  const found = (playlist ?? tracks).filter(FILTERS[filter]).filter(finder(part("search").value));
  if (!playlist) found.sort(SORTS[part("sort").value]);
  part("sort").disabled = Boolean(playlist);
  list = crate.songs = found;
  part("empty").hidden = found.length > 0 || playlist?.length === 0;
  const count = Math.max(PAGE, part("tracks").childElementCount);
  syncRows(part("tracks"), list.slice(0, count), rowKey, (row, track) => drawRow(row, track));
  fill();
}

// A playlist can include the same recording twice.
const rowKey = (track, index) => playlist ? `${index}:${keyOf(track)}` : keyOf(track);
function musicRow(track) {
  const row = trackRow(track, { note: note(track), queue: () => list, tools: deckButtons(track) });
  row.classList.toggle("chosen", Boolean(crate.chosen) && track.id === crate.chosen.id);
  return row;
}
// The note depends on the sort too, so it is part of what decides whether a row is drawn again.
const drawRow = (row, track) => updateRow(row, { ...track, note: note(track) }, () => musicRow(track));

// The controller's BROWSE knob: rows are made as they are needed, so make them as far as the chosen song.
crate.reveal = (song) => {
  const index = list.findIndex((track) => track.id === song.id);
  while (part("tracks").childElementCount <= index) append();
  [...part("tracks").children].forEach((row, at) => row.classList.toggle("chosen", at === index));
  part("tracks").children[index]?.scrollIntoView({ block: "center" });
};

function fill() {
  const count = part("tracks").childElementCount;
  if (count >= list.length || part("more").getBoundingClientRect().top >= innerHeight + AHEAD) return;
  append();
  requestAnimationFrame(fill);
}

function append() {
  const count = part("tracks").childElementCount;
  const batch = list.slice(count, count + PAGE).map((track, offset) => {
    const row = drawRow(null, track);
    row.dataset.key = rowKey(track, count + offset);
    return row;
  });
  part("tracks").append(...batch);
}

new IntersectionObserver(([end]) => { if (end.isIntersecting) fill(); }, { rootMargin: `${AHEAD}px` }).observe(part("more"));

function lay(layout) {
  localStorage.setItem(LAYOUT, layout);
  part("tracks").classList.toggle("covers", layout === "covers");
  for (const button of part("layout").children) button.setAttribute("aria-pressed", String(button.value === layout));
  fill();
}

function drawPrep({ to_prepare: waiting, prepared }) {
  part("prep").hidden = !waiting;
  part("prep").textContent = `Prepare ${plural(waiting, "track")}`;
  page.querySelector("#prep-title").textContent = waiting ? `${plural(waiting, "track")} without cues` : `${plural(prepared, "track")} ready for rekordbox`;
  part("prep-text").textContent = waiting
    ? "Studio can place them from rekordbox's own phrases: mix in, drop, break, second drop and mix out. Tracks that already have cues are left alone."
    : "Export them on the Export page, then import the file in rekordbox. Your library changes only when you import.";
  part("prepare").hidden = !waiting;
  part("prepare").classList.toggle("primary", waiting > 0);
}

function drawSpotify({ connected, problem, client_id: clientId, reads_playlists: allowed, makes_playlists: makes, playlists = [] }) {
  const own = tracks.filter(FILTERS.spotify);
  part("spotify").textContent = problem ? "Reconnect Spotify" : connected ? "Spotify" : "Connect Spotify";
  part("spotify").classList.toggle("attention", Boolean(problem));
  part("spotify-form").hidden = connected;
  if (clientId) part("spotify-form").elements.client_id.value = clientId;
  part("disconnect").hidden = !connected;
  part("allow").hidden = !connected || allowed === undefined || (allowed && makes);
  part("allow").textContent = allowed ? "Allow new playlists" : "Allow playlists";
  part("spotify-title").textContent = connected ? "Spotify is connected" : "Connect your Spotify";
  const state = allowed === undefined ? "Studio was updated after it started. Restart it to see your playlists."
    : allowed ? "Choose a playlist. Studio looks for your own files for the decks and rekordbox hot cues."
      : "Your tracks have their names. One more click lets Studio read your playlists and Liked Songs, and make new ones from your shared playlist.";
  part("spotify-text").textContent = connected ? state
    : `Bring in your playlists and Liked Songs, and the artists of the ${plural(own.length, "Spotify track")} you use in rekordbox. You do this once.`;
  status(part("spotify-status"), problem ?? "", Boolean(problem));
  part("playlist-field").hidden = !playlists.length;
  const chosen = part("playlist").value;
  part("playlist").replaceChildren(element("option", { value: "", textContent: "All my music" }), ...playlists.map(({ id, name, total }) => element("option", { value: id, textContent: total == null ? name : `${name} (${total})` })));
  part("playlist").value = chosen;
  if (chosen && !part("playlist").value) openPlaylist();
  // Names and playlists arrive while the page is open.
  const waiting = own.some((track) => track.title == null) || (allowed && !playlists.length);
  if (!problem && waits < 30 && waiting) { waits += 1; setTimeout(load, 2000); }
}

let reading = 0; // A slower, earlier selection must not replace the current one.
async function openPlaylist() {
  const { value } = part("playlist");
  const request = ++reading;
  playlist = value ? [] : null;
  part("recover").hidden = true;
  status(part("folder-status"), "");
  status(part("playlist-status"), value ? "Checking your library and New songs…" : "");
  draw();
  if (!value) return;
  try {
    const songs = await api(`/api/audio/spotify/playlists/${encodeURIComponent(value)}`);
    if (request !== reading) return;
    if (songs.length && !("local" in songs[0])) throw new Error("Restart Studio to check your files.");
    playlist = songs.map((song) => song.local?.available ? { ...song.local, spotify_id: song.spotify_id } : song);
    const ready = playlist.filter(FILTERS.available);
    const missing = ready.length < playlist.length;
    const hint = missing ? " Add your audio files to New songs, then check again." : "";
    status(part("playlist-status"), playlist.length ? `${ready.length} of ${plural(playlist.length, "track")} on this computer.${hint}` : "This playlist is empty.");
    part("recover").hidden = !playlist.length;
    part("folder").hidden = !missing;
    part("cue-export").href = `/audio/export?playlist=${encodeURIComponent(value)}`;
    const [first, second] = new Map(ready.filter(forPractice).map((track) => [track.id, track])).values();
    part("practise").hidden = !first;
    part("practise").onclick = () => loadDecks({ 1: first, 2: second });
    draw();
    await load(); // Keep All my music and its counts in step with newly indexed files.
  } catch (error) {
    if (request === reading) status(part("playlist-status"), error.message, true);
  }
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
  drawSpotify(library.spotify);
  draw();
  const [first, second] = ["deck1", "deck2"].map((name) => tracks.find((track) => track.id === wanted.get(name)));
  wanted = new URLSearchParams();
  if (first || second) loadDecks({ 1: first, 2: second });
}

async function run(button, work) {
  button.disabled = true;
  try { await work(); } catch (error) { status(part("prep-status"), error.message, true); } finally { button.disabled = false; }
}

part("search").addEventListener("input", draw);
part("sort").addEventListener("change", draw);
part("playlist").addEventListener("change", openPlaylist);
part("add-playlist").after(playlistThunder(() => playlist));
part("add-playlist").onclick = () => keep(playlist, part("playlist").selectedOptions[0].textContent);
part("recheck").addEventListener("click", openPlaylist);
part("folder").addEventListener("click", async () => {
  try {
    await api("/api/audio/folder", { method: "POST" });
    status(part("folder-status"), "Once your files have finished copying, wait two seconds and check again.");
  } catch (error) { status(part("folder-status"), error.message, true); }
});
part("copy").addEventListener("click", async () => { await navigator.clipboard.writeText(part("redirect").textContent); part("copy").textContent = "Copied"; });
part("layout").addEventListener("click", ({ target }) => { if (target.value) lay(target.value); });
lay(localStorage.getItem(LAYOUT) ?? "list");
for (const name of ["spotify", "prep"]) part(name).addEventListener("click", () => part(`${name}-sheet`).showModal());
shortcut("v", "List or covers", () => lay(part("tracks").classList.contains("covers") ? "list" : "covers"));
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

async function signIn() {
  try {
    const { url } = await api("/api/audio/spotify", { method: "POST", body: JSON.stringify({ client_id: part("spotify-form").elements.client_id.value }) });
    location.href = url;
  } catch (error) { status(part("spotify-status"), error.message, true); }
}
part("spotify-form").addEventListener("submit", (event) => { event.preventDefault(); signIn(); });
part("allow").addEventListener("click", signIn);
part("disconnect").addEventListener("click", async () => { await api("/api/audio/spotify", { method: "DELETE" }); forgetSpotify(); await load(); });

load().catch((error) => { part("problem").hidden = false; part("problem").textContent = error.message; });
