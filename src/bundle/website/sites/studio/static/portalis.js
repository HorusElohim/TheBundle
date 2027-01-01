// TheBundle Studio Portalis: open a share link and choose its files, share this Studio's files, and follow every
// collection live. A link is sent or shown and then dropped: it never reaches the address bar or storage.

import { DASH, api, bytes, chip, disclosure, element, follow, keyed, place, plural, progressBar, status as say, updateBar, when } from "./ui.js";

const STATE = {
  resolving_metadata: ["Asking the sender", "queued", "Asking the sender for the list of files…"],
  waiting_for_sender: ["Waiting for the sender", "queued", "Keep Portalis open on the sending device, on a network this computer can reach."],
  retrying_metadata: ["Retrying the sender", "queued", "The sender has not answered yet. Studio keeps trying."],
  metadata_ready: ["Choose files", "awaiting_approval", null],
  download_requested: ["Starting", "running", null],
  downloading: ["Receiving", "running", null],
  checking: ["Checking", "running", "Checking the files already here…"],
  available: ["Received", "succeeded", null],
  paused: ["Paused", "queued", null],
  failed: ["Failed", "failed", null],
  draft: ["Preparing", "running", "Preparing the files…"],
  preparing: ["Preparing", "running", "Reading the files so devices can check what they receive…"],
  seeding: ["Sharing", "succeeded", null],
  unknown: ["Unknown state", "", "This Studio does not know this state: update it to match its Portalis receiver."],
};
const PAUSABLE = ["download_requested", "downloading", "available", "seeding", "checking"];

const root = document.querySelector("[data-portalis]");
const part = (name, within = root) => within.querySelector(`[data-${name}]`);
const receive = part("receive");
const share = part("share");
const invite = part("invite");
const notice = part("notice");
const collections = new Map();
const rows = new Map();
let sharing = false;

const post = (path, body = {}) => api(path, { method: "POST", body: JSON.stringify(body) });
const at = (collection, action) => `/api/portalis/collections/${encodeURIComponent(collection.id)}${action}`;

// A button that works once at a time and says, beside the list, why it could not.
function button(label, act, className = "") {
  const node = element("button", { type: "button", className, textContent: label });
  node.addEventListener("click", async () => {
    node.disabled = true;
    notice.textContent = "";
    try {
      await act();
    } catch (error) {
      notice.textContent = error.message;
    }
    node.disabled = false;
  });
  return node;
}

function live(collection) {
  const { owned, phase, bytes: total, verified_bytes: done, down_rate: down, up_rate: up, peers, uploaded_bytes: sent } = collection;
  const connected = peers ? ` · ${plural(peers, "device")} connected` : "";
  if (owned) return phase === "seeding" ? `${bytes(sent)} sent${up ? ` · ${bytes(up)}/s` : ""}${connected}` : "";
  if (["download_requested", "downloading", "checking", "paused"].includes(phase))
    return `${total ? Math.floor((done / total) * 100) : 0}% · ${bytes(done)} of ${bytes(total)}${down ? ` · ${bytes(down)}/s` : ""}${connected}`;
  return "";
}

function chooser(collection) {
  const boxes = collection.files.filter((file) => file.bytes > 0).map((file) => [file, element("input", { type: "checkbox", checked: true })]);
  const go = button("", () => post(at(collection, "/download"), { entries: chosen().map(([file]) => file.id) }), "primary");
  const chosen = () => boxes.filter(([, box]) => box.checked);
  const count = () => {
    go.textContent = `Download ${plural(chosen().length, "file")} · ${bytes(chosen().reduce((sum, [file]) => sum + file.bytes, 0))}`;
    go.disabled = chosen().length === 0;
  };
  const all = button("Select all or none", () => {
    const every = chosen().length === boxes.length;
    for (const [, box] of boxes) box.checked = !every;
    count();
  });
  const list = element("ul", { className: "choices-list" }, boxes.map(([file, box]) => element("li", {}, [element("label", {}, [box, element("span", { textContent: file.name }), element("small", { textContent: bytes(file.bytes) })])])));
  list.addEventListener("change", count);
  count();
  return [list, element("div", { className: "actions" }, [go, all])];
}

