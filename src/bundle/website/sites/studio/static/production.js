// TheBundle Studio one-click production: the New montage form (media source, creative direction, duration, aspect
// ratio, generation engine, soundtrack) with its live summary, and every production with its stages, live from the
// job stream, and its montage playing once it is made. The options and every value come from the server; a pasted
// share link is sent in a request body and dropped.

import { assetUrl, title } from "./jobs.js";
import { api, bytes, chip, disclosure, element, follow, keyed, place, plural, projectName, status as say, when } from "./ui.js";

const STAGE_LABEL = { import: "Import", analysis: "Analyze", soundtrack: "Music", direction: "Edit", render: "Export" };
const ENGINE_LABEL = { local: "With one AI transition", conventional: "Without AI transitions" };
const STATE_LABEL = { queued: "Queued", submitted: "Starting", running: "Running", succeeded: "Ready", failed: "Failed", cancelled: "Cancelled", interrupted: "Interrupted" };

function radio(name, value, checked, label, detail = null, figure = null) {
  const text = [element("strong", { textContent: label })];
  if (detail) text.push(element("small", { textContent: detail }));
  const children = [element("input", { type: "radio", name, value, checked }), element("span", {}, text)];
  if (figure) children.splice(1, 0, figure);
  return element("label", { className: "choice" }, children);
}

// The frame's shape, drawn: a ratio is easier seen than read.
function shape(size) {
  const node = element("i", { className: "shape" });
  node.style.aspectRatio = `${size.width} / ${size.height}`;
  node.style[size.width >= size.height ? "width" : "height"] = "1.5rem";
  return node;
}

function summary(form, options) {
  const profile = options.profiles[form.elements.profile.value]?.label ?? "—";
  return `${profile}, ${form.elements.duration_s.value} seconds, ${form.elements.aspect.value}. Free.`;
}

const finished = (job, stage) => job.checkpoints.find((entry) => entry.stage === stage && entry.state === "done");

// One mark per stage, so how far a montage got shows at a glance.
function stageMark(job, stage, stopped) {
  const current = !finished(job, stage) && job.state === "running" && job.progress?.node === stage;
  const node = element("li", { textContent: STAGE_LABEL[stage] });
  node.dataset.state = finished(job, stage) ? "succeeded" : current ? "running" : stage === stopped ? "failed" : "queued";
  return node;
}

function progressText(progress) {
  if (!progress) return "Starting…";
  return progress.value != null ? `${progress.label} · ${progress.value}%` : progress.label;
}

function stageResult(stage, result) {
  if (stage === "import") return `${Object.keys(result.media).length} files`;
  if (stage === "analysis") return `${Object.keys(result.jobs).length} analyzed${result.left_out.length ? `, ${result.left_out.length} left out` : ""}`;
  if (stage === "soundtrack") return `${result.name} — ${result.reason}`;
  if (stage === "direction") {
    const shorter = result.fallback ? ` · shortened to ${result.fallback.duration_s} s: ${result.fallback.reason}` : "";
    return `${plural(result.clips, "shot")}, version ${result.revision}${shorter}`;
  }
  const units = result.units ? ` · ${result.units.reused} of ${result.units.total} shots reused` : "";
  const ai = result.generated ? ` · AI transition ${result.generated.status}${result.generated.reason ? ` (${result.generated.reason})` : ""}` : "";
  return `Checked and published${units}${ai}`;
}

