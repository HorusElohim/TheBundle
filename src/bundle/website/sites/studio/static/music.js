// The Music page: the library, what still needs cues, the way back to rekordbox, and Spotify's names.

import { finder, title, trackRow } from "./tracks.js";
import { api, element, plural, status } from "./ui.js";

const PAGE = 100;
const page = document.querySelector("[data-music]");
const part = (name) => page.querySelector(`[data-${name}]`);
let tracks = [];
let shown = PAGE;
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
  part("tracks").replaceChildren(...found.slice(0, shown).map((track) => trackRow(track, { note: note(track) })));
  part("empty").hidden = found.length > 0;
  part("more").hidden = found.length <= shown;
}

function drawPrep({ to_prepare: waiting, prepared }) {
  part("prep").hidden = !waiting && !prepared;
  page.querySelector("#prep-title").textContent = waiting ? `${plural(waiting, "track")} without cues` : `${plural(prepared, "track")} ready for rekordbox`;
  part("prep-text").textContent = waiting
    ? "Studio can place them from rekordbox's own phrases: mix in, drop, break, second drop and mix out. Tracks that already have cues are left alone."
    : "Export them with their cues, then import the file in rekordbox. Your library changes only when you import.";
  part("prepare").hidden = !waiting;
  part("prepare").classList.toggle("primary", waiting > 0);
  part("export").hidden = !prepared;
  part("export").classList.toggle("primary", !waiting);
}

function drawSpotify({ connected, problem, client_id: clientId, reads_playlists: allowed, makes_playlists: makes, playlists = [] }) {
  const own = tracks.filter(FILTERS.spotify);
  part("spotify").hidden = !own.length && !connected;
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
  shown = PAGE;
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
  drawSpotify(library.spotify);
  draw();
}

async function run(button, work) {
  button.disabled = true;
  try { await work(); } catch (error) { status(part("prep-status"), error.message, true); } finally { button.disabled = false; }
}

part("search").addEventListener("input", () => { shown = PAGE; draw(); });
part("sort").addEventListener("change", draw);
part("playlist").addEventListener("change", openPlaylist);
part("copy").addEventListener("click", async () => { await navigator.clipboard.writeText(part("redirect").textContent); part("copy").textContent = "Copied"; });
part("more").addEventListener("click", () => { shown += PAGE; draw(); });
part("filter").addEventListener("click", ({ target }) => {
  if (!target.value) return;
  filter = target.value;
  shown = PAGE;
  for (const button of part("filter").children) button.setAttribute("aria-pressed", String(button === target));
  draw();
});
part("prepare").addEventListener("click", () => run(part("prepare"), async () => {
  status(part("prep-status"), "Reading the phrases of every track…");
  const { prepared } = await api("/api/audio/prepare", { method: "POST" });
  await load();
  status(part("prep-status"), prepared ? `Cues placed in ${plural(prepared, "track")}. Open any of them to adjust.` : "rekordbox found no phrases in the remaining tracks, so their cues are yours to set.");
}));
part("export").addEventListener("click", () => run(part("export"), async () => {
  const { path, tracks: count, drives } = await api("/api/audio/export", { method: "POST" });
  status(part("prep-status"), [`${plural(count, "track")} written.`, ...Object.entries(drives).map(([drive, away]) => `${away} of them are on the drive ${drive}: plug it in before you load them in rekordbox.`)].join(" "));
  part("xml").textContent = path;
  part("import-steps").hidden = false;
}));
async function signIn() {
  try {
    const { url } = await api("/api/audio/spotify", { method: "POST", body: JSON.stringify({ client_id: part("spotify-form").elements.client_id.value }) });
    location.href = url;
  } catch (error) { status(part("spotify-status"), error.message, true); }
}
part("spotify-form").addEventListener("submit", (event) => { event.preventDefault(); signIn(); });
part("allow").addEventListener("click", signIn);
part("disconnect").addEventListener("click", async () => { await api("/api/audio/spotify", { method: "DELETE" }); await load(); });

load().catch((error) => { part("problem").hidden = false; part("problem").textContent = error.message; });
