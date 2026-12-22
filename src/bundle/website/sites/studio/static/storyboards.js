// TheBundle Studio storyboards: the list of boards, and a board's editor. A board is its shots in order; each shot runs
// one library workflow with its own inputs, only when the operator submits it, as a job of the job service. Every
// attempt stays with its shot, with its live state and its result.

import { api, assetUrl, connect, element, jobRow } from "./jobs.js";
import { field, formValues } from "./workflows.js";

function status(node, text, failed = false) {
  node.textContent = text;
  node.classList.toggle("failed", failed);
}

const plural = (count, word) => `${count} ${word}${count === 1 ? "" : "s"}`;
const changed = (iso) => `changed ${new Date(iso).toLocaleString()}`;

// The list of boards, and a new one

async function initList(list) {
  const boards = await api("/api/storyboards");
  list.replaceChildren(
    ...boards.map((board) =>
      element("li", {}, [
        element("a", { className: "workflow-card", href: `/storyboards/${board.id}` }, [
          element("strong", { textContent: board.name }),
          element("small", { textContent: `${plural(board.shots, "shot")} · ${changed(board.updated_at)}` }),
          element("span", { className: "open", textContent: "Open" }),
        ]),
      ]),
    ),
  );
  document.querySelector("[data-boards-empty]").hidden = boards.length > 0;
}

function initCreate(form) {
  const out = form.querySelector("[data-status]");
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    status(out, "Creating…");
    try {
      const board = await api("/api/storyboards", { method: "POST", body: JSON.stringify({ name: form.elements.name.value }) });
      location.assign(`/storyboards/${board.id}`);
    } catch (error) {
      status(out, error.message, true);
    }
  });
}

// One board

const workflows = new Map(); // name -> the workflow's API answer, asked once per page
function workflow(name) {
  if (!workflows.has(name)) {
    const answer = api(`/api/workflows/${encodeURIComponent(name)}`);
    answer.catch(() => workflows.delete(name));
    workflows.set(name, answer);
  }
  return workflows.get(name);
}

// A workflow input as the Workflows page shows it, unique to its shot, holding the shot's saved value.
function shotField(shotId, control, values) {
  const node = field(control);
  const input = node.querySelector("[data-kind]");
  input.id = `${shotId}-${input.id}`;
  node.querySelector("label").htmlFor = input.id;
  if (control.key in values) input.value = values[control.key];
  return node;
}

function attemptItem(job, number) {
  const item = jobRow(job);
  const results = job.state === "succeeded" ? job.assets.flatMap((asset, index) => (asset.size == null ? [] : [[asset, index]])) : [];
  const links = results.map(([asset, index]) =>
    element("a", {
      className: "open",
      href: assetUrl(job, index),
      target: "_blank",
      rel: "noopener",
      textContent: results.length > 1 ? `Open ${asset.path.split("/").at(-1)}` : "Open result",
    }),
  );
  const failure = job.error ? [element("span", { className: "attempt-error", textContent: job.error })] : [];
  item.append(element("div", { className: "attempt-links" }, [element("small", { textContent: `Attempt ${number}` }), ...links, ...failure]));
  return item;
}

