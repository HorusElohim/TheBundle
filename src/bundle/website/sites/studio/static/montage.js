// TheBundle Studio Montage: the share-link form and project list, and a project's media library, kept live from the
// Montage stream. Every value comes from the server; what it does not know renders as "—". A pasted link is sent in
// a request body and dropped: it never reaches the address bar, storage or the page.

import { assetUrl, jobRow } from "./jobs.js";
import { DASH, api, bytes, chip, disclosure, duration, element, follow, keyed, place, plural, progressBar, projectName, status as say, updateBar, when } from "./ui.js";

const STATE_LABEL = {
  resolving_metadata: "Asking the sender",
  waiting_for_sender: "Waiting for the sender",
  retrying_metadata: "Retrying the sender",
  ready: "Ready to import",
  metadata_ready: "Starting",
  download_requested: "Starting",
  downloading: "Transferring",
  checking: "Checking",
  available: "Imported",
  complete: "Imported",
  paused: "Paused",
  failed: "Failed",
  detached: "Not in the receiver",
  unavailable: "Receiver off",
};
const STATE_MESSAGE = {
  resolving_metadata: "Asking the sender for the collection's file list…",
  waiting_for_sender: "Waiting for the sender: keep Portalis open on the sharing device, on a network this machine can reach.",
  retrying_metadata: "The sender has not answered yet; the receiver keeps trying.",
  ready: "The file list is here. Press Import to bring every file to this machine.",
  metadata_ready: "Starting the import…",
  download_requested: "Import requested; the transfer is starting…",
  downloading: "Transferring: each file joins the library once every piece of it is verified.",
  checking: "Checking the pieces already here before resuming…",
  paused: "The transfer is paused in the receiver.",
  failed: "The receiver cannot continue this collection: ask the sender for a new share link and paste it on the Montage page.",
  detached: "The receiver no longer holds this collection: paste its share link again on the Montage page to reopen it.",
};
// The chip colours of the shared job states.
const STATE_TONE = { complete: "succeeded", available: "succeeded", downloading: "running", checking: "running", failed: "failed", detached: "interrupted" };

function facts(item) {
  const info = item.info ?? {};
  const size = info.width && info.height ? `${info.width}×${info.height}` : null;
  return [bytes(item.bytes), info.media_type, size, duration(info.duration_s)].filter(Boolean).join(" · ");
}

function counts(project) {
  const wanted = project.media.filter((item) => item.bytes > 0);
  const verified = wanted.filter((item) => item.state === "verified").length;
  if (!wanted.length) return "No files yet";
  return verified === wanted.length ? plural(verified, "file") : `${verified} of ${wanted.length} files here`;
}

function progressText(project) {
  const { verified_bytes: done, total_bytes: total, fraction, rate } = project.progress;
  if (total == null) return "";
  const percent = fraction != null ? `${Math.floor(fraction * 100)}% · ` : "";
  return `${percent}${bytes(done)} of ${bytes(total)}${rate != null ? ` · ${bytes(rate)}/s` : ""}`;
}

const stateChip = (project) => chip(STATE_LABEL[project.state] ?? project.state, STATE_TONE[project.state] ?? "queued");

const transferring = (project) => project.import_requested_at != null && project.state !== "complete";

function preview(item, className) {
  if (item.thumbnail) return element("img", { className, src: item.thumbnail, alt: "" });
  const text = item.state === "empty" ? "Empty file" : item.state !== "verified" ? "Not verified yet" : item.preview === false ? `No preview · ${item.info?.kind ?? "file"}` : "Preview…";
  return element("span", { className: `${className} empty`, textContent: text });
}

// A project is recognised by its pictures: up to three of them, then its name and state.
function projectCard(project) {
  const covers = project.media.filter((item) => item.thumbnail).slice(0, 3);
  const cover = element("span", { className: "cover" }, covers.length ? covers.map((item) => element("img", { src: item.thumbnail, alt: "", loading: "lazy" })) : [element("span", { className: "empty", textContent: "No pictures yet" })]);
  const children = [cover, element("strong", { textContent: projectName(project) }), element("small", { textContent: `${counts(project)} · ${when(project.created_at)}` })];
  if (project.state !== "complete") children.push(stateChip(project));
  if (transferring(project)) children.push(element("small", { textContent: progressText(project) }), progressBar(project.progress.fraction, true));
  const item = element("li", {}, [element("a", { className: "result", href: `/montage/${project.id}` }, children)]);
  item.dataset.id = project.id;
  return item;
}

