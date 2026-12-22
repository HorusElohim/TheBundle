// TheBundle Studio workflows: the provider choice, the ComfyUI library with upload and its run pages (form and raw
// JSON) with the models each needs, and the curated Higgsfield models with their run pages, which estimate a job for the
// owner to approve.

import { install, licenseFlag } from "./models.js";

const DASH = "—";
const REQUIREMENT = {
  installed: "Installed",
  missing: "Missing · in the catalog",
  mismatch: "File differs from the catalog",
  not_in_catalog: "Missing · not in the catalog",
};

async function api(path, options = {}) {
  const response = await fetch(path, { headers: { "Content-Type": "application/json" }, ...options });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(body.detail ?? `${response.status} ${response.statusText}`);
  return body;
}

function element(tag, properties = {}, children = []) {
  const node = Object.assign(document.createElement(tag), properties);
  node.append(...children);
  return node;
}

function status(node, text, failed = false) {
  node.textContent = text;
  node.classList.toggle("failed", failed);
}

const stem = (filename) => filename.replace(/\.api\.json$|\.json$/i, "").replace(/[^A-Za-z0-9._-]+/g, "-").slice(0, 80);

async function readJson(file) {
  if (!file) return null;
  try {
    return JSON.parse(await file.text());
  } catch {
    throw new Error(`${file.name} is not valid JSON.`);
  }
}

// Library

async function initLibrary(list) {
  const empty = document.querySelector("[data-workflows-empty]");
  const workflows = await api("/api/workflows");
  list.replaceChildren(
    ...workflows.map((workflow) =>
      element("li", {}, [
        element("a", { className: "workflow-card", href: `/workflows/${encodeURIComponent(workflow.name)}` }, [
          element("strong", { textContent: workflow.name }),
          element("small", {
            textContent: `${workflow.nodes} nodes · ${workflow.controls} inputs · ${workflow.has_graph ? "editor graph" : "no editor graph"}`,
          }),
          element("span", { className: "open", textContent: "Open" }),
        ]),
      ]),
    ),
  );
  empty.hidden = workflows.length > 0;
}

function initUpload(form) {
  const out = form.querySelector("[data-status]");
  form.elements.api.addEventListener("change", () => {
    const file = form.elements.api.files[0];
    if (file && !form.elements.name.value) form.elements.name.value = stem(file.name);
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    status(out, "Uploading…");
    try {
      const name = form.elements.name.value;
      const [apiDocument, graph] = await Promise.all([readJson(form.elements.api.files[0]), readJson(form.elements.graph.files[0])]);
      const saved = await api(`/api/workflows/${encodeURIComponent(name)}`, {
        method: "PUT",
        body: JSON.stringify({ api: apiDocument, graph }),
      });
      location.assign(`/workflows/${encodeURIComponent(saved.name)}`);
    } catch (error) {
      status(out, error.message, true);
    }
  });
}

// One workflow

export function field(control) {
  const id = `control-${control.key}`;
  let input;
  if (control.kind === "text") {
    input = element("textarea", { rows: 5 });
  } else if (control.kind === "string") {
    input = element("input", { type: "text" });
  } else {
    input = element("input", { type: "number", step: control.kind === "float" ? "any" : "1" });
    if (control.kind === "seed") input.min = "-1";
  }
  Object.assign(input, { id, name: control.key, required: true });
  input.dataset.kind = control.kind;
  input.dataset.default = JSON.stringify(control.default);
  input.value = control.default;
  const hint = control.kind === "seed" ? element("button", { type: "button", className: "link", textContent: "Random (−1)" }) : "";
  if (hint) hint.addEventListener("click", () => (input.value = "-1"));
  return element("div", { className: `field ${control.kind}` }, [
    element("label", { htmlFor: id, textContent: control.label }),
    input,
    element("small", {}, [control.key, hint ? " · " : "", hint]),
  ]);
}

export function formValues(form) {
  const values = {};
  for (const input of form.querySelectorAll("[data-kind]")) {
    const kind = input.dataset.kind;
    values[input.name] = kind === "text" || kind === "string" ? input.value : Number(input.value);
  }
  return values;
}

