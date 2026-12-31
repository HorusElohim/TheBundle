import { playlistThunder } from "./video-links.js";
import { shortcut } from "./audio-keys.js";
import { lastFile, written } from "./exports.js";
import { draft, rename } from "./selection.js";
import { syncRows, updateRow } from "./rows.js";
import { forPractice, trackRow } from "./tracks.js";
import { api, element, plural, status } from "./ui.js";

const sheet = document.querySelector("[data-playlist-sheet]");
const part = (key) => sheet.querySelector(`[data-${key}]`);
const form = part("crate");
const button = element("button", { type: "button", className: "open-playlist", onclick: open });
button.dataset.openCrate = "";
document.querySelector(".audio-tools").prepend(button);
shortcut("m", "My playlist", open);
let library = new Map();
let queue = [];
const thunder = playlistThunder(() => queue);
part("decks-selection").after(thunder);
let saving = false;

function render() {
  const count = draft.tracks.length;
  button.textContent = `Playlist · ${count}`;
  thunder.hidden = !count;
  form.elements.name.value = draft.name;
  part("create").disabled = saving || !count;
  part("selection-summary").textContent = count ? `${plural(count, "song")} · Saved in this browser. Use ✓ to remove.` : "Use + on any track. Your picks stay together across tools.";
  if (!sheet.open) return;
  queue = draft.tracks.map((entry) => ({ ...entry, ...library.get(entry.id), spotify_id: entry.spotify_id || library.get(entry.id)?.spotify_id }));
  const pair = queue.filter(forPractice).slice(0, 2);
  const decks = part("decks-selection");
  decks.hidden = !pair.length;
  decks.href = `/audio?${new URLSearchParams(pair.map(({ id }, index) => [`deck${index + 1}`, id]))}`;
  syncRows(part("selection"), queue, (track) => track.id || track.spotify_id, (row, track) => updateRow(row, track,
    () => trackRow(track, { queue: () => queue })));
}
async function open() {
  sheet.showModal();
  render();
  try {
    const { tracks, spotify } = await api("/api/audio");
    part("allow-spotify").hidden = !spotify.connected || spotify.makes_playlists;
    library = new Map(tracks.map((track) => [track.id, track]));
    render();
  } catch (error) { status(part("made"), error.message, true); }
}
part("allow-spotify").onclick = async () => {
  try {
    const { url } = await api("/api/audio/spotify", { method: "POST", body: JSON.stringify({ page: "/audio/radio" }) });
    location.href = url;
  } catch (error) { status(part("made"), error.message, true); }
};
form.elements.name.oninput = () => { rename(form.elements.name.value); part("made").replaceChildren(); };
form.elements.file.value = lastFile();
document.addEventListener("selection-updated", () => { part("made").replaceChildren(); render(); });
document.addEventListener("selection-full", () => {
  if (!sheet.open) open();
  status(part("made"), "Playlist full. Remove a track to add more (100 maximum).", true);
});
render();

form.onsubmit = async (event) => {
  event.preventDefault();
  const name = draft.name.trim();
  const file = form.elements.file.value.trim();
  if (saving || !draft.tracks.length) return;
  if (!name || !file) return status(part("made"), "Enter a playlist name and a file name.", true);
  const songs = draft.tracks.map(({ id, spotify_id, title, artist, duration_s, note }) => ({
    track: id || null, spotify_id: spotify_id || null, title: (title || "").slice(0, 300), artist: (artist || "").slice(0, 300),
    duration_s: duration_s || 0, note: (note || "Picked in Studio").slice(0, 300),
  }));
  part("create").disabled = saving = true;
  status(part("made"), "Creating your playlist…");
  try {
    result(await api("/api/audio/crates", { method: "POST", body: JSON.stringify({ name, file, songs, about: "Made with TheBundle Studio." }) }), file);
  } catch (error) { status(part("made"), error.message, true); }
  finally { saving = false; part("create").disabled = !draft.tracks.length; }
};

function result({ spotify, rekordbox, problem }, file) {
  const lines = [];
  if (spotify) lines.push(element("p", {}, [`${plural(spotify.songs, "song")} in your Spotify${spotify.missing ? `, ${spotify.missing} not found there` : ""}. rekordbox shows the playlist under Spotify. `, element("a", { href: spotify.url, target: "_blank", rel: "noopener", textContent: "Open it" })]));
  if (rekordbox) lines.push(...written(rekordbox, file));
  if (problem) lines.push(element("p", { className: "failed", textContent: problem }));
  if (!lines.length) return status(part("made"), "No matching files or Spotify tracks were found.", true);
  part("made").replaceChildren(...lines);
}