function initMontage(root) {
  const list = root.querySelector("[data-projects]");
  const form = root.querySelector("[data-link-form]");
  const status = root.querySelector("[data-status]");
  const projects = new Map();
  const rows = new Map();

  function render() {
    const ordered = [...projects.values()].sort((a, b) => b.created_at.localeCompare(a.created_at));
    place(list, keyed(rows, ordered, projectCard));
    root.querySelector("[data-projects-empty]").hidden = ordered.length > 0;
  }

  async function load() {
    try {
      const overview = await api("/api/montage");
      root.querySelector("[data-summary]").textContent = overview.available
        ? "Turn shared photos and videos into a finished video. Everything stays on this machine."
        : overview.reason;
      form.querySelector("[data-submit]").disabled = !overview.available;
      form.querySelector("[data-open-only]").disabled = !overview.available;
      projects.clear();
      for (const project of overview.projects) projects.set(project.id, project);
      render();
    } catch (error) {
      status.textContent = error.message;
    }
  }

  async function open() {
    const link = form.elements.link.value;
    if (!link.trim()) return;
    say(status, "Opening the link…");
    form.querySelector("[data-open-only]").disabled = true;
    try {
      const project = await api("/api/montage/links", { method: "POST", body: JSON.stringify({ link, name: form.elements.name.value }) });
      form.reset();
      location.assign(`/montage/${project.id}`);
    } catch (error) {
      say(status, error.message, true);
      form.querySelector("[data-open-only]").disabled = false;
    }
  }

  form.querySelector("[data-open-only]").addEventListener("click", open);  // Produce is production.js's

  follow("/ws/montage", (project) => {
    projects.set(project.id, project);
    render();
  }, { onOpen: load });
}

// `scene` plays that scene: a media fragment plays its range of the file's own time. A video scene plays from the
// analysis proxy (H.264, upright, on the original's clock), which every browser decodes; an HEVC original may not.
function viewerBody(item, scene = null) {
  const kind = item.info?.kind;
  const original = element("a", { className: "button", href: `${item.url}?download=1`, textContent: "Save original" });
  const proxy = scene && kind === "video" ? item.analysis?.proxy : null;
  const range = scene && scene.end_s != null ? `Scene ${scene.index + 1} · ${clock(scene.start_s)} – ${clock(scene.end_s)}` : null;
  const caption = element("figcaption", {}, [element("span", { textContent: range ?? facts(item) }), original]);
  const fragment = scene && scene.end_s != null ? `#t=${scene.start_s},${scene.end_s}` : "";
  if (kind === "video") return [element("video", { src: `${proxy ?? item.url}${fragment}`, controls: true, autoplay: Boolean(fragment), playsInline: true, preload: "metadata" }), caption];
  if (kind === "image") return [element("img", { src: item.url, alt: item.name }), caption];
  if (kind === "audio") return [element("audio", { src: `${item.url}${fragment}`, controls: true, autoplay: Boolean(fragment), preload: "metadata" }), caption];
  return [element("p", { className: "hint", textContent: "Studio cannot show this file; save the original to open it." }), caption];
}

// Analysis: each analysed file's scenes, every one a range of the file's own time.
const ANALYSIS_LABEL = {
  queued: "Queued",
  submitted: "Starting",
  running: "Analyzing",
  succeeded: "Analyzed",
  failed: "Failed",
  interrupted: "Interrupted",
  cancelled: "Cancelled",
  unsupported: "Nothing to analyze",
};
const ANALYSABLE = new Set(["video", "image", "audio"]);

function clock(seconds) {
  if (seconds == null) return DASH;
  const tenths = Math.round(seconds * 10);  // 59.97 s is 1:00.0, not 0:60.0
  return `${Math.floor(tenths / 600)}:${((tenths % 600) / 10).toFixed(1).padStart(4, "0")}`;
}

const fixed = (value, digits, suffix = "") => (value == null ? DASH : `${value.toFixed(digits)}${suffix}`);

function sceneFacts(metrics) {
  const sound = metrics.silent ? "silent" : metrics.audio_rms_db != null ? `${fixed(metrics.audio_rms_db, 0)} dB` : null;
  return [
    ["Exposure", metrics.exposure == null ? DASH : `${Math.round(metrics.exposure * 100)}%`],
    ["Clipped", metrics.bright == null ? DASH : `${(metrics.bright * 100).toFixed(1)}% · ${(metrics.dark * 100).toFixed(1)}% dark`],
    ["Sharpness", fixed(metrics.sharpness, 0)],
    ["Motion", fixed(metrics.motion, 1)],
    ["Stability", metrics.stability == null ? DASH : `${Math.round(metrics.stability * 100)}%`],
    ["Sound", sound ?? DASH],
  ].map(([name, value]) => element("span", {}, [element("small", { textContent: name }), element("b", { textContent: value })]));
}

function sceneRow(item, scene, play, mark) {
  const range = scene.end_s == null ? "Still" : `${clock(scene.start_s)} – ${clock(scene.end_s)}`;
  const still = scene.keyframe ? element("img", { className: "scene-still", src: scene.keyframe, alt: "", loading: "lazy" }) : element("span", { className: "scene-still empty", textContent: DASH });
  const button = element("button", { type: "button", textContent: item.info?.kind === "image" ? "Open" : "Play" });
  button.addEventListener("click", () => play(item, scene));
  const marker = element("button", { type: "button", textContent: "Mark as highlight", title: "Add this scene to your own picks" });
  marker.dataset.mark = "";
  marker.addEventListener("click", () => mark({ media_id: item.id, start_s: scene.start_s, end_s: scene.end_s, label: "highlight" }));
  const row = element("li", { className: "scene" }, [
    still,
    element("div", { className: "scene-main" }, [
      element("strong", { textContent: `Scene ${scene.index + 1} · ${range}` }),
      element("p", { className: "scene-text", textContent: scene.description ?? "No description." }),
      disclosure(`scene-${item.id}-${scene.index}`, "Measurements", [element("div", { className: "scene-facts" }, sceneFacts(scene.metrics ?? {}))]),
    ]),
    element("div", { className: "scene-actions" }, [button, marker]),
  ]);
  row.dataset.start = String(scene.start_s);
  return row;
}

