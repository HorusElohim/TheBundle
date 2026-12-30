// The decks on the Music page: two of them, played from the screen or the controller, and a coach that measures how well
// they are held together. There is no sync: matching by hand is the exercise.

import { shortcut } from "./audio-keys.js";
import { Booth, compare } from "./deck.js";
import { EFFECTS, PAD_EFFECTS, lengthName } from "./effects.js";
import { allowed, connect } from "./midi.js";
import { youtubeLink, bpm, cover, forPractice, keyChip, signed, time, title } from "./tracks.js";
import { api, element, plural, status } from "./ui.js";
import { Wave, cueColor } from "./wave.js";

const VIEW_S = 8;
const CHECK_S = 10;
const PADS = "ABCDEFGH";
const JUMPS = [-1, 1, -2, 2, -4, 4, -8, 8]; // the BEAT JUMP pads, as in rekordbox
const OPEN = "studio-decks";
const SILENT = "Click anywhere on this page once to turn the sound on.";
const HOT_CUE = 0;
const PAD_FX = [1, 5];
const BEAT_JUMP = 2;
const BEAT_LOOP = 6;
const LOOPS = [1 / 4, 1 / 2, 1, 2, 4, 8, 16, 32]; // the BEAT LOOP pads
const CHANNEL = [["trim", "Trim"], ["high", "High"], ["mid", "Mid"], ["low", "Low"], ["filter", "Filter"], ["volume", "Volume"]];

const page = document.querySelector("[data-booth]");
const opener = document.querySelector("[data-decks]");
const part = (name) => page.querySelector(`[data-${name}]`);
const booth = new Booth();
// What the page lists, and the song the controller's BROWSE knob is on. The page says how to bring its row into view.
export const crate = { songs: [], chosen: null, reveal: () => {} };
let controller;
let checking;
const inputs = new Map(); // "low_1": its range input, moved by the controller too

const say = (text, failed = false) => status(part("notice"), text, failed);

// Closed, the decks are silent: a sound needs its controls in sight.
function show(open) {
  if (open === !page.hidden) return;
  page.hidden = !open;
  opener.setAttribute("aria-expanded", String(open));
  cancelAnimationFrame(next);
  if (open) draw();
  else for (const deck of booth.decks) deck.pause();
}
function choose(open) {
  localStorage.setItem(OPEN, open ? "open" : "closed");
  show(open);
}

// The decks and the mixer on screen

function range(id, label, value, onInput) {
  const input = element("input", { type: "range", min: 0, max: 1, step: 0.001, value, ariaLabel: label });
  input.addEventListener("input", () => onInput(Number(input.value)));
  input.addEventListener("dblclick", () => { input.value = value; onInput(value); });
  inputs.set(id, { input, onInput });
  return input;
}

// A control moved on the device: the screen follows, through the same path as a hand on the screen.
function turn(id, value) {
  const known = inputs.get(id);
  if (!known) return;
  known.input.value = value;
  known.onInput(value);
}

