import { shortcut } from "./audio-keys.js";
// The Sets page: each recorded set as a strip of its transitions, and one of them step by step.

import { RELATION, bpm, cover, keyChip, signed, title } from "./tracks.js";
import { api, day, element, plural } from "./ui.js";
import { shape } from "./viewport.js";

const page = document.querySelector("[data-sets]");
const list = page.querySelector("[data-list]");
const view = page.querySelector("[data-set]");
const SAID = { smooth: "Easy blend", tempo: "Tempo jump", key: "Keys clash", both: "Tempo jump and key clash", unknown: "Not enough known", skipped: "Tried, not played" };

const strip = (verdicts) => element("span", { className: "strip", ariaHidden: "true" }, verdicts.map((verdict) => {
  const step = element("i");
  step.dataset.verdict = verdict;
  return step;
}));
const tally = (verdicts) => {
  const real = verdicts.filter((verdict) => !["skipped", "unknown"].includes(verdict));
  return { easy: real.filter((verdict) => verdict === "smooth").length, real: real.length };
};
const link = (track) => element("a", { href: `/audio/tracks/${encodeURIComponent(track.id)}`, textContent: [title(track), track.artist].filter(Boolean).join(", ") });
const clock = (iso) => new Date(iso).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });

// One thing to work on next time, from what the set shows most.
function lesson(transitions) {
  const count = (...verdicts) => transitions.filter((step) => verdicts.includes(step.verdict)).length;
  const [tempo, key, real] = [count("tempo", "both"), count("key", "both"), tally(transitions.map((step) => step.verdict)).real];
  if (!real) return "Too few tracks were played through to say anything.";
  if (Math.max(tempo, key) / real < 0.25) return "Tempo and key flow well here. Listen back for phrasing: does each new track start where a section ends?";
  return tempo >= key
    ? `${tempo} of ${real} transitions jump more than 6% in tempo, further than the fader reaches. Next time, move a few BPM per track, or cut on a break where the beat stops.`
    : `${key} of ${real} transitions clash in key. Next time, choose the next track from the same or a neighbouring colour.`;
}

function step(transition, tracks) {
  const target = tracks[transition.target];
  const facts = [SAID[transition.verdict]];
  if (transition.tempo_pct != null) facts.push(`${signed(transition.tempo_pct)}% tempo to match`);
  if (!["key", "both"].includes(transition.verdict)) facts.push(RELATION[transition.relation]);
  const item = element("li", { className: "set-step" }, [
    element("span", { className: "track-time", textContent: clock(transition.at) }), cover(target), keyChip(target),
    element("div", {}, [element("strong", {}, [link(target)]), element("small", { textContent: transition.verdict === "skipped" ? SAID.skipped : facts.join(", ") })]),
    element("span", { className: "track-bpm", textContent: bpm(target.bpm) }),
  ]);
  item.dataset.verdict = transition.verdict;
  if (transition.bridge) item.children[3].append(element("small", { className: "bridge" }, ["Would have joined them: ", link(tracks[transition.bridge])]));
  return item;
}