function mediaSymbol(item) {
  const node = element("span", { className: "thumb icon" });
  node.dataset.icon = item.info?.kind ?? "workflow";
  return node;
}

function analysisBlock(item, play, mark) {
  const analysis = item.analysis;
  const state = chip(ANALYSIS_LABEL[analysis.state] ?? analysis.state, analysis.state === "unsupported" ? "interrupted" : analysis.state);
  const progress = analysis.progress;
  const step = progress?.label ? `${progress.label}${progress.max ? ` ${progress.value ?? 0}/${progress.max}` : ""}` : "";
  const facts = [analysis.scenes ? plural(analysis.scenes.length, "scene") : null, analysis.orientation, analysis.duration_s != null ? duration(analysis.duration_s) : null, analysis.rotation ? `rotated ${analysis.rotation}°` : null];
  const head = element("span", { className: "analysis-head" }, [
    item.thumbnail ? element("img", { className: "thumb", src: item.thumbnail, alt: "", loading: "lazy" }) : mediaSymbol(item),
    element("span", { className: "job-main" }, [element("strong", { textContent: item.name }), element("small", { textContent: step || facts.filter(Boolean).join(" · ") })]),
    state,
  ]);
  const children = [];
  if (analysis.error) children.push(element("p", { className: "notice failed", textContent: analysis.error }));
  for (const missing of analysis.unavailable ?? []) children.push(element("p", { className: "hint", textContent: `Unavailable · ${missing.field}: ${missing.reason}` }));
  if (analysis.scenes) children.push(element("ol", { className: "scene-list" }, analysis.scenes.map((scene) => sceneRow(item, scene, play, mark))));
  if (analysis.semantics) children.push(element("p", { className: "hint", textContent: `Described by ${analysis.semantics.model} on ${analysis.semantics.runtime}.` }));
  const block = element("article", { className: "analysis" }, [disclosure(`analysis-${item.id}`, head, children, analysis.state === "failed")]);
  block.dataset.id = item.id;
  return block;
}

// Best moments: the ranked segments with what scored them, the reference selection, and how both selections compare.
const COMPONENT_LABEL = { action: "Action", sound: "Sound", expression: "Expression", moment: "Moment", distinct: "Distinct" };
const percent = (value) => (value == null ? DASH : `${Math.round(value * 100)}%`);
const span = (start, end) => (end == null ? "Still" : `${clock(start)} – ${clock(end)}`);

function momentRow(candidate, item, play) {
  const facts = [["Quality", percent(candidate.quality)], ["Interest", percent(candidate.interest)]];
  for (const [name, label] of Object.entries(COMPONENT_LABEL)) facts.push([label, percent(candidate.components[name])]);
  const state = candidate.selected ? chip(`Pick ${candidate.rank}`, "succeeded") : candidate.rejected ? chip("Rejected", "failed") : chip("Not picked");
  const still = element("img", { className: "scene-still", src: `/api/montage/media/${candidate.media_id}/keyframes/${candidate.scene}`, alt: "", loading: "lazy" });
  const children = [
    element("strong", { textContent: `${candidate.name} · ${span(candidate.start_s, candidate.end_s)}` }),
    element("p", { className: "scene-text", textContent: `Score ${percent(candidate.score)}` }),
  ];
  if (candidate.rejection) children.push(element("p", { className: "notice", textContent: candidate.rejection }));
  children.push(disclosure(`moment-${candidate.id}`, "Why this score", [
    element("p", { className: "scene-text", textContent: candidate.cues.join(" · ") }),
    element("div", { className: "scene-facts" }, facts.map(([name, value]) => element("span", {}, [element("small", { textContent: name }), element("b", { textContent: value })]))),
  ]));
  const button = element("button", { type: "button", textContent: "Play", disabled: !item });
  button.addEventListener("click", () => play(item, { index: candidate.scene, start_s: candidate.start_s, end_s: candidate.end_s }));
  const row = element("li", { className: "scene moment" }, [still, element("div", { className: "scene-main" }, children), element("div", { className: "scene-actions" }, [state, button])]);
  row.dataset.id = candidate.id;
  row.dataset.selected = String(candidate.selected);
  return row;
}

function comparisonTable(comparison) {
  const rows = [
    ["Highlights hit", (m) => `${m.hits} of ${m.highlights}`],
    ["Coverage", (m) => percent(m.coverage)],
    ["Precision", (m) => percent(m.precision)],
    ["Duplicates", (m) => String(m.duplicates)],
    ["Unusable picks", (m) => String(m.unusable)],
    ["Picks", (m) => String(m.selected)],
  ];
  const head = element("tr", {}, ["", "Studio's picks", "Evenly spaced"].map((text) => element("th", { textContent: text })));
  const body = rows.map(([name, value]) => element("tr", {}, [element("th", { textContent: name }), element("td", { textContent: value(comparison.auto) }), element("td", { textContent: value(comparison.baseline) })]));
  return element("table", { className: "comparison" }, [element("thead", {}, [head]), element("tbody", {}, body)]);
}

