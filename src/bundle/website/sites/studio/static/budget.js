// TheBundle Studio budget: the Budget page (switch, caps, spend, ledger) and the Dashboard's spend card.
// Every figure comes from the server's ledger; Studio never computes a price.

import { DASH, api, chip, element, follow, status, usd, when } from "./ui.js";

function set(root, name, text) {
  for (const node of root.querySelectorAll(`[data-field="${name}"]`)) node.textContent = text ?? DASH;
}

function meter(root, name, spent, cap) {
  const node = root.querySelector(`[data-meter="${name}"]`);
  if (node) node.value = Number(cap) > 0 ? Math.min(Number(spent) / Number(cap), 1) : 0;
}

function renderSpend(root, view) {
  const { budget, spend } = view;
  const paid = root.querySelector('[data-field="paid"]');
  paid.textContent = budget.paid_enabled ? "On" : "Off";
  paid.dataset.state = budget.paid_enabled ? "online" : "cancelled";
  set(root, "today", `${usd(spend.today)} of ${usd(budget.daily_usd)}`);
  set(root, "month", `${usd(spend.month)} of ${usd(budget.monthly_usd)}`);
  meter(root, "today", spend.today, budget.daily_usd);
  meter(root, "month", spend.month, budget.monthly_usd);
}

const LEDGER_LABEL = { reserved: "Reserved", settled: "Settled", released: "Released" };
const LEDGER_CHIP = { reserved: "running", settled: "succeeded", released: "cancelled" };

function ledgerRow(entry) {
  return element("li", {}, [
    element("a", { className: "job-row ledger-row", href: `/jobs/${entry.job_id}` }, [
      element("span", { className: "job-main" }, [
        element("strong", { textContent: entry.model }),
        element("small", { textContent: when(entry.reserved_at) }),
      ]),
      element("span", { className: "amount", textContent: usd(entry.usd) }),
      chip(LEDGER_LABEL[entry.state] ?? entry.state, LEDGER_CHIP[entry.state]),
    ]),
  ]);
}

function initPage(root) {
  const form = root.querySelector("[data-budget-form]");
  const out = form.querySelector("[data-status]");
  const caps = ["per_job_usd", "daily_usd", "monthly_usd"];
  let edited = false;
  form.addEventListener("input", () => (edited = true));

  function render(view) {
    renderSpend(root, view);
    set(root, "configured", view.configured ? "Higgsfield is connected" : "Higgsfield is not connected: its key is not installed on this host");
    if (!edited) {
      form.elements.paid_enabled.checked = view.budget.paid_enabled;
      for (const name of caps) form.elements[name].value = view.budget[name];
    }
    const list = root.querySelector("[data-ledger]");
    list.replaceChildren(...view.ledger.map(ledgerRow));
    root.querySelector("[data-ledger-empty]").hidden = view.ledger.length > 0;
  }

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    status(out, "Saving…");
    try {
      const body = { paid_enabled: form.elements.paid_enabled.checked };
      for (const name of caps) body[name] = form.elements[name].value;
      edited = false;
      render(await api("/api/budget", { method: "PUT", body: JSON.stringify(body) }));
      status(out, "Saved.");
    } catch (error) {
      status(out, error.message, true);
    }
  });
  return render;
}

// Refresh on every job change: a reservation, settlement or release happens with one.
function start(root, render) {
  let pending = null;
  const refresh = () => api("/api/budget").then(render, (error) => set(root, "today", error.message));
  follow("/ws/jobs", () => {
    clearTimeout(pending);
    pending = setTimeout(refresh, 300);
  }, { onOpen: refresh });
}

const page = document.querySelector("[data-budget-page]");
if (page) start(page, initPage(page));
const card = document.querySelector("[data-spend]");
if (card) start(card, (view) => renderSpend(card, view));