async function initBoard(root) {
  const id = root.dataset.board;
  const list = root.querySelector("[data-shots]");
  const boardStatus = root.querySelector("[data-board-status]");
  const library = (await api("/api/workflows")).map((item) => item.name);
  const cards = new Map(); // shot id -> its card, kept across changes so what is being typed survives a re-order
  let board = null;

  const call = (path, method, body) => api(`/api/storyboards/${id}${path}`, { method, body: body && JSON.stringify(body) });

  function apply(next) {
    board = next;
    root.querySelector("[data-board-name]").textContent = board.name;
    document.title = `${board.name} · TheBundle Studio`;
    root.querySelector("[data-board-summary]").textContent = `${plural(board.shots.length, "shot")} · ${changed(board.updated_at)}`;
    for (const [shotId, card] of cards) {
      if (!board.shots.some((shot) => shot.id === shotId)) {
        card.node.remove();
        cards.delete(shotId);
      }
    }
    const focused = document.activeElement;
    board.shots.forEach((shot, index) => {
      if (!cards.has(shot.id)) cards.set(shot.id, shotCard(shot));
      const card = cards.get(shot.id);
      card.update(shot, index, board.shots.length);
      list.append(card.node); // appending moves a card that is already there: this is the board's order
    });
    if (focused instanceof HTMLElement && focused.isConnected) focused.focus();
    root.querySelector("[data-shots-empty]").hidden = board.shots.length > 0;
  }

  function shotCard(shot) {
    const node = element("li", { className: "card shot" });
    node.dataset.shot = shot.id;
    const number = element("p", { className: "eyebrow" });
    const heading = element("h2");
    const up = element("button", { type: "button", textContent: "↑ Earlier" });
    const down = element("button", { type: "button", textContent: "↓ Later" });
    const remove = element("button", { type: "button", textContent: "Remove" });
    const title = element("input", { name: "title", maxLength: 200, autocomplete: "off" });
    const notes = element("textarea", { name: "notes", rows: 2 });
    const picker = element("select", { name: "workflow" }, [
      element("option", { value: "", textContent: "Choose a workflow" }),
      ...library.map((name) => element("option", { value: name, textContent: name })),
    ]);
    if (shot.workflow && !library.includes(shot.workflow)) {
      picker.append(element("option", { value: shot.workflow, textContent: `${shot.workflow} (not in the library)` }));
    }
    const inputs = element("div", { className: "fields" });
    const submit = element("button", { type: "button", className: "primary" });
    const out = element("p", { className: "status", role: "status" });
    const attempts = element("ol", { className: "job-list attempts" });
    const none = element("p", { className: "hint", textContent: "No attempts yet: Submit runs this shot as a job." });
    const form = element("form", { className: "form" }, [
      element("label", { textContent: "Title" }, [title]),
      element("label", { textContent: "Notes" }, [notes]),
      element("label", { textContent: "Workflow" }, [picker]),
      inputs,
      element("div", { className: "actions" }, [element("button", { type: "submit", textContent: "Save" }), submit]),
      out,
    ]);
    node.append(
      element("div", { className: "card-head" }, [
        element("div", {}, [number, heading]),
        element("div", { className: "actions" }, [up, down, remove]),
      ]),
      form,
      element("section", { className: "shot-attempts" }, [element("p", { className: "eyebrow", textContent: "Attempts" }), attempts, none]),
    );

    async function showInputs(name, values) {
      inputs.replaceChildren();
      if (!name) return;
      try {
        const { controls } = await workflow(name);
        if (picker.value !== name) return; // another workflow was chosen meanwhile
        inputs.replaceChildren(...controls.map((control) => shotField(shot.id, control, values)));
        if (!controls.length) inputs.append(element("p", { className: "hint", textContent: "This workflow has no detected inputs." }));
      } catch (error) {
        status(out, error.message, true);
      }
    }

    const saved = () => ({ title: title.value, notes: notes.value, workflow: picker.value || null, values: formValues(form) });
    const save = async () => apply(await call(`/shots/${shot.id}`, "PUT", saved()));

    picker.addEventListener("change", () => showInputs(picker.value, {}));
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      status(out, "Saving…");
      try {
        await save();
        status(out, "Saved.");
      } catch (error) {
        status(out, error.message, true);
      }
    });
    // What runs is what the card shows: the shot is saved first, then submitted from what was stored.
    submit.addEventListener("click", async () => {
      submit.disabled = true;
      status(out, "Saving and submitting…");
      try {
        await save();
        const job = await call(`/shots/${shot.id}/jobs`, "POST");
        status(out, job.state === "failed" ? job.error : `Submitted as job ${job.id.slice(0, 8)}.`, job.state === "failed");
        apply(await call("", "GET"));
      } catch (error) {
        status(out, error.message, true);
      } finally {
        submit.disabled = false;
      }
    });
    const move = (delta, button) => async () => {
      const order = board.shots.map((item) => item.id);
      const at = order.indexOf(shot.id);
      [order[at], order[at + delta]] = [order[at + delta], order[at]];
      try {
        apply(await call("/order", "PUT", { shots: order }));
        status(boardStatus, "");
        button.focus();
      } catch (error) {
        status(boardStatus, error.message, true);
      }
    };
    up.addEventListener("click", move(-1, up));
    down.addEventListener("click", move(1, down));
    remove.addEventListener("click", async () => {
      if (!confirm(`Remove “${heading.textContent}” from the board? Its jobs stay on the Jobs page.`)) return;
      try {
        apply(await call(`/shots/${shot.id}`, "DELETE"));
      } catch (error) {
        status(boardStatus, error.message, true);
      }
    });

    // Newest first. A row whose job did not change is kept, so a running attempt's progress does not reload the
    // thumbnails of the others.
    function showAttempts(list) {
      const rows = list.map((job, index) => {
        const key = JSON.stringify([index, job]);
        const old = [...attempts.children].find((row) => row.dataset.id === job.id);
        if (old?.dataset.key === key) return old;
        const row = attemptItem(job, index + 1);
        row.dataset.key = key;
        return row;
      });
      attempts.replaceChildren(...rows.reverse());
      none.hidden = list.length > 0;
      submit.textContent = list.length ? "Retry" : "Submit";
    }

    title.value = shot.title;
    notes.value = shot.notes;
    picker.value = shot.workflow ?? "";
    showInputs(shot.workflow, shot.values);
    return {
      node,
      attempts: showAttempts,
      update(next, index, count) {
        number.textContent = `Shot ${index + 1}`;
        heading.textContent = next.title || "Untitled shot";
        up.disabled = index === 0;
        down.disabled = index === count - 1;
        showAttempts(next.attempts);
      },
    };
  }

  root.querySelector("[data-rename]").addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      apply(await call("", "PATCH", { name: event.target.elements.name.value }));
      status(boardStatus, "Renamed.");
    } catch (error) {
      status(boardStatus, error.message, true);
    }
  });
  const adder = root.querySelector("[data-new-shot]");
  adder.addEventListener("submit", async (event) => {
    event.preventDefault();
    const out = adder.querySelector("[data-status]");
    try {
      apply(await call("/shots", "POST", { title: adder.elements.title.value }));
      adder.reset();
      status(out, "");
    } catch (error) {
      status(out, error.message, true);
    }
  });

  apply(await call("", "GET"));
  // Each attempt's state and progress, live: the job stream carries every job, each naming its shot.
  connect((job) => {
    const shot = board.shots.find((item) => item.id === job.shot);
    if (!shot) return;
    const at = shot.attempts.findIndex((item) => item.id === job.id);
    if (at < 0) shot.attempts.push(job);
    else shot.attempts[at] = { ...shot.attempts[at], ...job };
    cards.get(shot.id).attempts(shot.attempts);
  });
}

const boards = document.querySelector("[data-boards]");
if (boards) initList(boards).catch((error) => (document.querySelector("[data-boards-empty]").textContent = error.message));
const creator = document.querySelector("[data-new-board]");
if (creator) initCreate(creator);
const editor = document.querySelector("[data-board]");
if (editor) initBoard(editor).catch((error) => status(editor.querySelector("[data-board-status]"), error.message, true));
