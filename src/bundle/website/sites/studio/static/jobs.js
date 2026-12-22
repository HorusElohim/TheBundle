// TheBundle Studio jobs: the live job lists (dashboard and Jobs page), the job detail page, and the job rows and
// stream a storyboard shows its attempts with.
// Every value comes from the server; what it does not know renders as "—".

import { usd } from "./budget.js";
import { bytes } from "./models.js";

const DASH = "—";
const STATE_LABEL = {
  awaiting_approval: "Awaiting approval",
  queued: "Queued",
  submitted: "Submitted",
  running: "Running",
  succeeded: "Succeeded",
  failed: "Failed",
  interrupted: "Interrupted",
  cancelled: "Cancelled",
};
const FINAL = new Set(["succeeded", "failed", "interrupted", "cancelled"]);

const time = (iso) => (iso ? new Date(iso).toLocaleString() : DASH);
const title = (job) => {
  if (job.provider === "download") return `Install ${job.model}`;
  if (job.provider === "analysis") return `Analyse ${job.model}`;
  if (job.provider === "render") return `Render ${job.model}`;
  return job.workflow ?? job.model ?? (job.origin === "comfyui" ? "Queued in ComfyUI" : "API prompt");
};
const PROVIDER = {
  comfyui: { request: "ComfyUI prompt", prompt: "Show the JSON sent to ComfyUI" },
  higgsfield: { request: "Higgsfield request", prompt: "Show the JSON sent to Higgsfield" },
  download: { request: "Download", prompt: "Show the catalog files requested" },
  analysis: { request: "Analysis", prompt: "Show the source and configuration analysed" },
  render: { request: "Render", prompt: "Show the timeline, sources and parameters rendered" },
};

function runtime(job) {
  if (!job.started_at || !job.finished_at) return DASH;
  const seconds = (Date.parse(job.finished_at) - Date.parse(job.started_at)) / 1000;
  return seconds < 90 ? `${seconds.toFixed(1)} s` : `${Math.floor(seconds / 60)} min ${Math.round(seconds % 60)} s`;
}

function progressText(job) {
  const progress = job.progress;
  if (!progress) return job.state === "running" && job.started_at ? `since ${new Date(job.started_at).toLocaleTimeString()}` : "";
  const percent = progress.fraction != null ? `${Math.floor(progress.fraction * 100)}% · ` : "";
  if (job.provider === "download") {
    const rate = progress.rate != null ? ` · ${bytes(progress.rate)}/s` : "";
    return `${percent}${progress.label ?? DASH} · ${bytes(progress.value)} of ${bytes(progress.max)}${rate}`;
  }
  const step = progress.value != null && progress.max != null ? ` · ${progress.value}/${progress.max}` : "";
  const nodes = progress.total ? ` · node ${Math.min(progress.done + 1, progress.total)} of ${progress.total}` : "";
  return `${percent}${progress.label ?? progress.node ?? DASH}${step}${nodes}`;
}

// The bar shows while a job runs: filled to the fraction the server reports, sliding without one (nothing countable).
function updateBar(bar, job) {
  const fraction = job.progress?.fraction;
  bar.hidden = job.state !== "running";
  bar.classList.toggle("indeterminate", fraction == null);
  bar.firstElementChild.style.width = fraction == null ? "" : `${(fraction * 100).toFixed(1)}%`;
  if (fraction == null) bar.removeAttribute("aria-valuenow");
  else bar.setAttribute("aria-valuenow", String(Math.floor(fraction * 100)));
}

function progressBar(job) {
  const bar = element("span", { className: "job-bar" }, [element("span")]);
  for (const [name, value] of [["role", "progressbar"], ["aria-valuemin", "0"], ["aria-valuemax", "100"]]) bar.setAttribute(name, value);
  updateBar(bar, job);
  return bar;
}

export const assetUrl = (job, index, download = false) => `/api/jobs/${job.id}/assets/${index}${download ? "?download=1" : ""}`;
const kind = (asset) => (asset.media_type ?? "").split("/")[0];