function renderRequirements(root, requirements, form) {
  const card = root.querySelector("[data-requirements]");
  card.hidden = requirements == null;
  if (requirements == null) return;
  root.querySelector("[data-requirement-list]").replaceChildren(
    ...(requirements.length
      ? requirements.map((item) => {
          const state = element("span", { className: "chip", textContent: REQUIREMENT[item.state] });
          state.dataset.requirement = item.state;
          const entry = item.entry ? element("a", { href: "/models", textContent: item.entry }) : element("span", { textContent: "" });
          const flag = item.commercial === false ? licenseFlag({ commercial: false }) : "";
          return element("li", {}, [element("code", { textContent: item.folder ? `${item.folder}/${item.name}` : item.name }), entry, flag, state]);
        })
      : [element("li", { className: "hint", textContent: "This workflow loads no model files." })]),
  );
  const blocked = requirements.filter((item) => item.state !== "installed");
  const message = root.querySelector("[data-blocked]");
  message.textContent = blocked.length ? `Run is unavailable until every model is installed: ${blocked.map((item) => item.name).join(", ")}.` : "";
  message.hidden = !blocked.length;
  form.querySelector("button[type=submit]").disabled = blocked.length > 0;
  const restricted = [...new Set(requirements.filter((item) => item.commercial === false).map((item) => item.license))];
  const flag = root.querySelector("[data-license-flag]");
  flag.textContent = restricted.length ? `Non-commercial license: ${restricted.join(", ")}. Outputs are for research, evaluation or personal use.` : "";
  flag.hidden = !restricted.length;
  const installable = [...new Set(blocked.filter((item) => item.state === "missing" && item.entry).map((item) => item.entry))];
  const button = root.querySelector("[data-install-missing]");
  button.hidden = !installable.length;
  button.onclick = async () => {
    button.disabled = true;
    const out = root.querySelector("[data-install-status]");
    status(out, "Starting the installs…");
    const started = [];
    for (const entry of installable) {
      try {
        started.push(await install(entry));
      } catch (error) {
        status(out, error.message, true);
      }
    }
    if (started.length === 1) location.assign(`/jobs/${started[0].id}`);
    else if (started.length) location.assign("/jobs");
    button.disabled = false;
  };
}

async function initWorkflow(root) {
  const name = root.dataset.workflow;
  const form = root.querySelector("[data-run]");
  const raw = root.querySelector("[data-raw]");
  const runStatus = form.querySelector("[data-status]");
  const rawStatus = root.querySelector("[data-raw-status]");
  const workflow = await api(`/api/workflows/${encodeURIComponent(name)}`);
  const summary = `${Object.keys(workflow.api).length} nodes · ${workflow.controls.length} inputs · ${workflow.has_graph ? "editor graph kept" : "no editor graph"}`;
  root.querySelector("[data-summary]").textContent = summary;
  const fields = root.querySelector("[data-controls]");
  fields.replaceChildren(...workflow.controls.map(field));
  if (!workflow.controls.length) fields.append(element("p", { className: "hint", textContent: "No inputs detected; edit the JSON below." }));
  raw.value = JSON.stringify(workflow.api, null, 1);
  renderRequirements(root, workflow.requirements, form);

  async function run(body, out) {
    status(out, "Submitting…");
    try {
      const job = await api("/api/jobs", { method: "POST", body: JSON.stringify({ workflow: name, ...body }) });
      location.assign(`/jobs/${job.id}`);
    } catch (error) {
      status(out, error.message, true);
    }
  }

  function parsedRaw() {
    try {
      return JSON.parse(raw.value);
    } catch (error) {
      throw new Error(`The JSON does not parse: ${error.message}`);
    }
  }

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    run({ values: formValues(form) }, runStatus);
  });
  form.querySelector("[data-reset]").addEventListener("click", () => {
    for (const input of form.querySelectorAll("[data-kind]")) input.value = JSON.parse(input.dataset.default);
    status(runStatus, "");
  });
  root.querySelector("[data-run-raw]").addEventListener("click", () => {
    try {
      run({ prompt: parsedRaw() }, rawStatus);
    } catch (error) {
      status(rawStatus, error.message, true);
    }
  });
  root.querySelector("[data-save]").addEventListener("click", async () => {
    const target = root.querySelector("[data-save-name]").value.trim();
    if (!target) return status(rawStatus, "Give the new workflow a name.", true);
    try {
      const saved = await api(`/api/workflows/${encodeURIComponent(target)}`, {
        method: "PUT",
        body: JSON.stringify({ api: parsedRaw(), based_on: name }),
      });
      location.assign(`/workflows/${encodeURIComponent(saved.name)}`);
    } catch (error) {
      status(rawStatus, error.message, true);
    }
  });
}

// Provider choice and the curated Higgsfield models

