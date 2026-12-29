// Controllers over Web MIDI. A device's description (/api/devices) says what each message means; this turns the bytes into
// "control" events and lights into bytes, and knows nothing of any one device.

const hex = (byte) => byte.toString(16).toUpperCase().padStart(2, "0");
const PLAIN = new Set(["press", "shift", "hold", "touch", "position"]);

export class Controller extends EventTarget {
  constructor(device) {
    super();
    this.device = device;
    this.heard = new Map();
    this.coarse = new Map(); // a 14-bit value's first half, until its second arrives
    this.controls = new Map(device.controls.map((control) => [control.id, control]));
    for (const control of device.controls) {
      for (const message of control.messages) {
        const [status, data] = message.on.split(" ");
        const modes = message.role.startsWith("pad") ? device.pad_modes.length : 1;
        for (let mode = 0; mode < modes; mode += 1) this.heard.set(`${status} ${hex(parseInt(data, 16) + 16 * mode)}`, { control, message, mode });
        if (message.fine) this.heard.set(message.fine, { control, message, mode: 0, fine: true });
      }
    }
  }

  get connected() { return this.input?.state === "connected"; }

  attach(input, output) {
    this.input = input;
    this.output = output;
    input.onmidimessage = ({ data }) => this.receive(data);
  }

  receive([status, data, value = 0]) {
    if (status >= 0x80 && status < 0x90) [status, value] = [status + 0x10, 0]; // a note-off is that note, let go
    const known = this.heard.get(`${hex(status)} ${hex(data ?? 0)}`);
    const bytes = [status, data, value].map(hex).join(" ");
    if (!known) return this.tell("unknown", { bytes });
    const { control, message, mode, fine } = known;
    const event = { control, role: message.role.replace(/^(pad|step)_shift$/, "$1"), shift: message.role.endsWith("shift"), mode, bytes };
    if (message.role === "value") {
      if (message.fine && !fine) { this.coarse.set(control.id, value); return undefined; }
      event.value = message.fine ? ((this.coarse.get(control.id) ?? 0) * 128 + value) / 16383 : value / 127;
    } else if (message.role.startsWith("step")) event.delta = value < 64 ? value : value - 128;
    else if (PLAIN.has(message.role) || message.role.startsWith("pad")) event.on = value > 0;
    else event.delta = value - 64;
    if (message.position) event.position = message.position;
    return this.tell("control", event);
  }

  tell(type, detail) { this.dispatchEvent(new CustomEvent(type, { detail })); }

  light(id, on, mode = 0) { this.level(id, on ? 1 : 0, mode); }

  level(id, amount, mode = 0) {
    const address = this.controls.get(id)?.light;
    if (!address || this.output?.state !== "connected") return;
    const [status, data] = address.split(" ").map((part) => parseInt(part, 16));
    this.output.send([status, data + 16 * mode, Math.round(amount * 127)]);
  }

  dark() {
    for (const control of this.device.controls) {
      for (let mode = 0; mode < (control.kind === "pad" ? this.device.pad_modes.length : 1); mode += 1) this.light(control.id, false, mode);
    }
  }
}

export const allowed = async () => {
  try { return (await navigator.permissions.query({ name: "midi" })).state === "granted"; } catch { return false; }
};

// Find the described devices among the MIDI ports, now and whenever one is plugged in or out. `onChange` gets the
// controllers that are connected. Throws, in words for the owner, when this browser cannot.
export async function connect(devices, onChange) {
  if (!window.isSecureContext) throw new Error("A browser only opens devices on this computer's own address. Open Studio at http://127.0.0.1 on the computer the controller is plugged into.");
  if (!navigator.requestMIDIAccess) throw new Error("This browser cannot talk to controllers. Open Studio in Chrome or Edge.");
  let access;
  try { access = await navigator.requestMIDIAccess(); } catch { throw new Error(`This browser refused MIDI. In Chrome, allow it from the icon beside the address and connect again. A browser inside another app, such as VS Code, cannot allow it: open ${location.origin} in Chrome.`); }
  const controllers = new Map(devices.map((device) => [device.id, new Controller(device)]));
  const look = () => {
    for (const controller of controllers.values()) {
      const named = (port) => port.name?.includes(controller.device.port) && port.state === "connected";
      const input = [...access.inputs.values()].find(named);
      if (input && input !== controller.input) controller.attach(input, [...access.outputs.values()].find(named));
      if (!input) controller.input = controller.output = undefined;
      else controller.output = [...access.outputs.values()].find(named);
    }
    onChange([...controllers.values()].filter((controller) => controller.connected));
  };
  access.onstatechange = look;
  look();
}
