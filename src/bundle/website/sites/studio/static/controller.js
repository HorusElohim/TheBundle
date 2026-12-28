// A controller drawn from its description, moving as the real one does. A control nobody has moved yet is drawn faint:
// the device does not say where its knobs stand until they move.

const make = (name, attributes = {}, children = []) => {
  const node = document.createElementNS("http://www.w3.org/2000/svg", name);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
  node.append(...children);
  return node;
};
const TURN = 270; // degrees between a knob's ends

const SHAPES = {
  button: ({ w, h }) => [Math.abs(w - h) < 4 ? make("circle", { class: "body", cx: w / 2, cy: h / 2, r: w / 2 }) : make("rect", { class: "body", width: w, height: h, rx: 3 })],
  pad: ({ w, h }) => [make("rect", { class: "body", width: w, height: h, rx: 4 })],
  knob: ({ w }) => [make("circle", { class: "body", cx: w / 2, cy: w / 2, r: w / 2 }), make("line", { class: "pointer", x1: w / 2, y1: w * 0.42, x2: w / 2, y2: w * 0.06 })],
  encoder: ({ w }) => [make("circle", { class: "body", cx: w / 2, cy: w / 2, r: w / 2 }), make("circle", { class: "pointer dot", cx: w / 2, cy: w * 0.2, r: 2.5 })],
  fader: ({ w, h }) => [make("rect", { class: "slot", x: w / 2 - 2, width: 4, height: h, rx: 2 }), make("rect", { class: "body pointer", y: h / 2 - 9, width: w, height: 18, rx: 3 })],
  slider: ({ w, h }) => [make("rect", { class: "slot", y: h / 2 - 2, width: w, height: 4, rx: 2 }), make("rect", { class: "body pointer", x: w / 2 - 8, width: 16, height: h, rx: 3 })],
  switch: ({ w, h }) => [make("rect", { class: "body", width: w, height: h, rx: 4 }), make("rect", { class: "pointer", x: w / 2 - 5, y: 2, width: 10, height: h - 4, rx: 2 })],
  meter: ({ w, h }) => Array.from({ length: 5 }, (_, step) => make("rect", { class: "segment", y: h - ((step + 1) * h) / 5 + 2, width: w, height: h / 5 - 4, rx: 1.5 })),
  jog: ({ w }) => [
    make("circle", { class: "body", cx: w / 2, cy: w / 2, r: w / 2 }),
    make("circle", { class: "top", cx: w / 2, cy: w / 2, r: w * 0.43 }),
    make("circle", { class: "groove", cx: w / 2, cy: w / 2, r: w * 0.33 }),
    make("circle", { class: "groove", cx: w / 2, cy: w / 2, r: w * 0.25 }),
    make("circle", { class: "hub", cx: w / 2, cy: w / 2, r: w * 0.16 }),
    make("line", { class: "pointer", x1: w / 2, y1: w * 0.08, x2: w / 2, y2: w * 0.3 }),
  ],
};

export class Drawing {
  constructor(host, device, { onPick } = {}) {
    this.nodes = new Map();
    this.angles = new Map();
    const svg = make("svg", { viewBox: `-8 -8 ${device.width + 16} ${device.height + 16}`, class: "controller-svg", role: "group", "aria-label": device.name });
    svg.append(make("rect", { class: "case", width: device.width, height: device.height, rx: 22 }));
    for (const control of device.controls) {
      const name = make("title");
      name.textContent = control.deck ? `${control.label}, deck ${control.deck}` : control.label;
      const node = make("g", { class: `control ${control.kind}`, transform: `translate(${control.x} ${control.y})`, "data-control": control.id }, [name, ...SHAPES[control.kind](control)]);
      const print = control.short ?? control.label;
      if (print) {
        const inside = control.kind === "pad" || (control.kind === "button" && control.w > 50);
        const text = make("text", { x: control.w / 2, y: inside ? control.h / 2 + 4 : -6, class: inside ? "inside" : "" });
        text.textContent = print;
        node.append(text);
      }
      if (control.kind !== "meter") {
        node.append(make("rect", { class: "reach", x: -4, y: -4, width: control.w + 8, height: control.h + 8 }));
        if (onPick) {
          node.setAttribute("tabindex", "0");
          node.setAttribute("role", "button");
          node.setAttribute("aria-label", name.textContent);
          node.addEventListener("click", () => onPick(control));
          node.addEventListener("keydown", (event) => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); onPick(control); } });
        }
      }
      this.nodes.set(control.id, node);
      svg.append(node);
    }
    host.replaceChildren(svg);
  }

  show({ control, role, value, delta, on, position }) {
    const node = this.nodes.get(control.id);
    node.classList.add("known");
    if (value != null) this.place(control, value);
    else if (delta != null) this.spin(control, delta * (role === "step" ? 18 : 0.5));
    else if (role === "position") { if (position && on) this.place(control, position.endsWith("1") ? 0.1 : 0.9); }
    else node.classList.toggle("down", on);
    this.flash(node);
  }

  place(control, value) {
    const mark = this.nodes.get(control.id).querySelector(".pointer");
    if (control.kind === "knob") mark.setAttribute("transform", `rotate(${(value - 0.5) * TURN} ${control.w / 2} ${control.w / 2})`);
    // The tempo fader's far end is its slow end; a channel fader's far end is its loud end.
    else if (control.kind === "fader") mark.setAttribute("y", (control.id.startsWith("tempo") ? value : 1 - value) * (control.h - 18));
    else mark.setAttribute("x", value * (control.w - mark.width.baseVal.value));
  }

  spin(control, degrees) {
    const angle = (this.angles.get(control.id) ?? 0) + degrees;
    this.angles.set(control.id, angle);
    this.nodes.get(control.id).querySelector(".pointer").setAttribute("transform", `rotate(${angle} ${control.w / 2} ${control.w / 2})`);
  }

  flash(node) {
    node.classList.add("live");
    clearTimeout(node.timer);
    node.timer = setTimeout(() => node.classList.remove("live"), 260);
  }

  light(id, on) { this.nodes.get(id)?.classList.toggle("lit", on); }
  point(id) { for (const [name, node] of this.nodes) node.classList.toggle("wanted", name === id); }
}