function findingList(findings, names) {
  const label = { missed: "Missed", duplicate: "Duplicate", unusable: "Unusable", unmatched: "Not a highlight" };
  return element("ul", { className: "findings" }, findings.map((finding) => {
    const node = element("li", { textContent: `${label[finding.kind]} · ${names.get(finding.media_id) ?? finding.media_id} ${span(finding.start_s, finding.end_s)} · ${finding.detail}` });
    node.dataset.kind = finding.kind;
    return node;
  }));
}

// Timeline: the director's plan, every time a whole number of ticks (`ticks_per_second` of them to the second).
const MODE_LABEL = { tracked: "Follows the subject", centered: "Centred", full: "Full frame" };

function timelineTrack(timeline, names) {
  const tick = timeline.ticks_per_second;
  const total = timeline.output.duration;
  const at = (t) => `${((t / total) * 100).toFixed(3)}%`;
  const clips = timeline.video.map((clip) => {
    const block = element("span", { className: "tl-clip", title: `${clip.index + 1} · ${names.get(clip.asset) ?? clip.asset} · ${clock(clip.start / tick)} – ${clock(clip.end / tick)}`, textContent: String(clip.index + 1) });
    block.style.left = at(clip.start);
    block.style.width = at(clip.end - clip.start);
    block.dataset.mode = clip.reframe.mode;
    return block;
  });
  const marks = timeline.markers.filter((marker) => marker.kind !== "cut").map((marker) => {
    const mark = element("span", { className: "tl-marker", title: `${marker.kind} · ${clock(marker.t / tick)}` });
    mark.style.left = at(marker.t);
    mark.dataset.kind = marker.kind;
    return mark;
  });
  const cues = (timeline.effects ?? []).map((effect) => {
    const mark = element("span", { className: "tl-marker", title: `${effect.kind} · ${clock(effectTime(effect, timeline) / tick)}` });
    mark.style.left = at(effectTime(effect, timeline));
    mark.dataset.kind = effect.kind;
    return mark;
  });
  const sound = timeline.soundtrack;
  const music = element("span", { className: "tl-music", textContent: sound ? `${names.get(sound.asset) ?? sound.asset} · from ${clock(sound.source_in / tick)}${sound.tempo_bpm ? ` · ${sound.tempo_bpm.toFixed(1)} BPM` : ""}` : "No soundtrack" });
  return [element("div", { className: "tl-row" }, clips), element("div", { className: "tl-row tl-beats" }, marks), element("div", { className: "tl-row tl-beats tl-effects" }, cues), music];
}

// Effects: when each starts on the output, and the line that says what it is, what it is cued to and why.
function effectTime(effect, timeline) {
  if (effect.cue) return effect.cue.t;
  if (effect.keys) return effect.keys[0].t;
  if (effect.words) return effect.words[0].t;
  return effect.t ?? timeline.video[effect.clip]?.start ?? 0;
}

function effectLines(timeline) {
  const tick = timeline.ticks_per_second;
  const shot = (index) => (index == null ? "" : ` · shot ${index + 1}`);
  const placed = (timeline.effects ?? []).map((effect) => {
    const cue = effect.cue ? ` · on the ${effect.cue.kind} at ${clock(effect.cue.t / tick)}` : "";
    return element("li", { textContent: `${clock(effectTime(effect, timeline) / tick)} · ${effect.kind}${shot(effect.clip)}${cue} · ${effect.why}` });
  });
  const plain = (timeline.fallbacks ?? []).map((fallback) => element("li", { textContent: `Plain picture instead of ${fallback.effect}${shot(fallback.clip)} · ${fallback.reason}` }));
  for (const line of plain) line.dataset.kind = "unusable";
  return [...placed, ...plain];
}

function clipRow(clip, timeline, item, play) {
  const tick = timeline.ticks_per_second;
  const crop = clip.reframe.keyframes[0];
  const frame = element("span", { className: "crop-frame" });
  frame.style.left = `${crop.x * 100}%`;
  frame.style.top = `${crop.y * 100}%`;
  frame.style.width = `${crop.w * 100}%`;
  frame.style.height = `${crop.h * 100}%`;
  const picture = item?.thumbnail ? element("img", { src: item.thumbnail, alt: "" }) : element("span", { className: "empty", textContent: DASH });
  const still = element("span", { className: "crop-preview" }, [picture, frame]);
  const source = clip.source_out === clip.source_in ? "still" : `${clock(clip.source_in / tick)} – ${clock(clip.source_out / tick)}`;
  const facts = [
    ["In the montage", `${clock(clip.start / tick)} – ${clock(clip.end / tick)}`],
    ["From the file", source],
    ["Framing", `${MODE_LABEL[clip.reframe.mode] ?? clip.reframe.mode}${clip.reframe.keyframes.length > 1 ? ` · ${clip.reframe.keyframes.length} keyframes` : ""}`],
    ["Own sound", clip.audio_gain_db == null ? "muted" : `${clip.audio_gain_db} dB`],
  ];
  if (clip.match != null) facts.push(["Camera move", `${Math.round(clip.match * 100)}% like the last shot's`]);
  const speed = (timeline.effects ?? []).find((effect) => effect.kind === "speed" && effect.clip === clip.index);
  if (speed) facts.push(["Speed", speed.why]);
  const button = element("button", { type: "button", textContent: "Play", disabled: !item || clip.source_out === clip.source_in });
  button.addEventListener("click", () => play(item, { index: clip.index, start_s: clip.source_in / tick, end_s: clip.source_out / tick }));
  const row = element("li", { className: "scene" }, [
    still,
    element("div", { className: "scene-main" }, [
      element("strong", { textContent: `${clip.index + 1} · ${item?.name ?? clip.asset}` }),
      element("div", { className: "scene-facts" }, facts.map(([name, value]) => element("span", {}, [element("small", { textContent: name }), element("b", { textContent: value })]))),
      element("p", { className: "scene-text", textContent: `${clip.why} · ${clip.reframe.reason}` }),
    ]),
    element("div", { className: "scene-actions" }, [button]),
  ]);
  row.dataset.index = String(clip.index);
  row.dataset.mode = clip.reframe.mode;
  return row;
}

