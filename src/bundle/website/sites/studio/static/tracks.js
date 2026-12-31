// The audio pages' shared words and rows: a track as a line, a key as a colour of the Camelot wheel, a time, a tempo change.

import { pickButton } from "./selection.js";
import { isPlaying, play, playable } from "./player.js";
import { api, DASH, element } from "./ui.js";

export const time = (seconds) => {
  const whole = Math.max(0, Math.floor(seconds));
  return `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, "0")}`;
};
export const bpm = (value) => (value == null ? DASH : value.toFixed(Math.abs(value - Math.round(value)) < 0.05 ? 0 : 1));
// A tempo Studio estimated is marked, so it never passes for one rekordbox measured.
export const tempoOf = (track) => element("span", { className: "track-bpm", textContent: `${track.estimated && track.bpm ? "≈" : ""}${bpm(track.bpm)}`, title: track.bpm == null ? "Tempo not known yet" : track.estimated ? "Estimated by Studio: rekordbox has not analysed this song" : "" });
export const signed = (value, digits = 1) => {
  const size = Math.abs(value).toFixed(digits);
  return Number(size) === 0 ? size : `${value > 0 ? "+" : "−"}${size}`;
};
export const title = (track) => track.title ?? (track.source === "spotify" ? "Name not known yet" : "Untitled");
export const keyOf = (track) => track.id || track.spotify_id;
export const forPractice = (track) => track.available && track.duration_s >= 30; // shorter files are samples
export const RELATION = { same: "same key", relative: "relative key", neighbour: "adjacent key", clash: "keys clash", unknown: "key unknown" };

// Neighbours on the wheel get neighbouring hues, so tracks that blend look alike.
export function trackHue(track) {
  if (track.camelot) return (parseInt(track.camelot, 10) - 1) * 30;
  const identity = track.artist || track.title || keyOf(track) || "";
  return [...identity].reduce((hue, letter) => (hue * 31 + letter.codePointAt(0)) % 360, 0);
}

export function keyChip(track) {
  const chip = element("span", { className: "key-chip", textContent: track.camelot ?? DASH, title: track.key ? `Key: ${track.key}` : "Key unknown" });
  if (track.camelot) chip.style.setProperty("--hue", String(trackHue(track)));
  chip.classList.toggle("major", Boolean(track.camelot?.endsWith("B")));
  return chip;
}

export const spotifyLink = (track) => element("a", { href: `https://open.spotify.com/track/${track.spotify_id}`, target: "_blank", rel: "noopener", textContent: "Open in Spotify" });

// Follow a known source; otherwise let the listener choose a version on YouTube. No lookup until clicked.
export function youtubeLink(track) {
  const id = track.id ?? track.track;
  const video = track.video ?? id?.match(/^youtube-([\w-]{11})$/)?.[1] ?? (["fetching", "failed"].includes(track.state) ? track.key : null);
  const words = [track.artist, track.title].filter(Boolean).join(" ").trim();
  const actions = element("span", { className: "youtube-link" });
  const href = video ? `https://www.youtube.com/watch?v=${encodeURIComponent(video)}`
    : `https://www.youtube.com/results?${new URLSearchParams({ search_query: words })}`;
  const label = `${video ? "Watch" : "Find"} ${words || video} on YouTube`;
  const link = element("a", { href, target: "_blank", rel: "noopener noreferrer", textContent: "YouTube", ariaLabel: label, title: label });
  const copy = video ? `Copy YouTube link for ${words || video}` : `Copy first YouTube result for ${words}`;
  if (video || track.title) actions.append(link, flashButton(copy, words, video ? href : null));
  else {
    const waiting = "Waiting for the title to search YouTube";
    actions.append(element("button", { type: "button", className: "flash", disabled: true, title: waiting, ariaLabel: waiting }));
  }
  if (keyOf(track)) actions.append(pickButton(track));
  return actions;
}

export function flashButton(label, words, source) {
  const flash = element("button", { type: "button", className: "flash", title: label, ariaLabel: label,
    onclick: () => copyVideo(flash, words, source) });
  return flash;
}

// Start the clipboard write inside the click. Safari needs the gesture even while the search is pending.
let copying = false;
let lastNotice;
function reportCopy(message, match, failed = false) {
  const host = document.querySelector("dialog[open]") ?? document.body;
  lastNotice?.remove();
  const notice = element("div", { className: "copy-notice", role: "status" });
  host.append(notice);
  lastNotice = notice;
  notice.replaceChildren(element("strong", { textContent: message }));
  if (match) notice.append(element("a", { href: match.url, textContent: failed ? match.url : match.title, target: "_blank", rel: "noopener noreferrer" }));
  notice.append(element("button", { type: "button", ariaLabel: "Dismiss", textContent: "×", onclick: () => notice.remove() }));
  if (!failed) setTimeout(() => notice.remove(), 4800);
}