function files(collection) {
  const shown = collection.files.filter((file) => collection.owned || file.selected);
  if (!shown.length) return [];
  const list = shown.map((file) => {
    const save = file.here && !collection.owned ? element("a", { className: "button", href: at(collection, `/files/${file.id}`), textContent: "Save to this device", download: "" }) : element("small", { textContent: bytes(file.bytes) });
    return element("li", { className: "file-row" }, [element("span", { textContent: file.name }), save]);
  });
  return [disclosure(`files-${collection.id}`, plural(shown.length, "file"), [element("ul", {}, list)])];
}

function actions(collection) {
  const { owned, phase } = collection;
  const found = [];
  if (owned && collection.shareable && sharing) found.push(button("Show link and QR code", () => showLink(collection), "primary"));
  if (!owned && phase === "available")
    found.push(button("Use in Montage", async () => location.assign(`/montage/${(await post(at(collection, "/montage"))).project}`)));
  if (phase === "paused") found.push(button("Resume", () => post(at(collection, "/pause"), { paused: false })));
  else if (PAUSABLE.includes(phase) && (owned || phase !== "available")) found.push(button(owned ? "Pause sharing" : "Pause", () => post(at(collection, "/pause"), { paused: true })));
  found.push(button(owned ? "Stop sharing" : "Remove from list", async () => {
    const question = owned ? "Stop sharing this collection? Its link will no longer work. The files stay on this computer." : "Remove this collection from the list? Files already received stay on this computer.";
    if (confirm(question)) await api(at(collection, ""), { method: "DELETE" });
  }));
  return element("div", { className: "actions" }, found);
}

function row({ id }) {
  const collection = collections.get(id);
  const [label, tone, hint] = STATE[collection.phase] ?? STATE.unknown;
  const failure = collection.owned ? "Portalis cannot share these files: check that they are still in place, then share them again." : "Portalis cannot continue this collection: ask the sender for a new link.";
  const head = element("div", { className: "card-head" }, [
    element("div", {}, [element("h3", { textContent: collection.name || "Shared collection" }), element("small", { className: "hint", textContent: collection.owned ? "Shared from this computer" : "Received" })]),
    chip(label, tone),
  ]);
  const facts = element("p", { className: "hint" });
  facts.dataset.live = "";
  const bar = progressBar(null, false);
  const message = collection.phase === "failed" ? failure : hint;
  const body = collection.phase === "metadata_ready" ? chooser(collection) : files(collection);
  return element("li", { className: "card collection" }, [head, ...(message ? [element("p", { className: "hint", textContent: message })] : []), bar, facts, ...body, actions(collection)]);
}

// Only a change of state or files rebuilds a row; bytes and rates are written into it, so a button is never replaced
// under the pointer.
function render(list) {
  collections.clear();
  for (const collection of list) collections.set(collection.id, collection);
  const shape = list.map(({ id, name, owned, phase, shareable, files: entries }) => ({ id, name, owned, phase, shareable, sharing, files: entries.map((file) => [file.id, file.here, file.selected]) }));
  const nodes = keyed(rows, shape, row);
  place(part("collections"), nodes);
  list.forEach((collection, index) => {
    const text = live(collection);
    part("live", nodes[index]).textContent = text;
    part("live", nodes[index]).hidden = !text;
    const moving = !collection.owned && ["download_requested", "downloading", "paused"].includes(collection.phase);
    updateBar(nodes[index].querySelector(".job-bar"), collection.bytes ? collection.verified_bytes / collection.bytes : null, moving || collection.phase === "preparing");
  });
  part("empty").hidden = list.length > 0;
}

async function showLink(collection) {
  const { link, qr } = await post(at(collection, "/invitation"));
  part("qr", invite).src = qr;
  part("link", invite).value = link;
  invite.querySelector("h2").textContent = `Share “${collection.name}”`;
  say(part("status", invite), "");
  invite.showModal();
}