// What render.json measured of a published montage.
function renderFacts(record) {
  const out = record.output;
  const accel = record.acceleration;
  const decode = accel.decoder ? ` · ${accel.decoder} decode` : "";
  const units = record.units;
  return `${record.profile.name} · ${out.codec} ${out.width}×${out.height} · ${out.frame_rate} fps · ${out.frames} frames · ${out.duration_s.toFixed(2)} s · ${out.audio.codec} ${out.audio.sample_rate / 1000} kHz ×${out.audio.channels} · ${accel.encoder}${decode} · ${units.reused} of ${units.total} shots reused · revision ${record.revision}`;
}

function mediaTile(item, open) {
  const fraction = item.bytes && item.verified_bytes != null ? item.verified_bytes / item.bytes : null;
  const children = [
    preview(item, "media-preview"),
    element("strong", { textContent: item.name }),
    element("small", { textContent: facts(item) || DASH }),
  ];
  if (item.state === "waiting") {
    const percent = fraction != null ? `${Math.floor(fraction * 100)}% verified` : "Waiting";
    children.push(element("small", { textContent: item.selected === false ? "Not imported" : percent }), progressBar(fraction, item.selected !== false));
  }
  const tile = item.state === "verified" ? element("button", { type: "button", className: "media-tile" }, children) : element("div", { className: "media-tile pending" }, children);
  if (item.state === "verified") tile.addEventListener("click", () => open(item));
  const node = element("li", {}, [tile]);
  node.dataset.id = item.id;
  node.dataset.state = item.state;
  return node;
}

// The project's steps, each on its own tab. A step opens once the one before it has something to show.
function initSteps(root) {
  const tabs = [...root.querySelectorAll("[data-step]")];
  const panel = (tab) => root.querySelector(`#${tab.getAttribute("aria-controls")}`);
  const find = (name) => tabs.find((tab) => tab.dataset.step === name);

  function open(name) {
    const chosen = find(name);
    if (!chosen || chosen.disabled) return;
    for (const tab of tabs) {
      tab.setAttribute("aria-selected", String(tab === chosen));
      tab.tabIndex = tab === chosen ? 0 : -1;
      panel(tab).hidden = tab !== chosen;
    }
  }

  for (const tab of tabs) {
    tab.addEventListener("click", () => {
      open(tab.dataset.step);
      history.replaceState(null, "", `#${tab.dataset.step}`);
    });
    tab.addEventListener("keydown", (event) => {
      const move = { ArrowRight: 1, ArrowLeft: -1 }[event.key];
      if (!move) return;
      const enabled = tabs.filter((item) => !item.disabled);
      const next = enabled[(enabled.indexOf(tab) + move + enabled.length) % enabled.length];
      next.focus();
      next.click();
    });
  }
  return {
    open,
    set(name, available, note) {
      const tab = find(name);
      tab.disabled = !available;
      if (note != null) tab.querySelector("small").textContent = note;
    },
  };
}

