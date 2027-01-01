// The booth's effects, timed by each deck's own beat. A deck's sound passes its unit after the faders, so an echo keeps
// ringing once the fader is down.

export const EFFECTS = ["Echo", "Reverb", "Roll", "Gate", "Flanger"];
export const LENGTHS = [1 / 8, 1 / 4, 1 / 2, 3 / 4, 1, 2, 4]; // in beats
export const lengthName = (beats) => ({ 0.125: "1/8", 0.25: "1/4", 0.5: "1/2", 0.75: "3/4" })[beats] ?? String(beats);
// Held on the PAD FX pads, 1 to 8: effect, beats, depth.
export const PAD_EFFECTS = [["Echo", 1 / 2, 0.7], ["Echo", 3 / 4, 0.8], ["Reverb", 1, 0.8], ["Flanger", 2, 0.8], ["Roll", 1 / 2, 1], ["Roll", 1 / 4, 1], ["Roll", 1 / 8, 1], ["Gate", 1 / 2, 1]];
const AHEAD_S = 0.08; // how far ahead the gate is written
const LONGEST_S = 5;
const HALL_S = 2.6;

// One reverb for the booth: noise that dies away.
export function hall(context) {
  const { sampleRate } = context;
  const buffer = new AudioBuffer({ length: Math.round(HALL_S * sampleRate), numberOfChannels: 2, sampleRate });
  for (let channel = 0; channel < 2; channel += 1) {
    const data = buffer.getChannelData(channel);
    for (let i = 0; i < data.length; i += 1) data[i] = (Math.random() * 2 - 1) * Math.exp((-6 * i) / data.length);
  }
  return new ConvolverNode(context, { buffer });
}

export class Unit {
  constructor(deck, room, output) {
    const { context } = deck.booth;
    const gain = (value) => new GainNode(context, { gain: value });
    this.deck = deck;
    this.context = context;
    this.input = gain(1);
    this.dry = gain(1);
    this.input.connect(this.dry).connect(output);
    // Echo: what is sent in keeps coming back, softer each time.
    this.echo = new DelayNode(context, { maxDelayTime: LONGEST_S });
    [this.echoIn, this.echoBack, this.echoOut] = [gain(0), gain(0), gain(0)];
    this.input.connect(this.echoIn).connect(this.echo).connect(this.echoOut).connect(output);
    this.echo.connect(this.echoBack).connect(this.echo);
    // Roll: a line that always holds the last beats, closed into a ring while the roll is on.
    this.ring = new DelayNode(context, { maxDelayTime: LONGEST_S });
    [this.ringIn, this.ringBack, this.ringOut] = [gain(1), gain(0), gain(0)];
    this.input.connect(this.ringIn).connect(this.ring).connect(this.ringOut).connect(output);
    this.ring.connect(this.ringBack).connect(this.ring);
    // Reverb, and SMART CFX's wash.
    [this.hall, this.wash] = [gain(0), gain(0)];
    for (const send of [this.hall, this.wash]) this.input.connect(send).connect(room);
    // Flanger: a copy a few milliseconds late, swept by a slow wave.
    this.late = new DelayNode(context, { delayTime: 0.004, maxDelayTime: 0.02 });
    this.lateOut = gain(0);
    this.input.connect(this.late).connect(this.lateOut).connect(output);
    this.sweep = new OscillatorNode(context, { frequency: 0.25 });
    this.sweep.connect(gain(0.003)).connect(this.late.delayTime);
    this.sweep.start();
    this.now = null;
    setInterval(() => this.keepTime(), 25);
  }

  get beatS() { return (this.deck.beat?.ms ?? 500) / 1000; }
  glide(parameter, value, seconds = 0.008) { parameter.cancelScheduledValues(0); parameter.setTargetAtTime(value, this.context.currentTime, seconds); }

  // Turn on `effect` ({ name, beats, depth }), or off with null. Turning one on ends the one before.
  play(effect) {
    const fresh = this.now?.name !== effect?.name;
    if (this.now && fresh) this.stop();
    this.now = effect;
    if (!effect) return;
    const { name, depth } = effect;
    this.setTimes(fresh);
    if (name === "Echo") { this.glide(this.echoIn.gain, 1); this.glide(this.echoBack.gain, 0.35 + 0.45 * depth); this.glide(this.echoOut.gain, 0.25 + 0.65 * depth); }
    if (name === "Reverb") { this.glide(this.hall.gain, depth); this.glide(this.dry.gain, 1 - 0.4 * depth); }
    if (name === "Flanger") this.glide(this.lateOut.gain, 0.9 * depth);
    if (name === "Roll") {
      const share = Math.min(1, depth * 2);
      for (const [node, value] of [[this.ringIn, 0], [this.ringBack, 1], [this.ringOut, share], [this.dry, 1 - share]]) this.glide(node.gain, value, 0.003);
    }
  }

  stop() {
    for (const [node, value] of [[this.echoIn, 0], [this.hall, 0], [this.lateOut, 0], [this.ringBack, 0], [this.ringOut, 0], [this.ringIn, 1], [this.dry, 1]]) this.glide(node.gain, value);
    this.written = null;
  }

  setTimes(fresh = false) {
    const { name, beats } = this.now;
    const seconds = Math.min(LONGEST_S, beats * this.beatS);
    const line = { Echo: this.echo, Roll: this.ring }[name];
    if (name === "Flanger") this.sweep.frequency.value = 1 / Math.max(0.5, seconds * 8);
    // A roll under way keeps the length it caught, unless the owner chooses another.
    if (!line || (this.seconds === seconds && !fresh)) return;
    if (name === "Roll" && !fresh && this.beats === beats) return;
    line.delayTime.value = seconds;
    [this.seconds, this.beats] = [seconds, beats];
  }

  // The echo follows the tempo fader, and the gate opens and closes on the deck's grid.
  keepTime() {
    if (!this.now) return;
    this.setTimes();
    const { beat, playing, speed } = this.deck;
    if (this.now.name !== "Gate" || !beat || !playing || !speed) return;
    const slot = this.now.beats / 2;
    const place = beat.index + beat.part;
    for (let step = Math.floor(place / slot) + 1; (step * slot - place) * this.beatS < AHEAD_S; step += 1) {
      if (this.written != null && step <= this.written && this.written - step < 4) continue;
      const open = step % 2 === 0;
      this.dry.gain.setTargetAtTime(open ? 1 : 1 - this.now.depth, this.context.currentTime + (step * slot - place) * this.beatS, 0.003);
      this.written = step;
    }
  }
}
