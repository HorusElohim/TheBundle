// One ordered draft per Studio origin. No files, paths or credentials.
import { element } from "./ui.js";

const KEY = "studio-audio-selection";
const load = () => JSON.parse(localStorage.getItem(KEY) ?? "null") ?? { name: "My set", tracks: [] };
export let draft = load();
const same = (a, b) => (a.id && a.id === b.id) || (a.spotify_id && a.spotify_id === b.spotify_id);
const selected = (track) => draft.tracks.some((entry) => same(entry, track));
function refresh() {
  for (const button of document.querySelectorAll("button.pick")) button.refreshPick();
  document.dispatchEvent(new Event("selection-updated"));
}
function save() {
  localStorage.setItem(KEY, JSON.stringify(draft));
  refresh();
}
function reload() { draft = load(); refresh(); }
window.addEventListener("storage", ({ key }) => { if (key === KEY) reload(); });
window.addEventListener("pageshow", ({ persisted }) => { if (persisted) reload(); });
export function rename(name) {
  draft.name = name;
  localStorage.setItem(KEY, JSON.stringify(draft));
}
export function forgetSpotify() {
  draft.tracks = draft.tracks.filter((track) => track.id && track.source !== "spotify").map((track) => ({ ...track, spotify_id: null }));
  save();
}
export function keep(tracks, name) {
  if (!draft.tracks.length && name && draft.name === "My set") draft.name = name.slice(0, 100);
  let full = false;
  for (const track of tracks) {
    const { id, spotify_id, title, artist, duration_s, note, source } = track;
    if (!id && !spotify_id) continue;
    const entry = draft.tracks.find((song) => same(song, track));
    if (entry) {
      entry.spotify_id ||= spotify_id;
      if (track.available || !entry.id) { entry.id = id; entry.source = source; }
      entry.note ||= note;
    } else if (draft.tracks.length < 100) draft.tracks.push({ id, spotify_id, title, artist, duration_s, note, source });
    else full = true;
  }
  save();
  if (full) document.dispatchEvent(new Event("selection-full"));
}
export function pickButton(track) {
  const button = element("button", { type: "button", className: "pick", onclick: () => {
    if (!selected(track)) return keep([track]);
    draft.tracks = draft.tracks.filter((entry) => !same(entry, track));
    save();
  } });
  button.refreshPick = () => {
    const picked = selected(track);
    button.setAttribute("aria-pressed", String(picked));
    button.textContent = picked ? "✓" : "+";
    const name = track.title || "track";
    button.title = button.ariaLabel = picked ? `Remove ${name} from playlist` : `Add ${name} to playlist`;
  };
  button.refreshPick();
  return button;
}