// The set as a line: its tempo from the first track to the last, each step in the colour of how it blends, each track in the
// colour of its key.
function curve(set) {
  const played = [set.tracks[set.plays[0].track], ...set.transitions.filter(({ verdict }) => verdict !== "skipped").map(({ target }) => set.tracks[target])];
  const verdicts = set.transitions.filter(({ verdict }) => verdict !== "skipped").map(({ verdict }) => verdict);
  const tempos = played.map((track) => track.bpm).filter(Boolean);
  if (tempos.length < 2) return "";
  const [low, high] = [Math.min(...tempos), Math.max(...tempos)];
  const spots = played.map((track, index) => ({ track, x: 20 + (index / (played.length - 1)) * 960, y: track.bpm ? 150 - ((track.bpm - low) / (high - low || 1)) * 105 : null }));
  const lines = spots.slice(1).flatMap((to, index) => {
    const from = spots[index];
    if (from.y == null || to.y == null) return [];
    const middle = (from.x + to.x) / 2;
    const line = shape("path", { d: `M${from.x} ${from.y}C${middle} ${from.y} ${middle} ${to.y} ${to.x} ${to.y}` });
    line.dataset.verdict = verdicts[index];
    return [line];
  });
  const dots = spots.filter(({ y }) => y != null).map(({ track, x, y }) => {
    const dot = shape("circle", { cx: x, cy: y, r: 9 }, [shape("title", {}, [`${title(track)}, ${bpm(track.bpm)} BPM`])]);
    if (track.camelot) dot.style.setProperty("--hue", String((parseInt(track.camelot, 10) - 1) * 30));
    return dot;
  });
  const words = [low, high].map((tempo, index) => shape("text", { x: 0, y: [178, 20][index] }, [`${bpm(tempo)} BPM`]));
  return shape("svg", { class: "set-curve", viewBox: "0 0 1000 185", role: "img", "aria-label": `Tempo from ${bpm(low)} to ${bpm(high)} BPM` }, [...lines, ...dots, ...words]);
}

function choose(step) {
  if (!step) return;
  view.querySelector('[aria-current="step"]')?.removeAttribute("aria-current");
  step.setAttribute("aria-current", "step");
  step.scrollIntoView({ block: "nearest" });
}
const current = () => view.querySelector('[aria-current="step"]');
shortcut("arrowup", "Previous transition", () => choose(current()?.previousElementSibling));
shortcut("arrowdown", "Next transition", () => choose(current()?.nextElementSibling));
view.addEventListener("click", ({ target }) => choose(target.closest(".set-step")));
let selected;
async function open(id) {
  selected = id;
  for (const button of list.querySelectorAll("button")) button.setAttribute("aria-pressed", String(button.value === id));
  const set = await api(`/api/audio/sets/${encodeURIComponent(id)}`);
  if (id !== selected) return;
  const { easy, real } = tally(set.transitions.map((transition) => transition.verdict));
  const first = set.tracks[set.plays[0].track];
  view.replaceChildren(
    element("div", { className: "card" }, [
      element("h2", { textContent: `${day(set.at)}, ${plural(set.plays.length, "track")}` }),
      element("p", { className: "figure" }, [element("strong", { textContent: real ? `${easy} of ${real}` : "—" }), element("small", { textContent: "transitions blend easily" })]),
      element("p", { textContent: lesson(set.transitions) }),
      curve(set),
    ]),
    element("ol", { className: "set-steps" }, [
      element("li", { className: "set-step" }, [element("span", { className: "track-time", textContent: clock(set.at) }), cover(first), keyChip(first), element("div", {}, [element("strong", {}, [link(first)]), element("small", { textContent: "Opening track" })]), element("span", { className: "track-bpm", textContent: bpm(first.bpm) })]),
      ...set.transitions.map((transition) => step(transition, set.tracks)),
    ]),
  );
  view.querySelector(".set-step")?.setAttribute("aria-current", "step");
}

async function load() {
  const sets = (await api("/api/audio/sets")).filter((set) => set.tracks > 1);
  if (!sets.length) { view.replaceChildren(element("p", { className: "hint well", textContent: "No recorded sets yet. rekordbox writes one each time you play." })); return; }
  list.replaceChildren(...sets.map((set) => {
    const { easy, real } = tally(set.verdicts);
    return element("li", {}, [element("button", { type: "button", value: set.id, onclick: () => open(set.id).catch(fail) }, [element("strong", { textContent: day(set.at) }), element("small", { textContent: `${plural(set.tracks, "track")}${real ? `, ${easy} of ${real} easy` : ""}` }), strip(set.verdicts)])]);
  }));
  await open(sets[0].id);
}

function fail(error) {
  const problem = page.querySelector("[data-problem]");
  problem.hidden = false;
  problem.textContent = error.message;
}
load().catch(fail);