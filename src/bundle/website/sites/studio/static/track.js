import { shortcut } from "./audio-keys.js";
// One track: its waveform and phrases, its hot cues, an edit cut on its beats, and what mixes after it.

import { play as playInDock, stop as closeDock } from "./player.js";
import { RELATION, audition, youtubeLink, bpm, cover, deckUrl, keyChip, signed, spotifyLink, time, title, trackRow, waveOf } from "./tracks.js";
import { api, element, plural, status } from "./ui.js";
import { Wave, cueColor } from "./wave.js";

const PADS = "ABCDEFGH";
const VIEW_S = 12;
const page = document.querySelector("[data-track]");
const part = (name) => page.querySelector(`[data-${name}]`);
const url = `/api/audio/tracks/${encodeURIComponent(page.dataset.track)}`;
const wave = new Wave(part("wave"));
const overview = new Wave(part("overview"));
const player = new Audio();
let track;
let cues = [];
let offset = 0; // heard time less grid time, for this file
let at = 0; // the playhead, on the grid's clock
let blocks = [];

const length = () => wave.duration || track.duration_s;
const phraseAt = (t) => track.analysis.phrases.find((phrase) => t >= phrase.start && t < phrase.end);
// What an edit is made of: the phrases, or 8 bars at a time where rekordbox found none.
function parts({ beats, phrases }) {
  if (phrases.length) return phrases;
  const starts = Array.from({ length: Math.ceil((beats.length - 1) / 32) }, (_, index) => index * 32);
  return starts.map((first) => ({ kind: `Bar ${first / 4 + 1}`, first, last: Math.min(first + 32, beats.length - 1) }));
}
const bars = (first, last) => Math.max(1, Math.round((last - first) / 4));

let frame;
function draw() {
  if (!track) return;
  if (!player.paused) at = player.currentTime - offset;
  wave.zoomed(at, VIEW_S);
  overview.overview(at);
  part("time").textContent = `${time(at)} / ${time(length())}`;
  part("phrase").textContent = phraseAt(at)?.kind ?? "";
  if (!player.paused && !frame) frame = requestAnimationFrame(() => { frame = null; draw(); });
}

function seek(t) {
  at = Math.min(Math.max(0, t), length());
  if (player.src) player.currentTime = Math.max(0, at + offset);
  draw();
}

const nearestBeat = (t) => track.analysis.beats.reduce((best, beat) => (Math.abs(beat - t) < Math.abs(best - t) ? beat : best), track.analysis.beats[0] ?? t);

function change(next) {
  cues = next;
  part("save").disabled = false;
  drawCues();
}

function drawCues() {
  wave.cues = overview.cues = cues;
  const editable = track.source !== "spotify";
  part("pads").replaceChildren(...[...PADS].map((letter, hot) => {
    const cue = cues.find((candidate) => candidate.hot === hot);
    const pad = element("button", { type: "button", className: "pad", disabled: !cue && !editable }, [element("b", { textContent: letter }), element("span", { textContent: cue ? cue.name || "Cue" : "Set here" }), element("small", { textContent: cue ? time(cue.t) : "" })]);
    if (cue) pad.style.setProperty("--pad", cueColor(cue));
    pad.classList.toggle("set", Boolean(cue));
    pad.addEventListener("click", () => (cue ? seek(cue.t) : change([...cues, { t: nearestBeat(at), end: null, hot, name: phraseAt(at)?.kind ?? "", color: null }])));
    const item = element("li", {}, [pad]);
    if (cue && editable) item.append(element("button", { type: "button", className: "link", textContent: "Remove", ariaLabel: `Remove cue ${letter}`, onclick: () => change(cues.filter((other) => other !== cue)) }));
    return item;
  }));
  part("suggest").hidden = !editable || !track.suggested.length;
  part("save").hidden = !editable;
  part("reset").hidden = !track.prepared;
  draw();
}

function drawBlocks() {
  part("blocks").replaceChildren(...blocks.map((block) => {
    const name = `${block.kind}, ${plural(bars(block.first, block.last), "bar")}`;
    const toggle = element("button", { type: "button", className: "block-use", ariaPressed: String(block.use), onclick: () => { block.use = !block.use; drawBlocks(); } }, [element("strong", { textContent: block.kind }), element("small", { textContent: plural(bars(block.first, block.last), "bar") })]);
    toggle.dataset.kind = block.kind;
    const repeat = element("button", { type: "button", className: "block-repeat", textContent: `×${block.repeat}`, ariaLabel: `${name}: played ${plural(block.repeat, "time")}. Press to change.`, disabled: !block.use, onclick: () => { block.repeat = (block.repeat % 4) + 1; drawBlocks(); } });
    return element("li", {}, [toggle, repeat]);
  }));
  const { beats } = track.analysis;
  const seconds = blocks.filter((block) => block.use).reduce((sum, block) => sum + (beats[block.last] - beats[block.first]) * block.repeat, 0);
  part("edit-length").textContent = `${time(seconds)}, from ${time(track.duration_s)}`;
}

