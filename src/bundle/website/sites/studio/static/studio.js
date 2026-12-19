// TheBundle Studio: render the live telemetry stream. Values the server did not measure stay "—",
// and the charts break where samples are missing instead of inventing a line.

const WINDOW_MS = 120_000;
const GAP_MS = 5_000;
const STALE_MS = 6_000;
const STATUS_LABEL = { connecting: "Connecting", online: "Online", unavailable: "Unavailable" };
const POD_LABEL = {
  absent: "Not created",
  stopped: "Stopped",
  starting: "Starting",
  running: "Running",
  healthy: "Healthy",
  unhealthy: "Unhealthy",
  failing: "Failing",
};
const GIB = 2 ** 30;

const history = new Map();
const rendered = new Map();
const live = document.getElementById("live");
let lastMessageAt = 0;

// Lists are rebuilt only when their content changed, not on every snapshot.
function changed(key, value) {
  const json = JSON.stringify(value);
  if (rendered.get(key) === json) return false;
  rendered.set(key, json);
  return true;
}

const dash = (value, digits = 0) => (value == null ? "—" : Number(value).toFixed(digits));
const ratio = (part, whole) => (part == null || !whole ? null : part / whole);
const gib = (bytes) => (bytes == null ? "—" : (bytes / GIB).toFixed(1));

function record(key, t, value) {
  let series = history.get(key);
  if (!series) history.set(key, (series = []));
  if (series.at(-1)?.t !== t) series.push({ t, value });
  while (series.length && series[0].t < t - WINDOW_MS) series.shift();
  return series;
}

function linePath(series, width, height) {
  const end = series.at(-1)?.t ?? 0;
  let d = "";
  let previous = null;
  for (const { t, value } of series) {
    if (value == null) {
      previous = null;
      continue;
    }
    const x = (1 - (end - t) / WINDOW_MS) * width;
    const y = height - Math.max(0, Math.min(value, 100)) / 100 * height;
    d += `${previous == null || t - previous > GAP_MS ? "M" : "L"}${x.toFixed(1)} ${y.toFixed(1)}`;
    previous = t;
  }
  return d;
}

function plot(root, key, name, t, value) {
  const path = root.querySelector(`[data-series="${name}"]`);
  const box = path.ownerSVGElement.viewBox.baseVal;
  path.setAttribute("d", linePath(record(key, t, value), box.width, box.height));
}

function ring(root, name, fraction) {
  const circle = root.querySelector(`[data-ring="${name}"]`);
  const pct = fraction == null ? 0 : Math.max(0, Math.min(fraction, 1)) * 100;
  circle.style.strokeDasharray = `${pct.toFixed(1)} 100`;
  const gauge = circle.closest(".gauge");
  gauge.classList.toggle("unknown", fraction == null);
  gauge.classList.toggle("zero", fraction != null && pct < 0.5);
}

function setText(selector, text, root = document) {
  for (const node of root.querySelectorAll(selector)) node.textContent = text;
}

function setStatus(name, status) {
  for (const chip of document.querySelectorAll(`[data-status="${name}"]`)) {
    chip.textContent = STATUS_LABEL[status] ?? status;
    chip.dataset.state = status;
  }
}

function setMeter(name, fraction) {
  for (const meter of document.querySelectorAll(`[data-meter="${name}"]`)) meter.value = fraction ?? 0;
}

function fillGpu(card, gpu, t) {
  const vram = ratio(gpu.memory_used_mib, gpu.memory_total_mib);
  if (gpu.name) setText('[data-field="name"]', gpu.name, card);
  setText('[data-field="index"]', `#${gpu.index}`, card);
  setText('[data-field="util"]', dash(gpu.utilization_pct), card);
  setText('[data-field="vram"]', gpu.memory_used_mib == null ? "—" : (gpu.memory_used_mib / 1024).toFixed(1), card);
  setText('[data-field="vram_total"]', `of ${dash(gpu.memory_total_mib == null ? null : gpu.memory_total_mib / 1024)} GiB`, card);
  setText('[data-field="temp"]', dash(gpu.temperature_c), card);
  setText('[data-field="power"]', dash(gpu.power_w), card);
  setText('[data-field="power_limit"]', `of ${dash(gpu.power_limit_w)} W`, card);
  ring(card, "util", gpu.utilization_pct == null ? null : gpu.utilization_pct / 100);
  ring(card, "vram", vram);
  ring(card, "temp", gpu.temperature_c == null ? null : gpu.temperature_c / 100);
  ring(card, "power", ratio(gpu.power_w, gpu.power_limit_w));
  plot(card, `gpu${gpu.index}.util`, "util", t, gpu.utilization_pct);
  plot(card, `gpu${gpu.index}.vram`, "vram", t, vram == null ? null : vram * 100);
}

