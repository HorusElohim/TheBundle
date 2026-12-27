// TheBundle Studio models: the catalog with each entry's state on this host, its license, the workflows that load it
// and its install, kept live from the job stream. Installing is a job; nothing here deletes a model.

import { DASH, api, bytes, chip, disclosure, element, follow, plural, workflowTitle } from "./ui.js";

export const ENTRY_STATE = {
  verified: "Installed",
  unverified: "Installed, not checked yet",
  partial: "Partly installed",
  missing: "Not installed",
  mismatch: "Different file on disk",
};

const ENTRY_TONE = { verified: "succeeded", unverified: "running", partial: "running", mismatch: "failed" };

export function licenseFlag(license) {
  return license.commercial
    ? chip("Commercial use allowed")
    : chip("Non-commercial", "awaiting_approval");
}

export async function install(entryId) {
  return api("/api/jobs", { method: "POST", body: JSON.stringify({ provider: "download", model: entryId }) });
}

function licenseBlock(license) {
  const lines = [element("a", { href: license.url, textContent: license.name, target: "_blank", rel: "noopener" })];
  if (license.notes) lines.push(element("small", { textContent: license.notes }));
  if (license.excluded_regions.length) lines.push(element("small", { textContent: `Not licensed in: ${license.excluded_regions.join(", ")}` }));
  return element("div", { className: "license" }, lines);
}

function entryCard(entry, configured, progress) {
  const state = chip(configured ? ENTRY_STATE[entry.state] : "No models folder", ENTRY_TONE[entry.state]);
  const files = entry.files.map((file) =>
    element("li", {}, [
      element("code", { textContent: `${file.folder}/${file.name}` }),
      element("small", { textContent: ` ${bytes(file.size)}${file.state ? ` · ${file.state}` : ""}` }),
    ]),
  );
  const workflows = entry.workflows.length
    ? entry.workflows.map((name) => element("a", { href: `/workflows/${encodeURIComponent(name)}`, textContent: workflowTitle(name), title: name }))
    : [element("span", { className: "hint", textContent: "No workflow uses it yet" })];
  const actions = element("div", { className: "actions" });
  if (entry.install_job) {
    actions.append(element("a", { className: "button", href: `/jobs/${entry.install_job}`, textContent: progress ?? "Installing…" }));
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
      element("h2", { textContent: entry.name }),
      state,
    ]),
    element("p", { className: "purpose", textContent: entry.purpose }),
    element("p", { className: "tally" }, [element("span", { className: "amount", textContent: bytes(entry.size) }), licenseFlag(entry.license)]),
    actions,
    disclosure(`model-${entry.id}`, "License, files and workflows", [
      element("dl", { className: "facts" }, [
        element("div", {}, [element("dt", { textContent: "License" }), element("dd", {}, [licenseBlock(entry.license)])]),
        element("div", {}, [element("dt", { textContent: "Used by" }), element("dd", { className: "links" }, workflows)]),
        element("div", {}, [element("dt", { textContent: "Source" }), element("dd", {}, [source])]),
        element("div", {}, [element("dt", { textContent: "Files" }), element("dd", {}, [element("ul", { className: "file-list" }, files)])]),
      ]),
    ]),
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
  const search = root.querySelector("[data-search]");
  const buttons = [...root.querySelectorAll("[data-show]")];
  let view = "all";
  let library = null;

  const present = (entry) => entry.state === "verified" || entry.state === "unverified";
  function matches(entry) {
    const text = [entry.name, entry.id, entry.purpose, ...entry.workflows].join(" ").toLowerCase();
    return (view === "all" || present(entry) === (view === "installed")) && text.includes(search.value.trim().toLowerCase());
  }

  function render() {
    const { configured, entries, unknown, verifying } = library;
    const shown = entries.filter(matches);
    list.replaceChildren(...shown.map((entry) => entryCard(entry, configured, progress[entry.install_job])));
    root.querySelector("[data-entries-empty]").hidden = shown.length > 0;
    const installed = entries.filter(present).length;
    const unverified = entries.some((entry) => entry.files.some((file) => file.state === "unverified"));
    root.querySelector("[data-summary]").textContent = configured
      ? `${installed} of ${entries.length} installed.${verifying ? " Checking files…" : ""}`
      : "No models folder configured: set BUNDLE_STUDIO_MODELS to ComfyUI's models folder.";
    verify.hidden = !configured || !unverified || verifying;
    root.querySelector("[data-unknown]").replaceChildren(
      ...unknown.map((model) => element("li", {}, [element("code", { textContent: model.path }), element("small", { textContent: ` ${bytes(model.size)}` })])),
    );
    root.querySelector("[data-unknown-count]").textContent = plural(unknown.length, "file");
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

  search.addEventListener("input", render);
  for (const button of buttons) {
    button.addEventListener("click", () => {
      view = button.dataset.show;
      for (const other of buttons) other.setAttribute("aria-pressed", String(other === button));
      render();
    });
  }

  follow("/ws/jobs", (job) => {
    if (job.provider !== "download" || !library) return;
    const known = library.entries.find((entry) => entry.id === job.model);
    progress[job.id] = progressText(job);
    if (!known || known.install_job !== job.id || ["succeeded", "failed", "interrupted", "cancelled"].includes(job.state)) load();
    else render();
  }, { onOpen: load });
}

const root = document.querySelector("[data-catalog]");
if (root) initCatalog(root);
