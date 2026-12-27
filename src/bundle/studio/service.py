# Copyright 2026 HorusElohim
#
# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

"""Studio's jobs: generation, model installs, media analysis and montage renders; submission, approval, the provider monitors,
reconciliation and assets, in one owner.

Every state change is decided here, written to the store, then published. The provider is the authority on what
happened: ComfyUI's WebSocket says when and its history how it ended; Higgsfield's request status says both; a model
download, a media analysis and a montage render are Studio's own work, so each is resumed where it stopped. A prompt queued in ComfyUI
by another client (its own page, a script) is taken in as a Studio job too, so every run on the host shows in Studio.
Nothing is resubmitted on Studio's own initiative, no paid request leaves the host before the owner approved it and
its estimate was reserved inside the budget, and no workflow is sent to ComfyUI while a model it loads is missing.
"""

from __future__ import annotations

import asyncio
import copy
import json
import random
import shutil
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from bundle.core import logger

from . import bridges, budget
from .analysis import AnalysisError, Analyzer, Manifest
from .assets import inside, reference, reference_outputs, sha256
from .catalog import Catalog, CatalogEntry, ModelFile, load_catalog
from .comfy import (
    ComfyProvider,
    ComfyQueue,
    ComfyRejected,
    ComfyUnavailable,
    QueuedPrompt,
    UnreadableHistory,
    queued_by_another,
)
from .describer import ComfyDescriber
from .downloads import TIMEOUT as DOWNLOAD_TIMEOUT
from .downloads import DownloadRejected, DownloadUnavailable, credentials, fetch, partial_path
from .graph import graph_for
from .higgsfield import (
    CURATED,
    NOT_CONFIGURED,
    HiggsfieldGone,
    HiggsfieldModel,
    HiggsfieldProvider,
    HiggsfieldRejected,
    HiggsfieldUnavailable,
    Status,
)
from .hub import StudioSettings
from .inventory import Inventory, Requirement, model_references
from .jobs import Asset, Job, JobState, JobStore, Progress, Quote, now
from .render import Renderer, RenderError
from .workflows import RANDOM_SEED, WorkflowError, WorkflowLibrary, apply_values, detect_controls, parse_api, resolve_seeds

log = logger.get_logger(__name__)

IDLE_RECONCILE_S = 10.0
RETRY_MIN_S, RETRY_MAX_S = 1.0, 30.0
HISTORY_ATTEMPTS, HISTORY_RETRY_S = 20, 0.5
OPEN_FOLDER = "studio-open"
WATCHER_BACKLOG = 512
LOST_BY_COMFY = "ComfyUI has no record of this job: it restarted before the job finished."
LOST_BY_STUDIO = "Studio stopped before the job reached ComfyUI."
LOST_BY_HIGGSFIELD = "Higgsfield has no record of this request: it was deleted or has expired."
MODERATED = "Moderated: Higgsfield's content moderation rejected the input or the output."
QUOTE_TTL = timedelta(minutes=5)  # an older estimate is asked again before the owner can approve it
HIGGSFIELD_OUTPUTS = "higgsfield"  # outputs land in <output root>/higgsfield/<job id>/
DISK_RESERVE_BYTES = 1024**3  # an install leaves at least this much free on the models disk
DOWNLOAD_ATTEMPTS = 5  # consecutive failures without a new byte before an install gives up
PROGRESS_PERIOD_S = 0.5
STOP_REPEAT_S = 0.1
# What the ComfyUI page's own WebSocket tells Studio, through its relay, about a job that page queued.
RELAYED_EVENTS = frozenset({"execution_start", "executing", "progress", "execution_cached"})
EARLY_PROMPTS, EARLY_MESSAGES = 8, 512  # relayed messages kept for prompts not taken in yet
RECENT_FINISHED = 8  # finished prompts looked at on each queue change, for those that never showed queued
NO_MODELS_ROOT = "Studio has no models folder configured: set BUNDLE_STUDIO_MODELS to ComfyUI's models folder."
NO_ANALYSIS = "Media analysis is off: Montage has no receiver folder (BUNDLE_STUDIO_PORTALIS)."
NO_RENDER = "Rendering is off: Montage has no receiver folder (BUNDLE_STUDIO_PORTALIS)."


class JobError(Exception):
    """A request the job service refuses; `status` is the HTTP status that says why."""

    status = 400


class JobNotFound(JobError):
    status = 404


class JobConflict(JobError):
    status = 409


class AssetRefused(JobError):
    status = 403


class AssetGone(JobError):
    status = 410


class ProviderUnavailable(JobError):
    status = 502


class ProviderDisabled(JobError):
    status = 503


class BudgetRefused(JobError):
    status = 403


class InvalidRequest(JobError):
    status = 422


class ModelsMissing(JobError):
    """A workflow loads a model file this host does not have."""

    status = 409


def _gib(size: int) -> str:
    return f"{size / 1024**3:.1f} GiB"


def missing_text(requirements: list[Requirement]) -> str | None:
    """Why a workflow cannot run here, or None when every model it loads is installed."""
    reasons = {
        "missing": "install it on the Models page",
        "mismatch": "the file on disk is not the catalog's; Studio never replaces it",
        "not_in_catalog": "not in the model catalog",
    }
    blocked = [f"{item.name} ({reasons[item.state]})" for item in requirements if item.state != "installed"]
    return f"Missing models: {'; '.join(blocked)}." if blocked else None


async def stop_tasks(*tasks: asyncio.Task[Any] | None) -> None:
    """Cancel the tasks and wait until each has ended. The cancel is repeated while a task runs on: before Python
    3.11, a library that runs its own cancel scopes (httpx through anyio) can absorb a single cancel, and the task
    then carries on as if it had never been asked to stop."""
    pending = {task for task in tasks if task is not None}
    while pending:
        for task in pending:
            task.cancel()
        _, pending = await asyncio.wait(pending, timeout=STOP_REPEAT_S)


