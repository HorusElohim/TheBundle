// Radio searches the map immediately and adds distinct credits from the same catalogue as Song mix.
import { api, element } from "./ui.js";
import { title } from "./tracks.js";

const fold = (text) => text.normalize("NFKD").replace(/[\p{M}\p{P}\s]/gu, "").toLowerCase();
const entry = (name, source, node, first) => ({ name, key: fold(name), source, node, first });

export function artistSearch(form, choose) {
  const field = form.querySelector("input");
  const list = form.querySelector("ul");
  let artists = [], songs = [];
  let timer, pending;

  function index(nodes, songOf) {
    artists = nodes.map((node) => entry(node.name, node.songs.length ? "Library" : "On map", node));
    songs = nodes.flatMap((node) => node.songs.map((key) => entry(title(songOf(key)), node.name, node, key)));
  }

  function close() {
    clearTimeout(timer);
    pending?.abort();
    pending = null;
    list.hidden = true;
    list.replaceChildren();
  }

  function select(match) {
    close();
    field.value = match.name;
    choose(match);
  }

  function offer(match) {
    const button = element("button", { type: "button", onclick: () => select(match) }, [
      element("strong", { textContent: match.name }), element("small", { textContent: match.source }),
    ]);
    list.append(element("li", {}, [button]));
    list.hidden = false;
  }

  function search(submit) {
    close();
    const name = field.value.trim();
    const key = fold(name);
    if (!key) {
      if (submit && name) select({ name });
      return;
    }
    const exact = artists.find((one) => one.key === key) ?? songs.find((one) => one.key === key);
    if (submit && exact) return select(exact);
    const local = (items) => items.filter((one) => one.key.includes(key))
      .sort((a, b) => a.key.indexOf(key) - b.key.indexOf(key) || a.key.length - b.key.length);
    local(artists).slice(0, 4).forEach(offer);
    local(songs).slice(0, 3).forEach(offer);
    if (!submit && name.length < 3) return;
    if (name.length === 1) return select({ name });
    const notice = element("li", { className: "hint", role: "status", textContent: "Searching Spotify…" });
    list.append(notice);
    list.hidden = false;
    timer = setTimeout(async () => {
      pending = new AbortController();
      const { signal } = pending;
      try {
        const filtered = `artist:${name}`;
        const params = new URLSearchParams({ words: filtered.length <= field.maxLength ? filtered : name });
        const tracks = await api(`/api/audio/search?${params}`, { signal });
        if (signal.aborted) return;
        const seen = new Set(artists.map((one) => one.key));
        const matches = [];
        for (const track of tracks) {
          const credits = fold(track.artist).includes(key) && name.includes(",") ? [track.artist] : track.artist.split(", ");
          for (const credit of credits) {
            const item = entry(credit, "Spotify");
            if (!item.key.includes(key) || seen.has(item.key)) continue;
            if (submit && item.key === key) return select(item);
            seen.add(item.key);
            matches.push(item);
          }
        }
        notice.remove();
        matches.slice(0, 6).forEach(offer);
        if (!list.children.length) {
          if (submit) return select({ name });
          notice.textContent = "No suggestions. Press Find to try the full artist name.";
          list.append(notice);
        }
      } catch (error) {
        if (!signal.aborted) notice.textContent = error.message;
      }
    }, submit ? 0 : 350);
  }

  field.oninput = () => search(false);
  form.onsubmit = (event) => { event.preventDefault(); search(true); };
  form.addEventListener("keydown", (event) => {
    if (list.hidden || event.isComposing) return;
    if (event.key === "Escape") {
      event.preventDefault();
      close();
      field.focus();
    } else if (["ArrowDown", "ArrowUp"].includes(event.key)) {
      const items = [field, ...list.querySelectorAll("button")];
      const step = event.key === "ArrowDown" ? 1 : -1;
      event.preventDefault();
      items[(items.indexOf(event.target) + step + items.length) % items.length].focus();
    }
  });
  document.addEventListener("click", ({ target }) => { if (!form.contains(target)) close(); });
  return { index };
}
