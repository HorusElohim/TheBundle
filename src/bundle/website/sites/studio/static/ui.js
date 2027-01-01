// TheBundle Studio: what every page shares. Building nodes, asking the API, following a live stream, and saying sizes,
// times and names the same way everywhere. A value the server does not know renders as "—".

export const DASH = "—";
export const ACTIVE = ["awaiting_approval", "queued", "submitted", "running"]; // the states of a job not finished yet

export function element(tag, properties = {}, children = []) {
  const node = Object.assign(document.createElement(tag), properties);
  node.append(...children);
  return node;
}

export function chip(label, state = "") {
  const node = element("span", { className: "chip", textContent: label });
  node.dataset.state = state;
  return node;
}

export function status(node, text, failed = false) {
  node.textContent = text;
  node.classList.toggle("failed", failed);
}

export async function api(path, options = {}) {
  const response = await fetch(path, { headers: { "Content-Type": "application/json" }, ...options });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(body.detail ?? `${response.status} ${response.statusText}`);
  return body;
}

// A live stream that reconnects by itself, waiting longer each time. `onOpen` catches up on what was missed meanwhile.
export function follow(path, onMessage, { onOpen, onClose } = {}, delay = 1000) {
  const socket = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}${path}`);
  socket.onopen = () => {
    delay = 1000;
    onOpen?.();
  };
  socket.onmessage = (event) => onMessage(JSON.parse(event.data));
  socket.onclose = () => {
    onClose?.();
    setTimeout(() => follow(path, onMessage, { onOpen, onClose }, Math.min(delay * 2, 15_000)), delay);
  };
}

export function bytes(size) {
  if (size == null) return DASH;
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let value = size;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value.toFixed(unit ? 1 : 0)} ${units[unit]}`;
}

export function duration(seconds) {
  if (seconds == null) return null;
  return seconds < 90 ? `${seconds.toFixed(1)} s` : `${Math.floor(seconds / 60)} min ${Math.round(seconds % 60)} s`;
}

export const usd = (value) =>
  value == null ? DASH : `$${Number(value).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 4 })}`;

export const plural = (count, word) => `${count} ${word}${count === 1 ? "" : "s"}`;

// "Today", "Yesterday" or the date: it stays true while the page is open, unlike "5 minutes ago".
export function day(iso) {
  const date = new Date(iso);
  const midnight = new Date().setHours(0, 0, 0, 0);
  const days = Math.round((midnight - new Date(date).setHours(0, 0, 0, 0)) / 86_400_000);
  if (days === 0) return "Today";
  if (days === 1) return "Yesterday";
  const year = date.getFullYear() === new Date().getFullYear() ? undefined : "numeric";
  return date.toLocaleDateString(undefined, { day: "numeric", month: "short", year });
}

export const when = (iso) => `${day(iso)}, ${new Date(iso).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" })}`;

export const projectName = (project) => project.name || `Shared on ${when(project.created_at)}`;

// ComfyUI's file-name convention, read aloud: video_wan2_2_14B_t2v is "Wan2.2 14B, text to video".
const TASKS = { t2v: "text to video", i2v: "image to video", t2i: "text to image", i2i: "image to image" };
export function workflowTitle(name) {
  const words = name.replace(/^(video|image|audio)_/, "").replace(/(\d)_(\d)(?=_|$)/g, "$1.$2").split("_");
  const task = TASKS[words.at(-1)];
  const title = (task ? words.slice(0, -1) : words).join(" ");
  return title.charAt(0).toUpperCase() + title.slice(1) + (task ? `, ${task}` : "");
}
export const workflowKind = (name) => /^(video|image|audio)_/.exec(name)?.[1] ?? "workflow";

// The bar of work under way: filled to the fraction the server reports, sliding without one (nothing countable).
export function updateBar(bar, fraction, active) {
  bar.hidden = !active;
  bar.classList.toggle("indeterminate", fraction == null);
  bar.firstElementChild.style.width = fraction == null ? "" : `${(fraction * 100).toFixed(1)}%`;
  if (fraction == null) bar.removeAttribute("aria-valuenow");
  else bar.setAttribute("aria-valuenow", String(Math.floor(fraction * 100)));
}

export function progressBar(fraction, active) {
  const bar = element("span", { className: "job-bar" }, [element("span")]);
  for (const [name, value] of [["role", "progressbar"], ["aria-label", "Progress"], ["aria-valuemin", "0"], ["aria-valuemax", "100"]]) bar.setAttribute(name, value);
  updateBar(bar, fraction, active);
  return bar;
}

// Details that stay as the reader left them when live data rebuilds the node around them.
const opened = new Map();
export function disclosure(key, summary, children, open = false) {
  const node = element("details", { className: "more", open: opened.get(key) ?? open }, [element("summary", {}, [].concat(summary)), ...children]);
  node.addEventListener("toggle", () => opened.set(key, node.open));
  return node;
}

// Rebuild only the nodes whose data changed, so a live list keeps its other nodes (and their players) as they are.
export function keyed(cache, items, build) {
  const kept = new Map();
  const nodes = items.map((item) => {
    const key = JSON.stringify(item);
    const node = cache.get(item.id)?.key === key ? cache.get(item.id).node : build(item);
    kept.set(item.id, { key, node });
    return node;
  });
  cache.clear();
  for (const [id, entry] of kept) cache.set(id, entry);
  return nodes;
}

// Swap only the nodes that changed, in place: a node moved or re-inserted would pause its player.
export function place(list, nodes) {
  const current = [...list.children];
  if (current.length !== nodes.length || current.some((node, index) => node !== nodes[index] && nodes.includes(node))) {
    list.replaceChildren(...nodes);
    return;
  }
  nodes.forEach((node, index) => node !== current[index] && current[index].replaceWith(node));
}