function productionCard(job, stages) {
  const stopped = job.state === "failed" ? stages.find((stage) => !finished(job, stage)) : null; // where it failed
  const video = job.state === "succeeded" && job.assets.length > 0;
  const project = `/montage/${job.parameters.project}`;
  const screen = video
    ? element("video", { className: "screen", controls: true, preload: "metadata", playsInline: true, src: assetUrl(job, 0) })
    : element("span", { className: "screen icon" });
  if (!video) screen.dataset.icon = "video";
  const body = [
    element("div", { className: "production-head" }, [element("h3", {}, [element("a", { href: `/jobs/${job.id}`, textContent: title(job) })]), chip(STATE_LABEL[job.state] ?? job.state, job.state)]),
    element("p", { className: "hint", textContent: `${job.parameters.summary} · ${when(job.created_at)}` }),
  ];
  if (!video) body.push(element("ol", { className: "stages" }, stages.map((stage) => stageMark(job, stage, stopped))));
  if (job.state === "running") body.push(element("p", { className: "status", textContent: progressText(job.progress) }));
  if (job.error) body.push(element("p", { className: "row-error", textContent: job.error, title: job.error }));
  const actions = [element("a", { className: "button", href: project, textContent: "Open project" })];
  if (video) actions.unshift(element("a", { className: "button", href: assetUrl(job, 0, true), textContent: `Download · ${bytes(job.assets[0].size)}` }));
  body.push(element("div", { className: "actions" }, actions));
  const done = stages.filter((stage) => finished(job, stage));
  if (done.length) {
    const lines = done.map((stage) => element("div", {}, [element("dt", { textContent: STAGE_LABEL[stage] }), element("dd", { textContent: stageResult(stage, finished(job, stage).result) })]));
    const provenance = video ? [element("a", { href: assetUrl(job, 1), textContent: "Full record (render.json)" })] : [];
    body.push(disclosure(`production-${job.id}`, "What each step did", [element("dl", { className: "facts" }, lines), ...provenance]));
  }
  const node = element("li", { className: "production" }, [screen, element("div", { className: "production-body" }, body)]);
  node.dataset.state = job.state;
  return node;
}

async function initProduction(root) {
  const form = root.querySelector("[data-link-form]");
  const status = root.querySelector("[data-status]");
  const list = root.querySelector("[data-productions]");
  const options = await api("/api/montage/production");
  const defaults = options.defaults;
  root.querySelector("[data-profiles]").replaceChildren(
    ...Object.entries(options.profiles).map(([name, p]) => radio("profile", name, name === defaults.profile, p.label, p.summary)),
  );
  root.querySelector("[data-durations]").replaceChildren(
    ...options.durations.map((d) => radio("duration_s", String(d), d === defaults.duration_s, `${d} s`)),
  );
  root.querySelector("[data-aspects]").replaceChildren(
    ...Object.entries(options.aspects).map(([name, size]) => radio("aspect", name, name === defaults.aspect, name, null, shape(size))),
  );
  root.querySelector("[data-engines]").replaceChildren(
    ...Object.entries(options.engines).map(([name, text]) => radio("engine", name, name === defaults.engine, ENGINE_LABEL[name] ?? name, text)),
  );
  const shown = root.querySelector("[data-produce-summary]");
  const refresh = () => (shown.textContent = summary(form, options));
  form.addEventListener("change", refresh);
  refresh();

  const overview = await api("/api/montage");
  const choice = root.querySelector("[data-project-choice]");
  for (const project of overview.projects) choice.append(element("option", { value: project.id, textContent: projectName(project) }));
  choice.value = new URLSearchParams(location.search).get("project") ?? ""; // "Make a montage" on a project's page
  if (choice.selectedIndex < 0) choice.value = "";

  const productions = new Map();
  const rows = new Map();
  function render() {
    const ordered = [...productions.values()].sort((a, b) => b.created_at.localeCompare(a.created_at));
    place(list, keyed(rows, ordered, (job) => productionCard(job, options.stages)));
    root.querySelector("[data-productions-empty]").hidden = ordered.length > 0;
  }
  follow("/ws/jobs", (job) => {
    if (job.provider !== "production") return;
    productions.set(job.id, job);
    render();
  }, {
    async onOpen() {
      for (const job of await api("/api/jobs?provider=production&limit=500")) productions.set(job.id, job);
      render();
    },
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const fields = form.elements;
    const body = {
      link: fields.link.value,
      name: fields.name.value,
      project: fields.project.value,
      profile: fields.profile.value,
      duration_s: Number(fields.duration_s.value),
      aspect: fields.aspect.value,
      engine: fields.engine.value,
      soundtrack_link: fields.soundtrack_link.value.trim() || null,
    };
    say(status, "Starting…");
    try {
      const job = await api("/api/montage/productions", { method: "POST", body: JSON.stringify(body) });
      fields.link.value = "";
      productions.set(job.id, job);
      render();
      say(status, "Started. Follow it under Your montages.");
    } catch (error) {
      say(status, error.message, true);
    }
  });
}

const montage = document.querySelector("[data-montage]");
if (montage) initProduction(montage);
