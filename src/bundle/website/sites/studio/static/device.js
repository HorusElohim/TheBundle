import { shortcut } from "./audio-keys.js";
// One controller, live: what is touched moves on the drawing and says what it is for; its lights can be tested; and the
// training asks for controls until the hands know where they are.

import { Drawing } from "./controller.js";
import { allowed, connect } from "./midi.js";
import { api, element, status } from "./ui.js";

const ROUNDS = 10;
const HINT_MS = 5000;
const page = document.querySelector("[data-device]");
const part = (name) => page.querySelector(`[data-${name}]`);
const device = (await api("/api/devices")).find((known) => known.id === page.dataset.device);
const drawing = new Drawing(part("drawing"), device, { onPick: (control) => touched(control) });
const readout = part("readout");
let controller;
let training;

const name = (control) => (control.deck ? `${control.label}, deck ${control.deck}` : control.label);

function describe(control, detail = {}) {
  const facts = [];
  if (detail.value != null) facts.push(`${Math.round(detail.value * 100)}%`);
  if (detail.shift) facts.push("with SHIFT");
  if (control.kind === "pad" && detail.mode != null) facts.push(device.pad_modes[detail.mode]);
  if (detail.position && detail.on) facts.push(detail.position);
  if (!readout.querySelector(".reading") || readout.dataset.control !== control.id) {
    readout.dataset.control = control.id;
    readout.replaceChildren(element("h2", { textContent: name(control) }), element("p", { textContent: control.help }), element("p", { className: "reading" }));
  }
  const value = facts.join(", ");
  if (readout.lastElementChild.textContent !== value) readout.lastElementChild.textContent = value;
}

function touched(control, detail) {
  if (training) { training.answer(control); return; }
  describe(control, detail);
}

function log(bytes, label) {
  part("log").prepend(element("li", { textContent: `${bytes}  ${label}` }));
  if (part("log").children.length > 40) part("log").lastElementChild.remove();
}

class Training {
  constructor() {
    this.left = device.controls.filter((control) => control.kind !== "meter").sort(() => Math.random() - 0.5).slice(0, ROUNDS);
    this.times = [];
    this.missed = 0;
    this.ask();
  }
  ask() {
    clearTimeout(this.hint);
    controller?.light(this.wanted?.id, false);
    drawing.point(null);
    this.wanted = this.left.pop();
    if (!this.wanted) { this.finish(); return; }
    this.asked = performance.now();
    readout.replaceChildren(element("p", { className: "hint", textContent: `${this.times.length + 1} of ${ROUNDS}` }), element("h2", { textContent: `Find ${name(this.wanted)}` }), element("p", { className: "hint", textContent: "Touch it on the device, or on the drawing." }));
    this.hint = setTimeout(() => { drawing.point(this.wanted.id); controller?.light(this.wanted.id, true); }, HINT_MS);
  }
  answer(control) {
    // Settling fingers and faders still moving from the last answer do not count against you.
    if (control.id !== this.wanted.id) { if (performance.now() - this.asked > 600 && control.id !== this.last) this.missed += 1; return; }
    this.last = control.id;
    this.times.push((performance.now() - this.asked) / 1000);
    this.ask();
  }
  finish() {
    const average = this.times.reduce((sum, seconds) => sum + seconds, 0) / this.times.length;
    readout.replaceChildren(element("h2", { textContent: `${average.toFixed(1)} seconds per control` }), element("p", { textContent: average < 1.5 ? "Your hands know this controller." : "Again tomorrow, and aim for under 1.5." }), element("p", { className: "hint", textContent: this.missed ? `Wrong controls touched: ${this.missed}` : "No wrong control touched." }));
    this.stop();
  }
  stop() {
    clearTimeout(this.hint);
    drawing.point(null);
    controller?.light(this.wanted?.id, false);
    training = null;
    part("train").textContent = "Train my hands";
  }
}

shortcut("t", "Start or stop hand training", () => part("train").click());
part("train").addEventListener("click", () => {
  if (training) { training.stop(); readout.replaceChildren(element("h2", { textContent: "Touch any control" }), element("p", { className: "hint", textContent: "On the device, or on the drawing." })); return; }
  part("train").textContent = "Stop training";
  training = new Training();
});

part("lights").addEventListener("click", async () => {
  part("lights").disabled = true;
  for (const control of device.controls.filter((candidate) => candidate.light)) {
    controller?.light(control.id, true);
    drawing.light(control.id, true);
    await new Promise((done) => { setTimeout(done, 70); });
    controller?.light(control.id, false);
    drawing.light(control.id, false);
  }
  part("lights").disabled = !controller;
});

const listening = new Set();
async function look() {
  try {
    await connect([device], ([found]) => {
      controller = found;
      Object.assign(part("status"), { textContent: found ? "Connected" : "Not connected" }).dataset.state = found ? "online" : "";
      part("lights").disabled = !found;
      status(part("notice"), found ? "" : `No ${device.name} found. Plug it in over USB and switch it on; it appears here by itself.`);
      if (!found || listening.has(found)) return;
      listening.add(found);
      found.addEventListener("control", ({ detail }) => { drawing.show(detail); log(detail.bytes, name(detail.control)); if (detail.on !== false) touched(detail.control, detail); });
      found.addEventListener("unknown", ({ detail }) => log(detail.bytes, "not in the description"));
    });
    part("connect").hidden = true;
  } catch (error) { status(part("notice"), error.message, true); }
}
part("connect").addEventListener("click", look);
if (await allowed()) look();