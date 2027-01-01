// The Devices page: every controller Studio knows, drawn small, and which of them is plugged in.

import { Drawing } from "./controller.js";
import { allowed, connect } from "./midi.js";
import { api, chip, element, status } from "./ui.js";

const page = document.querySelector("[data-devices]");
const notice = page.querySelector("[data-notice]");
const button = page.querySelector("[data-connect]");
const devices = await api("/api/devices");
const cards = new Map(devices.map((device) => {
  const picture = element("div", { className: "controller small" });
  const state = element("span", {}, [chip("Not connected")]);
  const card = element("a", { className: "device-card", href: `/devices/${device.id}` }, [picture, element("strong", { textContent: device.name }), element("small", { textContent: device.maker }), state]);
  return [device.id, { card, state, drawing: new Drawing(picture, device) }];
}));
page.querySelector("[data-list]").replaceChildren(...[...cards.values()].map(({ card }) => element("li", {}, [card])), element("li", { className: "hint well", textContent: "More devices will come. Each is one description file in Studio." }));

const listening = new Set();
async function look() {
  try {
    await connect(devices, (connected) => {
      for (const [id, { state }] of cards) state.replaceChildren(connected.some((controller) => controller.device.id === id) ? chip("Connected", "online") : chip("Not connected"));
      status(notice, connected.length ? "" : "No known controller found. Plug it in over USB and switch it on; it appears here by itself.");
      for (const controller of connected.filter((found) => !listening.has(found))) {
        listening.add(controller);
        controller.addEventListener("control", ({ detail }) => cards.get(controller.device.id).drawing.show(detail));
      }
    });
    button.hidden = true;
  } catch (error) { status(notice, error.message, true); }
}
button.addEventListener("click", look);
if (await allowed()) look();
