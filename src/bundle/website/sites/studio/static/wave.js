// A track's waveform as rekordbox draws it: bass blue, mids amber, highs white, with the beat grid and the cues. What the
// eye learns here it can read there.

export const RATE = 150; // columns per second, three bytes each: low, mid, high
const BANDS = ["#2f6bff", "#f2a23c", "#fff6e6"];
const PADS = ["#28E214", "#E62828", "#305AFF", "#E0641B", "#B432FF", "#00E0FF", "#FF127B", "#F8E71C"];
export const cueColor = (cue) => cue.color ?? PADS[cue.hot ?? 0];

export class Wave {
  constructor(canvas) {
    this.canvas = canvas;
    this.context = canvas.getContext("2d");
    this.columns = new Uint8Array();
    this.peak = 1;
    this.analysis = { beats: [], numbers: [], phrases: [] };
    this.cues = [];
    new ResizeObserver(() => this.resize()).observe(canvas);
  }

  resize() {
    const scale = window.devicePixelRatio || 1;
    this.canvas.width = Math.round(this.canvas.clientWidth * scale);
    this.canvas.height = Math.round(this.canvas.clientHeight * scale);
    this.still = null;
    this.onresize?.();
  }

  load(columns, analysis, cues) {
    this.columns = columns;
    this.analysis = analysis;
    this.cues = cues;
    this.peak = columns.reduce((most, value) => Math.max(most, value), 1);
    this.still = null;
  }

  get duration() { return this.columns.length / 3 / RATE; }

  // The sound between `from` and `to` seconds: each pixel shows the loudest column it covers.
  paint(context, width, height, from, to) {
    const middle = height / 2;
    const perPixel = ((to - from) * RATE) / width;
    BANDS.forEach((color, band) => {
      context.fillStyle = color;
      for (let x = 0; x < width; x += 1) {
        const first = Math.floor(from * RATE + x * perPixel);
        const last = Math.max(first + 1, Math.floor(from * RATE + (x + 1) * perPixel));
        let level = 0;
        for (let column = Math.max(first, 0); column < last; column += 1) level = Math.max(level, this.columns[column * 3 + band] ?? 0);
        const tall = (level / this.peak) * middle * [1, 0.8, 0.55][band];
        if (tall > 0) context.fillRect(x, middle - tall, 1, tall * 2);
      }
    });
  }

  // Around the playhead at `t`, which stays in the middle, as on a deck.
  zoomed(t, seconds, dim = false) {
    const { context, canvas: { width, height } } = this;
    const from = t - seconds / 2;
    const at = (when) => ((when - from) / seconds) * width;
    const scale = window.devicePixelRatio || 1;
    context.globalAlpha = 1;
    context.fillStyle = "#0b0c0a";
    context.fillRect(0, 0, width, height);
    context.globalAlpha = dim ? 0.35 : 1;
    this.paint(context, width, height, from, from + seconds);
    context.globalAlpha = 1;
    const { beats, numbers, phrases } = this.analysis;
    let low = 0;
    for (let high = beats.length; low < high;) { const mid = (low + high) >> 1; if (beats[mid] < from) low = mid + 1; else high = mid; }
    for (let beat = low; beat < beats.length && beats[beat] < from + seconds; beat += 1) {
      const first = numbers[beat] === 1;
      context.fillStyle = first ? "rgb(255 90 80 / 90%)" : "rgb(255 255 255 / 35%)";
      const tall = first ? height * 0.13 : height * 0.07;
      context.fillRect(at(beats[beat]), 0, scale, tall);
      context.fillRect(at(beats[beat]), height - tall, scale, tall);
    }
    for (const phrase of phrases) {
      const x = at(phrase.start);
      if (x > 0 && x < width) { context.fillStyle = "rgb(210 242 74 / 55%)"; context.fillRect(x, 0, scale, height); }
    }
    for (const cue of this.cues) this.flag(cue, at(cue.t), scale);
    context.fillStyle = "#d2f24a";
    context.fillRect(width / 2 - scale, 0, 2 * scale, height);
  }

  flag(cue, x, scale) {
    const { context, canvas: { height } } = this;
    if (x < -40 * scale || x > this.canvas.width) return;
    context.fillStyle = cueColor(cue);
    context.fillRect(x, 0, 2 * scale, height);
    if (cue.hot == null) return;
    context.fillRect(x, 0, 16 * scale, 16 * scale);
    context.fillStyle = "#0b0c0a";
    context.font = `700 ${11 * scale}px "Instrument Sans", sans-serif`;
    context.fillText("ABCDEFGH"[cue.hot], x + 4.5 * scale, 12 * scale);
  }

  // The whole track, drawn once, with the playhead moving over it.
  overview(t) {
    const { context, canvas: { width, height } } = this;
    if (!width || !height) return;
    if (!this.still) {
      this.still = new OffscreenCanvas(width, height);
      const still = this.still.getContext("2d");
      still.fillStyle = "#0b0c0a";
      still.fillRect(0, 0, width, height);
      this.paint(still, width, height, 0, this.duration || 1);
    }
    context.drawImage(this.still, 0, 0);
    const scale = window.devicePixelRatio || 1;
    context.fillStyle = "rgb(11 12 10 / 55%)";
    context.fillRect(0, 0, (t / (this.duration || 1)) * width, height);
    for (const cue of this.cues) {
      context.fillStyle = cueColor(cue);
      context.fillRect((cue.t / (this.duration || 1)) * width, 0, 3 * scale, height * 0.35);
    }
    context.fillStyle = "#d2f24a";
    context.fillRect((t / (this.duration || 1)) * width - scale, 0, 2 * scale, height);
  }
}