function show(detail) {
  track = detail;
  document.title = `${title(track)} · TheBundle Studio`;
  part("title").textContent = title(track);
  if (!part("art").firstChild) part("art").append(cover(track, true));
  part("facts").replaceChildren(keyChip(track), element("span", { textContent: `${track.estimated && track.bpm ? "≈" : ""}${bpm(track.bpm)} BPM` }), element("span", { textContent: time(track.duration_s) }), element("span", { textContent: track.artist ?? "" }), ...(track.source === "spotify" ? [spotifyLink(track)] : []));
  cues = track.cues;
  part("save").disabled = true;
  wave.load(wave.columns, track.analysis, cues);
  overview.load(wave.columns, track.analysis, cues);
  drawCues();
  part("matches").replaceChildren(...track.matches.map((match) => trackRow(match.track, { queue: () => track.matches.map((other) => other.track), note: `${RELATION[match.relation]}, ${signed(match.tempo_pct)}% tempo` })));
  part("no-matches").hidden = track.matches.length > 0;
}

async function open() {
  const [detail, columns] = await Promise.all([api(url), waveOf({ id: page.dataset.track })]);
  wave.columns = columns;
  show(detail);
  page.querySelector(".page-head .actions").prepend(youtubeLink(track));
  const toDeck = part("to-deck");
  toDeck.href = `/audio?deck1=${encodeURIComponent(track.id)}`;
  toDeck.hidden = !track.available;
  if (track.source === "spotify") {
    part("play").disabled = false;
    part("play").addEventListener("click", () => playInDock(track));
    part("notice").textContent = "Play opens Spotify's own player. To mix this track, load it in rekordbox: Spotify does not let other apps mix its music.";
    return;
  }
  if (!track.available) {
    part("play").disabled = false;
    part("play").textContent = "Find playback";
    part("play").onclick = () => audition(track, [], part("play"));
    part("notice").textContent = `${track.drive ? `This file is on the drive ${track.drive}, which is not connected.` : "This file is no longer where rekordbox last saw it."} You can still set cues. Try a local match or Spotify to listen. Editing needs the original file.`;
    return;
  }
  player.src = deckUrl(track, "sound");
  player.preload = "auto";
  part("play").disabled = false;
  blocks = parts(track.analysis).map((phrase) => ({ kind: phrase.kind, first: phrase.first, last: phrase.last, use: true, repeat: 1 }));
  part("edit").hidden = !blocks.length;
  part("edit-form").elements.name.value = `${title(track)} (Studio edit)`;
  drawBlocks();
  const alignment = await api(deckUrl(track, "alignment"));
  offset = alignment.offset_s;
}

function scrub(canvas, when) {
  canvas.addEventListener("pointerdown", (event) => {
    canvas.setPointerCapture(event.pointerId);
    let from = event.clientX;
    if (when) seek((event.offsetX / canvas.clientWidth) * length());
    canvas.onpointermove = (move) => {
      if (when) seek((move.offsetX / canvas.clientWidth) * length());
      else { seek(at - ((move.clientX - from) / canvas.clientWidth) * VIEW_S); from = move.clientX; }
    };
  });
  canvas.addEventListener("lostpointercapture", () => { canvas.onpointermove = null; });
}
scrub(part("wave"), false);
scrub(part("overview"), true);
wave.onresize = overview.onresize = draw;

document.addEventListener("dock", () => player.pause());
const toggle = () => (player.paused ? player.play().catch(() => {}) : player.pause()); // a refusal shows as the player's error
part("play").addEventListener("click", () => { if (track.available) toggle(); });
player.addEventListener("play", () => { closeDock(); part("play").textContent = "Pause"; draw(); });
player.addEventListener("error", () => { status(part("notice"), "This browser could not play the file. Open Studio in Chrome.", true); });
player.addEventListener("pause", () => { part("play").textContent = "Play"; });
shortcut(" ", "Play or pause", () => part("play").click());
shortcut("arrowleft", "Back five seconds", () => { if (track?.available) seek(at - 5); });
shortcut("arrowright", "Forward five seconds", () => { if (track?.available) seek(at + 5); });
for (let hot = 0; hot < 8; hot++) shortcut(String(hot + 1), `Jump to cue ${String.fromCharCode(65 + hot)}`, () => {
  const cue = cues.find((candidate) => candidate.hot === hot);
  if (cue) seek(cue.t);
});

part("suggest").addEventListener("click", () => {
  const taken = new Set(cues.map((cue) => cue.hot));
  const added = track.suggested.filter((cue) => !taken.has(cue.hot));
  if (added.length) change([...cues, ...added]);
  status(part("cue-status"), added.length ? `${plural(added.length, "cue")} placed. Listen, then save.` : "Those pads are already set.");
});
async function store(options, said) {
  try {
    show(await api(`${url}/cues`, options));
    status(part("cue-status"), said);
  } catch (error) { status(part("cue-status"), error.message, true); }
}
part("save").addEventListener("click", () => store({ method: "PUT", body: JSON.stringify({ cues }) }, "Saved in Studio. Export from Music to bring them into rekordbox."));
part("reset").addEventListener("click", () => store({ method: "DELETE" }, "These are rekordbox's own cues again."));

part("edit-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = event.target.querySelector("button");
  button.disabled = true;
  status(part("edit-status"), "Cutting on the beat…");
  try {
    const chosen = blocks.filter((block) => block.use).map(({ first, last, repeat }) => ({ first, last, repeat }));
    const edit = await api(`${url}/edits`, { method: "POST", body: JSON.stringify({ blocks: chosen, name: event.target.elements.name.value }) });
    location.href = `/audio/tracks/${edit.id}`;
  } catch (error) {
    status(part("edit-status"), error.message, true);
    button.disabled = false;
  }
});

open().catch((error) => { part("notice").textContent = error.message; part("notice").classList.add("failed"); });