const panels = booth.decks.map((deck) => {
  const host = page.querySelector(`[data-deck="${deck.number}"]`);
  const name = element("strong", { textContent: `Deck ${deck.number}` });
  const artist = element("small", { textContent: "Empty" });
  const key = element("span");
  const art = element("span", { className: "deck-art" });
  const tempo = element("strong", { className: "deck-bpm", textContent: "—" });
  const shift = element("small", { textContent: "0.0%" });
  const left = element("span", { className: "track-time" });
  const mark = element("span", { className: "platter-mark" });
  const platter = element("div", { className: "platter", ariaHidden: "true" }, [mark, element("span", { className: "platter-hub", textContent: deck.number })]);
  const cue = element("button", { type: "button", className: "round cue", textContent: "Cue" });
  const play = element("button", { type: "button", className: "round play", textContent: "Play", onclick: () => press(deck) });
  cue.addEventListener("pointerdown", () => act(() => deck.cueDown()));
  for (const end of ["pointerup", "pointerleave"]) cue.addEventListener(end, () => deck.cueUp());
  cue.addEventListener("keydown", (event) => { if ((event.key === " " || event.key === "Enter") && !event.repeat) act(() => deck.cueDown()); });
  cue.addEventListener("keyup", () => deck.cueUp());
  const leftDeck = deck.number === 1;
  shortcut(leftDeck ? "a" : "l", `Deck ${deck.number} · play or pause`, () => press(deck));
  shortcut(leftDeck ? "q" : "p", `Deck ${deck.number} · cue (hold to listen)`, () => { show(true); act(() => deck.cueDown()); }, () => deck.cueUp());
  play.title = leftDeck ? "Play / pause (A)" : "Play / pause (L)";
  cue.title = leftDeck ? "Cue (Q)" : "Cue (P)";
  const pads = element("div", { className: "deck-pads" });
  const slider = range(`tempo_${deck.number}`, `Deck ${deck.number} tempo`, 0.5, (value) => deck.set("tempo", value));
  const reach = element("button", { type: "button", className: "link", textContent: `±${deck.range}%`, ariaLabel: `Deck ${deck.number} tempo range`, onclick: () => { deck.nextRange(); reach.textContent = `±${deck.range}%`; } });
  const nudge = (steps, label) => element("button", { type: "button", textContent: label, ariaLabel: `${steps < 0 ? "Hold back" : "Push"} deck ${deck.number}`, onclick: () => deck.jog(steps) });
  host.replaceChildren(
    element("div", { className: "deck-head" }, [art, element("div", { className: "job-main" }, [name, artist, key]), element("div", { className: "deck-tempo" }, [tempo, shift])]),
    element("div", { className: "deck-body" }, [platter, element("div", { className: "deck-buttons" }, [cue, play, nudge(-20, "Hold"), nudge(20, "Push")])]),
    pads,
    element("div", { className: "tempo" }, [element("span", {}, [element("span", {}, ["Tempo ", reach]), left]), slider]),
  );
  return { deck, name, artist, key, art, tempo, shift, left, mark, play, pads, reach, wave: new Wave(page.querySelector(`[data-wave="${deck.number}"]`)) };
});

function act(work) {
  booth.wake().catch(() => {});
  work();
}

// PLAY on an empty deck says what is missing.
function press(deck) {
  show(true);
  if (deck.buffer) act(() => deck.toggle());
  else say(crate.songs.some(forPractice) ? `Deck ${deck.number} is empty. Press ${deck.number} beside a song below to load it.` : "No song in this list is on this computer right now. Plug in the drive that holds your music, or choose another list.", true);
}

function drawPads({ deck, pads }) {
  const cues = deck.track?.cues ?? [];
  pads.replaceChildren(...[...PADS].map((letter, hot) => {
    const cue = cues.find((candidate) => candidate.hot === hot);
    const pad = element("button", { type: "button", className: cue ? "pad set" : "pad", disabled: !cue, title: cue?.name ?? "", onclick: () => act(() => deck.jumpTo(cue)) }, [element("b", { textContent: letter }), element("span", { textContent: cue?.name || (cue ? time(cue.t) : "") })]);
    if (cue) pad.style.setProperty("--pad", cueColor(cue));
    controller?.light(`pad${hot + 1}_${deck.number}`, Boolean(cue), HOT_CUE);
    return pad;
  }));
}

function phones(deck) {
  deck.listen(!deck.inPhones);
  page.querySelector(`[data-phones="${deck.number}"]`).setAttribute("aria-pressed", String(deck.inPhones));
  controller?.light(`phones_${deck.number}`, deck.inPhones);
}

