// The practice booth's sound: two decks through a DJ mixer in Web Audio, on one clock, so where each deck is can be
// compared to the millisecond. A deck's position is in seconds of its sound file; the grid is moved to where it is heard.

import { EFFECTS, LENGTHS, Unit, hall } from "./effects.js";
import { hush } from "./player.js";
import { deckUrl, waveOf } from "./tracks.js";
import { api } from "./ui.js";

export const RANGES = [6, 10, 16]; // the tempo fader's reach in percent, as rekordbox offers it
const BEND = 0.12; // the most a nudge changes the speed
const NUDGE_S = 0.0005; // what one jog step moves a playing track
const SEARCH_S = 1.8 / 720; // and a paused one: a 33 rpm record under 720 steps
const TICK_MS = 20;
const EQ_DB = [-26, 6];
const level = (value) => (value < 0.5 ? EQ_DB[0] * (1 - value * 2) : EQ_DB[1] * (value * 2 - 1));

export class Booth {
  constructor() {
    this.context = new AudioContext({ latencyHint: "interactive" });
    const { context } = this;
    this.master = new GainNode(context, { gain: 0.8 });
    this.phones = new GainNode(context, { gain: 1 });
    this.phonesMaster = new GainNode(context, { gain: 0 });
    this.master.connect(this.phonesMaster).connect(this.phones);
    const output = context.destination;
    this.hasPhones = output.maxChannelCount >= 4; // a DJ controller: the room on 1-2, the headphones on 3-4
    if (this.hasPhones) {
      output.channelCount = 4;
      output.channelInterpretation = "discrete";
      const join = new ChannelMergerNode(context, { numberOfInputs: 4 });
      for (const [node, first] of [[this.master, 0], [this.phones, 2]]) {
        const split = new ChannelSplitterNode(context, { numberOfOutputs: 2 });
        const stereo = new GainNode(context, { channelCount: 2, channelCountMode: "explicit" });
        node.connect(stereo).connect(split);
        split.connect(join, 0, first);
        split.connect(join, 1, first + 1);
      }
      join.connect(output);
    } else this.master.connect(output);
    this.room = hall(context);
    this.room.connect(new GainNode(context, { gain: 3 })).connect(this.master);
    this.effect = { name: EFFECTS[0], beats: 1 / 2, depth: 0.5, on: false, decks: new Set([1]) };
    this.smart = false;
    this.decks = [new Deck(this, 1), new Deck(this, 2)];
    this.fade(0.5);
    this.mixPhones(0);
  }

  fade(value) {
    this.crossfader = value;
    this.decks[0].cross.gain.value = Math.min(1, 2 * (1 - value));
    this.decks[1].cross.gain.value = Math.min(1, 2 * value);
  }

  mixPhones(value) {
    this.phonesMix = value;
    this.phonesMaster.gain.value = value;
    for (const deck of this.decks) deck.listen(deck.inPhones);
  }

  // The BEAT FX section: one effect, on the decks its switch chooses.
  setEffect(changes) {
    Object.assign(this.effect, changes);
    for (const deck of this.decks) deck.refreshEffect();
  }
  nextEffect(step) { this.setEffect({ name: EFFECTS[(EFFECTS.indexOf(this.effect.name) + step + EFFECTS.length) % EFFECTS.length] }); }
  nextLength(step) { this.setEffect({ beats: LENGTHS[Math.min(LENGTHS.length - 1, Math.max(0, LENGTHS.indexOf(this.effect.beats) + step))] }); }

  // SMART CFX: the CFX knob opens the reverb as it closes the filter.
  setSmart(on) {
    this.smart = on;
    for (const deck of this.decks) deck.filter(deck.values.filter);
  }

  get running() { return this.context.state === "running"; }
  async wake() { if (!this.running) await this.context.resume(); }
}

export class Deck {
  constructor(booth, number) {
    this.booth = booth;
    this.number = number;
    const { context } = booth;
    this.trimmer = new GainNode(context);
    this.eq = {
      low: new BiquadFilterNode(context, { type: "lowshelf", frequency: 220 }),
      mid: new BiquadFilterNode(context, { type: "peaking", frequency: 1000, Q: 0.6 }),
      high: new BiquadFilterNode(context, { type: "highshelf", frequency: 3500 }),
    };
    this.color = new BiquadFilterNode(context, { type: "allpass" });
    this.fader = new GainNode(context);
    this.cross = new GainNode(context);
    this.tap = new GainNode(context, { gain: 0 });
    this.meter = new AnalyserNode(context, { fftSize: 1024 });
    this.trimmer.connect(this.eq.low).connect(this.eq.mid).connect(this.eq.high).connect(this.color);
    this.unit = new Unit(this, booth.room, booth.master);
    this.held = null; // the effect of the PAD FX pad under a finger
    this.color.connect(this.fader).connect(this.cross).connect(this.unit.input);
    this.color.connect(this.tap).connect(booth.phones);
    this.fader.connect(this.meter);
    this.values = { trim: 0.5, low: 0.5, mid: 0.5, high: 0.5, filter: 0.5, volume: 1, tempo: 0.5 };
    this.range = RANGES[0];
    this.inPhones = false;
    this.cue = 0;
    this.pending = 0;
    this.anchor = { at: 0, position: 0, rate: 0 };
    this.samples = new Float32Array(1024);
  }

