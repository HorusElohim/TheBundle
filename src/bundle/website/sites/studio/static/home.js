// TheBundle Studio home: the jobs under way, and the newest videos and images made, live from the job stream.

import { jobRow, resultCard } from "./jobs.js";
import { ACTIVE, api, follow, keyed, place } from "./ui.js";

const MAKERS = ["production", "render", "comfyui", "higgsfield"]; // the providers whose jobs make something to watch
const SHOWN = 8;

const root = document.querySelector("[data-home]");
const jobs = new Map();
const rows = new Map();
const cards = new Map();

function render() {
  const ordered = [...jobs.values()].sort((a, b) => b.created_at.localeCompare(a.created_at));
  const active = ordered.filter((job) => ACTIVE.includes(job.state));
  root.querySelector("[data-active-block]").hidden = active.length === 0;
  place(root.querySelector("[data-active]"), keyed(rows, active, jobRow));
  // A production and the render it ran publish the same file: it is one result, the production's. The clip an AI
  // transition generated is a part of a montage, not a result.
  const files = new Map();
  for (const job of ordered) {
    const file = job.assets[0]?.sha256;
    if (job.state !== "succeeded" || !MAKERS.includes(job.provider) || !file || job.parameters.bridge_key) continue;
    if (!files.has(file) || job.provider === "production") files.set(file, job);
  }
  const results = [...files.values()];
  place(root.querySelector("[data-results]"), keyed(cards, results.slice(0, SHOWN), resultCard));
  root.querySelector("[data-results-empty]").hidden = results.length > 0;
}

async function load() {
  const query = (name, values) => values.map((value) => `${name}=${value}`).join("&");
  const [active, made] = await Promise.all([
    api(`/api/jobs?limit=500&${query("state", ACTIVE)}`),
    api(`/api/jobs?limit=${SHOWN * 3}&state=succeeded&${query("provider", MAKERS)}`),
  ]);
  jobs.clear();
  for (const job of [...active, ...made]) jobs.set(job.id, job);
  render();
}

follow("/ws/jobs", (job) => {
  jobs.set(job.id, job);
  render();
}, { onOpen: () => load().catch(() => {}) });
