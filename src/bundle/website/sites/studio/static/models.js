// TheBundle Studio models: the catalog with each entry's state on this host, its license, the workflows that load it
// and its install, kept live from the job stream. Installing is a job; nothing here deletes a model.

const DASH = "—";
export const ENTRY_STATE = {
  verified: "Installed · verified",
  unverified: "Installed · not verified yet",
  partial: "Partly installed",
  missing: "Not installed",
  mismatch: "File differs from the catalog",
};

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

export function licenseFlag(license) {
  return license.commercial
    ? element("span", { className: "chip", textContent: "Commercial use allowed" })
    : element("span", { className: "chip flag", textContent: "Non-commercial" });
}

export async function install(entryId) {
  return api("/api/jobs", { method: "POST", body: JSON.stringify({ provider: "download", model: entryId }) });
}

function licenseBlock(license) {
  const lines = [element("a", { href: license.url, textContent: license.name, target: "_blank", rel: "noopener" }), " ", licenseFlag(license)];
  if (license.notes) lines.push(element("small", { textContent: license.notes }));
  if (license.excluded_regions.length) lines.push(element("small", { textContent: `Not licensed in: ${license.excluded_regions.join(", ")}` }));
  return element("div", { className: "license" }, lines);
}

function entryCard(entry, configured, progress) {
  const state = element("span", { className: "chip", textContent: configured ? ENTRY_STATE[entry.state] : "No models folder" });
  state.dataset.model = entry.state ?? "";
  const files = entry.files.map((file) =>
    element("li", {}, [
      element("code", { textContent: `${file.folder}/${file.name}` }),
      element("small", { textContent: ` ${bytes(file.size)}${file.state ? ` · ${file.state}` : ""}` }),
    ]),
  );
  const workflows = entry.workflows.length
    ? entry.workflows.map((name) => element("a", { href: `/workflows/${encodeURIComponent(name)}`, textContent: name }))
    : [element("span", { className: "hint", textContent: "No workflow in the library loads it." })];
  const actions = element("div", { className: "actions" });
  if (entry.install_job) {
    actions.append(element("a", { className: "open", href: `/jobs/${entry.install_job}`, textContent: progress ?? "Installing…" }));
  } else if (configured && entry.state !== "verified") {
    const button = element("button", { type: "button", className: "primary", textContent: `Install · ${bytes(entry.size)}` });
    button.disabled = entry.state === "mismatch";
    button.title = entry.state === "mismatch" ? "A different file holds this name; Studio never replaces a model." : "";
    button.addEventListener("click", async () => {
      button.disabled = true;
      try {
        const job = await install(entry.id);
        location.assign(`/jobs/${job.id}`);
      } catch (error) {
        button.disabled = false;
        document.querySelector("[data-status]").textContent = error.message;
      }
    });
    actions.append(button);
  }
  const source = element("a", { href: entry.source.page, textContent: entry.source.kind === "civitai" ? "Civitai" : "Hugging Face", target: "_blank", rel: "noopener" });
  const card = element("li", { className: "card catalog-entry" }, [
    element("div", { className: "card-head" }, [
      element("div", {}, [element("p", { className: "eyebrow", textContent: entry.id }), element("h2", { textContent: entry.name })]),
      state,
    ]),
    element("p", { className: "purpose", textContent: entry.purpose }),
    element("dl", { className: "facts" }, [
      element("div", {}, [element("dt", { textContent: "Size" }), element("dd", { textContent: bytes(entry.size) })]),
      element("div", {}, [element("dt", { textContent: "License" }), element("dd", {}, [licenseBlock(entry.license)])]),
      element("div", {}, [element("dt", { textContent: "Source" }), element("dd", {}, [source])]),
      element("div", {}, [element("dt", { textContent: "Workflows" }), element("dd", { className: "links" }, workflows)]),
      element("div", {}, [element("dt", { textContent: "Files" }), element("dd", {}, [element("ul", { className: "file-list" }, files)])]),
    ]),
    actions,
  ]);
  card.dataset.entry = entry.id;
  return card;
}

function progressText(job) {
  const progress = job.progress;
  if (!progress || progress.value == null) return null;
  const rate = progress.rate != null ? ` · ${bytes(progress.rate)}/s` : "";
  return `Installing · ${bytes(progress.value)} of ${bytes(progress.max)}${rate}`;
}

function initCatalog(root) {
  const list = root.querySelector("[data-entries]");
  const out = root.querySelector("[data-status]");
  const verify = root.querySelector("[data-verify]");
  const progress = {};
  let library = null;

  function render() {
    const { configured, entries, unknown, verifying } = library;
    list.replaceChildren(...entries.map((entry) => entryCard(entry, configured, progress[entry.install_job])));
    const installed = entries.filter((entry) => entry.state === "verified" || entry.state === "unverified").length;
    const unverified = entries.some((entry) => entry.files.some((file) => file.state === "unverified"));
    root.querySelector("[data-summary]").textContent = configured
      ? `${entries.length} in the catalog · ${installed} installed${verifying ? " · verifying hashes…" : ""}`
      : "No models folder configured: set BUNDLE_STUDIO_MODELS to ComfyUI's models folder.";
    verify.hidden = !configured || !unverified || verifying;
    root.querySelector("[data-unknown]").replaceChildren(
      ...unknown.map((model) => element("li", {}, [element("code", { textContent: model.path }), element("small", { textContent: ` ${bytes(model.size)}` })])),
    );
    root.querySelector("[data-unknown-empty]").hidden = unknown.length > 0;
  }

  async function load() {
    try {
      library = await api("/api/catalog");
      render();
      if (library.verifying) setTimeout(load, 3000);
    } catch (error) {
      out.textContent = error.message;
    }
  }

  verify.addEventListener("click", async () => {
    verify.disabled = true;
    library = await api("/api/catalog/verify", { method: "POST" }).catch((error) => ((out.textContent = error.message), library));
    verify.disabled = false;
    render();
    setTimeout(load, 3000);
  });

  function connect(delay = 1000) {
    const socket = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws/jobs`);
    socket.onopen = () => (delay = 1000);
    socket.onmessage = (event) => {
      const job = JSON.parse(event.data);
      if (job.provider !== "download" || !library) return;
      const known = library.entries.find((entry) => entry.id === job.model);
      progress[job.id] = progressText(job);
      if (!known || known.install_job !== job.id || ["succeeded", "failed", "interrupted", "cancelled"].includes(job.state)) load();
      else render();
    };
    socket.onclose = () => setTimeout(() => connect(Math.min(delay * 2, 15_000)), delay);
  }

  load();
  connect();
}

const root = document.querySelector("[data-catalog]");
if (root) initCatalog(root);