export function element(tag, properties = {}, children = []) {
  const node = Object.assign(document.createElement(tag), properties);
  node.append(...children);
  return node;
}

function chip(state) {
  return element("span", { className: "chip", textContent: STATE_LABEL[state] ?? state }, []);
}

function thumbnail(job) {
  const index = job.state === "succeeded" ? job.assets.findIndex((asset) => asset.size != null) : -1;
  const asset = job.assets[index];
  if (asset && kind(asset) === "video") {
    return element("video", { className: "thumb", src: `${assetUrl(job, index)}#t=0.5`, muted: true, preload: "metadata" });
  }
  if (asset && kind(asset) === "image") return element("img", { className: "thumb", src: assetUrl(job, index), alt: "" });
  return element("span", { className: "thumb empty", textContent: STATE_LABEL[job.state] ?? DASH });
}

export function jobRow(job) {
  const state = chip(job.state);
  state.dataset.state = job.state;
  const link = element("a", { className: "job-row", href: `/jobs/${job.id}` }, [
    thumbnail(job),
    element("span", { className: "job-main" }, [
      element("strong", { textContent: title(job) }),
      element("small", { textContent: `${time(job.created_at)} · ${job.id.slice(0, 8)}` }),
    ]),
    element("span", { className: "job-progress" }, [progressText(job) || runtime(job), progressBar(job)]),
    state,
  ]);
  const item = element("li", {}, [link]);
  item.dataset.id = job.id;
  item.dataset.state = job.state;
  item.dataset.created = job.created_at;
  return item;
}

// Rebuild only the rows whose data changed, so a live list keeps its other nodes (and their players) as they are.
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