function renderGpus(worker, t) {
  const list = document.getElementById("gpu-list");
  const template = document.getElementById("gpu-template");
  const reported = new Map(worker.gpus.map((gpu) => [String(gpu.index), gpu]));
  for (const [index, gpu] of reported) {
    if (!list.querySelector(`[data-gpu="${index}"]`)) {
      const card = template.content.firstElementChild.cloneNode(true);
      card.dataset.gpu = index;
      list.append(card);
    }
    fillGpu(list.querySelector(`[data-gpu="${index}"]`), gpu, t);
  }
  // A GPU that stopped reporting keeps its card and history, with every value unknown.
  for (const card of list.querySelectorAll("[data-gpu]")) {
    if (!reported.has(card.dataset.gpu)) fillGpu(card, { index: card.dataset.gpu }, t);
  }
  document.querySelector('[data-empty="worker"]').hidden = list.childElementCount > 0;
}

function renderHost(host, t) {
  const card = document.querySelector(".card.host");
  if (!host) {
    plot(card, "cpu", "cpu", t, null);
    return;
  }
  const ramUsed = host.ram_total_bytes == null || host.ram_available_bytes == null ? null : host.ram_total_bytes - host.ram_available_bytes;
  const diskUsed = host.disk_total_bytes - host.disk_free_bytes;
  setText('[data-bind="host.name"]', host.name);
  setText('[data-bind="host.cpu_load_pct"]', dash(host.cpu_load_pct));
  setText('[data-bind="host.cpu_count"]', dash(host.cpu_count));
  setText('[data-bind="host.ram"]', `${gib(ramUsed)} / ${gib(host.ram_total_bytes)} GiB`);
  setText('[data-bind="host.disk"]', `${gib(diskUsed)} / ${gib(host.disk_total_bytes)} GiB`);
  setMeter("host.ram", ratio(ramUsed, host.ram_total_bytes));
  setMeter("host.disk", ratio(diskUsed, host.disk_total_bytes));
  plot(card, "cpu", "cpu", t, host.cpu_load_pct);
}

function renderComfy(comfy) {
  const online = comfy.status === "online";
  setStatus("comfy.status", comfy.status);
  setText('[data-bind="comfy.queue_remaining"]', dash(comfy.queue_remaining));
  setText('[data-bind="comfy.models_count"]', comfy.models == null ? "—" : String(comfy.models.length));
  document.querySelector('[data-empty="comfy"]').hidden = online || comfy.status === "connecting";
  document.querySelector('[data-open="comfy"]').hidden = !online;
  if (!changed("models", comfy.models)) return;
  const list = document.getElementById("model-list");
  list.replaceChildren(...(comfy.models ?? []).map((name) => Object.assign(document.createElement("li"), { textContent: name })));
  const empty = document.querySelector('[data-empty="models"]');
  empty.hidden = Boolean(comfy.models?.length);
  empty.textContent = comfy.models ? "No diffusion models or checkpoints installed." : "The inventory appears once ComfyUI is online.";
}

function renderPods(pods) {
  const card = document.querySelector(".card.pods");
  card.hidden = pods == null;
  if (!pods || !changed("pods", pods)) return;
  setStatus("pods.status", pods.status);
  const template = document.getElementById("pod-template");
  const items = pods.pods.map((pod) => {
    const item = template.content.firstElementChild.cloneNode(true);
    const chip = item.querySelector('[data-field="status"]');
    item.querySelector('[data-field="pod"]').textContent = pod.pod;
    chip.textContent = POD_LABEL[pod.status] ?? pod.status;
    chip.dataset.pod = pod.status;
    const rows = pod.containers.map((container) => [container.name, container.status, ...container.ports].join(" · "));
    item.querySelector(".containers").replaceChildren(...rows.map((text) => Object.assign(document.createElement("li"), { textContent: text })));
    return item;
  });
  document.getElementById("pod-list").replaceChildren(...items);
  document.querySelector('[data-empty="pods"]').hidden = pods.status !== "unavailable";
}

function render(snapshot) {
  const t = Date.parse(snapshot.observed_at);
  lastMessageAt = Date.now();
  setLive("live");
  setText('[data-bind="observed_at"]', new Date(t).toLocaleTimeString());
  setStatus("worker.status", snapshot.worker.status);
  renderGpus(snapshot.worker, t);
  renderHost(snapshot.host, t);
  renderComfy(snapshot.comfy);
  renderPods(snapshot.pods);
}

function setLive(state) {
  live.dataset.state = state;
  live.querySelector("[data-live-label]").textContent = { live: "Live", stale: "Stale", connecting: "Connecting", reconnecting: "Reconnecting" }[state];
}

function connect(delay = 1000) {
  const socket = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws/telemetry`);
  socket.onopen = () => (delay = 1000);
  socket.onmessage = (event) => render(JSON.parse(event.data));
  socket.onclose = () => {
    setLive("reconnecting");
    setTimeout(() => connect(Math.min(delay * 2, 15_000)), delay);
  };
}

setInterval(() => {
  if (live.dataset.state === "live" && Date.now() - lastMessageAt > STALE_MS) setLive("stale");
}, 1000);
connect();