function initProviders(buttons) {
  const show = (provider) => {
    for (const button of buttons) button.setAttribute("aria-pressed", String(button.dataset.provider === provider));
    for (const panel of document.querySelectorAll("[data-provider-panel]")) panel.hidden = panel.dataset.providerPanel !== provider;
  };
  for (const button of buttons) {
    button.addEventListener("click", () => {
      show(button.dataset.provider);
      history.replaceState(null, "", button.dataset.provider === "comfyui" ? location.pathname : `?provider=${button.dataset.provider}`);
    });
  }
  show(new URLSearchParams(location.search).get("provider") ?? "comfyui");
}

async function initModels(list) {
  const { higgsfield } = await api("/api/models");
  document.querySelector("[data-higgsfield-state]").textContent = higgsfield.configured
    ? "Paid models. A job is estimated first (free) and runs only after you approve it, inside the budget."
    : "Higgsfield not configured: its key is not installed on this host, so paid models are disabled.";
  list.replaceChildren(
    ...higgsfield.models.map((model) =>
      element("li", {}, [
        element("a", { className: "workflow-card", href: `/models/${model.slug}` }, [
          element("strong", { textContent: model.label }),
          element("small", { textContent: `${model.output} · ${model.slug}` }),
          element("span", { className: "open", textContent: higgsfield.configured ? "Open" : "Not configured" }),
        ]),
      ]),
    ),
  );
}

function modelField(input) {
  const id = `input-${input.name}`;
  let control;
  if (input.kind === "text") {
    control = element("textarea", { rows: 5, required: input.required });
  } else if (input.kind === "choice") {
    control = element("select", {}, input.choices.map((choice) => element("option", { value: JSON.stringify(choice), textContent: String(choice) })));
  } else if (input.kind === "boolean") {
    control = element("input", { type: "checkbox" });
  } else {
    control = element("input", { type: "number", step: input.kind === "number" ? "any" : "1" });
    if (input.minimum != null) control.min = input.minimum;
    if (input.maximum != null) control.max = input.maximum;
  }
  Object.assign(control, { id, name: input.name });
  control.dataset.kind = input.kind;
  if (input.kind === "boolean") control.checked = Boolean(input.default);
  else if (input.kind === "choice") control.value = JSON.stringify(input.default ?? input.choices[0]);
  else if (input.default != null) control.value = input.default;
  return element("div", { className: `field ${input.kind}` }, [element("label", { htmlFor: id, textContent: input.label }), control]);
}

function modelValues(form) {
  const values = {};
  for (const control of form.querySelectorAll("[data-kind]")) {
    const kind = control.dataset.kind;
    if (kind === "boolean") values[control.name] = control.checked;
    else if (kind === "choice") values[control.name] = JSON.parse(control.value);
    else if (kind === "text") values[control.name] = control.value;
    else if (control.value !== "") values[control.name] = Number(control.value);
  }
  return values;
}

async function initModel(root) {
  const slug = root.dataset.model;
  const form = root.querySelector("[data-run-model]");
  const out = form.querySelector("[data-status]");
  const { higgsfield } = await api("/api/models");
  const model = higgsfield.models.find((candidate) => candidate.slug === slug);
  form.querySelector("[data-controls]").replaceChildren(...model.inputs.map(modelField));
  const estimate = form.querySelector("[data-estimate]");
  estimate.disabled = !higgsfield.configured;
  if (!higgsfield.configured) status(out, "Higgsfield not configured: its key is not installed on this host.", true);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    status(out, "Asking Higgsfield for the price…");
    try {
      const body = { provider: "higgsfield", model: slug, values: modelValues(form) };
      const job = await api("/api/jobs", { method: "POST", body: JSON.stringify(body) });
      location.assign(`/jobs/${job.id}`);
    } catch (error) {
      status(out, error.message, true);
    }
  });
}

const providers = [...document.querySelectorAll("[data-provider]")];
if (providers.length) initProviders(providers);
const models = document.querySelector("[data-models]");
if (models) initModels(models).catch((error) => (document.querySelector("[data-higgsfield-state]").textContent = error.message));
const modelPage = document.querySelector("[data-model]");
if (modelPage) initModel(modelPage).catch((error) => status(modelPage.querySelector("[data-status]"), error.message, true));

const library = document.querySelector("[data-workflows]");
if (library) initLibrary(library).catch((error) => (document.querySelector("[data-workflows-empty]").textContent = error.message));
const upload = document.querySelector("[data-upload]");
if (upload) initUpload(upload);
const page = document.querySelector("[data-workflow]");
if (page) initWorkflow(page).catch((error) => (page.querySelector("[data-summary]").textContent = error.message || DASH));
