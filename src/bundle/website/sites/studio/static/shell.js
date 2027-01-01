// TheBundle Studio shell, on every page: how many jobs are under way, beside Jobs in the navigation, and forms that show
// a field they refuse even when it sits in closed details (the browser alone would refuse without a word).

import { ACTIVE, api, follow } from "./ui.js";

const badge = document.querySelector("[data-active-jobs]");
let active = new Set();

function show() {
  badge.hidden = active.size === 0;
  badge.textContent = String(active.size);
  badge.setAttribute("aria-label", `${active.size} under way`);
}

async function load() {
  const jobs = await api(`/api/jobs?limit=500&${ACTIVE.map((state) => `state=${state}`).join("&")}`);
  active = new Set(jobs.map((job) => job.id));
  show();
}

document.addEventListener("invalid", ({ target }) => {
  for (let details = target.closest("details"); details; details = details.parentElement.closest("details")) details.open = true;
}, true);

follow("/ws/jobs", (job) => {
  if (ACTIVE.includes(job.state)) active.add(job.id);
  else active.delete(job.id);
  show();
}, { onOpen: () => load().catch(() => {}) });
