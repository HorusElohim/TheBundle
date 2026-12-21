// TheBundle Studio one-click production: the New montage form (media source, creative direction, duration, aspect
// ratio, generation engine, soundtrack) with its live summary, and every production with its stages, live from the
// job stream, and its montage playing once it is made. The options and every value come from the server; a pasted
// share link is sent in a request body and dropped.

import { api, assetUrl, connect, element, keyed } from "./jobs.js";

const STAGE_LABEL = { import: "Import", analysis: "Analysis", soundtrack: "Soundtrack", direction: "Direction", render: "Render" };
const ENGINE_LABEL = { local: "Local AI", conventional: "Deterministic" };
const STATE_LABEL = { queued: "Queued", submitted: "Starting", running: "Running", succeeded: "Ready", failed: "Failed", cancelled: "Cancelled", interrupted: "Interrupted" };

function radio(name, value, checked, label, detail = null) {
  const input = element("input", { type: "radio", name, value, checked });
  const text = [element("strong", { textContent: label })];
  if (detail) text.push(element("small", { textContent: detail }));
  return element("label", { className: "choice" }, [input, element("span", {}, text)]);
}

function summary(form, options) {
  const profile = options.profiles[form.elements.profile.value]?.label ?? "—";
  const engine = ENGINE_LABEL[form.elements.engine.value] ?? form.elements.engine.value;
  return `${profile} · ${form.elements.duration_s.value}s · ${form.elements.aspect.value} · ${engine} · no cost`;
}

function stageRow(job, stage, index, stopped) {
  const done = job.checkpoints.find((entry) => entry.stage === stage && entry.state === "done");
  const current = !done && job.state === "running" && job.progress?.node === stage;
  const state = done ? "succeeded" : current ? "running" : stage === stopped ? "failed" : "queued";
  const detail = done ? stageResult(stage, done.result) : current ? progressText(job.progress) : "";
  const node = element("li", { className: "stage" }, [
    element("span", { className: "chip", textContent: `${index + 1} · ${STAGE_LABEL[stage]}` }),
    element("small", { textContent: detail }),
  ]);
  node.querySelector(".chip").dataset.state = state;
  return node;
}

function progressText(progress) {
  if (!progress) return "Starting…";
  return progress.value != null ? `${progress.label} · ${progress.value}%` : progress.label;
}

function stageResult(stage, result) {
  if (stage === "import") return `${Object.keys(result.media).length} files verified`;
  if (stage === "analysis") return `${Object.keys(result.jobs).length} analysed${result.left_out.length ? `, ${result.left_out.length} left out` : ""}`;
  if (stage === "soundtrack") return `${result.name} — ${result.reason}`;
  if (stage === "direction") {
    const shorter = result.fallback ? ` · shortened to ${result.fallback.duration_s} s: ${result.fallback.reason}` : "";
    return `revision ${result.revision} · ${result.clips} clips${shorter}`;
  }
  const units = result.units ? ` · ${result.units.reused} of ${result.units.total} units reused` : "";
  const ai = result.generated ? ` · AI transition ${result.generated.status}${result.generated.reason ? ` (${result.generated.reason})` : ""}` : "";
  return `${result.sha256.slice(0, 12)}…${units}${ai}`;
}

function productionRow(job, stages) {
  const state = element("span", { className: "chip", textContent: STATE_LABEL[job.state] ?? job.state });
  state.dataset.state = job.state;
  const head = element("div", { className: "job-head" }, [
    element("a", { href: `/jobs/${job.id}`, textContent: job.model ?? "Production" }),
    element("span", { className: "chip", textContent: job.parameters.summary }),
    state,
  ]);
  const done = new Set(job.checkpoints.filter((entry) => entry.state === "done").map((entry) => entry.stage));
  const stopped = job.state === "failed" ? stages.find((stage) => !done.has(stage)) : null;  // where it failed
  const children = [head, element("ol", { className: "stages" }, stages.map((stage, index) => stageRow(job, stage, index, stopped)))];
  if (job.error) children.push(element("p", { className: "status failed", textContent: job.error }));
  if (job.state === "succeeded") {
    children.push(element("video", { className: "montage-player", controls: true, preload: "metadata", playsInline: true, src: assetUrl(job, 0) }));
    children.push(element("p", { className: "hint" }, [
      element("a", { href: assetUrl(job, 0, true), textContent: "Download the MP4" }),
      " · ",
      element("a", { href: assetUrl(job, 1), textContent: "render.json (provenance)" }),
      " · ",
      element("a", { href: `/montage/${job.parameters.project}`, textContent: "Open the project" }),
    ]));
  }
  return element("li", { className: "job production" }, children);
}

// Swap only the rows that changed, in place: a row moved or re-inserted would pause its player.
function place(list, nodes) {
  const current = [...list.children];
  if (current.length !== nodes.length || current.some((node, index) => node !== nodes[index] && nodes.includes(node))) {
    list.replaceChildren(...nodes);
    return;
  }
  nodes.forEach((node, index) => node !== current[index] && current[index].replaceWith(node));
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
    ...Object.entries(options.aspects).map(([name, size]) => radio("aspect", name, name === defaults.aspect, name, `${size.width}×${size.height}`)),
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
  for (const project of overview.projects) choice.append(element("option", { value: project.id, textContent: project.name || project.id.slice(0, 8) }));

  const productions = new Map();
  const rows = new Map();
  function render() {
    const ordered = [...productions.values()].sort((a, b) => b.created_at.localeCompare(a.created_at));
    place(list, keyed(rows, ordered, (job) => productionRow(job, options.stages)));
    root.querySelector("[data-productions-empty]").hidden = ordered.length > 0;
  }
  for (const job of await api("/api/jobs")) if (job.provider === "production") productions.set(job.id, job);
  render();
  connect((job) => {
    if (job.provider !== "production") return;
    productions.set(job.id, job);
    render();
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
    status.classList.remove("failed");
    status.textContent = "Starting the production…";
    try {
      const job = await api("/api/montage/productions", { method: "POST", body: JSON.stringify(body) });
      fields.link.value = "";
      productions.set(job.id, job);
      render();
      status.textContent = `Producing ${job.parameters.summary}: follow it below.`;
    } catch (error) {
      status.classList.add("failed");
      status.textContent = error.message;
    }
  });
}

const montage = document.querySelector("[data-montage]");
if (montage) initProduction(montage);