const strip = (deck) => element("div", { className: "strip-channel" }, [
  element("strong", { textContent: `Deck ${deck.number}` }),
  ...CHANNEL.map(([control, label]) => element("label", {}, [label, range(`${control}_${deck.number}`, `Deck ${deck.number} ${label.toLowerCase()}`, control === "volume" ? 1 : 0.5, (value) => deck.set(control, value))])),
  Object.assign(element("button", { type: "button", textContent: "Headphones", onclick: () => phones(deck) }), { ariaPressed: "false" }),
]);
part("mixer").replaceChildren(
  element("div", { className: "channels" }, booth.decks.map(strip)),
  element("label", { className: "crossfader" }, ["Crossfader", range("crossfader", "Crossfader", 0.5, (value) => booth.fade(value))]),
  element("p", { className: "hint", textContent: booth.hasPhones ? "Headphones play through the controller." : "To hear a deck in the controller's headphones, choose it as this Mac's sound output, then reload." }),
);
const choices = (label, names, choose) => element("div", { className: "segments", role: "group", ariaLabel: label }, names.map((name) => element("button", { type: "button", value: name, textContent: name, onclick: () => choose(name) })));
const CHANNELS = { "Deck 1": [1], "Deck 2": [2], Both: [1, 2] };
const effects = {
  names: choices("Effect", EFFECTS, (name) => effect(() => booth.setEffect({ name }))),
  decks: choices("Effect on", Object.keys(CHANNELS), (name) => effect(() => booth.setEffect({ decks: new Set(CHANNELS[name]) }))),
  length: element("output"),
  on: element("button", { type: "button", className: "fx-on", textContent: "Effect on", onclick: () => effect(() => booth.setEffect({ on: !booth.effect.on })) }),
  smart: element("button", { type: "button", textContent: "Smart CFX", title: "The Filter knobs open a reverb too", onclick: () => effect(() => booth.setSmart(!booth.smart)) }),
};

// Every change of the effects, from the screen or the controller, shows on both.
function effect(change) {
  change();
  const { name, beats, on, decks } = booth.effect;
  for (const button of effects.names.children) button.setAttribute("aria-pressed", String(button.value === name));
  for (const button of effects.decks.children) button.setAttribute("aria-pressed", String(CHANNELS[button.value].join() === [...decks].sort().join()));
  effects.length.textContent = `${lengthName(beats)} beat${beats > 1 ? "s" : ""}`;
  effects.on.setAttribute("aria-pressed", String(on));
  effects.smart.setAttribute("aria-pressed", String(booth.smart));
  controller?.light("fx_on", on);
  controller?.light("smart_cfx", booth.smart);
}

part("effects").append(
  element("div", { className: "block-head" }, [element("h2", { textContent: "Effects" }), effects.smart]),
  effects.names,
  element("div", { className: "fx-row" }, [
    element("button", { type: "button", textContent: "◁", ariaLabel: "Shorter", onclick: () => effect(() => booth.nextLength(-1)) }), effects.length,
    element("button", { type: "button", textContent: "▷", ariaLabel: "Longer", onclick: () => effect(() => booth.nextLength(1)) }),
    element("label", {}, ["Depth", range("fx_depth", "Effect depth", 0.5, (depth) => booth.setEffect({ depth }))]),
  ]),
  element("div", { className: "fx-row" }, [effects.decks, effects.on]),
);
effect(() => {});
for (const deck of booth.decks) part("mixer").querySelectorAll(".strip-channel button")[deck.number - 1].dataset.phones = deck.number;
inputs.set("phones_mix", { input: {}, onInput: (value) => booth.mixPhones(value) });

// Loading

async function load(deck, track) {
  if (deck.playing) { say(`Deck ${deck.number} is playing. Pause it before loading another track.`, true); return; }
  const panel = panels[deck.number - 1];
  say(track.bpm ? `Loading ${title(track)} on deck ${deck.number}…` : `Finding the beat of ${title(track)}. The first time takes a few seconds…`);
  try {
    await deck.load(track);
    panel.name.textContent = title(track);
    panel.artist.textContent = track.artist ?? "";
    panel.key.replaceChildren(keyChip(track));
    panel.art.replaceChildren(cover(track));
    panel.name.parentElement.querySelector(".youtube-link")?.remove();
    panel.name.parentElement.append(youtubeLink(track));
    panel.position = null;
    panel.wave.load(deck.columns, deck.track.analysis, deck.track.cues);
    drawPads(panel);
    const [slowest, fastest] = deck.wander;
    if (!deck.beats.length) say("No steady beat was found in this track, so it plays but cannot be compared.");
    else say(fastest - slowest > 1 ? `${title(track)} moves between ${bpm(slowest)} and ${bpm(fastest)} BPM. To learn, pick one with a steady tempo.` : "");
  } catch (error) { say(error.message, true); }
}