  async load(track) {
    this.pause();
    const [detail, columns, alignment, sound] = await Promise.all([
      api(`/api/audio/tracks/${encodeURIComponent(track.id)}`),
      waveOf(track),
      api(deckUrl(track, "alignment")),
      fetch(deckUrl(track, "sound")).then(async (answer) => {
        if (!answer.ok) throw new Error((await answer.json()).detail);
        return this.booth.context.decodeAudioData(await answer.arrayBuffer());
      }),
    ]);
    Object.assign(this, { track: detail, columns, buffer: sound, offset: alignment.offset_s, measured: alignment.measured });
    this.beats = detail.analysis.beats;
    this.cue = Math.max(0, (this.beats[0] ?? 0) + this.offset);
    this.loop = null;
    this.anchor = { at: 0, position: this.cue, rate: 0 };
  }

  // Where the needle is

  get position() {
    const { at, position, rate } = this.anchor;
    const now = position + Math.max(0, this.booth.context.currentTime - at) * rate;
    const { loop } = this;
    if (loop && this.playing && now >= loop.end) return loop.start + ((now - loop.start) % (loop.end - loop.start));
    return Math.min(now, this.buffer?.duration ?? 0);
  }
  get gridTime() { return this.position - (this.offset ?? 0); }
  get playing() { return Boolean(this.source); }
  get speed() { return 1 + ((this.values.tempo - 0.5) * 2 * this.range) / 100; }
  get tempoPct() { return (this.speed - 1) * 100; }
  // The tempo at the needle: a track played by hand moves around the one number the library shows.
  get bpm() {
    const here = this.track?.analysis.tempos[this.beat?.index ?? 0] ?? this.track?.bpm;
    return here ? here * this.speed : null;
  }
  get wander() {
    const { tempos } = this.track.analysis;
    return tempos.length ? [Math.min(...tempos), Math.max(...tempos)] : [0, 0];
  }

  // The grid at the needle: which beat, how far into it, its place in the bar, and how long a beat lasts at this speed.
  get beat() {
    const { beats } = this;
    if (!beats || beats.length < 2) return null;
    let low = 0;
    for (let high = beats.length - 1; low < high;) { const mid = (low + high + 1) >> 1; if (beats[mid] <= this.gridTime) low = mid; else high = mid - 1; }
    const index = Math.min(low, beats.length - 2);
    const length = beats[index + 1] - beats[index];
    return { index, part: (this.gridTime - beats[index]) / length, number: this.track.analysis.numbers[index], ms: (length / this.speed) * 1000 };
  }

  // Transport

  play() {
    if (!this.buffer || this.playing) return;
    hush();
    const { context } = this.booth;
    const from = this.position >= this.buffer.duration - 0.01 ? 0 : this.position;
    this.source = new AudioBufferSourceNode(context, { buffer: this.buffer, playbackRate: this.speed });
    this.source.connect(this.trimmer);
    const at = context.currentTime + 0.01;
    this.applyLoop();
    this.source.start(at, from);
    this.anchor = { at, position: from, rate: this.speed };
    this.startedAt = at;
    const { source } = this;
    source.onended = () => { if (this.source === source) this.pause(); };
    this.ticking = setInterval(() => this.bend(), TICK_MS);
  }

  pause() {
    if (!this.playing) return;
    const { position, source } = this;
    this.source = null;
    clearInterval(this.ticking);
    this.pending = this.bending = 0;
    source.onended = null;
    source.stop();
    this.anchor = { at: 0, position, rate: 0 };
  }

  toggle() { if (this.previewing) this.previewing = false; else if (this.playing) this.pause(); else this.play(); }

  seek(position) {
    const { playing, startedAt } = this;
    this.pause();
    this.anchor = { at: 0, position: Math.min(Math.max(0, position), this.buffer?.duration ?? 0), rate: 0 };
    if (!playing) return;
    this.play();
    this.startedAt = startedAt; // a jump does not make the playing deck the incoming one
  }

  // The CUE button: playing, back to the point; paused elsewhere, set it here; paused on it, listen while held.
  cueDown() {
    if (!this.buffer) return;
    if (this.playing) { this.pause(); this.seek(this.cue); } else if (Math.abs(this.position - this.cue) < 0.005) { this.previewing = true; this.play(); } else this.cue = this.onBeat(this.position);
    if (!this.playing) this.seek(this.cue);
  }
  cueUp() {
    if (!this.previewing) return;
    this.previewing = false;
    this.pause();
    this.seek(this.cue);
  }

  onBeat(position) {
    if (!this.beats?.length) return position;
    const wanted = position - this.offset;
    return Math.max(0, this.beats.reduce((best, beat) => (Math.abs(beat - wanted) < Math.abs(best - wanted) ? beat : best)) + this.offset);
  }