export function connect(onJob, delay = 1000) {
  const socket = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws/jobs`);
  socket.onopen = () => (delay = 1000);
  socket.onmessage = (event) => onJob(JSON.parse(event.data));
  socket.onclose = () => setTimeout(() => connect(onJob, Math.min(delay * 2, 15_000)), delay);
}

export async function api(path, options = {}) {
  const response = await fetch(path, { headers: { "Content-Type": "application/json" }, ...options });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(body.detail ?? `${response.status} ${response.statusText}`);
  return body;
}

// Lists: the dashboard's recent jobs and the Jobs page, filtered by state, kept live.

function initList(list) {
  const limit = Number(list.dataset.limit ?? 50);
  const empty = list.parentElement.querySelector("[data-jobs-empty]");
  const buttons = [...document.querySelectorAll("[data-filter]")];
  let filter = new URLSearchParams(location.search).get("state") ?? "";

  const show = (job) => !filter || job.state === filter;
  const refreshEmpty = () => (empty.hidden = list.childElementCount > 0);

  function upsert(job) {
    const old = list.querySelector(`[data-id="${job.id}"]`);
    if (!show(job)) {
      old?.remove();
    } else if (old) {
      old.replaceWith(jobRow(job));
    } else {
      // Newest first: an older job that changed is placed by its creation time, not on top.
      const next = [...list.children].find((row) => row.dataset.created < job.created_at);
      list.insertBefore(jobRow(job), next ?? null);
      while (list.childElementCount > limit) list.lastElementChild.remove();
    }
    refreshEmpty();
  }

  async function load() {
    for (const button of buttons) button.setAttribute("aria-pressed", String(button.dataset.filter === filter));
    const query = new URLSearchParams({ limit: String(limit), ...(filter ? { state: filter } : {}) });
    const jobs = await api(`/api/jobs?${query}`);
    list.replaceChildren(...jobs.map(jobRow));
    refreshEmpty();
  }

  for (const button of buttons) {
    button.addEventListener("click", () => {
      filter = button.dataset.filter;
      history.replaceState(null, "", filter ? `?state=${filter}` : location.pathname);
      load();
    });
  }
  load();
  connect(upsert);
}

// Detail: one job, its player, parameters and actions.

function setField(name, text) {
  for (const node of document.querySelectorAll(`[data-field="${name}"]`)) node.textContent = text ?? DASH;
}

function players(job) {
  const media = job.assets.map((asset, index) => {
    const url = assetUrl(job, index);
    const name = asset.path.split("/").at(-1);
    let player;
    if (asset.size == null) {
      player = element("p", { className: "hint", textContent: `${name} was missing when the job finished.` });
    } else if (kind(asset) === "video") {
      player = element("video", { src: url, controls: true, preload: "metadata", playsInline: true });
    } else if (kind(asset) === "image") {
      player = element("img", { src: url, alt: name });
    } else if (kind(asset) === "audio") {
      player = element("audio", { src: url, controls: true, preload: "metadata" });
    } else {
      player = element("p", { className: "hint", textContent: asset.media_type ?? "file" });
    }
    const size = asset.size == null ? DASH : `${(asset.size / 2 ** 20).toFixed(1)} MiB`;
    const download = element("a", { className: "open", href: assetUrl(job, index, true), textContent: "Download" });
    download.toggleAttribute("hidden", asset.size == null);
    const caption = element("figcaption", {}, [
      element("span", { textContent: `${asset.path} · ${size}` }),
      element("code", { textContent: asset.sha256 ? `sha256 ${asset.sha256.slice(0, 16)}…` : "" }),
      download,
    ]);
    return element("figure", { className: "player" }, [player, caption]);
  });
  return job.state === "succeeded" ? media : [];
}

function fileRows(job) {
  return (job.prompt?.files ?? []).map((file) =>
    element("div", {}, [
      element("dt", { textContent: `${file.folder}/${file.name}` }),
      element("dd", { textContent: `${bytes(file.size)} · sha256 ${file.sha256.slice(0, 16)}…` }),
    ]),
  );
}

function parameterRows(job) {
  if (job.provider === "download") return fileRows(job);
  const rows = Object.entries(job.parameters).map(([key, value]) => {
    const seed = job.seeds[key];
    const shown = seed != null && seed !== value ? `${value} → ${seed}` : String(value);
    const text = element("dd", { textContent: shown });
    if (typeof value === "string" && value.length > 60) text.className = "long";
    return element("div", {}, [element("dt", { textContent: key }), text]);
  });
  return rows.length ? rows : [element("p", { className: "hint", textContent: "No detected inputs." })];
}

function initDetail(root) {
  const id = root.dataset.job;
  const notice = root.querySelector("[data-notice]");
  const buttons = Object.fromEntries([...root.querySelectorAll("[data-action]")].map((button) => [button.dataset.action, button]));
  let job = null;
  let mediaKey = "";

  function say(text) {
    notice.textContent = text;
    notice.hidden = !text;
  }

  function renderApproval() {
    const card = root.querySelector("[data-approval]");
    const approval = job.approval;
    card.hidden = !approval;
    if (!approval) return;
    setField("estimate", usd(approval.usd));
    setField("estimated_at", time(approval.estimated_at));
    setField("left_per_job", usd(approval.remaining.per_job));
    setField("left_today", usd(approval.remaining.today));
    setField("left_month", usd(approval.remaining.month));
    const refusal = root.querySelector('[data-field="refusal"]');
    refusal.textContent = approval.refusal ?? "";
    refusal.hidden = !approval.refusal;
    setField("freshness", approval.fresh ? "Estimates are asked again when they are older than 5 minutes." : "This estimate is old: approving asks Higgsfield again first.");
    buttons.approve.textContent = approval.usd == null ? "Approve" : `Approve and spend $${approval.usd}`;
    buttons.approve.disabled = Boolean(approval.refusal) || approval.usd == null;
  }

  function render() {
    const paid = job.provider === "higgsfield";
    setField("workflow", title(job));
    const state = document.querySelector('[data-field="state"]');
    state.textContent = STATE_LABEL[job.state] ?? job.state;
    state.dataset.state = job.state;
    setField("progress", progressText(job));
    updateBar(root.querySelector("[data-progress-bar]"), job);
    for (const name of ["id", "provider", "provider_job_id", "model"]) setField(name, job[name]);
    setField("provider_job_label", PROVIDER[job.provider]?.request);
    root.querySelector('[data-field="provider_job_id"]').parentElement.hidden = ["download", "analysis", "render"].includes(job.provider);  // Studio is the provider
    setField("prompt_label", PROVIDER[job.provider]?.prompt);
    for (const row of root.querySelectorAll("[data-paid]")) row.hidden = !paid;
    setField("charge", job.charge ? `${usd(job.charge.usd)} · ${job.charge.state}` : "nothing reserved");
    renderApproval();
    for (const name of ["created_at", "submitted_at", "started_at", "finished_at"]) setField(name, time(job[name]));
    setField("runtime", runtime(job));
    const error = document.querySelector('[data-field="error"]');
    error.textContent = job.error ?? "";
    error.hidden = !job.error;
    root.querySelector("[data-parameters]").replaceChildren(...parameterRows(job));
    buttons.cancel.disabled = FINAL.has(job.state) || (paid && job.state === "running");
    buttons.cancel.title = paid && job.state === "running" ? "Higgsfield has started it; it runs to its end." : "";
    buttons.open.hidden = job.provider !== "comfyui";
    buttons.open.disabled = !job.has_graph;
    buttons.open.title = job.has_graph ? "Open this job's graph in ComfyUI" : "This job has no editor graph.";
    const key = JSON.stringify([job.state, job.assets]);
    if (key !== mediaKey) {
      mediaKey = key;
      const media = players(job);
      root.querySelector("[data-media]").replaceChildren(...media);
      const empty = root.querySelector("[data-media-empty]");
      empty.hidden = media.length > 0;
      empty.textContent = FINAL.has(job.state) && job.state !== "succeeded" ? "This job produced no result." : "The result appears here when the job succeeds.";
      if (job.provider === "download") empty.textContent = job.state === "succeeded" ? "Installed and verified in ComfyUI's models folder." : "The files land in ComfyUI's models folder once each one's SHA-256 matches.";
    }
  }

  async function act(name, run) {
    buttons[name].disabled = true;
    say("");
    try {
      await run();
    } catch (error) {
      say(error.message);
    } finally {
      if (job) render();
      buttons.rerun.disabled = false;
    }
  }

  buttons.rerun.addEventListener("click", () =>
    act("rerun", async () => {
      const next = await api(`/api/jobs/${id}/rerun`, { method: "POST" });
      location.assign(`/jobs/${next.id}`);
    }),
  );
  buttons.cancel.addEventListener("click", () =>
    act("cancel", async () => {
      job = await api(`/api/jobs/${id}/cancel`, { method: "POST" });
      say(FINAL.has(job.state) ? "" : "Interrupt sent to ComfyUI.");
    }),
  );
  buttons.approve.addEventListener("click", () =>
    act("approve", async () => {
      try {
        job = await api(`/api/jobs/${id}/approve`, { method: "POST", body: JSON.stringify({ usd: job.approval.usd }) });
      } finally {
        job = await api(`/api/jobs/${id}`);  // a changed estimate or a refusal shows at once
      }
    }),
  );
  buttons.estimate.addEventListener("click", () =>
    act("estimate", async () => {
      job = await api(`/api/jobs/${id}/estimate`, { method: "POST" });
    }),
  );
  buttons.open.addEventListener("click", () =>
    act("open", async () => {
      const { url } = await api(`/api/jobs/${id}/open-in-comfy`, { method: "POST" });
      if (!window.open(url, "_blank")) location.assign(url);
    }),
  );

  api(`/api/jobs/${id}`).then((loaded) => {
    job = loaded;
    root.querySelector("[data-prompt]").textContent = JSON.stringify(job.prompt, null, 1);
    render();
  }, (error) => say(error.message));
  connect((event) => {
    if (event.id !== id || !job) return;
    job = { ...job, ...event };
    render();
    if (job.provider === "higgsfield") api(`/api/jobs/${id}`).then((loaded) => ((job = loaded), render()));  // approval and charge
  });
}

for (const list of document.querySelectorAll("[data-jobs]")) initList(list);
const detail = document.querySelector("[data-job]");
if (detail) initDetail(detail);
