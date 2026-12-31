// Only Music owns a booth. Other pages can target either deck without creating another AudioContext.
import { element } from "./ui.js";

const local = (track) => track.id && track.available && track.source !== "spotify";
export const forPractice = (track) => local(track) && track.duration_s >= 30; // skip samples when choosing automatically

function send(songs) {
  document.querySelector("[data-playlist-sheet][open]")?.close();
  const booth = document.querySelector("[data-booth]");
  if (booth) booth.dispatchEvent(new CustomEvent("load-decks", { detail: songs }));
  else {
    const query = new URLSearchParams();
    for (const [number, song] of Object.entries(songs)) query.set(`deck${number}`, song.id);
    location.assign(`/audio?${query}`);
  }
}

export function deckButtons(track) {
  if (!local(track)) return [];
  return [element("span", { className: "to-deck" }, [1, 2].map((number) => {
    const label = `Load ${track.title || "track"} on deck ${number}`;
    return element("button", { type: "button", textContent: `Deck ${number}`, title: label, ariaLabel: label,
      onclick: () => send({ [number]: track }) });
  }))];
}

export function offerPair(button, tracks) {
  const pair = new Map();
  for (const song of tracks) {
    if (forPractice(song)) pair.set(song.id, song);
    if (pair.size === 2) break;
  }
  button.hidden = !pair.size;
  const [first, second] = pair.values();
  button.onclick = () => send(second ? { 1: first, 2: second } : { 1: first });
}
