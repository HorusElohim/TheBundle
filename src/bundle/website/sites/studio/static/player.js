// Listening to one song anywhere in the audio pages: a bar at the bottom with this computer's file, or with Spotify's own
// player in a frame. One song at a time, so a Spotify track never overlaps another: its terms forbid that.

import { deckUrl, title } from "./tracks.js";
import { element } from "./ui.js";

let dock;

export const playable = (track) => track.available || Boolean(track.spotify_id);

export function stop() {
  dock?.remove();
  dock = null;
}

function sound(track) {
  const audio = element("audio", { controls: true, autoplay: true, src: deckUrl(track, "sound") });
  audio.addEventListener("error", () => audio.replaceWith(element("p", { className: "status failed", textContent: "This browser could not play the file. Open Studio in Chrome." })));
  return [audio];
}

function spotify(track) {
  const frame = element("iframe", { title: `${title(track)} on Spotify`, src: `https://open.spotify.com/embed/track/${encodeURIComponent(track.spotify_id)}?theme=0`, allow: "autoplay; encrypted-media; clipboard-write; fullscreen" });
  const login = element("a", { href: "https://open.spotify.com", target: "_blank", rel: "noopener", textContent: "log in to Spotify in this browser" });
  return [frame, element("p", { className: "hint" }, ["Press play in Spotify's player. Only 30 seconds? Then ", login, " and reload."])];
}

export function play(track) {
  stop();
  document.dispatchEvent(new Event("dock"));
  const close = element("button", { type: "button", textContent: "Close", onclick: stop });
  const name = element("div", { className: "dock-name" }, [element("strong", { textContent: title(track) }), element("small", { textContent: track.artist ?? "" })]);
  dock = element("aside", { className: "dock", ariaLabel: "Player" }, [name, element("div", { className: "dock-player" }, track.available ? sound(track) : spotify(track)), close]);
  document.body.append(dock);
}
