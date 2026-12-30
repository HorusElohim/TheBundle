// The audio pages' shared words and rows: a track as a line, a key as a colour of the Camelot wheel, a time, a tempo change.

import { isPlaying, play, playable } from "./player.js";
import { DASH, element } from "./ui.js";

export const time = (seconds) => {
  const whole = Math.max(0, Math.floor(seconds));
  return `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, "0")}`;
};
export const bpm = (value) => (value == null ? DASH : value.toFixed(Math.abs(value - Math.round(value)) < 0.05 ? 0 : 1));
export const signed = (value, digits = 1) => {
  const size = Math.abs(value).toFixed(digits);
  return Number(size) === 0 ? size : `${value > 0 ? "+" : "−"}${size}`;
};
export const title = (track) => track.title ?? (track.source === "spotify" ? "Name not known yet" : "Untitled");
export const keyOf = (track) => track.id || track.spotify_id;
export const forPractice = (track) => track.available && track.duration_s >= 30; // shorter files are samples
export const RELATION = { same: "same key", relative: "relative key", neighbour: "next key on the wheel", clash: "keys clash", unknown: "key unknown" };

// Neighbours on the wheel get neighbouring hues, so tracks that blend look alike.
export function keyChip(track) {
  const chip = element("span", { className: "key-chip", textContent: track.camelot ?? DASH, title: track.key ? `Key: ${track.key}` : "Key unknown" });
  if (track.camelot) chip.style.setProperty("--hue", String((parseInt(track.camelot, 10) - 1) * 30));
  chip.classList.toggle("major", Boolean(track.camelot?.endsWith("B")));
  return chip;
}

export const spotifyLink = (track) => element("a", { href: `https://open.spotify.com/track/${track.spotify_id}`, target: "_blank", rel: "noopener", textContent: "Open in Spotify" });

// Follow a known source; otherwise let the listener choose a version on YouTube. No lookup until clicked.
export function youtubeLink(track) {
  const id = track.id ?? track.track;
  const video = id?.match(/^youtube-([\w-]{11})$/)?.[1] ?? (["fetching", "failed"].includes(track.state) ? track.key : null);
  const words = [track.artist, track.title].filter(Boolean).join(" ").trim();
  if (!video && !words) return element("span", { className: "youtube-link", textContent: "Title unknown" });
  const href = video ? `https://www.youtube.com/watch?v=${encodeURIComponent(video)}`
    : `https://www.youtube.com/results?${new URLSearchParams({ search_query: words })}`;
  const label = `${video ? "Watch" : "Find"} ${words || video} on YouTube`;
  return element("a", { className: "youtube-link", href, target: "_blank", rel: "noopener noreferrer", textContent: "YouTube", ariaLabel: label, title: label });
}

// The cover, or a record in the colour of the key. Spotify's covers stay whole and uncovered, as its terms ask.
export function cover(track, large = false) {
  const art = element("span", { className: "art", ariaHidden: "true" });
  if (track.camelot) art.style.setProperty("--hue", String((parseInt(track.camelot, 10) - 1) * 30));
  const address = track.cover ?? (track.spotify_id ? `/api/audio/covers/${track.spotify_id}` : null);
  if (address) art.append(element("img", { alt: "", loading: "lazy", decoding: "async", onerror: ({ target }) => target.remove(), src: large && address.endsWith("/cover") ? `${address}?large=true` : address }));
  return art;
}

// `queue` gives the songs that play after this one; `action` makes the row a button for it instead.
export function trackRow(track, { note = "", action, queue = () => [] } = {}) {
  const name = element(action ? "button" : track.id ? "a" : "span", { className: "track-name" }, [element("strong", { textContent: title(track) }), element("small", { textContent: track.artist ?? "" })]);
  if (action) Object.assign(name, { type: "button", onclick: () => action(track) });
  else if (track.id) name.href = `/audio/tracks/${encodeURIComponent(track.id)}`;
  const facts = element("span", { className: "track-note" }, [note]);
  if (track.spotify_id) facts.append(" ", spotifyLink(track));
  const listen = element("button", { type: "button", className: "track-play", ariaLabel: `Play ${title(track)}`, disabled: !playable(track), onclick: () => play(track, queue()) });
  const row = element("li", { className: "track-row" }, [...(action ? [] : [listen]), cover(track), name, facts, keyChip(track), element("span", { className: "track-bpm", textContent: bpm(track.bpm) }), element("span", { className: "track-time", textContent: time(track.duration_s) })]);
  row.classList.toggle("listed", !action);
  row.classList.toggle("now", isPlaying(track));
  row.dataset.id = keyOf(track);
  return row;
}

// "128" finds a tempo, "8A" a key, anything else a title or artist.
export function finder(text) {
  const wanted = text.trim().toLowerCase();
  if (/^\d{2,3}$/.test(wanted)) return (track) => track.bpm != null && Math.abs(track.bpm - Number(wanted)) < 1;
  if (/^(1[0-2]|[1-9])[ab]$/.test(wanted)) return (track) => track.camelot?.toLowerCase() === wanted;
  const words = wanted.split(/\s+/);
  return (track) => words.every((word) => `${title(track)} ${track.artist ?? ""}`.toLowerCase().includes(word));
}

export const deckUrl = (track, part) => `/api/audio/tracks/${encodeURIComponent(track.id)}/${part}`;
export async function waveOf(track) {
  const answer = await fetch(deckUrl(track, "wave"));
  return new Uint8Array(answer.ok ? await answer.arrayBuffer() : 0);
}
