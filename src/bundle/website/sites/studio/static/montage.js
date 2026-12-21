// TheBundle Studio Montage: the share-link form and project list, and a project's media library, kept live from the
// Montage stream. Every value comes from the server; what it does not know renders as "—". A pasted link is sent in
// a request body and dropped: it never reaches the address bar, storage or the page.

import { api, element } from "./jobs.js";
import { bytes } from "./models.js";

const DASH = "—";
const STATE_LABEL = {
  resolving_metadata: "Asking the sender",
  waiting_for_sender: "Waiting for the sender",
  retrying_metadata: "Retrying the sender",
  ready: "Ready to import",
  metadata_ready: "Starting",
  download_requested: "Starting",
  downloading: "Transferring",
  checking: "Checking",
  available: "Imported",
  complete: "Imported",
  paused: "Paused",
  failed: "Failed",
  detached: "Not in the receiver",
  unavailable: "Receiver off",
};
const STATE_MESSAGE = {
  resolving_metadata: "Asking the sender for the collection's file list…",
  waiting_for_sender: "Waiting for the sender: keep Portalis open on the sharing device, on a network Atlas can reach.",
  retrying_metadata: "The sender has not answered yet; the receiver keeps trying.",
  ready: "The file list is here. Press Import to bring every file to Atlas.",
  metadata_ready: "Starting the import…",
  download_requested: "Import requested; the transfer is starting…",
  downloading: "Transferring: each file joins the library once every piece of it is verified.",
  checking: "Checking the pieces already on Atlas before resuming…",
  paused: "The transfer is paused in the receiver.",
  failed: "The receiver cannot continue this collection: ask the sender for a new share link and paste it on the Montage page.",
  detached: "The receiver no longer holds this collection: paste its share link again on the Montage page to reopen it.",
};
// The chip colours of the shared job states.
const STATE_TONE = { complete: "succeeded", available: "succeeded", downloading: "running", checking: "running", failed: "failed", detached: "interrupted" };

const projectName = (project) => project.name || `Collection · ${new Date(project.created_at).toLocaleDateString()}`;

function duration(seconds) {
  if (seconds == null) return null;
  return seconds < 90 ? `${seconds.toFixed(1)} s` : `${Math.floor(seconds / 60)} min ${Math.round(seconds % 60)} s`;
}

function facts(item) {
  const info = item.info ?? {};
  const size = info.width && info.height ? `${info.width}×${info.height}` : null;
  return [bytes(item.bytes), info.media_type, size, duration(info.duration_s)].filter(Boolean).join(" · ");
}

function counts(project) {
  const wanted = project.media.filter((item) => item.bytes > 0);
  const verified = wanted.filter((item) => item.state === "verified").length;
  return wanted.length ? `${verified} of ${wanted.length} verified` : DASH;
}

function progressText(project) {
  const { verified_bytes: done, total_bytes: total, fraction, rate } = project.progress;
  if (total == null) return "";
  const percent = fraction != null ? `${Math.floor(fraction * 100)}% · ` : "";
  return `${percent}${bytes(done)} of ${bytes(total)}${rate != null ? ` · ${bytes(rate)}/s` : ""}`;
}

function chip(project) {
  const node = element("span", { className: "chip", textContent: STATE_LABEL[project.state] ?? project.state });
  node.dataset.state = STATE_TONE[project.state] ?? "queued";
  return node;
}

// The bar shows while files remain to verify after Import, filled to the verified fraction the server reports.
function updateBar(bar, fraction, active) {
  bar.hidden = !active;
  bar.classList.toggle("indeterminate", fraction == null);
  bar.firstElementChild.style.width = fraction == null ? "" : `${(fraction * 100).toFixed(1)}%`;
  if (fraction == null) bar.removeAttribute("aria-valuenow");
  else bar.setAttribute("aria-valuenow", String(Math.floor(fraction * 100)));
}