part("close", invite).addEventListener("click", () => invite.close());
invite.addEventListener("close", () => {
  part("link", invite).value = "";
  part("qr", invite).removeAttribute("src");
});
part("copy", invite).addEventListener("click", async () => {
  const field = part("link", invite);
  field.select();
  // The clipboard API exists only on HTTPS and localhost; Studio is often opened over plain HTTP at home.
  const copied = navigator.clipboard ? await navigator.clipboard.writeText(field.value).then(() => true, () => false) : document.execCommand("copy");
  say(part("status", invite), copied ? "Copied" : "Press Ctrl+C or ⌘C to copy the selected link", !copied);
});

const picked = () => [...share.querySelectorAll("input[type=checkbox]:checked")].map((box) => JSON.parse(box.value));

async function loadSources() {
  const found = await api("/api/portalis/sources");
  const kept = new Set([...share.querySelectorAll("input[type=checkbox]:checked")].map((box) => box.value));
  const [job, index] = (new URLSearchParams(location.search).get("job") ?? "").split("/");
  part("sources").replaceChildren(...found.map(({ source, name, bytes: size, group, at: made }) => {
    const value = JSON.stringify(source);
    const asked = source.kind === "job" && source.id === job && String(source.index) === index;
    const box = element("input", { type: "checkbox", value, checked: kept.has(value) || asked });
    const label = element("span", {}, [name, " ", element("small", { textContent: [group, made && when(made)].filter(Boolean).join(" · ") })]);
    const item = element("li", {}, [element("label", {}, [box, label, element("small", { textContent: size == null ? DASH : bytes(size) })])]);
    if (asked) requestAnimationFrame(() => item.scrollIntoView({ block: "nearest" }));
    return item;
  }));
  part("no-sources").hidden = found.length > 0;
  share.querySelector("button").disabled = picked().length === 0;
}

share.addEventListener("change", () => {
  share.querySelector("button").disabled = picked().length === 0;
});

share.addEventListener("submit", async (event) => {
  event.preventDefault();
  const line = part("status", share);
  const submit = share.querySelector("button");
  submit.disabled = true;
  say(line, "Sharing…");
  try {
    await post("/api/portalis/shares", { name: share.elements.name.value, sources: picked() });
    share.reset();
    history.replaceState(null, "", location.pathname);
    say(line, "Added below. Its link appears when the files are ready.");
  } catch (error) {
    say(line, error.message, true);
    submit.disabled = false;
  }
});

receive.addEventListener("submit", async (event) => {
  event.preventDefault();
  const line = part("status", receive);
  const submit = receive.querySelector("button");
  submit.disabled = true;
  say(line, "Opening the link…");
  try {
    await post("/api/portalis/links", { link: receive.elements.link.value });
    receive.reset();
    say(line, "Opened below.");
  } catch (error) {
    say(line, error.message, true);
  }
  submit.disabled = false;
});

let retry;
async function load() {
  clearTimeout(retry);
  const overview = await api("/api/portalis");
  sharing = overview.available && overview.sharing;
  part("problem").textContent = overview.reason ?? "";
  part("problem").hidden = overview.available;
  part("folder").textContent = overview.folder ? `, in ${overview.folder}` : "";
  receive.querySelector("button").disabled = !overview.available;
  for (const node of share.querySelectorAll("[data-share-on]")) node.hidden = !sharing;
  part("share-off").hidden = sharing;
  part("share-off").textContent = overview.available ? "This Studio only receives. To share too, set BUNDLE_STUDIO_PORTALIS_SHARE=1 on this computer and restart Studio." : "Sharing needs the Portalis receiver.";
  render(overview.collections);
  if (sharing) await loadSources();
  if (!overview.available) retry = setTimeout(() => load().catch(failed), 3000); // it may still be starting
}

function failed(error) {
  part("problem").textContent = error.message;
  part("problem").hidden = false;
}

let ready = "";
follow("/ws/portalis", (list) => {
  render(list);
  const here = JSON.stringify(list.map((collection) => [collection.id, collection.files.map((file) => file.here)]));
  if (sharing && here !== ready) loadSources().catch(failed); // a file just received can be shared too
  ready = here;
}, { onOpen: () => load().catch(failed) });
