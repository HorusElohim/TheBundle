// Moving around in a drawing: drag to move, pinch (two fingers, or a trackpad) or the buttons to zoom, and flying to a part.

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
  #touches = new Map(); // the fingers on it, by pointer: where each is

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
    this.#touches.set(event.pointerId, event);
    if (this.#touches.size === 1) this.dragged = false;
    let [last, moved] = [event, 0];
    const move = (next) => {
      if (next.pointerId !== event.pointerId) return;
      const other = [...this.#touches.values()].find((touch) => touch.pointerId !== event.pointerId);
      moved += Math.hypot(next.clientX - last.clientX, next.clientY - last.clientY);
      if (other) {
        const apart = (touch) => Math.hypot(touch.clientX - other.clientX, touch.clientY - other.clientY) || 1;
        this.dragged = true;
        this.zoom(apart(last) / apart(next), (next.clientX + other.clientX) / 2, (next.clientY + other.clientY) / 2);
      }
      if (this.dragged || moved >= 5) {
        const share = this.svg.getScreenCTM().a * this.#touches.size; // each of two fingers moves it half
        this.dragged = true;
        cancelAnimationFrame(this.#flight);
        this.show({ ...this.box, x: this.box.x - (next.clientX - last.clientX) / share, y: this.box.y - (next.clientY - last.clientY) / share });
      }
      last = next;
      this.#touches.set(event.pointerId, next);
    };
    const end = (next) => {
      if (next.pointerId !== event.pointerId) return;
      this.#touches.delete(event.pointerId);
      removeEventListener("pointermove", move); removeEventListener("pointerup", end); removeEventListener("pointercancel", end);
    };
    addEventListener("pointermove", move);
    addEventListener("pointerup", end);
    addEventListener("pointercancel", end);
  }
}