def _from_ms(value: Any) -> datetime | None:
    """Treat unreadable ComfyUI timestamps as missing telemetry, not job failures."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        return datetime.fromtimestamp(value / 1000, timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def _error_text(error: dict[str, Any]) -> str:
    node = " ".join(str(part) for part in (error.get("node_type"), error.get("node_id")) if part)
    message = error.get("exception_message") or "ComfyUI reported an error"
    return f"{node}: {message}".strip(": ") if node else str(message).strip()


def _parameters(prompt: dict[str, Any]) -> dict[str, Any]:
    """The values of the run inputs Studio detects in an API prompt, keyed `<node>/<input>`."""
    return {control.key: prompt[control.node]["inputs"][control.input] for control in detect_controls(prompt)}


class JobService:
    def __init__(
        self,
        store: JobStore,
        library: WorkflowLibrary,
        comfy: ComfyProvider,
        higgsfield: HiggsfieldProvider,
        output_root: Path | None,
        poll_s: tuple[float, float],
        catalog: Catalog,
        inventory: Inventory | None,
        downloads: httpx.AsyncClient,
        tokens: dict[str, Any],
        analyzer: Analyzer | None = None,
        analysis_sources: Path | None = None,
        renderer: Renderer | None = None,
    ) -> None:
        self.store, self.library, self.comfy, self.higgsfield = store, library, comfy, higgsfield
        self.output_root, self.poll_s = output_root, poll_s
        self.catalog, self.inventory, self._downloads, self._tokens = catalog, inventory, downloads, tokens
        self._active: dict[str, str] = {}  # ComfyUI prompt_id -> job id, for the unfinished jobs it holds
        self._followers: dict[str, asyncio.Task[None]] = {}  # job id -> its Higgsfield follower or its download
        self._download_turn = asyncio.Lock()  # one download at a time; the others wait queued
        self.analyzer, self.analysis_sources = analyzer, analysis_sources  # the analysis reads originals from there
        self._analysis_turn = asyncio.Lock()  # one analysis at a time, so it never takes the host from the others
        self.renderer = renderer  # renders read the same verified originals as the analysis
        self._render_turn = asyncio.Lock()  # one render at a time, for the same reason
        self._verification: asyncio.Task[int] | None = None
        self._progress: dict[str, Progress] = {}
        self._ran: dict[str, set[str]] = {}  # job id -> the prompt nodes ComfyUI finished or took from its cache
        self._early: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()  # relayed before the prompt was taken in
        self._since = now()  # prompts other clients queued before this are not taken in once finished
        self._watchers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._monitor: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()

    @classmethod
    def from_settings(cls, settings: StudioSettings) -> JobService:
        """The service as `settings` describe it; a catalog that does not load stops Studio from starting."""
        catalog = load_catalog(settings.models_catalog)
        root = settings.models_root
        comfy = ComfyProvider(settings.comfy_port)
        inventory = Inventory(root, catalog, settings.data_dir / "model-hashes.json") if root else None
        describer = ComfyDescriber(comfy, settings.comfy_output, lambda name: model_state(catalog, inventory, name))
        return cls(
            JobStore(settings.data_dir / "jobs.sqlite3"),
            WorkflowLibrary(settings.data_dir / "workflows", settings.workflow_seeds),
            comfy,
            HiggsfieldProvider(settings.higgsfield_key_id, settings.higgsfield_key_secret, settings.higgsfield_url),
            settings.comfy_output,
            settings.higgsfield_poll_s,
            catalog,
            inventory,
            httpx.AsyncClient(timeout=DOWNLOAD_TIMEOUT, follow_redirects=True),
            {"huggingface": settings.hf_token, "civitai": settings.civitai_token},
            Analyzer(settings.data_dir / "analysis", describer),
            settings.portalis_root / "output" if settings.portalis_root else None,
            Renderer(settings.data_dir / "renders", fetched=settings.fetched_dir),
        )

    # Lifecycle

    @asynccontextmanager
    async def running(self) -> AsyncIterator[JobService]:
        """Settle what Studio itself left unfinished, then follow each provider while it holds an unfinished job, and
        ComfyUI for as long as Studio runs, so a prompt queued from ComfyUI's own page shows up as it is queued.

        A paid job still awaiting approval keeps waiting for the owner; an approved one is followed by its request id,
        or, if Studio stopped before Higgsfield answered the submit, by asking again under the same idempotency key,
        which returns the original request instead of starting another. An unfinished download resumes from its
        `.part` file, an analysis from its finished stages and a render from its verified units. Catalogued model files not yet verified are hashed once, in the background."""
        for job in self.store.unfinished():
            if job.provider == "higgsfield":
                if job.state != "awaiting_approval":
                    self.follow(job.id, self._follow_paid)
            elif job.provider == "download":
                self.follow(job.id, self._install)
            elif job.provider == "analysis":
                self.follow(job.id, self._analyse)
            elif job.provider == "render":
                self.follow(job.id, self._render)
            elif job.provider == "production":
                continue  # Montage resumes it, once it runs (`Productions.resume`)
            elif job.provider_job_id is None:
                await self.move(job, "interrupted", error=LOST_BY_STUDIO)
            else:
                self._active[job.provider_job_id] = job.id
        self._ensure_monitor()
        self.verify_models()
        try:
            yield self
        finally:
            if self.inventory is not None:
                self.inventory.close()  # a verification stops at its next chunk
            await stop_tasks(self._monitor, self._verification, *self._followers.values())
            await self.comfy.aclose()
            await self.higgsfield.aclose()
            await self._downloads.aclose()
            self.store.close()

    def _ensure_monitor(self) -> None:
        if self._monitor is None or self._monitor.done():
            self._monitor = asyncio.create_task(self._watch_comfy())

    async def _watch_comfy(self) -> None:
        """Follow ComfyUI's WebSocket. On every (re)connect and each time ComfyUI announces a queue change, reconcile
        with its queue; while Studio holds unfinished jobs, also after each quiet spell."""
        retry, reported = RETRY_MIN_S, False
        while True:
            try:
                async with self.comfy.events() as events:
                    retry, reported = RETRY_MIN_S, False
                    await self.reconcile()
                    while True:
                        message = await events.receive(IDLE_RECONCILE_S)
                        if message is None:
                            if self._active:
                                await self.reconcile()
                        elif message.get("type") == "status":  # sent to every client whenever the queue changes
                            await self.reconcile()
                        else:
                            await self._on_message(message)
            except ComfyUnavailable as error:
                if not reported:
                    log.warning("ComfyUI unavailable (%s); retrying", error)
                reported = True
            except Exception:  # an answer Studio cannot read must not end the monitor for good
                log.exception("ComfyUI job monitor failed; retrying in %ss", retry)
            else:
                continue
            await asyncio.sleep(retry)
            retry = min(retry * 2, RETRY_MAX_S)

    # Reconciliation

    async def reconcile(self) -> None:
        """Refresh unfinished Studio jobs and bring in jobs queued by other ComfyUI clients."""
        active = tuple(self._active)  # a submission during this request is not covered by the queue snapshot
        queue = await self.comfy.queue()
        for prompt_id in active:
            await self._reconcile_one(prompt_id, queue)
        await self._adopt(queue)
        await self._adopt_finished()

    async def _adopt(self, queue: ComfyQueue) -> None:
        """Make each prompt another client queued a Studio job from ComfyUI, with the prompt and editor graph it was
        queued with, so its run, progress and outputs show in Studio like any other job's. Only the monitor calls
        this, one reconcile at a time, so a prompt is never taken in twice."""
        for queued in queue.foreign:
            if queued.prompt_id not in self._active:
                await self._take_in(queued, "running" if queued.prompt_id in queue.running else "submitted")

    async def _adopt_finished(self) -> None:
        """Take in, with how they ended, the prompts other clients queued since Studio started that ComfyUI finished
        before Studio saw them queued: a run ComfyUI answers from its cache leaves the queue within milliseconds."""
        since_ms = self._since.timestamp() * 1000
        for prompt_id, created_ms in await self.comfy.finished(RECENT_FINISHED):
            if created_ms is None or created_ms < since_ms or prompt_id in self._active or self.store.holds(prompt_id):
                continue
            entry = await self.comfy.history(prompt_id)
            if entry and (queued := queued_by_another(entry.get("prompt"), self.comfy.client_id)):
                await self._apply_history(await self._take_in(queued, "submitted"), entry)

    async def _take_in(self, queued: QueuedPrompt, state: JobState) -> Job:
        queued_at = _from_ms(queued.created_ms) or now()
        job = Job(
            origin="comfyui",
            provider_job_id=queued.prompt_id,
            state="submitted",
            prompt=queued.prompt,
            graph=queued.graph,
            parameters=_parameters(queued.prompt),
            created_at=queued_at,
            submitted_at=queued_at,
        )
        log.info("job %s: prompt %s queued in ComfyUI by another client", job.id, queued.prompt_id)
        job = await self.move(job, state)
        for message in self._early.pop(queued.prompt_id, ()):
            await self._on_message(message)
        return self.get(job.id)

    async def _reconcile_one(self, prompt_id: str, queue: ComfyQueue) -> None:
        job = self._job(self._active.get(prompt_id))
        if job is None or job.finished:
            self._active.pop(prompt_id, None)
        elif prompt_id in queue.running:
            if job.state != "running":
                await self.move(job, "running")
        elif prompt_id not in queue.pending:
            # Off the queue: ComfyUI wrote its history entry in the same step, so a missing one means it was lost.
            entry = await self.comfy.history(prompt_id)
            await (self._apply_history(job, entry) if entry else self.move(job, "interrupted", error=LOST_BY_COMFY))

    async def _settle(self, prompt_id: str) -> None:
        """After ComfyUI reports the end of a prompt, wait briefly for the history entry it writes next."""
        for _ in range(HISTORY_ATTEMPTS):
            job = self._job(self._active.get(prompt_id))
            if job is None:
                return
            if entry := await self.comfy.history(prompt_id):
                await self._apply_history(job, entry)
                return
            await asyncio.sleep(HISTORY_RETRY_S)

    async def _apply_history(self, job: Job, entry: dict[str, Any]) -> Job:
        status = entry.get("status", {})
        messages = dict(status.get("messages", []))
        times = {"started_at": _from_ms(messages.get("execution_start", {}).get("timestamp")) or job.started_at}
        if "execution_interrupted" in messages:
            finished = _from_ms(messages["execution_interrupted"].get("timestamp"))
            state: JobState = "cancelled" if job.cancel_requested else "interrupted"
            error = None if job.cancel_requested else "Interrupted in ComfyUI."
            return await self.move(job, state, finished_at=finished, error=error, **times)
        if status.get("status_str") == "error":
            failure = messages.get("execution_error", {})
            finished = _from_ms(failure.get("timestamp"))
            return await self.move(job, "failed", finished_at=finished, error=_error_text(failure), **times)
        if status.get("completed"):
            finished = _from_ms(messages.get("execution_success", {}).get("timestamp"))
            assets = await asyncio.to_thread(reference_outputs, self.output_root, entry.get("outputs", {}))
            return await self.move(job, "succeeded", finished_at=finished, assets=assets, **times)
        return job

    async def _on_message(self, message: dict[str, Any]) -> None:
        kind, data = message.get("type"), message.get("data")
        if not isinstance(data, dict) or (job := self._job(self._active.get(data.get("prompt_id")))) is None:
            return
        prompt_id = data["prompt_id"]
        if kind == "execution_start" and job.started_at is None:
            # The queue may have shown it running first; ComfyUI's own start time arrives only here.
            await self.move(job, "running", started_at=_from_ms(data.get("timestamp")))
        elif kind == "executing" and isinstance(data.get("node"), str):
            self._set_progress(job, data["node"], None, None)
        elif kind == "progress" and isinstance(data.get("node"), str):
            self._set_progress(job, data["node"], data.get("value"), data.get("max"))
        elif kind == "execution_cached" and isinstance(data.get("nodes"), list):
            self._set_progress(job, None, None, None, cached=data["nodes"])
        elif kind in {"execution_success", "execution_error", "execution_interrupted"}:
            await self._settle(prompt_id)

    async def observe(self, message: dict[str, Any]) -> None:
        """A message ComfyUI sent to its own page, seen as Studio relays it under `/comfy/`. ComfyUI tells only the
        client that queued a prompt how it progresses, so this is how Studio follows a job queued from that page; how
        such a job ends still comes from ComfyUI's queue and history. The page can hear of its prompt before Studio's
        next look at the queue takes it in, so the first messages of a prompt Studio does not hold yet are kept, a few
        prompts' worth, for when it does."""
        data = message.get("data")
        prompt_id = data.get("prompt_id") if isinstance(data, dict) else None
        if message.get("type") not in RELAYED_EVENTS or not isinstance(prompt_id, str):
            return
        if prompt_id in self._active:
            await self._on_message(message)
            return
        early = self._early.setdefault(prompt_id, [])
        self._early.move_to_end(prompt_id)
        if len(early) < EARLY_MESSAGES:
            early.append(message)
        while len(self._early) > EARLY_PROMPTS:
            self._early.popitem(last=False)

    def _set_progress(self, job: Job, node: str | None, value: Any, maximum: Any, cached: Iterable[Any] = ()) -> None:
        """Note where the job is: ComfyUI runs one node at a time, so the node it starts ends the one before it, and
        it reports the nodes it takes from its cache. `node` None keeps the current node, for a cache report."""
        ran = self._ran.setdefault(job.id, set())
        ran.update(item for item in cached if isinstance(item, str))
        current = self._progress.get(job.id)
        if node is None:
            node, value, maximum = (current.node, current.value, current.max) if current else (None, None, None)
        elif current and current.node not in (None, node):
            ran.add(current.node)
        meta = job.prompt.get(node, {}) if node else {}
        label = meta.get("_meta", {}).get("title") or meta.get("class_type")
        numbers = [number if isinstance(number, int) and not isinstance(number, bool) else None for number in (value, maximum)]
        done = len(ran & job.prompt.keys())
        self._progress[job.id] = Progress(
            node=node, label=label, value=numbers[0], max=numbers[1], done=done, total=len(job.prompt)
        )
        self._publish(job)

    # Store and watchers

    def _job(self, job_id: str | None) -> Job | None:
        return self.store.get(job_id) if job_id else None

    async def move(self, job: Job, state: JobState, **changes: Any) -> Job:
        async with self._lock:
            current = self.store.get(job.id) or job
            if current.finished:
                return current
            moved = self.store.put(current.moved(state, **changes))
        if moved.finished:
            self._active = {prompt: job_id for prompt, job_id in self._active.items() if job_id != moved.id}
            self._progress.pop(moved.id, None)
            self._ran.pop(moved.id, None)
        elif moved.provider == "comfyui" and moved.provider_job_id:
            self._active[moved.provider_job_id] = moved.id
        self._publish(moved)
        return moved

    def report(self, job: Job, progress: Progress) -> None:
        """Where a job Studio itself runs stands now, told to every watcher; never stored."""
        self._progress[job.id] = progress
        self._publish(job)

    async def put(self, job: Job) -> Job:
        self._publish(self.store.put(job))
        return job

    def view(self, job: Job) -> dict[str, Any]:
        progress = self._progress.get(job.id)
        return {**job.summary(), "progress": progress.model_dump(mode="json") if progress else None}

    def approval(self, job: Job) -> dict[str, Any] | None:
        """For a job awaiting approval: its estimate, whether it is fresh, the budget left, and why approving it
        would be refused right now (None: it would be admitted)."""
        if job.state != "awaiting_approval":
            return None
        rules, spend = self.store.budget(), self.spend()
        usd = job.quote.usd if job.quote else None
        refused = budget.refusal(rules, spend, usd) if self.higgsfield.configured else NOT_CONFIGURED
        return {
            "usd": str(usd) if usd is not None else None,
            "estimated_at": job.quote.at.isoformat() if job.quote else None,
            "fresh": bool(job.quote and now() - job.quote.at < QUOTE_TTL),
            "refusal": refused,
            "remaining": {name: str(value) for name, value in budget.remaining(rules, spend).items()},
        }

    def _publish(self, job: Job) -> None:
        event = self.view(job)
        for watcher in self._watchers:
            if watcher.full():
                watcher.get_nowait()
            watcher.put_nowait(event)

    @asynccontextmanager
    async def watch(self) -> AsyncIterator[asyncio.Queue[dict[str, Any]]]:
        """A queue of job views, one per change, from now on."""
        watcher: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=WATCHER_BACKLOG)
        self._watchers.add(watcher)
        try:
            yield watcher
        finally:
            self._watchers.discard(watcher)

    # Commands

    def get(self, job_id: str) -> Job:
        if (job := self.store.get(job_id)) is None:
            raise JobNotFound(f"No job {job_id}")
        return job

    async def submit(
        self, workflow: str | None, values: dict[str, Any] | None = None, prompt: Any = None, shot: str | None = None
    ) -> Job:
        """Run a library workflow (its prompt, or `prompt` edited from it) with form `values`; seeds of -1 are drawn.
        `shot` names the storyboard shot the job is an attempt of."""
        try:
            source = self.library.get(workflow) if workflow else None
        except KeyError:
            raise JobNotFound(f"No workflow {workflow}") from None
        if prompt is None and source is None:
            raise WorkflowError("Give a workflow, an API prompt, or both.")
        requested = apply_values(parse_api(prompt) if prompt is not None else source.api, values or {})
        graph_source = (source.graph, source.api) if source else (None, requested)
        return await self._submit(workflow, requested, *graph_source, shot)

    async def rerun(self, job_id: str) -> Job:
        """The same request again: the submitted prompt, with every seed asked as random drawn anew, as another attempt
        of the same storyboard shot. A paid job comes back as a new job awaiting approval, at a fresh estimate; a
        download installs its catalog entry again."""
        job = self.get(job_id)
        if job.provider == "higgsfield":
            return await self.quote(job.model, job.parameters)
        if job.provider == "download":
            return await self.install(job.model)
        if job.provider == "analysis":
            return await self.analyze(job.prompt["media"], job.prompt["path"], job.prompt["name"])
        if job.provider == "render":
            return await self.render(job.prompt, job.model)
        if job.provider == "production":
            raise JobConflict("Produce it again from its project on the Montage page: finished stages are reused.")
        if job.parameters.get("bridge_key"):
            raise JobConflict("Re-run the montage render to reuse or regenerate this transition.")
        requested = copy.deepcopy(job.prompt)
        for key, value in job.parameters.items():
            node, _, name = key.rpartition("/")
            if value == RANDOM_SEED and key in job.seeds and node in requested:
                requested[node]["inputs"][name] = RANDOM_SEED
        return await self._submit(job.workflow, requested, job.graph, job.prompt, job.shot)

    async def _submit(
        self,
        workflow: str | None,
        requested: dict,
        graph: dict | None,
        graph_base: dict,
        shot: str | None,
        *,
        bridge: dict[str, str] | None = None,
    ) -> Job:
        if (requirements := self.requirements(requested, graph)) and (refused := missing_text(requirements)):
            raise ModelsMissing(refused)
        prompt, seeds = resolve_seeds(requested)
        job = Job(
            workflow=workflow,
            prompt=prompt,
            graph=graph_for(graph, graph_base, prompt),
            parameters={**_parameters(requested), **(bridge or {})},
            seeds=seeds,
            shot=shot,
        )
        self._publish(self.store.put(job))
        try:
            prompt_id = await self.comfy.submit(job.prompt, job.graph)
        except (ComfyRejected, ComfyUnavailable) as error:
            return await self.move(job, "failed", error=str(error))
        job = await self.move(job, "submitted", provider_job_id=prompt_id, submitted_at=now())
        self._ensure_monitor()
        return job

    async def cancel(self, job_id: str) -> Job:
        """Drop a queued job from ComfyUI's queue at once; interrupt a running one, which ends when ComfyUI says so."""
        job = self.get(job_id)
        if job.finished:
            raise JobConflict(f"Job {job_id} already ended: {job.state}")
        if job.provider == "higgsfield":
            return await self._cancel_paid(job)
        if job.provider in ("download", "analysis", "render", "production"):
            return await self._cancel_follower(job)
        if job.provider_job_id is None:
            return await self.move(job, "cancelled")
        try:
            queue = await self.comfy.queue()
            if job.provider_job_id in queue.pending:
                await self.comfy.delete_queued(job.provider_job_id)
                return await self.move(job, "cancelled")
            if job.provider_job_id in queue.running:
                job = await self.move(job, job.state, cancel_requested=True)
                await self.comfy.interrupt(job.provider_job_id)
                return job
            await self._reconcile_one(job.provider_job_id, queue)
        except ComfyUnavailable as error:
            raise ProviderUnavailable(str(error)) from None
        return self.get(job_id)

    async def open_in_comfy(self, job_id: str) -> str:
        """Put the job's editor graph where ComfyUI opens it from a link, and return that link."""
        job = self.get(job_id)
        if job.graph is None:
            raise JobConflict("This job has no editor graph: its workflow has none, or the prompt was changed beyond it.")
        name = f"{job.workflow or 'job'}-{job.id[:8]}"
        try:
            await self.comfy.open_workflow(OPEN_FOLDER, name, job.graph)
        except ComfyUnavailable as error:
            raise ProviderUnavailable(str(error)) from None
        return f"/comfy/?workflows={OPEN_FOLDER}"

    def asset(self, job_id: str, index: int) -> tuple[Path, Asset]:
        """The file of output `index`: 404 unknown, 409 not succeeded, 410 gone; never a path outside the root."""
        job = self.get(job_id)
        if job.state != "succeeded":
            raise JobConflict(f"Job {job_id} has not succeeded: {job.state}")
        if not 0 <= index < len(job.assets):
            raise JobNotFound(f"Job {job_id} has no output {index}")
        asset, root = job.assets[index], self._asset_root(job)
        if root is None:
            raise AssetGone("Studio has no output folder configured")
        path = inside(root, asset.path)
        if path is None:
            raise AssetRefused(f"{asset.path} resolves outside the output folder")
        if not path.is_file():
            raise AssetGone(f"{asset.path} is no longer in the output folder")
        return path, asset

    def _asset_root(self, job: Job) -> Path | None:
        """Where a job's outputs are: an analysis' and a render's in their own folders (a production's are its render's),
        every other job's in ComfyUI's output folder."""
        if job.provider == "analysis":
            return self.analyzer.root if self.analyzer else None
        if job.provider in ("render", "production"):
            return self.renderer.root if self.renderer else None
        return self.output_root

    # Media analysis: one verified original's analysis, run as a job, stage by stage

    async def analyze(self, media: str, path: str, name: str) -> Job:
        """An analysis job for Montage media `media`, the verified original at `path` in the receiver's output
        folder; while one for the same media is unfinished, that one."""
        if self.analyzer is None or self.analysis_sources is None:
            raise ProviderDisabled(NO_ANALYSIS)
        if inside(self.analysis_sources, path) is None:
            raise AssetRefused(f"{name} resolves outside the receiver's output folder")
        for job in self.store.unfinished():
            if job.provider == "analysis" and job.prompt.get("media") == media:
                return job
        request = {"media": media, "path": path, "name": name, "config": self.analyzer.config.model_dump(mode="json")}
        job = Job(provider="analysis", model=name, prompt=request, parameters={"media": media})
        self._publish(self.store.put(job))
        self.follow(job.id, self._analyse)
        return job

    async def _analyse(self, job_id: str) -> None:
        """Run the stages, after the analyses ahead. Studio stopping leaves the job as it is, to resume from its
        finished stages on the next start. A stage that cannot read the source ends it failed with the reason, and so
        does any other error (a Studio defect): an analysis never stays running with nobody following it."""
        async with self._analysis_turn:
            if (job := self._job(job_id)) is None or job.finished:
                return
            try:
                source = inside(self.analysis_sources, job.prompt["path"]) if self.analysis_sources else None
                if source is None or not source.is_file():
                    raise AnalysisError(f"{job.prompt['name']} is no longer where the receiver verified it")
                if job.state == "queued":
                    job = await self.move(job, "submitted", submitted_at=now())
                if job.state == "submitted":
                    job = await self.move(job, "running", started_at=now())

                def report(stage: str, value: int | None, maximum: int | None) -> None:
                    self._progress[job_id] = Progress(node=stage, label=stage.capitalize(), value=value, max=maximum)
                    self._publish(job)

                manifest, path = await self.analyzer.analyze(source, job.prompt["name"], report)
                assets = await self._analysis_assets(manifest, path)
            except (AnalysisError, OSError) as error:
                log.warning("analysis %s of %s failed: %s", job_id, job.prompt.get("name"), error)
                await self.move(job, "failed", error=str(error))
                return
            except Exception as error:  # not cancellation (a BaseException): Studio stopping still leaves it to resume
                log.exception("analysis %s of %s failed unexpectedly", job_id, job.prompt.get("name"))
                await self.move(job, "failed", error=f"Studio could not analyse this file ({type(error).__name__}: {error})")
                return
            log.info("analysis %s of %s: %d scenes", job_id, job.prompt["name"], len(manifest.scenes))
            await self.move(job, "succeeded", assets=assets)

    async def _analysis_assets(self, manifest: Manifest, path: Path) -> list[Asset]:
        """The analysis job's outputs: the source manifest, then the proxy when there is one."""
        folder = self.analyzer.folder(manifest.source.sha256)
        files = [path, *([folder / manifest.proxy] if manifest.proxy else [])]
        assets = [
            await asyncio.to_thread(reference, self.analyzer.root, file.relative_to(self.analyzer.root).as_posix())
            for file in files
        ]
        return [asset for asset in assets if asset is not None]

    def manifest(self, job: Job) -> Manifest | None:
        """The source manifest an analysis job wrote, or None while it has none."""
        if job.provider != "analysis" or job.state != "succeeded" or not job.assets or self.analyzer is None:
            return None
        path = inside(self.analyzer.root, job.assets[0].path)
        if path is None or not path.is_file():
            return None
        return Manifest.model_validate_json(path.read_text())

    # Montage renders: one saved timeline revision made into a published MP4, unit by unit

    async def render(self, request: dict[str, Any], name: str) -> Job:
        """A render job for `request` (the timeline revision, its verified sources and every render parameter, as
        Montage built it); while one for the same request is unfinished, that one."""
        if self.renderer is None or self.analysis_sources is None:
            raise ProviderDisabled(NO_RENDER)
        for job in self.store.unfinished():
            if job.provider == "render" and job.prompt == request:
                return job
        parameters = {name: request[name] for name in ("project", "revision", "profile", "acceleration")}
        job = Job(provider="render", model=name, prompt=request, parameters=parameters)
        self._publish(self.store.put(job))
        self.follow(job.id, self._render)
        return job

    async def _render(self, job_id: str) -> None:
        """Render after the renders ahead. Studio stopping kills FFmpeg and leaves the job as it is, to resume from its
        verified units on the next start; a source gone or an output that fails its checks ends it failed, and so does
        any other error (a Studio defect): a render never stays running with nobody following it."""
        async with self._render_turn:
            if (job := self._job(job_id)) is None or job.finished:
                return
            try:
                if job.state == "queued":
                    job = await self.move(job, "submitted", submitted_at=now())
                if job.state == "submitted":
                    job = await self.move(job, "running", started_at=now())

                def report(label: str, done: int, total: int, value: int | None, maximum: int | None) -> None:
                    self._progress[job_id] = Progress(
                        node="render", label=label, value=value, max=maximum, done=done, total=total
                    )
                    self._publish(job)

                files = await self.renderer.render(job_id, job.prompt, self.analysis_sources, report, self._generate_bridge)
                root = self.renderer.root
                assets = [await asyncio.to_thread(reference, root, file.relative_to(root).as_posix()) for file in files]
            except (RenderError, OSError) as error:
                log.warning("render %s of %s failed: %s", job_id, job.model, error)
                await self.move(job, "failed", error=str(error))
                return
            except Exception as error:  # not cancellation (a BaseException): Studio stopping still leaves it to resume
                log.exception("render %s of %s failed unexpectedly", job_id, job.model)
                await self.move(job, "failed", error=f"Studio could not render this montage ({type(error).__name__}: {error})")
                return
            await self.move(job, "succeeded", assets=[asset for asset in assets if asset is not None])

    async def _generate_bridge(
        self,
        render_id: str,
        request: bridges.GeneratedTransition,
        size: tuple[int, int],
        first: bytes,
        last: bytes,
        same_source: bool,
        record: dict[str, Any],
    ) -> Path | None:
        """Use a genuine local generation job; only a verified child asset may be spliced by the renderer."""
        try:
            return await self._local_bridge(render_id, request, size, first, last, same_source, record)
        except (
            JobError,
            WorkflowError,
            ComfyUnavailable,
            ComfyRejected,
            bridges.BridgeError,
            OSError,
            asyncio.TimeoutError,
        ) as error:
            record.update(status="fallback", reason=str(error) or "the local transition exceeded its time limit")
            return None

    async def _local_bridge(
        self,
        render_id: str,
        request: bridges.GeneratedTransition,
        size: tuple[int, int],
        first: bytes,
        last: bytes,
        same_source: bool,
        record: dict[str, Any],
    ) -> Path | None:
        workflow = bridges.WORKFLOW
        prompt, workflow_hash = bridges.workflow_prompt(request, size)
        if self.output_root is None or self.inventory is None:
            raise bridges.BridgeError("local generation needs the configured ComfyUI output and model folders")
        if refused := missing_text(self.requirements(prompt, None)):
            raise ModelsMissing(refused)
        models = {}
        for _, name in model_references(prompt):
            digest, state = model_state(self.catalog, self.inventory, name)
            if digest is None or state != "verified":
                raise bridges.BridgeError(f"local model {name} has not been verified by the Studio inventory")
            models[name] = digest
        try:
            stats = await self.comfy.system_stats()
        except ValueError:
            raise bridges.BridgeError("ComfyUI returned unreadable runtime information") from None
        system = stats.get("system") if isinstance(stats, dict) else None
        runtime = system.get("comfyui_version") if isinstance(system, dict) else None
        if not isinstance(runtime, str):
            raise bridges.BridgeError("ComfyUI did not identify its runtime")
        material = {
            "version": bridges.VERSION,
            "workflow": workflow,
            "workflow_sha256": workflow_hash,
            "models": models,
            "runtime": runtime,
            "request": request.model_dump(mode="json"),
            "size": list(size),
            "first_sha256": bridges.digest(first),
            "last_sha256": bridges.digest(last),
            "same_source": same_source,
        }
        key = bridges.identity(material)
        record.update(material, key=key)
        folder = self.renderer.root / "bridges" / key
        folder.mkdir(parents=True, exist_ok=True)
        for name, data in (("first.png", first), ("last.png", last)):
            path = folder / name
            if not path.is_file() or path.read_bytes() != data:
                path.write_bytes(data)
        child = self.store.bridge_attempt(key)
        if child is None or (
            child.finished and child.state != "succeeded" and child.parameters.get("bridge_render") != render_id
        ):
            queue = await self.comfy.queue()
            if queue.pending or queue.running:
                raise bridges.BridgeError("local ComfyUI is busy; left the conventional transition in place")
            for node, data in (("first_frame", first), ("last_frame", last)):
                prompt[node]["inputs"]["image"] = await self.comfy.upload_image(data, f"{key}-{node}.png", bridges.FOLDER)
            prompt["save"]["inputs"]["filename_prefix"] = f"{bridges.FOLDER}/{key[:24]}"
            child = await self._submit(
                workflow, prompt, None, prompt, None, bridge={"bridge_key": key, "bridge_render": render_id}
            )
        record.update(job=child.id, prompt_id=child.provider_job_id, seeds=child.seeds)
        try:
            child = await asyncio.wait_for(self._bridge_finished(child.id), timeout=bridges.TIMEOUT_S)
        except asyncio.TimeoutError:
            try:
                await self.cancel(child.id)
            except JobError as error:
                log.warning("transition job %s not cancelled after timeout: %s", child.id, error)
            raise
        if child.state != "succeeded" or len(child.assets) != 1:
            raise bridges.BridgeError(child.error or f"local generation ended {child.state}, with {len(child.assets)} assets")
        video, asset = self.asset(child.id, 0)
        if (
            asset.media_type != "video/mp4"
            or video.parent != self.output_root.resolve() / bridges.FOLDER
            or not video.name.startswith(key[:24] + "_")
            or not asset.sha256
            or not asset.size
            or not 0 < video.stat().st_size <= bridges.MAX_BYTES
            or await asyncio.to_thread(sha256, video) != asset.sha256
        ):
            raise bridges.BridgeError("the generated video is missing, oversized, or changed")
        provenance = folder / "verdict.json"
        verdict = bridges.read_verdict(provenance, asset.sha256)
        reused = verdict is not None
        if verdict is None:
            try:
                await bridges.check_timing(video, size)
                verdict = await bridges.evaluate(video, first, last, same_source)
            except bridges.BridgeError as error:
                verdict = bridges.Verdict(passed=False, reason=str(error))
            partial = provenance.with_suffix(".part")
            partial.write_text(
                json.dumps({"video_sha256": asset.sha256, "verdict": verdict.model_dump(mode="json")}), encoding="utf-8"
            )
            partial.replace(provenance)
        record.update(
            status="accepted" if verdict.passed else "fallback",
            reused=reused,
            video=asset.model_dump(mode="json"),
            reason=verdict.reason,
            checks=verdict.checks,
        )
        return video if verdict.passed else None

    async def _bridge_finished(self, job_id: str) -> Job:
        """The existing monitor settles children. A loopback check also reconciles if its socket was disconnected."""
        while not (child := self.get(job_id)).finished:
            if child.provider_job_id:
                try:
                    entry = await self.comfy.history(child.provider_job_id)
                except UnreadableHistory as error:
                    return await self.move(child, "failed", error=str(error))
                if entry and (updated := await self._apply_history(child, entry)).finished:
                    return updated
            await asyncio.sleep(HISTORY_RETRY_S)
        return child

    # Paid jobs (Higgsfield): estimate, approval inside the budget, then the request followed to its end

    def models(self) -> tuple[HiggsfieldModel, ...]:
        return CURATED

    def _model(self, slug: str | None) -> HiggsfieldModel:
        if (model := next((model for model in CURATED if model.slug == slug), None)) is None:
            raise JobNotFound(f"No curated Higgsfield model {slug}")
        return model

    async def _estimate(self, model: str, arguments: dict[str, Any]) -> Quote:
        if not self.higgsfield.configured:
            raise ProviderDisabled(NOT_CONFIGURED)
        try:
            return Quote(usd=await self.higgsfield.estimate(model, arguments), at=now())
        except HiggsfieldRejected as error:
            raise InvalidRequest(str(error)) from None
        except HiggsfieldUnavailable as error:
            raise ProviderUnavailable(str(error)) from None

    async def quote(self, slug: str | None, values: dict[str, Any]) -> Job:
        """A new paid job awaiting the owner's approval, at Higgsfield's estimate for its exact request."""
        model = self._model(slug)
        try:
            arguments = model.arguments(values)
        except ValueError as error:
            raise InvalidRequest(str(error)) from None
        quote = await self._estimate(model.slug, arguments)
        job = Job(
            provider="higgsfield",
            model=model.slug,
            state="awaiting_approval",
            prompt=arguments,
            parameters=arguments,
            quote=quote,
        )
        self._publish(self.store.put(job))
        return job

    async def requote(self, job_id: str) -> Job:
        """Ask Higgsfield again for the price of a job still awaiting approval."""
        job = self.get(job_id)
        if job.state != "awaiting_approval":
            raise JobConflict(f"Job {job_id} is not awaiting approval: {job.state}")
        return await self.move(job, job.state, quote=await self._estimate(job.model, job.prompt))

    async def approve(self, job_id: str, usd: Decimal) -> Job:
        """The owner's approval to spend `usd`, the estimate they were shown. A stale estimate is asked again first,
        and one that changed is refused so the owner sees the new price. Inside the budget, the estimate is reserved
        and the job queued in one write; only then does the request leave the host."""
        job = self.get(job_id)
        if job.state != "awaiting_approval":
            raise JobConflict(f"Job {job_id} is not awaiting approval: {job.state}")
        if job.quote is None or now() - job.quote.at >= QUOTE_TTL:
            job = await self.requote(job_id)
        if job.quote.usd != usd:
            raise JobConflict(f"The estimate is now ${job.quote.usd}, not ${usd}: approve the new amount.")
        async with self._lock:
            current = self.store.get(job_id)
            if current is None or current.state != "awaiting_approval" or current.quote != job.quote:
                raise JobConflict(f"Job {job_id} changed while it was being approved; look again.")
            if refused := budget.refusal(self.store.budget(), self.spend(), current.quote.usd):
                log.info("refused paid job %s at $%s: %s", job_id, current.quote.usd, refused)
                raise BudgetRefused(refused)
            entry = budget.LedgerEntry(job_id=job_id, model=current.model, usd=current.quote.usd, reserved_at=now())
            job = self.store.reserve(current.moved("queued"), entry)
        log.info("approved paid job %s on %s for $%s", job_id, job.model, entry.usd)
        self._publish(job)
        self.follow(job_id, self._follow_paid)
        return job

    def follow(self, job_id: str, work: Callable[[str], Awaitable[None]]) -> None:
        """Run `work(job_id)` as the job's one follower, until it returns or Studio stops."""
        if job_id not in self._followers:
            task = asyncio.create_task(work(job_id))
            self._followers[job_id] = task
            task.add_done_callback(lambda _: self._followers.pop(job_id, None))

    async def _follow_paid(self, job_id: str) -> None:
        """Send the approved request (once: a repeat carries the job id as its idempotency key), then poll its status
        until it ends: first after `poll_s[0]`, then x1.5 with jitter up to `poll_s[1]`."""
        delay, reported = self.poll_s[0], False
        while (job := self._job(job_id)) is not None and not job.finished:
            try:
                await (self._send(job) if job.provider_job_id is None else self._poll(job))
                reported = False
            except HiggsfieldUnavailable as error:
                if not reported:
                    log.warning("Higgsfield unavailable for job %s (%s); retrying", job_id, error)
                reported = True
            except Exception:  # an answer Studio cannot read must not leave the job unfollowed
                log.exception("following paid job %s failed; retrying", job_id)
            if (job := self._job(job_id)) is None or job.finished:
                return
            await asyncio.sleep(delay + random.uniform(0, delay / 4))
            delay = min(delay * 1.5, self.poll_s[1])

    async def _send(self, job: Job) -> None:
        try:
            request_id = await self.higgsfield.submit(job.model, job.prompt, key=job.id)
        except HiggsfieldRejected as error:
            await self.move(job, "failed", error=str(error))
            return
        log.info("paid job %s accepted by Higgsfield as request %s", job.id, request_id)
        await self.move(job, "submitted", provider_job_id=request_id, submitted_at=now())

    async def _poll(self, job: Job) -> None:
        try:
            status = await self.higgsfield.status(job.provider_job_id)
        except HiggsfieldGone:
            await self.move(job, "interrupted", error=LOST_BY_HIGGSFIELD)
            return
        await self._apply_status(job, status)

    async def _apply_status(self, job: Job, status: Status) -> None:
        if status.status == "in_progress" and job.state != "running":
            await self.move(job, "running", started_at=now())  # Higgsfield reports no times: when Studio saw it
        elif status.status == "completed":
            await self.move(job, "succeeded", assets=await self._download(job, status.outputs))
        elif status.status == "failed":
            await self.move(job, "failed", error=status.error or "Higgsfield reported the generation failed.")
        elif status.status == "nsfw":
            await self.move(job, "failed", error=MODERATED)
        elif status.status == "canceled":
            await self.move(job, "cancelled")

    async def _download(self, job: Job, urls: list[str]) -> list[Asset]:
        """Fetch each output into `<output root>/higgsfield/<job id>/` while Higgsfield still keeps it. An output
        Higgsfield no longer serves is kept without a size, as a missing file; a network failure is retried."""
        relative = f"{HIGGSFIELD_OUTPUTS}/{job.id}"
        directory = inside(self.output_root, relative) if self.output_root else None
        assets = []
        for index, url in enumerate(urls):
            name = f"{index}"
            if directory is not None:
                try:
                    name = (await self.higgsfield.download(url, directory, str(index))).name
                except HiggsfieldRejected as error:
                    log.warning("output %s of paid job %s not downloaded: %s", index, job.id, error)
            assets.append(await asyncio.to_thread(reference, self.output_root, f"{relative}/{name}"))
        return [asset for asset in assets if asset is not None]

    async def _cancel_paid(self, job: Job) -> Job:
        """Before approval, or while Higgsfield still has it queued: cancelled, and nothing is charged. Once
        Higgsfield started it, it runs to its end."""
        if job.state == "awaiting_approval":
            return await self.move(job, "cancelled")
        if job.provider_job_id is None:
            raise JobConflict("This job is being sent to Higgsfield; cancel it once it is queued there.")
        try:
            cancelled = await self.higgsfield.cancel(job.provider_job_id)
        except HiggsfieldGone:
            return await self.move(job, "interrupted", error=LOST_BY_HIGGSFIELD)
        except HiggsfieldUnavailable as error:
            raise ProviderUnavailable(str(error)) from None
        if cancelled:
            return await self.move(job, "cancelled")
        if job.state != "running":
            await self.move(job, "running", started_at=now())
        raise JobConflict("Higgsfield has started this job; it can no longer be cancelled.")

    # Models: the catalog, what the models folder holds, what workflows need, and installs as download jobs

    def requirements(self, api: dict[str, Any], graph: dict[str, Any] | None) -> list[Requirement] | None:
        """The model files `api` loads and whether each is on this host; None when Studio has no models folder."""
        if self.inventory is None:
            return None
        return self.inventory.requirements(api, graph, self.inventory.scan())

    def verify_models(self) -> None:
        """Hash, once and in the background, every catalogued file not verified yet."""
        if self.inventory is not None and (self._verification is None or self._verification.done()):
            self._verification = asyncio.create_task(self._verify(self.inventory))

    async def _verify(self, inventory: Inventory) -> int:
        try:
            return await asyncio.to_thread(inventory.verify)
        except OSError as error:
            log.warning("model verification stopped: %s", error)
            return 0

    def model_library(self) -> dict[str, Any]:
        """The catalog with each entry's state on this host, the workflows that load it and its running install, and
        the model files on disk the catalog does not declare."""
        models = self.inventory.scan() if self.inventory else []
        on_disk = {model.path: model for model in models}
        used_by = self._workflows_by_entry()
        installing = {job.model: job.id for job in self.store.unfinished() if job.provider == "download"}
        entries = [
            {
                **entry.model_dump(mode="json"),
                "files": [
                    {**file.model_dump(mode="json"), **({"state": on_disk[file.path].state} if on_disk else {})}
                    for file in entry.files
                ],
                "size": entry.size,
                "state": Inventory.entry_state(entry, on_disk) if self.inventory else None,
                "workflows": used_by.get(entry.id, []),
                "install_job": installing.get(entry.id),
            }
            for entry in self.catalog.models
        ]
        return {
            "configured": self.inventory is not None,
            "verifying": bool(self.inventory and self.inventory.verifying),
            "entries": entries,
            "unknown": [model.model_dump(mode="json") for model in models if model.state == "unknown"],
        }

    def _workflows_by_entry(self) -> dict[str, list[str]]:
        used_by: dict[str, list[str]] = {}
        for name in self.library.names():
            try:
                workflow = self.library.get(name)
            except (OSError, ValueError):  # a broken file in the library shows on its own page
                continue
            for folder, model in model_references(workflow.api, workflow.graph):
                for entry, file in self.catalog.named(model):
                    if folder in (None, file.folder) and name not in used_by.setdefault(entry.id, []):
                        used_by[entry.id].append(name)
        return used_by

    async def install(self, entry_id: str | None) -> Job:
        """A download job for catalog entry `entry_id`; it waits queued while another download runs."""
        if self.inventory is None:
            raise ProviderDisabled(NO_MODELS_ROOT)
        if (entry := self.catalog.entry(entry_id) if entry_id else None) is None:
            raise JobNotFound(f"No catalog entry {entry_id}")
        if running := next(
            (job for job in self.store.unfinished() if job.provider == "download" and job.model == entry.id), None
        ):
            raise JobConflict(f"{entry.name} is already being installed by job {running.id}")
        if Inventory.entry_state(entry, {model.path: model for model in self.inventory.scan()}) == "verified":
            raise JobConflict(f"{entry.name} is already installed and verified")
        job = Job(provider="download", model=entry.id, prompt={"files": [file.model_dump(mode="json") for file in entry.files]})
        self._publish(self.store.put(job))
        self.follow(job.id, self._install)
        return job

    async def _install(self, job_id: str) -> None:
        """Fetch the entry's files one by one, after the downloads ahead of it. Studio stopping leaves the job as it is,
        to resume on the next start; anything else that stops it ends the job failed, with the reason."""
        async with self._download_turn:
            if (job := self._job(job_id)) is None or job.finished:
                return
            try:
                if (entry := self.catalog.entry(job.model)) is None:
                    raise DownloadRejected(f"{job.model} is no longer in the model catalog")
                todo = await asyncio.to_thread(self._plan, entry)
                if job.state == "queued":
                    job = await self.move(job, "submitted", submitted_at=now())
                if job.state == "submitted":
                    job = await self.move(job, "running", started_at=now())
                await self._fetch_files(job, entry, todo)
            except (DownloadRejected, DownloadUnavailable, OSError) as error:
                log.warning("install %s of %s failed: %s", job_id, job.model, error)
                await self.move(job, "failed", error=str(error))
            else:
                log.info("installed %s (job %s)", entry.id, job_id)
                await self.move(job, "succeeded")

    def _plan(self, entry: CatalogEntry) -> list[ModelFile]:
        """The entry's files still to fetch. Refused when another file already holds one of their names (Studio never
        replaces a model), or when the disk cannot take what is left to download."""
        root, todo = self.inventory.root, []
        for file in entry.files:
            if not (root / file.path).is_file():
                todo.append(file)
            elif (root / file.path).stat().st_size != file.size or self.inventory.digest(file.path) != file.sha256:
                raise DownloadRejected(f"{file.path} exists but is not the catalog's file; Studio never replaces a model")
        fetched = [partial.stat().st_size if (partial := partial_path(root / file.path)).is_file() else 0 for file in todo]
        needed = sum(max(file.size - done, 0) for file, done in zip(todo, fetched, strict=True))
        free = shutil.disk_usage(root).free
        if needed + DISK_RESERVE_BYTES > free:
            raise DownloadRejected(
                f"Not enough disk space for {entry.name}: it needs {_gib(needed)} more and keeps {_gib(DISK_RESERVE_BYTES)}"
                f" free, but only {_gib(free)} is free."
            )
        return todo

    async def _fetch_files(self, job: Job, entry: CatalogEntry, todo: list[ModelFile]) -> None:
        """Each file to its verified place, resuming after a dropped connection; it gives up after
        `DOWNLOAD_ATTEMPTS` failures in a row without a new byte."""
        meter, done = Meter(), entry.size - sum(file.size for file in todo)
        for file in todo:
            failures, headers = 0, credentials(file.url, self._tokens)

            def progress(count: int, file: ModelFile = file, base: int = done) -> None:
                self._download_progress(job, file, base + count, entry.size, meter)

            while True:
                seen = meter.latest
                try:
                    digest = await fetch(self._downloads, file, self.inventory.root / file.path, headers, progress)
                    break
                except DownloadUnavailable as error:
                    failures = 0 if meter.latest > seen else failures + 1
                    if failures >= DOWNLOAD_ATTEMPTS:
                        raise
                    log.warning("install %s: %s; resuming", job.id, error)
                    await asyncio.sleep(min(RETRY_MIN_S * 2**failures, RETRY_MAX_S))
            self.inventory.record(file.path, digest)
            done += file.size

    def _download_progress(self, job: Job, file: ModelFile, value: int, total: int, meter: Meter) -> None:
        if meter.due(value, final=value == total):
            self._progress[job.id] = Progress(node=file.path, label=file.name, value=value, max=total, rate=meter.rate)
            self._publish(job)

    async def _cancel_follower(self, job: Job) -> Job:
        """Stop the download, the analysis or the render at once. What it finished stays (a download's `.part` file, an
        analysis' stage files, a render's verified units), so the next attempt resumes from there."""
        await stop_tasks(self._followers.get(job.id))
        if job.provider == "production":  # its render, if it started one and it still runs
            started = [entry.result["job"] for entry in job.checkpoints if entry.state == "started"]
            for child in filter(None, map(self.store.get, started)):
                if not child.finished:
                    await self.cancel(child.id)
        if job.provider == "render":
            for child in self.store.render_children(job.id):
                try:
                    await self.cancel(child.id)
                except JobError as error:
                    log.warning("render %s: could not stop its ComfyUI job %s: %s", job.id, child.id, error)
        return await self.move(job, "cancelled")

    # Budget

    def spend(self) -> budget.Spend:
        day, month = budget.period_starts(now())
        return budget.Spend(today=self.store.committed_since(day), month=self.store.committed_since(month))

    def budget_view(self, ledger_limit: int = 100) -> dict[str, Any]:
        rules, spend = self.store.budget(), self.spend()
        return {
            "budget": rules.model_dump(mode="json"),
            "spend": spend.model_dump(mode="json"),
            "remaining": {name: str(value) for name, value in budget.remaining(rules, spend).items()},
            "configured": self.higgsfield.configured,
            "ledger": [entry.model_dump(mode="json") for entry in self.store.ledger(limit=ledger_limit)],
        }

    def set_budget(self, rules: budget.Budget) -> dict[str, Any]:
        self.store.save_budget(rules)
        log.info(
            "budget set: paid %s, $%s per job, $%s per day, $%s per month",
            "on" if rules.paid_enabled else "off",
            rules.per_job_usd,
            rules.daily_usd,
            rules.monthly_usd,
        )
        return self.budget_view()


