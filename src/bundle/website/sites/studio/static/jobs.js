// TheBundle Studio jobs: the Jobs page, the job detail page, and the job rows and result cards other pages show.
// Every value comes from the server; what it does not know renders as "—".

import { ACTIVE, DASH, api, bytes, chip, day, disclosure, duration, element, follow, keyed, place, plural, progressBar, updateBar, usd, when, workflowKind, workflowTitle } from "./ui.js";

const STATE_LABEL = {
  awaiting_approval: "Needs approval",
  queued: "Queued",
  submitted: "Starting",
  running: "Running",
  succeeded: "Done",
  failed: "Failed",
  interrupted: "Interrupted",
  cancelled: "Cancelled",
};
const FINAL = new Set(["succeeded", "failed", "interrupted", "cancelled"]);

const time = (iso) => (iso ? new Date(iso).toLocaleString() : DASH);

// What each provider makes, how a job of it is called, and what its page says about its request.
const PROVIDER = {
  production: { type: "Montage", icon: "video", prompt: "Show what was asked for" },
  render: { type: "Render", icon: "video", prompt: "Show the timeline, sources and settings rendered" },
  analysis: { type: "File analysis", icon: "analysis", prompt: "Show the file and settings analyzed" },
  comfyui: { type: "Workflow", icon: "workflow", request: "ComfyUI prompt", prompt: "Show the JSON sent to ComfyUI" },
  higgsfield: { type: "Paid generation", icon: "image", request: "Higgsfield request", prompt: "Show the JSON sent to Higgsfield" },
  download: { type: "Model install", icon: "download", prompt: "Show the files requested" },
};
const icon = (job) => (job.workflow ? workflowKind(job.workflow) : PROVIDER[job.provider]?.icon ?? "workflow");

// A production's name ends with its settings; those have their own place beside it.
const settings = (job) => (job.provider === "production" ? job.parameters.summary : null);
export function title(job) {
  if (job.provider === "production") return (job.model ?? "Montage").replace(` · ${settings(job)}`, "");
  if (job.workflow) return workflowTitle(job.workflow);
  if (job.provider === "render") return (job.model ?? "Render").replace(/ · revision (\d+) · (\w+)$/, (_, revision, profile) => `, version ${revision}${profile === "preview" ? " (preview)" : ""}`);
  return job.model ?? (job.origin === "comfyui" ? "Made in ComfyUI" : "Edited workflow");
}