function bar(fraction, active) {
  const node = element("span", { className: "job-bar" }, [element("span")]);
  for (const [name, value] of [["role", "progressbar"], ["aria-valuemin", "0"], ["aria-valuemax", "100"]]) node.setAttribute(name, value);
  updateBar(node, fraction, active);
  return node;
}

const transferring = (project) => project.import_requested_at != null && project.state !== "complete";

function preview(item, className) {
  if (item.thumbnail) return element("img", { className, src: item.thumbnail, alt: "" });
  const text = item.state === "empty" ? "Empty file" : item.state !== "verified" ? "Not verified yet" : item.preview === false ? `No preview · ${item.info?.kind ?? "file"}` : "Preview…";
  return element("span", { className: `${className} empty`, textContent: text });
}

function projectRow(project) {
  const first = project.media.find((item) => item.thumbnail);
  const row = element("a", { className: "job-row", href: `/montage/${project.id}` }, [
    first ? preview(first, "thumb") : element("span", { className: "thumb empty", textContent: counts(project) }),
    element("span", { className: "job-main" }, [
      element("strong", { textContent: projectName(project) }),
      element("small", { textContent: `${new Date(project.created_at).toLocaleString()} · ${counts(project)}` }),
    ]),
    element("span", { className: "job-progress" }, [progressText(project), bar(project.progress.fraction, transferring(project))]),
    chip(project),
  ]);
  const item = element("li", {}, [row]);
  item.dataset.id = project.id;
  return item;
}