function browse(steps) {
  const songs = crate.songs.filter(forPractice);
  const at = songs.findIndex((song) => song.id === crate.chosen?.id);
  crate.chosen = songs[Math.min(Math.max(0, at < 0 ? 0 : at + steps), songs.length - 1)] ?? null;
  if (crate.chosen) crate.reveal(crate.chosen);
}

// One button per deck beside each song that is on this computer.
export function deckButtons(track) {
  if (!forPractice(track)) return [];
  return [element("span", { className: "to-deck" }, booth.decks.map((deck) => {
    const label = `Load ${title(track)} on deck ${deck.number}`;
    return element("button", { type: "button", textContent: String(deck.number), title: label, ariaLabel: label, onclick: () => loadDecks({ [deck.number]: track }) });
  }))];
}

// Load songs by deck number and bring the decks into view.
export function loadDecks(songs) {
  choose(true);
  page.scrollIntoView({ block: "start", behavior: "smooth" });
  for (const deck of booth.decks) if (songs[deck.number]) load(deck, songs[deck.number]);
}

async function pair() {
  try { (await api("/api/audio/pair")).forEach((track, index) => load(booth.decks[index], track)); } catch (error) { say(error.message, true); }
}

// Every frame: the waves, the numbers, the needle

function text(node, value) {
  if (node.textContent !== value) node.textContent = value;
}

// While the decks are open, each frame asks for the next.
for (const panel of panels) panel.wave.onresize = () => { panel.position = null; };
let frame = 0;
let next;
function draw() {
  frame += 1;
  for (const panel of panels) {
    const { deck, wave, tempo, shift, left, mark, play } = panel;
    if (deck.buffer && (deck.playing || panel.position !== deck.position || panel.tempoPct !== deck.tempoPct)) {
      panel.position = deck.position;
      panel.tempoPct = deck.tempoPct;
      wave.zoomed(deck.gridTime, VIEW_S);
      const turned = (deck.position / 1.8) * 360;
      mark.style.transform = `rotate(${turned % 360}deg)`;
      text(left, `−${time(deck.buffer.duration - deck.position)}`);
      text(tempo, deck.bpm ? deck.bpm.toFixed(1) : bpm(null));
      text(shift, `${signed(deck.tempoPct)}%`);
    }
    text(play, deck.playing ? "Pause" : "Play");
    play.classList.toggle("on", deck.playing);
    if (controller && frame % 4 === 0) {
      controller.level(`meter_${deck.number}`, deck.playing ? deck.loudness : 0);
      controller.light(`play_${deck.number}`, deck.playing || (Boolean(deck.buffer) && frame % 60 < 30));
      controller.light(`cue_${deck.number}`, Boolean(deck.buffer) && !deck.playing);
    }
  }
  const state = compare(booth);
  const disabled = !state || Boolean(checking);
  if (part("check").disabled !== disabled) part("check").disabled = disabled;
  part("phase").classList.toggle("on", Boolean(state));
  if (state) {
    const { phaseMs, barKnown, beatOffset, tempoPct, incoming } = state;
    part("needle").style.left = `${50 + Math.max(-50, Math.min(50, (phaseMs / incoming.beat.ms) * 100))}%`;
    part("phase").dataset.state = Math.abs(phaseMs) < 10 ? "tight" : Math.abs(phaseMs) < 30 ? "near" : "off";
    text(part("phase-text"), `Deck ${incoming.number}: ${Math.abs(phaseMs) < 10 ? "on the beat" : `${Math.abs(phaseMs).toFixed(0)} ms ${phaseMs > 0 ? "ahead" : "behind"}`}, tempo ${signed(tempoPct, 2)}%, ${!barKnown ? "count the bars by ear" : beatOffset ? `bar off by ${plural(beatOffset, "beat")}` : "bars together"}`);
  } else text(part("phase-text"), "Play both decks to compare them");
  next = requestAnimationFrame(draw);
}

// The check

const bassOpen = () => booth.decks.every((deck) => deck.heard && deck.values.low > 0.4);

