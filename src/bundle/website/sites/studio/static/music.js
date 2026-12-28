// The Music page: the library, what still needs cues, the way back to rekordbox, and Spotify's names.

import { finder, title, trackRow } from "./tracks.js";
import { api, plural, status } from "./ui.js";

const PAGE = 100;
const page = document.querySelector("[data-music]");
const part = (name) => page.querySelector(`[data-${name}]`);
let tracks = [];
let shown = PAGE;
let filter = "all";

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
  if (track.source === "spotify") return "";
  const cues = track.cues ? plural(track.cues, "cue") : "No cues";
  if (track.available) return cues;
  return `${cues} · ${track.drive ? `on ${track.drive}` : "file not found"}`;
};

function draw() {
  const found = tracks.filter(FILTERS[filter]).filter(finder(part("search").value)).sort(SORTS[part("sort").value]);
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

function drawSpotify({ connected, problem, client_id: clientId }) {
  const own = tracks.filter(FILTERS.spotify);
  const nameless = own.filter((track) => track.title == null).length;
  part("spotify").hidden = !own.length && !connected;
  part("spotify-form").hidden = connected;
  if (clientId) part("spotify-form").elements.client_id.value = clientId;
  part("disconnect").hidden = !connected;
  part("spotify-text").textContent = connected
    ? `Connected. ${nameless ? `${plural(nameless, "name")} still to come.` : "Every Spotify track in your library has its name."}`
    : `rekordbox keeps the names of your ${plural(own.length, "Spotify track")} encrypted. Connect your account and Spotify gives Studio the names. Spotify's music itself plays only in rekordbox.`;
  status(part("spotify-status"), problem ?? "", Boolean(problem));
}

async function load() {
  const library = await api("/api/audio");
  tracks = library.tracks;
  part("problem").hidden = library.rekordbox.connected;
  part("problem").textContent = library.rekordbox.connected ? "" : `${library.rekordbox.problem} Open Studio on the computer where you use rekordbox.`;
  part("summary").textContent = tracks.length ? `${plural(tracks.length, "track")}, ${tracks.filter((track) => track.available).length} on this computer now` : "";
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
  const { path, tracks: count } = await api("/api/audio/export", { method: "POST" });
  status(part("prep-status"), `${plural(count, "track")} written.`);
  part("xml").textContent = path;
  part("import-steps").hidden = false;
}));
part("spotify-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    const { url } = await api("/api/audio/spotify", { method: "POST", body: JSON.stringify({ client_id: event.target.elements.client_id.value }) });
    location.href = url;
  } catch (error) { status(part("spotify-status"), error.message, true); }
});
part("disconnect").addEventListener("click", async () => { await api("/api/audio/spotify", { method: "DELETE" }); await load(); });

load().catch((error) => { part("problem").hidden = false; part("problem").textContent = error.message; });