def model_state(catalog: Catalog, inventory: Inventory | None, name: str) -> tuple[str | None, str | None]:
    """The catalogued SHA-256 of model file `name`, and what Studio's inventory found of it on disk."""
    declared = next((file for _, file in catalog.named(name)), None)
    found = next((model for model in inventory.scan() if model.name == name), None) if inventory else None
    return (declared.sha256 if declared else None), (found.state if found else None)


class Meter:
    """A download's latest byte count, and its rate over the last interval of at least `period_s`."""

    def __init__(self, period_s: float = PROGRESS_PERIOD_S) -> None:
        self.latest, self.rate, self.period_s = 0, None, period_s
        self._at: float | None = None
        self._value = 0

    def due(self, value: int, final: bool = False) -> bool:
        """Note `value`; True when a new rate was measured (or on the first value), so progress is worth publishing.
        The `final` value is always measured, over however short an interval it closes."""
        self.latest, moment = value, time.perf_counter()  # monotonic() can stand still for 16 ms on Windows
        if self._at is None:
            self._at, self._value = moment, value
            return True
        elapsed = moment - self._at
        if elapsed < self.period_s and not final:
            return False
        if elapsed > 0:
            self.rate = max(value - self._value, 0) / elapsed
        self._at, self._value = moment, value
        return True