function check() {
  const state = compare(booth);
  if (!state || checking) return;
  const [origin, target] = [state.lead.track.id, state.incoming.track.id];
  const begun = booth.context.currentTime;
  const samples = [];
  let basses = 0;
  checking = setInterval(async () => {
    const now = compare(booth);
    const t = booth.context.currentTime - begun;
    if (!now || now.lead.track.id !== origin || now.incoming.track.id !== target) { stop("A deck stopped, so there was nothing to compare. Check again with both playing."); return; }
    const beatMs = now.lead.beat.ms;
    const last = samples.at(-1)?.phase_ms ?? now.phaseMs; // follow a drift past the half beat, where the gap changes sides
    samples.push({ t, phase_ms: now.phaseMs + Math.round((last - now.phaseMs) / beatMs) * beatMs });
    basses += bassOpen();
    part("check").textContent = `Listening, ${Math.max(0, Math.ceil(CHECK_S - t))}`;
    if (t < CHECK_S) return;
    stop();
    try {
      const attempt = await api("/api/audio/practice", { method: "POST", body: JSON.stringify({ origin, target, by_ear: page.classList.contains("ears"), beat_offset: now.beatOffset, both_basses: basses > samples.length / 2, samples }) });
      result(attempt.grade);
      await history();
    } catch (error) { say(error.message, true); }
  }, 50);
}

function stop(why = "") {
  clearInterval(checking);
  checking = null;
  part("check").textContent = "Check my mix";
  if (why) part("result").replaceChildren(element("p", { className: "hint", textContent: why }));
}

function result({ score, phase_ms: gap, drift_ms_per_min: drift, advice }) {
  part("result").replaceChildren(
    element("p", { className: "figure" }, [element("strong", { textContent: score }), element("small", { textContent: "out of 100" })]),
    element("p", { className: "hint", textContent: `Kicks ${Math.abs(gap).toFixed(0)} ms apart, drifting ${Math.abs(drift).toFixed(0)} ms a minute.` }),
    advice.length ? element("ul", { className: "advice" }, advice.map((line) => element("li", { textContent: line }))) : element("p", { textContent: "Locked. Now bring it in on a phrase." }),
  );
}

async function history() {
  const attempts = await api("/api/audio/practice");
  if (!attempts.length) return;
  const recent = attempts.slice(-24);
  const best = Math.max(...attempts.filter((attempt) => attempt.check.by_ear).map((attempt) => attempt.grade.score), 0);
  const bars = element("div", { className: "scores", role: "img", ariaLabel: `Your last ${plural(recent.length, "check")}: ${recent.map((attempt) => attempt.grade.score).join(", ")}` }, recent.map((attempt) => {
    const bar = element("i", { title: `${attempt.grade.score}${attempt.check.by_ear ? ", by ear" : ""}` });
    bar.style.height = `${Math.max(4, attempt.grade.score)}%`;
    bar.classList.toggle("ear", attempt.check.by_ear);
    return bar;
  }));
  part("history").replaceChildren(bars, element("p", { className: "hint", textContent: `${plural(attempts.length, "check")}${best ? `, best by ear ${best}` : ". By ear only is where the skill grows"}` }));
}

// The controller

// The BEAT FX section and SMART CFX. FX ON also tells which deck the switch is on: it is sent on that deck's channel.
const fxSwitch = new Set(); // where the FX CHANNEL switch stands, once it has moved
function beatEffect({ control: { id }, on, shift, position, bytes }) {
  if (id === "fx_channel" && position) {
    if (on) fxSwitch.add(Number(position.at(-1))); else fxSwitch.delete(Number(position.at(-1)));
    if (fxSwitch.size) effect(() => booth.setEffect({ decks: new Set(fxSwitch) }));
  }
  if (!on) return;
  if (id === "fx_select") effect(() => booth.nextEffect(shift ? -1 : 1));
  if (id === "fx_shorter") effect(() => booth.nextLength(-1));
  if (id === "fx_longer") effect(() => booth.nextLength(1));
  if (id === "smart_cfx" && !shift) effect(() => booth.setSmart(!booth.smart));
  if (id === "fx_on") {
    const number = bytes.startsWith("95") ? 2 : 1;
    const decks = fxSwitch.size ? new Set(fxSwitch) : new Set([number]);
    effect(() => booth.setEffect({ decks, on: !shift && !booth.effect.on }));
  }
}

