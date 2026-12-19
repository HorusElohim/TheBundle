// TheBundle Studio workflows: the library with upload, and the run page of one workflow (form and raw JSON).

const DASH = "—";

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

function field(control) {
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

function formValues(form) {
  const values = {};
  for (const input of form.querySelectorAll("[data-kind]")) {
    const kind = input.dataset.kind;
    values[input.name] = kind === "text" || kind === "string" ? input.value : Number(input.value);
  }
  return values;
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

const library = document.querySelector("[data-workflows]");
if (library) initLibrary(library).catch((error) => (document.querySelector("[data-workflows-empty]").textContent = error.message));
const upload = document.querySelector("[data-upload]");
if (upload) initUpload(upload);
const page = document.querySelector("[data-workflow]");
if (page) initWorkflow(page).catch((error) => (page.querySelector("[data-summary]").textContent = error.message || DASH));
