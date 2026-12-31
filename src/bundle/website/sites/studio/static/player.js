// Listening anywhere in the audio pages: a bar at the bottom with this computer's file and its waveform, or with Spotify's
// own player in a frame. One song at a time, so a Spotify track never overlaps another: its terms forbid that. The list a
// song was started from is its queue, and both follow the owner from page to page.

import { deckButtons } from "./deck-targets.js";
import { cover, deckUrl, keyOf, time, title, waveOf } from "./tracks.js";
import { element } from "./ui.js";
import { Wave } from "./wave.js";

const PLAYING = "studio-playing";
const QUEUE = 200; // songs kept
let dock;
let audio;
let track;
let queue = [];

export const playable = (song) => song.available || Boolean(song.spotify_id);
export const isPlaying = (song) => Boolean(track) && keyOf(song) === keyOf(track);

// Light up the playing song wherever the page shows it.
export function mark() {
  for (const node of document.querySelectorAll("[data-id], [data-song]")) node.classList.toggle("now", Boolean(track) && (node.dataset.id ?? node.dataset.song) === keyOf(track));
}

function close() {
  audio?.pause();
  audio = null;
  dock?.remove();
  dock = track = null;
}

// The decks start: a file pauses, and Spotify's player closes, because no page can pause it.
export function hush() {
  if (audio) audio.pause();
  else if (dock) stop();
}
const speak = () => document.dispatchEvent(new Event("listening"));

export function stop() {
  close();
  sessionStorage.removeItem(PLAYING);
  mark();
}

function keep() {
  if (!track) return;
  const slim = ({ id, title: name, artist, source, spotify_id, cover: art, available, camelot, duration_s }) => ({ id, title: name, artist, source, spotify_id, cover: art, available, camelot, duration_s });
  sessionStorage.setItem(PLAYING, JSON.stringify({ track: slim(track), queue: queue.map(slim), at: audio?.currentTime ?? 0, paused: audio?.paused ?? true }));
}

const beside = (step) => queue[queue.findIndex(isPlaying) + step];
const skip = (step) => { const next = queue.length && beside(step); if (next) play(next, queue); };
const button = (className, label, onclick) => element("button", { type: "button", className, ariaLabel: label, title: label, onclick });

function sound(at, paused) {
  const player = new Audio(deckUrl(track, "sound"));
  audio = player;
  const canvas = element("canvas", { className: "dock-wave" });
  const wave = new Wave(canvas);
  const clock = element("span", { className: "dock-time" });
  const toggle = button("dock-play", "Play or pause", () => (player.paused ? player.play().catch(() => {}) : player.pause()));
  let frame;
  const draw = () => {
    if (player !== audio) return;
    wave.overview(player.currentTime);
    const text = `${time(player.currentTime)} / ${time(player.duration || track?.duration_s || 0)}`;
    if (clock.textContent !== text) clock.textContent = text;
    if (!frame && !player.paused && player === audio) frame = requestAnimationFrame(() => { frame = null; draw(); });
  };
  wave.onresize = draw;
  player.currentTime = at;
  player.addEventListener("play", () => { speak(); toggle.classList.add("on"); draw(); });
  player.addEventListener("pause", () => toggle.classList.remove("on"));
  player.addEventListener("seeked", draw);
  player.addEventListener("ended", () => skip(1));
  player.addEventListener("error", () => { if (player === audio) canvas.replaceWith(element("p", { className: "status failed", textContent: "This browser could not play the file. Open Studio in Chrome." })); });
  canvas.addEventListener("pointerdown", (event) => { player.currentTime = (event.offsetX / canvas.clientWidth) * (player.duration || 0); });
  waveOf(track).then((columns) => { wave.load(columns, wave.analysis, []); draw(); });
  if (!paused) player.play().catch(() => {}); // a browser may want a press first
  if (navigator.mediaSession) {
    navigator.mediaSession.metadata = new MediaMetadata({ title: title(track), artist: track.artist ?? "", artwork: track.cover ? [{ src: new URL(track.cover, location.href).href }] : [] });
    navigator.mediaSession.setActionHandler("nexttrack", () => skip(1));
    navigator.mediaSession.setActionHandler("previoustrack", () => skip(-1));
  }
  const name = element(track.id ? "a" : "div", { className: "dock-name" }, [element("strong", { textContent: title(track) }), element("small", { textContent: track.artist ?? "" })]);
  if (track.id) name.href = `/audio/tracks/${encodeURIComponent(track.id)}`;
  return { lead: [cover(track), name], toggle: [toggle], main: [canvas, clock, ...deckButtons(track)] };
}

function spotify() {
  speak();
  const frame = element("iframe", { title: `${title(track)} on Spotify`, src: `https://open.spotify.com/embed/track/${encodeURIComponent(track.spotify_id)}?theme=0`, allow: "autoplay; encrypted-media; clipboard-write; fullscreen" });
  const login = element("a", { href: "https://open.spotify.com", target: "_blank", rel: "noopener", textContent: "log in to Spotify in this browser" });
  return { lead: [], toggle: [], main: [frame, element("p", { className: "hint" }, ["Press play in Spotify's player. Only 30 seconds? Then ", login, " and reload."])] };
}

export function play(song, songs = [], { at = 0, paused = false } = {}) {
  close();
  track = song;
  const ready = songs.filter(playable);
  queue = ready.slice(Math.max(0, ready.findIndex(isPlaying) - QUEUE / 2)).slice(0, QUEUE);
  document.dispatchEvent(new Event("dock"));
  const { lead, toggle, main } = song.available ? sound(at, paused) : spotify();
  const [back, on] = [button("dock-skip previous", "Previous song", () => skip(-1)), button("dock-skip", "Next song", () => skip(1))];
  back.disabled = !queue.length || !beside(-1);
  on.disabled = !queue.length || !beside(1);
  dock = element("aside", { className: song.available ? "dock" : "dock framed", ariaLabel: "Player" }, [...lead, element("div", { className: "dock-buttons" }, [back, ...toggle, on]), element("div", { className: "dock-player" }, main), button("dock-close", "Close the player", stop)]);
  document.body.append(dock);
  mark();
  keep();
}

addEventListener("pagehide", keep);
addEventListener("DOMContentLoaded", () => {
  const kept = JSON.parse(sessionStorage.getItem(PLAYING) ?? "null");
  if (kept) play(kept.track, kept.queue, kept);
});