// Rows and tiles are rebuilt only when what they show changed, so a transfer's progress never reloads a thumbnail.
function keyed(cache, items, build) {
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

export function connect(onProject, onOpen, delay = 1000) {
  const socket = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws/montage`);
  socket.onopen = () => {
    delay = 1000;
    onOpen();  // catch up on what changed while the stream was down
  };
  socket.onmessage = (event) => onProject(JSON.parse(event.data));
  socket.onclose = () => setTimeout(() => connect(onProject, onOpen, Math.min(delay * 2, 15_000)), delay);
}

function initMontage(root) {
  const list = root.querySelector("[data-projects]");
  const form = root.querySelector("[data-link-form]");
  const status = root.querySelector("[data-status]");
  const projects = new Map();
  const rows = new Map();

  function render() {
    const ordered = [...projects.values()].sort((a, b) => b.created_at.localeCompare(a.created_at));
    list.replaceChildren(...keyed(rows, ordered, projectRow));
    root.querySelector("[data-projects-empty]").hidden = ordered.length > 0;
  }

  async function load() {
    try {
      const overview = await api("/api/montage");
      root.querySelector("[data-summary]").textContent = overview.available
        ? `Portalis receiver ${overview.backend} · ${overview.projects.length} project${overview.projects.length === 1 ? "" : "s"}`
        : overview.reason;
      form.querySelector("[data-submit]").disabled = !overview.available;
      projects.clear();
      for (const project of overview.projects) projects.set(project.id, project);
      render();
    } catch (error) {
      status.textContent = error.message;
    }
  }

  async function open() {
    const link = form.elements.link.value;
    if (!link.trim()) return;
    status.classList.remove("failed");
    status.textContent = "Opening the link…";
    form.querySelector("[data-submit]").disabled = true;
    try {
      const project = await api("/api/montage/links", { method: "POST", body: JSON.stringify({ link, name: form.elements.name.value }) });
      form.reset();
      location.assign(`/montage/${project.id}`);
    } catch (error) {
      status.classList.add("failed");
      status.textContent = error.message;
      form.querySelector("[data-submit]").disabled = false;
    }
  }

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    open();
  });
  form.elements.link.addEventListener("paste", () => setTimeout(open, 0));  // a paste is the whole link

  connect((project) => {
    projects.set(project.id, project);
    render();
  }, load);
}

function viewerBody(item) {
  const kind = item.info?.kind;
  const original = element("a", { className: "open", href: `${item.url}?download=1`, textContent: "Save original" });
  const caption = element("figcaption", {}, [element("span", { textContent: facts(item) }), original]);
  if (kind === "video") return [element("video", { src: item.url, controls: true, playsInline: true, preload: "metadata" }), caption];
  if (kind === "image") return [element("img", { src: item.url, alt: item.name }), caption];
  if (kind === "audio") return [element("audio", { src: item.url, controls: true, preload: "metadata" }), caption];
  return [element("p", { className: "hint", textContent: "Studio cannot show this file; save the original to open it." }), caption];
}

function mediaTile(item, open) {
  const fraction = item.bytes && item.verified_bytes != null ? item.verified_bytes / item.bytes : null;
  const children = [
    preview(item, "media-preview"),
    element("strong", { textContent: item.name }),
    element("small", { textContent: facts(item) || DASH }),
  ];
  if (item.state === "waiting") {
    const percent = fraction != null ? `${Math.floor(fraction * 100)}% verified` : "Waiting";
    children.push(element("small", { textContent: item.selected === false ? "Not imported" : percent }), bar(fraction, item.selected !== false));
  }
  const tile = item.state === "verified" ? element("button", { type: "button", className: "media-tile" }, children) : element("div", { className: "media-tile pending" }, children);
  if (item.state === "verified") tile.addEventListener("click", () => open(item));
  const node = element("li", {}, [tile]);
  node.dataset.id = item.id;
  node.dataset.state = item.state;
  return node;
}

function initProject(root) {
  const projectId = root.dataset.project;
  const grid = root.querySelector("[data-media]");
  const importButton = root.querySelector('[data-action="import"]');
  const viewer = root.querySelector("[data-viewer]");
  const field = (name) => root.querySelector(`[data-field="${name}"]`);
  const tiles = new Map();

  function openViewer(item) {
    root.querySelector("[data-viewer-title]").textContent = item.name;
    root.querySelector("[data-viewer-body]").replaceChildren(...viewerBody(item));
    viewer.showModal();
  }
  root.querySelector("[data-viewer-close]").addEventListener("click", () => viewer.close());
  viewer.addEventListener("close", () => root.querySelector("[data-viewer-body]").replaceChildren());

  function render(project) {
    field("name").textContent = projectName(project);
    const state = field("state");
    state.textContent = STATE_LABEL[project.state] ?? project.state;
    state.dataset.state = STATE_TONE[project.state] ?? "queued";
    field("progress").textContent = progressText(project);
    field("counts").textContent = counts(project);
    updateBar(root.querySelector("[data-progress-bar]"), project.progress.fraction, transferring(project));
    const message = project.import_requested_at == null && project.state === "metadata_ready" ? STATE_MESSAGE.ready : STATE_MESSAGE[project.state];
    field("message").textContent = message ?? "";
    field("message").hidden = !message;
    const imported = project.import_requested_at != null;
    importButton.hidden = imported;
    importButton.disabled = imported || !project.attached;
    grid.replaceChildren(...keyed(tiles, project.media, (item) => mediaTile(item, openViewer)));
    root.querySelector("[data-media-empty]").hidden = project.media.length > 0;
  }

  async function load() {
    try {
      render(await api(`/api/montage/projects/${projectId}`));
    } catch (error) {
      field("message").hidden = false;
      field("message").textContent = error.message;
    }
  }

  importButton.addEventListener("click", async () => {
    importButton.disabled = true;
    try {
      render(await api(`/api/montage/projects/${projectId}/import`, { method: "POST" }));
    } catch (error) {
      importButton.disabled = false;
      field("message").hidden = false;
      field("message").textContent = error.message;
    }
  });

  connect((project) => {
    if (project.id === projectId) render(project);
  }, load);
}

const montage = document.querySelector("[data-montage]");
if (montage) initMontage(montage);
const project = document.querySelector("[data-project]");
if (project) initProject(project);