function control({ detail }) {
  const { control: { id, label, deck: number }, role, on, value, delta, shift, mode } = detail;
  if (value != null) { turn(id, value); return; }
  if (id === "browse" && role === "step") { browse(delta); return; }
  if (id.startsWith("fx_") || id === "smart_cfx") { beatEffect(detail); return; }
  const deck = booth.decks[number - 1];
  if (!deck) { if (on && !shift) say(`${label} is not used by the decks yet.`); return; }
  const action = id.slice(0, id.lastIndexOf("_"));
  if (action === "jog" && delta) { deck.jog(role === "search" ? delta * 8 : delta); return; }
  if (action === "cue" && !shift) { act(() => (on ? deck.cueDown() : deck.cueUp())); return; }
  if (role === "pad" && PAD_FX.includes(mode)) {
    const [name, beats, depth] = PAD_EFFECTS[Number(action.slice(3)) - 1];
    deck.hold(on ? { name, beats, depth } : null);
    controller.light(id, on, mode);
    return;
  }
  if (!on) return;
  if (action === "play" && !shift) press(deck);
  else if (action === "cue") deck.seek(0);
  else if (action === "loop_4") deck.toggleLoop();
  else if (action === "phones" && !shift) phones(deck);
  else if (action === "load" && !shift && crate.chosen) load(deck, crate.chosen);
  else if (action === "load" && !shift) say("Turn BROWSE to choose a song, then load it.");
  else if (action === "sync" && shift) panels[number - 1].reach.click();
  else if (action === "sync") say("Sync does nothing here: matching by hand is the exercise.");
  else if (action.startsWith("pad") && role === "pad") {
    const index = Number(action.slice(3)) - 1;
    const cue = deck.track?.cues.find((candidate) => candidate.hot === index);
    if (mode === HOT_CUE && cue) act(() => deck.jumpTo(cue));
    if (mode === BEAT_JUMP) deck.jumpBeats(JUMPS[index]);
    if (mode === BEAT_LOOP) deck.toggleLoop(LOOPS[index]);
  } else if (role === "press" && !action.startsWith("mode")) say(`${label} is not used by the decks yet.`);
  if (!booth.running) say(SILENT);
}

const listening = new Set();
async function look() {
  try {
    await connect(await api("/api/devices"), ([found]) => {
      controller = found;
      Object.assign(part("controller"), { textContent: found ? found.device.name : "No controller" }).dataset.state = found ? "online" : "";
      say(found ? "" : "No known controller found. Plug it in over USB; it connects by itself.");
      if (found && !listening.has(found)) { listening.add(found); found.addEventListener("control", control); }
      for (const panel of panels) if (panel.deck.track) drawPads(panel);
      if (found && !localStorage.getItem(OPEN)) show(true);
    });
    part("connect").hidden = true;
  } catch (error) { say(error.message, true); }
}

part("connect").addEventListener("click", look);
part("pair").addEventListener("click", () => act(pair));
part("check").addEventListener("click", check);
opener.addEventListener("click", () => choose(page.hidden));
shortcut("d", "Show or hide the decks", () => choose(page.hidden));
// One thing plays at a time: a song in the player stops the decks, and a deck stops the player (`Deck.play`).
document.addEventListener("listening", () => { for (const deck of booth.decks) deck.pause(); });
part("help").addEventListener("click", ({ target }) => {
  if (!target.value) return;
  page.classList.toggle("ears", target.value === "ears");
  for (const button of part("help").children) button.setAttribute("aria-pressed", String(button === target));
});
document.addEventListener("pointerdown", () => booth.wake().then(() => { if (part("notice").textContent === SILENT) say(""); }).catch(() => {}), { once: true });
window.addEventListener("pagehide", () => controller?.dark());

history();
if (localStorage.getItem(OPEN) === "open") show(true);
if (await allowed()) look();