function runtime(job) {
  if (!job.started_at || !job.finished_at) return null;
  return duration((Date.parse(job.finished_at) - Date.parse(job.started_at)) / 1000);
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

export const assetUrl = (job, index, download = false) => `/api/jobs/${job.id}/assets/${index}${download ? "?download=1" : ""}`;
const kind = (asset) => (asset.media_type ?? "").split("/")[0];

export function thumbnail(job) {
  const index = job.state === "succeeded" ? job.assets.findIndex((asset) => asset.size != null) : -1;
  const asset = job.assets[index];
  if (asset && kind(asset) === "video") {
    return element("video", { className: "thumb", src: `${assetUrl(job, index)}#t=0.5`, muted: true, playsInline: true, preload: "metadata" });
  }
  if (asset && kind(asset) === "image") return element("img", { className: "thumb", src: assetUrl(job, index), alt: "", loading: "lazy" });
  const placeholder = element("span", { className: "thumb icon" });
  placeholder.dataset.icon = icon(job);
  return placeholder;
}

const stateChip = (job) => chip(STATE_LABEL[job.state] ?? job.state, job.state);

export function jobRow(job) {
  const running = job.state === "running";
  const facts = [PROVIDER[job.provider]?.type, settings(job), when(job.created_at), runtime(job)];
  const main = [
    element("strong", { textContent: title(job) }),
    element("small", { textContent: facts.filter(Boolean).join(" · ") }),
  ];
  if (job.error) main.push(element("small", { className: "row-error", textContent: job.error }));
  if (running) main.push(element("span", { className: "job-progress" }, [element("small", { textContent: progressText(job) }), progressBar(job.progress?.fraction, true)]));
  const link = element("a", { className: "job-row", href: `/jobs/${job.id}` }, [thumbnail(job), element("span", { className: "job-main" }, main), stateChip(job)]);
  const item = element("li", {}, [link]);
  item.dataset.id = job.id;
  item.dataset.state = job.state;
  return item;
}

// A finished video or image, large enough to recognise.
export function resultCard(job) {
  return element("li", {}, [
    element("a", { className: "result", href: `/jobs/${job.id}` }, [
      thumbnail(job),
      element("strong", { textContent: title(job) }),
      element("small", { textContent: `${PROVIDER[job.provider]?.type ?? job.provider} · ${when(job.created_at)}` }),
    ]),
  ]);
}

// The Jobs page: every job by day, newest first. A project's file analyses, one job per file, fold into one entry.

const VIEWS = {
  all: [],
  active: ACTIVE,
  done: ["succeeded"],
  stopped: ["failed", "interrupted", "cancelled"],
};
const PAGE_SIZE = 200;
const MOST = 500; // the API's limit

function entries(jobs) {
  const found = [];
  for (const job of jobs) {
    const last = found.at(-1);
    if (job.provider === "analysis" && last?.analyses && day(last.jobs[0].created_at) === day(job.created_at)) last.jobs.push(job);
    else if (job.provider === "analysis") found.push({ analyses: true, jobs: [job] });
    else found.push({ jobs: [job] });
  }
  // Named after its oldest job, which stays while newer files join.
  return found.map((entry) => ({ ...entry, id: entry.jobs.at(-1).id, day: day(entry.jobs[0].created_at) }));
}

function analysesEntry(entry) {
  const counts = new Map();
  for (const job of entry.jobs) counts.set(job.state, (counts.get(job.state) ?? 0) + 1);
  const tally = [...counts].map(([state, count]) => chip(`${count} ${(STATE_LABEL[state] ?? state).toLowerCase()}`, state));
  const symbol = element("span", { className: "thumb icon" });
  symbol.dataset.icon = "analysis";
  const summary = element("span", { className: "job-row" }, [
    symbol,
    element("span", { className: "job-main" }, [
      element("strong", { textContent: `${plural(entry.jobs.length, "file")} analyzed for Montage` }),
      element("small", { textContent: when(entry.jobs[0].created_at) }),
    ]),
    element("span", { className: "tally" }, tally),
  ]);
  return element("li", {}, [disclosure(`analyses-${entry.id}`, summary, [element("ul", { className: "job-list" }, entry.jobs.map(jobRow))])]);
}

function initList(root) {
  const list = root.querySelector("[data-jobs]");
  const buttons = [...root.querySelectorAll("[data-show]")];
  const type = root.querySelector("[data-type]");
  const older = root.querySelector("[data-older]");
  const query = new URLSearchParams(location.search);
  const jobs = new Map();
  const rows = new Map();
  let view = Object.hasOwn(VIEWS, query.get("show")) ? query.get("show") : "all";
  let limit = PAGE_SIZE;
  type.value = query.get("type") ?? "";
  if (type.selectedIndex < 0) type.value = "";

  const shown = (job) => (!VIEWS[view].length || VIEWS[view].includes(job.state)) && (!type.value || job.provider === type.value);

  function render() {
    const ordered = [...jobs.values()].filter(shown).sort((a, b) => b.created_at.localeCompare(a.created_at));
    const items = type.value === "analysis" ? ordered.map((job) => ({ id: job.id, day: day(job.created_at), jobs: [job] })) : entries(ordered);
    const withDays = items.flatMap((item, index) => (item.day === items[index - 1]?.day ? [item] : [{ id: `day-${item.day}`, heading: item.day }, item]));
    place(list, keyed(rows, withDays, (item) => {
      if (item.heading) return element("li", { className: "day" }, [element("h2", { textContent: item.heading })]);
      return item.jobs.length > 1 ? analysesEntry(item) : jobRow(item.jobs[0]);
    }));
    root.querySelector("[data-jobs-empty]").hidden = items.length > 0;
  }

  async function load() {
    for (const button of buttons) button.setAttribute("aria-pressed", String(button.dataset.show === view));
    const parameters = new URLSearchParams({ limit: String(limit) });
    for (const state of VIEWS[view]) parameters.append("state", state);
    if (type.value) parameters.append("provider", type.value);
    const found = await api(`/api/jobs?${parameters}`);
    jobs.clear();
    for (const job of found) jobs.set(job.id, job);
    older.hidden = found.length < limit || limit >= MOST;
    render();
  }

  const failed = (error) => {
    const empty = root.querySelector("[data-jobs-empty]");
    empty.hidden = false;
    empty.textContent = error.message;
  };

  function change() {
    limit = PAGE_SIZE;
    const chosen = new URLSearchParams({ ...(view !== "all" && { show: view }), ...(type.value && { type: type.value }) });
    history.replaceState(null, "", chosen.size ? `?${chosen}` : location.pathname);
    load().catch(failed);
  }

  for (const button of buttons) {
    button.addEventListener("click", () => {
      view = button.dataset.show;
      change();
    });
  }
  type.addEventListener("change", change);
  older.addEventListener("click", () => {
    limit = MOST;
    load().catch(failed);
  });
  follow("/ws/jobs", (job) => {
    jobs.set(job.id, job);
    render();
  }, { onOpen: () => load().catch(failed) });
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
      player = ""; // a data file: its caption offers it
    }
    const size = asset.size == null ? DASH : bytes(asset.size);
    const download = element("a", { className: "button", href: assetUrl(job, index, true), textContent: "Download" });
    download.toggleAttribute("hidden", asset.size == null);
    const share = element("a", { className: "button", href: `/portalis?job=${job.id}/${index}`, textContent: "Share" });
    share.toggleAttribute("hidden", asset.size == null || player === "" || job.provider === "production"); // a production's output is its render's
    const caption = element("figcaption", {}, [
      element("span", { textContent: `${name} · ${size}`, title: asset.sha256 ? `${asset.path} · sha256 ${asset.sha256}` : asset.path }),
      share,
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
  const shown = Object.entries(job.parameters).filter(([key]) => !["project", "summary"].includes(key)); // the page links and says them
  const rows = shown.map(([key, value]) => {
    const seed = job.seeds[key];
    const used = seed != null && seed !== value ? `${value} → ${seed}` : String(value);
    const text = element("dd", { textContent: used });
    if (typeof value === "string" && value.length > 60) text.className = "long";
    return element("div", {}, [element("dt", { textContent: key }), text]);
  });
  return rows.length ? rows : [element("p", { className: "hint", textContent: "This job took no settings." })];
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
    updateBar(root.querySelector("[data-progress-bar]"), job.progress?.fraction, job.state === "running");
    setField("type", [PROVIDER[job.provider]?.type, settings(job)].filter(Boolean).join(" · "));
    const project = root.querySelector("[data-project-link]");
    project.hidden = !job.parameters.project;
    project.href = `/montage/${job.parameters.project}`;
    for (const name of ["id", "provider", "provider_job_id", "model"]) setField(name, job[name]);
    setField("provider_job_label", PROVIDER[job.provider]?.request);
    root.querySelector('[data-field="provider_job_id"]').parentElement.hidden = !PROVIDER[job.provider]?.request;  // without one, Studio is the provider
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
    buttons.cancel.hidden = FINAL.has(job.state);
    buttons.cancel.disabled = FINAL.has(job.state) || (paid && job.state === "running");
    buttons.cancel.title = paid && job.state === "running" ? "Higgsfield has started it; it runs to its end." : "";
    buttons.rerun.hidden = job.provider === "production"; // Produce on the Montage page resumes from what is done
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
      empty.textContent = FINAL.has(job.state) && job.state !== "succeeded" ? "This job produced no result." : "The result appears here when the job is done.";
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
  follow("/ws/jobs", (event) => {
    if (event.id !== id || !job) return;
    job = { ...job, ...event };
    render();
    if (job.provider === "higgsfield") api(`/api/jobs/${id}`).then((loaded) => ((job = loaded), render()));  // approval and charge
  });
}

const page = document.querySelector("[data-jobs-page]");
if (page) initList(page);
const detail = document.querySelector("[data-job]");
if (detail) initDetail(detail);
