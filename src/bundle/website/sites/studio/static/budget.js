// TheBundle Studio budget: the Budget page (switch, caps, spend, ledger) and the Dashboard's spend card.
// Every figure comes from the server's ledger; Studio never computes a price.

const DASH = "—";

export const usd = (value) =>
  value == null ? DASH : `$${Number(value).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 4 })}`;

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
  paid.textContent = budget.paid_enabled ? "Paid on" : "Paid off";
  paid.dataset.state = budget.paid_enabled ? "online" : "cancelled";
  set(root, "today", `${usd(spend.today)} of ${usd(budget.daily_usd)}`);
  set(root, "month", `${usd(spend.month)} of ${usd(budget.monthly_usd)}`);
  meter(root, "today", spend.today, budget.daily_usd);
  meter(root, "month", spend.month, budget.monthly_usd);
}

const LEDGER_LABEL = { reserved: "Reserved", settled: "Settled", released: "Released" };
const LEDGER_CHIP = { reserved: "running", settled: "succeeded", released: "cancelled" };

function ledgerRow(entry) {
  const chip = element("span", { className: "chip", textContent: LEDGER_LABEL[entry.state] ?? entry.state });
  chip.dataset.state = LEDGER_CHIP[entry.state] ?? "";
  const closed = entry.closed_at ? ` → ${new Date(entry.closed_at).toLocaleString()}` : "";
  return element("li", {}, [
    element("a", { className: "job-row ledger-row", href: `/jobs/${entry.job_id}` }, [
      element("span", { className: "job-main" }, [
        element("strong", { textContent: entry.model }),
        element("small", { textContent: `${new Date(entry.reserved_at).toLocaleString()}${closed} · ${entry.job_id.slice(0, 8)}` }),
      ]),
      element("span", { className: "job-progress", textContent: usd(entry.usd) }),
      chip,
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
    set(root, "configured", view.configured ? "Higgsfield configured" : "Higgsfield not configured");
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
    out.textContent = "Saving…";
    out.classList.remove("failed");
    try {
      const body = { paid_enabled: form.elements.paid_enabled.checked };
      for (const name of caps) body[name] = form.elements[name].value;
      edited = false;
      render(await api("/api/budget", { method: "PUT", body: JSON.stringify(body) }));
      out.textContent = "Saved.";
    } catch (error) {
      out.textContent = error.message;
      out.classList.add("failed");
    }
  });
  return render;
}

// Refresh on every job change (a reservation, settlement or release happens with one), over the jobs stream.
function follow(refresh, delay = 1000) {
  let pending = null;
  const socket = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws/jobs`);
  socket.onopen = () => (delay = 1000);
  socket.onmessage = () => {
    clearTimeout(pending);
    pending = setTimeout(refresh, 300);
  };
  socket.onclose = () => setTimeout(() => follow(refresh, Math.min(delay * 2, 15_000)), delay);
}

function start(root, render) {
  const refresh = () => api("/api/budget").then(render, (error) => set(root, "today", error.message));
  refresh();
  follow(refresh);
}

const page = document.querySelector("[data-budget-page]");
if (page) start(page, initPage(page));
const card = document.querySelector("[data-spend]");
if (card) start(card, (view) => renderSpend(card, view));