function initProject(root) {
  const steps = initSteps(root);
  const projectId = root.dataset.project;
  const grid = root.querySelector("[data-media]");
  const importButton = root.querySelector('[data-action="import"]');
  const analyzeButton = root.querySelector('[data-action="analyze"]');
  const analyses = root.querySelector("[data-analyses]");
  const blocks = new Map();
  const referenceForm = root.querySelector("[data-reference-form]");
  const directForm = root.querySelector("[data-direct-form]");
  const renderForm = root.querySelector("[data-render-form]");
  const renderList = root.querySelector("[data-renders]");
  const renderPlayer = root.querySelector("[data-render-player]");
  let renders = new Map();
  let playing = null;
  let timeline = null;
  let directing = false;
  let media = new Map();
  let reference = null;
  let saving = false;
  let settled = false;
  let rankedFor = null;
  const viewer = root.querySelector("[data-viewer]");
  const field = (name) => root.querySelector(`[data-field="${name}"]`);
  const tiles = new Map();
  const renderRows = new Map();

  function openViewer(item, scene = null) {
    root.querySelector("[data-viewer-title]").textContent = item.name;
    root.querySelector("[data-viewer-body]").replaceChildren(...viewerBody(item, scene));
    viewer.showModal();
  }
  root.querySelector("[data-viewer-close]").addEventListener("click", () => viewer.close());
  viewer.addEventListener("close", () => root.querySelector("[data-viewer-body]").replaceChildren());

  function render(project) {
    field("name").textContent = projectName(project);
    const state = field("state");
    state.textContent = STATE_LABEL[project.state] ?? project.state;
    state.dataset.state = STATE_TONE[project.state] ?? "queued";
    field("progress").textContent = transferring(project) ? progressText(project) : "";
    field("counts").textContent = counts(project);
    updateBar(root.querySelector("[data-progress-bar]"), project.progress.fraction, transferring(project));
    steps.set("media", true, counts(project));
    root.querySelector("[data-produce]").hidden = !project.media.some((item) => item.state === "verified");
    const message = project.import_requested_at == null && project.state === "metadata_ready" ? STATE_MESSAGE.ready : STATE_MESSAGE[project.state];
    field("message").textContent = message ?? "";
    field("message").hidden = !message;
    const imported = project.import_requested_at != null;
    importButton.hidden = imported;
    importButton.disabled = imported || !project.attached;
    grid.replaceChildren(...keyed(tiles, project.media, (item) => mediaTile(item, openViewer)));
    root.querySelector("[data-media-empty]").hidden = project.media.length > 0;
    const analysable = project.media.filter((item) => item.state === "verified" && ANALYSABLE.has(item.info?.kind));
    analyzeButton.hidden = analysable.every((item) => item.analysis && !item.analysis.needs_picture_reprobe && !["failed", "interrupted", "cancelled"].includes(item.analysis.state));
    analyzeButton.disabled = false;
    const analysed = project.media.filter((item) => item.analysis);
    const finished = analysed.filter((item) => item.analysis.state === "succeeded").length;
    steps.set("scenes", analysed.length > 0, analysed.length ? `${finished} of ${analysed.length} analyzed` : "Analyze first");
    analyses.replaceChildren(...keyed(blocks, analysed, (item) => analysisBlock(item, openViewer, mark)));
    media = new Map(project.media.map((item) => [item.id, item]));
    syncMarks();
    syncDirect();
    // Rank again whenever an analysis finished or changed; nothing ranks while one is still running.
    settled = analysed.every((item) => !["queued", "submitted", "running"].includes(item.analysis.state));
    const signature = JSON.stringify(analysed.map((item) => [item.id, item.analysis.job, item.analysis.state]));
    if (settled && analysed.length && signature !== rankedFor) {
      rankedFor = signature;
      loadMoments();
    }
  }

  function renderMoments(found) {
    const names = new Map([...media.values()].map((item) => [item.id, item.name]));
    const { ranking, comparison } = found;
    const picked = ranking.candidates.filter((candidate) => candidate.selected).length;
    root.querySelector("[data-moments-summary]").textContent = `Studio picked ${picked} of ${plural(ranking.candidates.length, "moment")}.`;
    steps.set("moments", true, `${picked} picked`);
    const notes = [...ranking.unavailable, ...found.skipped.map((skip) => `${skip.name}: not ranked (${skip.reason})`)];
    root.querySelector("[data-moments-notes]").replaceChildren(...notes.map((text) => element("p", { className: "hint", textContent: text })));
    const compared = root.querySelector("[data-comparison]");
    compared.replaceChildren(
      ...(comparison
        ? [comparisonTable(comparison), element("p", { className: "hint", textContent: "Where they differ" }), findingList(comparison.auto.findings, names)]
        : [element("p", { className: "hint", textContent: "Mark the moments you would pick, here or on the Scenes step, to see how close Studio came." })]),
    );
    const row = (candidate) => momentRow(candidate, media.get(candidate.media_id), openViewer);
    const rest = ranking.candidates.filter((candidate) => !candidate.selected);
    root.querySelector("[data-moments]").replaceChildren(...ranking.candidates.filter((candidate) => candidate.selected).map(row));
    root.querySelector("[data-moments-rest]").replaceChildren(...(rest.length ? [disclosure("moments-rest", `${plural(rest.length, "moment")} left out, and why`, [element("ol", { className: "scene-list" }, rest.map(row))])] : []));
    if (reference != null) renderReference();
    steps.set("edit", true);
    syncDirect();
  }

  // The soundtrack choices are the project's verified sound files; Direct waits for the ranking and for a choice.
  function syncDirect() {
    const select = directForm.elements.soundtrack;
    const chosen = select.value;
    const sounds = [...media.values()].filter((item) => item.state === "verified" && item.info?.kind === "audio");
    select.replaceChildren(...sounds.map((item) => element("option", { value: item.id, textContent: item.name })));
    if (chosen && sounds.some((item) => item.id === chosen)) select.value = chosen;
    directForm.querySelector("button").disabled = directing || !sounds.length || rankedFor == null;
    if (!sounds.length) root.querySelector("[data-timeline-status]").textContent = "Import a sound file with the footage to cut the montage to.";
  }

  function renderTimeline(saved) {
    timeline = saved;
    const plan = saved.timeline;
    const names = new Map([...media.values()].map((item) => [item.id, item.name]));
    const out = plan.output;
    steps.set("edit", true, plural(plan.video.length, "shot"));
    root.querySelector("[data-timeline-summary]").textContent = `Version ${saved.revision} · ${plural(plan.video.length, "shot")} · ${clock(out.duration / plan.ticks_per_second)} · ${out.width}×${out.height} · ${out.fps} fps`;
    root.querySelector("[data-timeline-plan]").hidden = false;
    root.querySelector("[data-timeline-json]").href = `/api/montage/projects/${projectId}/timelines/${saved.revision}`;
    const track = root.querySelector("[data-timeline-track]");
    track.hidden = false;
    track.replaceChildren(...timelineTrack(plan, names));
    root.querySelector("[data-timeline-decisions]").replaceChildren(...plan.provenance.decisions.map((text) => element("li", { textContent: text })));
    root.querySelector("[data-timeline-effects]").replaceChildren(...effectLines(plan));
    root.querySelector("[data-timeline-clips]").replaceChildren(...plan.video.map((clip) => clipRow(clip, plan, media.get(clip.asset), openViewer)));
    syncDirect();
    // The form shows what the plan on screen was asked for, so Direct again repeats or varies it knowingly.
    const form = directForm.elements;
    if (plan.soundtrack && [...form.soundtrack.options].some((option) => option.value === plan.soundtrack.asset)) form.soundtrack.value = plan.soundtrack.asset;
    if ([...form.shape.options].some((option) => option.value === `${out.width}x${out.height}`)) form.shape.value = `${out.width}x${out.height}`;
    form.duration_s.value = String(out.duration / plan.ticks_per_second);
    const title = (plan.effects ?? []).find((effect) => effect.kind === "title");
    form.title.value = title ? title.words.map((word) => word.text).join(" ") : "";
    steps.set("export", true);
    syncRender();
  }

  // Renders: the project's render jobs, newest first, kept live from the jobs stream; the newest published montage plays.
  function syncRender() {
    root.querySelector("[data-render-summary]").textContent = timeline ? `Exports version ${timeline.revision} of the edit.` : "";
    for (const button of renderForm.querySelectorAll("button")) button.disabled = timeline == null;
  }

  async function showRenders() {
    const jobs = [...renders.values()].sort((a, b) => b.created_at.localeCompare(a.created_at));
    const videos = jobs.filter((job) => job.state === "succeeded").length;
    steps.set("export", timeline != null || jobs.length > 0, videos ? plural(videos, "video") : "");
    place(renderList, keyed(renderRows, jobs, jobRow));
    const newest = jobs.find((job) => job.state === "succeeded" && job.assets.length === 2);
    if (!newest || newest.id === playing) return;
    playing = newest.id;
    renderPlayer.querySelector("video").src = assetUrl(newest, 0);
    renderPlayer.hidden = false;
    try {
      const record = await api(assetUrl(newest, 1));
      if (playing !== newest.id) return;
      root.querySelector("[data-render-facts]").textContent = renderFacts(record);
      const transition = root.querySelector("[data-render-transition]");
      const result = record.generated_transition;
      transition.hidden = !result;
      transition.textContent = result ? `Local AI · ${result.status === "accepted" ? (result.reused ? "reused" : "accepted") : "original cut kept"} · ${result.reason}` : "";
    } catch (error) {
      root.querySelector("[data-render-facts]").textContent = error.message;
    }
  }

  async function loadRenders() {
    try {
      renders = new Map((await api(`/api/montage/projects/${projectId}/renders`)).map((job) => [job.id, job]));
      showRenders();
    } catch (error) {
      root.querySelector("[data-render-status]").textContent = error.message;
    }
  }

  renderForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const status = root.querySelector("[data-render-status]");
    const mode = renderForm.elements.transition.value;
    const dip = mode === "dip";
    const body = { revision: timeline.revision, profile: event.submitter.dataset.profile, transition: dip ? { kind: "dip", frames: 3 } : { kind: "cut", frames: 0 } };
    if (mode === "local") body.generated = {};
    status.textContent = "";
    try {
      const job = await api(`/api/montage/projects/${projectId}/renders`, { method: "POST", body: JSON.stringify(body) });
      renders.set(job.id, job);
      showRenders();
    } catch (error) {
      status.textContent = error.message;
    }
  });

  follow("/ws/jobs", (job) => {
    if (job.provider === "render" && job.parameters.project === projectId) {
      renders.set(job.id, job);
      showRenders();
    }
  });

  async function loadTimeline() {
    try {
      const revisions = await api(`/api/montage/projects/${projectId}/timelines`);
      if (revisions.length) renderTimeline(await api(`/api/montage/projects/${projectId}/timelines/${revisions.at(-1).revision}`));
    } catch (error) {
      root.querySelector("[data-timeline-status]").textContent = error.message;
    }
  }

  // The reference is loaded on its own, before and apart from any ranking; until it has loaded nothing can edit it,
  // and every edit names the revision it was made from, so the server refuses one from a stale copy.
  function renderReference() {
    const names = new Map([...media.values()].map((item) => [item.id, item.name]));
    steps.set("moments", true);
    if (rankedFor == null) root.querySelector("[data-moments-summary]").textContent = "Studio picks the best moments once every file is analyzed.";
    root.querySelector("[data-reference-author]").textContent = reference.annotations.length ? plural(reference.annotations.length, "pick") : "No picks yet";
    root.querySelector("[data-reference]").replaceChildren(...reference.annotations.map((annotation, index) => {
      const remove = element("button", { type: "button", textContent: "Remove" });
      remove.addEventListener("click", () => saveReference(reference.annotations.filter((_, other) => other !== index)));
      const text = `${annotation.label === "unusable" ? "Unusable" : "Highlight"} · ${names.get(annotation.media_id) ?? annotation.media_id} ${span(annotation.start_s, annotation.end_s)}${annotation.group ? ` · ${annotation.group}` : ""}`;
      return element("li", {}, [element("span", { textContent: text }), remove]);
    }));
    const select = referenceForm.elements.media_id;
    const chosen = select.value;
    select.replaceChildren(...[...media.values()].filter((item) => item.analysis?.state === "succeeded").map((item) => element("option", { value: item.id, textContent: item.name })));
    if (chosen) select.value = chosen;
    syncMarks();
  }

  function syncMarks() {
    for (const button of root.querySelectorAll("[data-mark], [data-reference-form] button")) button.disabled = reference == null || saving;
  }

  async function loadReference() {
    try {
      reference = await api(`/api/montage/projects/${projectId}/reference`);
      renderReference();
    } catch (error) {
      root.querySelector("[data-reference-status]").textContent = error.message;
    }
  }

  async function loadMoments() {
    try {
      renderMoments(await api(`/api/montage/projects/${projectId}/moments`));
    } catch (error) {
      steps.set("moments", true);
      root.querySelector("[data-moments-summary]").textContent = error.message;
    }
  }

  async function saveReference(annotations) {
    if (reference == null || saving) return;
    const status = root.querySelector("[data-reference-status]");
    status.textContent = "";
    saving = true;
    syncMarks();
    try {
      reference = await api(`/api/montage/projects/${projectId}/reference`, { method: "PUT", body: JSON.stringify({ annotations, author: "owner", revision: reference.revision }) });
      if (settled && rankedFor != null) loadMoments();  // the comparison follows the saved reference
    } catch (error) {
      status.textContent = `Not saved: ${error.message}. Showing the saved reference.`;
      reference = null;
      await loadReference();
    } finally {
      saving = false;
      if (reference != null) renderReference();
      syncMarks();
    }
  }

  function mark(annotation) {
    if (reference != null) saveReference([...reference.annotations, annotation]);
  }

  directForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = directForm.elements;
    const [width, height] = form.shape.value.split("x").map(Number);
    const status = root.querySelector("[data-timeline-status]");
    directing = true;
    syncDirect();
    status.textContent = "Directing…";
    try {
      const body = { soundtrack: form.soundtrack.value, target: { width, height, duration_s: Number(form.duration_s.value) } };
      if (form.title.value.trim()) body.title = form.title.value.trim();
      renderTimeline(await api(`/api/montage/projects/${projectId}/timeline`, { method: "POST", body: JSON.stringify(body) }));
      status.textContent = "";
    } catch (error) {
      status.textContent = error.message;
    } finally {
      directing = false;
      syncDirect();
    }
  });

  referenceForm.addEventListener("submit", (event) => {
    event.preventDefault();
    const form = referenceForm.elements;
    const end = form.end_s.value === "" ? null : Number(form.end_s.value);
    mark({ media_id: form.media_id.value, start_s: Number(form.start_s.value || 0), end_s: end, label: form.label.value, group: form.group.value.trim() || null });
  });

  // The finished video is what most visits are for; a link to a step (or the step last opened here) wins.
  let landed = false;
  function land() {
    if (landed) return;
    landed = true;
    const asked = location.hash.slice(1);
    if (asked) steps.open(asked);
    else if (playing) steps.open("export");
  }

  async function load() {
    try {
      render(await api(`/api/montage/projects/${projectId}`));
      await loadReference();
      if (timeline == null) await loadTimeline();
      await loadRenders();
      land();
    } catch (error) {
      field("message").hidden = false;
      field("message").textContent = error.message;
    }
  }

  analyzeButton.addEventListener("click", async () => {
    analyzeButton.disabled = true;
    try {
      render(await api(`/api/montage/projects/${projectId}/analyze`, { method: "POST" }));
    } catch (error) {
      analyzeButton.disabled = false;
      field("message").hidden = false;
      field("message").textContent = error.message;
    }
  });

  importButton.addEventListener("click", async () => {
    importButton.disabled = true;
    try {
      render(await api(`/api/montage/projects/${projectId}/import`, { method: "POST" }));
    } catch (error) {
      importButton.disabled = false;
      field("message").hidden = false;
      field("message").textContent = error.message;
    }
  });

  follow("/ws/montage", (project) => {
    if (project.id === projectId) render(project);
  }, { onOpen: load });
}

const montage = document.querySelector("[data-montage]");
if (montage) initMontage(montage);
const project = document.querySelector("[data-project]");
if (project) initProject(project);