  jumpTo(cue) { this.seek(cue.t + this.offset); }
  jumpBeats(count) {
    const { beat } = this;
    if (beat) this.seek(this.position + ((count * beat.ms) / 1000) * this.speed);
  }

  toggleLoop(count = 4) {
    const { beat } = this;
    if (this.loop) this.loop = null;
    else if (beat && beat.index + Math.ceil(count) < this.beats.length) {
      const start = this.beats[beat.index];
      const end = count < 1 ? start + count * (this.beats[beat.index + 1] - start) : this.beats[beat.index + count];
      this.loop = { start: start + this.offset, end: end + this.offset };
    }
    if (this.playing) this.seek(this.position);
  }
  applyLoop() {
    this.source.loop = Boolean(this.loop);
    if (this.loop) Object.assign(this.source, { loopStart: this.loop.start, loopEnd: this.loop.end });
  }

  // Speed

  setRate(rate) {
    if (!this.playing || rate === this.anchor.rate) return;
    const { currentTime } = this.booth.context;
    this.anchor = { at: currentTime, position: this.position, rate };
    this.source.playbackRate.setValueAtTime(rate, currentTime);
  }

  // Jog steps: push a playing track forward or back, move a paused one.
  jog(steps) {
    if (this.playing) this.pending += steps * NUDGE_S;
    else this.seek(this.position + steps * SEARCH_S);
  }

  // Spend a nudge as a short change of speed, as a hand on the platter does.
  bend() {
    const now = performance.now();
    const seconds = Math.min(0.1, (now - (this.bentAt ?? now - TICK_MS)) / 1000);
    this.bentAt = now;
    this.pending -= this.bending ? this.bending * seconds : 0;
    this.bending = Math.abs(this.pending) < 0.0002 ? 0 : Math.max(-BEND, Math.min(BEND, this.pending / (TICK_MS / 1000)));
    if (!this.bending) this.pending = 0;
    this.setRate(this.speed + this.bending);
  }

  // The channel

  set(name, value) {
    this.values[name] = value;
    const { currentTime } = this.booth.context;
    const glide = (parameter, target) => parameter.setTargetAtTime(target, currentTime, 0.01);
    if (name in this.eq) glide(this.eq[name].gain, level(value));
    else if (name === "trim") glide(this.trimmer.gain, 10 ** ((value - 0.5) * 24 / 20));
    else if (name === "volume") glide(this.fader.gain, value ** 1.5);
    else if (name === "tempo") this.setRate(this.speed + (this.bending ?? 0));
    else if (name === "filter") this.filter(value);
  }

  nextRange() {
    this.range = RANGES[(RANGES.indexOf(this.range) + 1) % RANGES.length];
    this.set("tempo", this.values.tempo);
  }

  filter(value) {
    const away = Math.abs(value - 0.5) * 2;
    this.unit.glide(this.unit.wash.gain, this.booth.smart && away >= 0.06 ? 0.7 * away : 0);
    this.color.type = away < 0.06 ? "allpass" : value < 0.5 ? "lowpass" : "highpass";
    this.color.frequency.value = value < 0.5 ? 20000 * (150 / 20000) ** away : 20 * (6000 / 20) ** away;
  }

  hold(effect) {
    this.held = effect;
    this.refreshEffect();
  }
  refreshEffect() {
    const { on, decks, ...effect } = this.booth.effect;
    this.unit.play(this.held ?? (on && decks.has(this.number) ? effect : null));
  }

  listen(on) {
    this.inPhones = on;
    this.tap.gain.value = on ? 1 - this.booth.phonesMix : 0;
  }

  get loudness() {
    this.meter.getFloatTimeDomainData(this.samples);
    return Math.min(1, Math.sqrt(this.samples.reduce((sum, value) => sum + value * value, 0) / this.samples.length) * 2.2);
  }
  get heard() { return this.playing && this.fader.gain.value * this.cross.gain.value > 0.25; }
}

// How the incoming deck sits against the one that has played longer: the gap between their beats, in milliseconds (+ is
// ahead), and how many beats apart their bars are.
export function compare(booth) {
  const [one, two] = booth.decks;
  if (!one.playing || !two.playing || !one.beat || !two.beat) return null;
  const [lead, incoming] = one.startedAt <= two.startedAt ? [one, two] : [two, one];
  const [a, b] = [lead.beat, incoming.beat];
  const gap = b.part - a.part;
  const wrapped = gap - Math.round(gap);
  const steps = b.number - a.number + (Math.round(gap) === 1 ? 1 : Math.round(gap) === -1 ? -1 : 0);
  // Studio only guesses where a bar starts, so bars are not compared for a grid it made itself.
  const barKnown = !one.track.estimated && !two.track.estimated;
  return { lead, incoming, phaseMs: wrapped * a.ms, barKnown, beatOffset: barKnown ? ((steps % 4) + 4) % 4 : 0, tempoPct: (incoming.bpm / lead.bpm - 1) * 100 };
}
