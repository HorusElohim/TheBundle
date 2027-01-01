// One metadata-only lookup path for a card and a whole playlist. Neither submits a transfer.
import { api, element } from "./ui.js";

function videoOf(track) {
  const id = track.id ?? track.track;
  const video = track.video ?? id?.match(/^youtube-([\w-]{11})$/)?.[1] ?? (["fetching", "failed"].includes(track.state) ? track.key : null);
  const words = [track.artist, track.title].filter(Boolean).join(" ").trim();
  const url = video ? `https://www.youtube.com/watch?v=${encodeURIComponent(video)}` : null;
  return { url, words, query: track.title?.trim() ? words.slice(0, 500) : "" };
}

export function videoActions(track) {
  const { url, words, query } = videoOf(track);
  const actions = element("span", { className: "youtube-link" });
  if (!url && !query) {
    const waiting = "Waiting for the title to search YouTube";
    actions.append(element("button", { type: "button", className: "flash", disabled: true, title: waiting, ariaLabel: waiting }));
    return actions;
  }
  const href = url || `https://www.youtube.com/results?${new URLSearchParams({ search_query: words })}`;
  const label = `${url ? "Watch" : "Find"} ${words || url} on YouTube`;
  const copy = url ? `Copy YouTube link for ${words || url}` : `Copy first YouTube result for ${words}`;
  actions.append(element("a", { href, target: "_blank", rel: "noopener noreferrer", textContent: "YouTube", ariaLabel: label, title: label }),
    element("button", { type: "button", className: "flash", title: copy, ariaLabel: copy,
      onclick: ({ currentTarget }) => copyLinks(currentTarget, [track], false) }));
  return actions;
}

export function playlistThunder(tracks) {
  return element("button", { type: "button", className: "flash playlist-thunder", textContent: "Copy YouTube links",
    title: "Copy one link per song in playlist order. Check first results before using them.",
    onclick: ({ currentTarget }) => copyLinks(currentTarget, tracks(), true) });
}

let lastNotice;
export function notice(message, extra, sticky = false) {
  const host = document.querySelector("dialog[open]") ?? document.body;
  lastNotice?.remove();
  const text = element("strong", { textContent: message });
  const box = element("div", { className: "copy-notice", role: "status" }, [text]);
  if (extra) box.append(extra);
  box.append(element("button", { type: "button", ariaLabel: "Dismiss", textContent: "×", onclick: () => box.remove() }));
  host.append(box);
  lastNotice = box;
  if (!sticky) setTimeout(() => box.remove(), 4800);
  return text;
}

// Keep only two requests in flight. Repeated songs share a search, not a playlist position.
async function resolveLinks(entries, progress) {
  const matches = new Map();
  const queries = new Set(entries.filter((entry) => !entry.url && entry.query).map((entry) => entry.query));
  const pending = queries.values();
  let problem;
  async function search() {
    for (const query of pending) {
      try {
        matches.set(query, await api("/api/audio/youtube/first", { method: "POST", body: JSON.stringify({ query }) }));
      } catch (error) {
        problem = error.message === "Not Found" ? "Restart Studio to enable quick copy." : error.message;
        matches.set(query, null);
      }
      progress.textContent = `Checking YouTube · ${matches.size} of ${queries.size}`;
    }
  }
  await Promise.all([search(), search()]);
  const rows = entries.map(({ url, words, query }) => url ? { url, title: words || url } : matches.get(query));
  const found = rows.filter(Boolean);
  if (!found.length) throw new Error(problem || "Waiting for song titles. Try again when they appear.");
  return { found, text: found.map(({ url }) => url).join("\n"), missing: rows.flatMap((row, i) => row ? [] : [i + 1]) };
}

// Safari needs the clipboard operation to start inside the click, before a search completes.
async function writeLinks(result) {
  if (navigator.clipboard?.write && window.ClipboardItem) {
    const text = result.then(({ text }) => new Blob([text], { type: "text/plain" }));
    await navigator.clipboard.write([new ClipboardItem({ "text/plain": text })]);
  } else {
    const { text } = await result;
    await navigator.clipboard.writeText(text);
  }
}

let copying = false;
async function copyLinks(button, tracks, playlist) {
  if (copying) return;
  const entries = tracks.map(videoOf);
  if (!entries.length) return notice("Add songs to the playlist first.");
  copying = true;
  button.setAttribute("aria-busy", "true");
  try {
    const result = resolveLinks(entries, notice("Checking YouTube…", null, true));
    const copied = await writeLinks(result).then(() => true, () => false);
    const { found, text, missing } = await result;
    if (!playlist) {
      const match = found[0];
      const message = entries[0].url ? "Copied video link" : "Copied first YouTube result";
      notice(copied ? message : "Clipboard blocked. Copy this link manually:", element("a", {
        href: match.url, textContent: copied ? match.title : match.url, target: "_blank", rel: "noopener noreferrer",
      }), !copied);
      return;
    }
    const skipped = missing.length ? ` Missing positions: ${missing.slice(0, 8).join(", ")}${missing.length > 8 ? "…" : ""}.` : "";
    const count = `${found.length} of ${entries.length} links.${skipped}`;
    if (copied) notice(`Copied ${count} Check first results before using them.`, null, Boolean(missing.length));
    else notice(`Clipboard blocked. Select and copy ${count}`, element("textarea", {
      ariaLabel: "Playlist links", readOnly: true, value: text, rows: 4, onfocus: (event) => event.target.select(),
    }), true);
  } catch (error) { notice(error.message, null, true); }
  finally { copying = false; button.removeAttribute("aria-busy"); }
}
