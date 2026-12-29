// Moving around in a drawing: drag to move, pinch or the buttons to zoom, and flying to a part of it.

const MOVE_MS = 450;
const NEAREST = 160; // the smallest width shown, in the drawing's units

export const shape = (tag, attributes = {}, children = []) => {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
  node.append(...children);
  return node;
};

export class Viewport {
  dragged = false; // whether the last press moved the drawing: then it was not a click
  box = null;
  whole = null; // the box around all of it
  onchange = () => {};
  #flight;

  constructor(svg) {
    this.svg = svg;
    svg.addEventListener("wheel", (event) => {
      if (!event.ctrlKey) return; // a pinch; a plain scroll moves the page
      event.preventDefault();
      this.zoom(Math.exp(event.deltaY * 0.01), event.clientX, event.clientY);
    }, { passive: false });
    svg.addEventListener("pointerdown", (event) => this.#drag(event));
  }

  show(box) {
    this.box = box;
    this.svg.setAttribute("viewBox", `${box.x} ${box.y} ${box.width} ${box.height}`);
    this.onchange();
  }

  fly(to) {
    cancelAnimationFrame(this.#flight);
    const from = this.box;
    if (!from || matchMedia("(prefers-reduced-motion: reduce)").matches) { this.show(to); return; }
    const began = performance.now();
    const step = (time) => {
      const done = Math.min(1, Math.max(0, (time - began) / MOVE_MS));
      const eased = 1 - (1 - done) ** 3;
      this.show(Object.fromEntries(Object.keys(to).map((key) => [key, from[key] + (to[key] - from[key]) * eased])));
      if (done < 1) this.#flight = requestAnimationFrame(step);
    };
    this.#flight = requestAnimationFrame(step);
  }

  // Around a point of the screen, or the middle.
  zoom(factor, clientX, clientY) {
    const { box, whole } = this;
    const width = Math.min(whole.width * 1.2, Math.max(NEAREST, box.width * factor));
    const scale = width / box.width;
    const point = clientX === undefined ? { x: box.x + box.width / 2, y: box.y + box.height / 2 } : new DOMPoint(clientX, clientY).matrixTransform(this.svg.getScreenCTM().inverse());
    const next = { x: point.x - (point.x - box.x) * scale, y: point.y - (point.y - box.y) * scale, width, height: box.height * scale };
    if (clientX === undefined) this.fly(next);
    else this.show(next);
  }

  #drag(event) {
    this.dragged = false;
    const [startX, startY, from, scale] = [event.clientX, event.clientY, this.box, this.svg.getScreenCTM().a];
    const move = (next) => {
      const [dx, dy] = [next.clientX - startX, next.clientY - startY];
      if (!this.dragged && Math.hypot(dx, dy) < 5) return;
      this.dragged = true;
      cancelAnimationFrame(this.#flight);
      this.show({ ...from, x: from.x - dx / scale, y: from.y - dy / scale });
    };
    const end = () => { removeEventListener("pointermove", move); removeEventListener("pointerup", end); removeEventListener("pointercancel", end); };
    addEventListener("pointermove", move);
    addEventListener("pointerup", end);
    addEventListener("pointercancel", end);
  }
}