async function copyVideo(button, query, source) {
  if (copying) { reportCopy("Finishing the previous link…"); return; }
  copying = true;
  button.setAttribute("aria-busy", "true");
  if (!source) reportCopy("Finding the first YouTube result…");
  const result = source ? Promise.resolve({ url: source, title: query || source })
    : api("/api/audio/youtube/first", { method: "POST", body: JSON.stringify({ query: query.slice(0, 500) }) });
  try {
    if (navigator.clipboard?.write && window.ClipboardItem) {
      const text = result.then(({ url }) => new Blob([url], { type: "text/plain" }));
      await navigator.clipboard.write([new ClipboardItem({ "text/plain": text })]);
    } else {
      const { url } = await result;
      await navigator.clipboard.writeText(url);
    }
    reportCopy(source ? "Copied video link" : "Copied first YouTube result", await result);
  } catch {
    try {
      reportCopy("Clipboard blocked. Copy this link manually:", await result, true);
    } catch (error) {
      reportCopy(error.message === "Not Found" ? "Restart Studio to enable quick copy." : error.message, null, true);
    }
  } finally {
    copying = false;
    button.removeAttribute("aria-busy");
  }
}

// The cover, or a record in the colour of the key. Spotify's covers stay whole and uncovered, as its terms ask.
export function cover(track, large = false) {
  const art = element("span", { className: "art", ariaHidden: "true" });
  art.style.setProperty("--hue", String(trackHue(track)));
  const address = track.cover ?? (track.spotify_id ? `/api/audio/covers/${track.spotify_id}` : null);
  if (address) art.append(element("img", { alt: "", loading: "lazy", decoding: "async", onerror: ({ target }) => target.remove(), src: large && address.endsWith("/cover") ? `${address}?large=true` : address }));
  return art;
}

// An offline file can still be auditioned: check for a restored copy, then ask for a Spotify reference.
let requested = 0;
export async function audition(track, queue = [], button) {
  const request = ++requested;
  try {
    if (!playable(track)) {
      button?.setAttribute("aria-busy", "true");
      const source = await api(`/api/audio/tracks/${encodeURIComponent(track.id)}/preview`, { method: "POST" });
      if (request !== requested) return;
      queue = queue.map((item) => item.id === track.id ? source : item);
      track = source;
    }
    button?.closest("dialog")?.close();
    play(track, queue);
  } catch (error) {
    if (request === requested) reportCopy(error.message === "Not Found" ? "Restart Studio to check for playback sources." : error.message, null, true);
  }
  finally { button?.removeAttribute("aria-busy"); }
}

// One card for the library, suggestions, playlists, file choices and transfer rows.
// A tool supplies only the extra actions and status it owns.
export function trackRow(track, { note = "", action, queue = () => [], variant = "track-row", tools = [], detail, playButton = !action } = {}) {
  const text = title(track);
  const local = track.id && !track.id.startsWith("spotify:");
  const name = element(action ? "button" : local ? "a" : "span", { className: "track-name" }, [element("strong", { textContent: text }), element("small", { textContent: track.artist ?? "" })]);
  name.title = [text, track.artist].filter(Boolean).join(" · ");
  if (action) Object.assign(name, { type: "button", onclick: () => action(track) });
  else if (local) name.href = `/audio/tracks/${encodeURIComponent(track.id)}`;
  const offline = track.drive ? `Connect ${track.drive}` : "File missing";
  const source = track.available ? "Local" : track.spotify_id ? "Spotify" : local ? offline : "";
  if (source) name.append(element("small", { className: "source", textContent: source }));
  const facts = element("span", { className: "track-note" }, [note]);
  if (track.spotify_id && !action) facts.append(note ? " · " : "", spotifyLink(track));
  const label = track.available ? `Play ${text}` : track.spotify_id ? `Listen to ${text} on Spotify` : `Check for ${text} locally or on Spotify`;
  const listen = element("button", { type: "button", className: "track-play", title: label, ariaLabel: label,
    disabled: !keyOf(track), onclick: () => audition(track, queue(), listen) });
  if (!playable(track)) listen.dataset.lookup = "";
  const actions = youtubeLink(track);
  actions.append(...tools);
  const row = element("li", { className: `track-card ${variant}` }, [
    ...(playButton ? [listen] : []), cover(track), name,
    ...(detail ? [detail] : [facts, keyChip(track), tempoOf(track),
      element("span", { className: "track-time", textContent: time(track.duration_s || 0) })]), actions,
  ]);
  row.style.setProperty("--tint", `hsl(${trackHue(track)} 83% 70%)`);
  row.dataset.source = track.available ? "file" : track.spotify_id ? "spotify" : "offline";
  row.classList.toggle("listed", playButton);
  row.classList.toggle("now", isPlaying(track));
  if (keyOf(track)) row.dataset.id = keyOf(track);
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
