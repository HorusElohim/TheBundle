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

"""Studio's generation jobs: submission, the ComfyUI monitor, reconciliation and asset lookup, in one owner.

Every state change is decided here, written to the store, then published. ComfyUI is the authority on what happened:
its WebSocket says when, its history says how it ended. Nothing is resubmitted on Studio's own initiative.
"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bundle.core import logger

from .assets import inside, reference_outputs
from .comfy import ComfyProvider, ComfyQueue, ComfyRejected, ComfyUnavailable
from .graph import graph_for
from .hub import StudioSettings
from .jobs import Asset, Job, JobState, JobStore, Progress, now
from .workflows import RANDOM_SEED, WorkflowError, WorkflowLibrary, apply_values, detect_controls, parse_api, resolve_seeds

log = logger.get_logger(__name__)

IDLE_RECONCILE_S = 10.0
RETRY_MIN_S, RETRY_MAX_S = 1.0, 30.0
HISTORY_ATTEMPTS, HISTORY_RETRY_S = 20, 0.5
OPEN_FOLDER = "studio-open"
WATCHER_BACKLOG = 512
LOST_BY_COMFY = "ComfyUI has no record of this job: it restarted before the job finished."
LOST_BY_STUDIO = "Studio stopped before the job reached ComfyUI."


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


def _from_ms(value: Any) -> datetime | None:
    return datetime.fromtimestamp(value / 1000, timezone.utc) if isinstance(value, (int, float)) else None


def _error_text(error: dict[str, Any]) -> str:
    node = " ".join(str(part) for part in (error.get("node_type"), error.get("node_id")) if part)
    message = error.get("exception_message") or "ComfyUI reported an error"
    return f"{node}: {message}".strip(": ") if node else str(message).strip()


class JobService:
    def __init__(self, store: JobStore, library: WorkflowLibrary, comfy: ComfyProvider, output_root: Path | None) -> None:
        self.store, self.library, self.comfy, self.output_root = store, library, comfy, output_root
        self._active: dict[str, str] = {}  # ComfyUI prompt_id -> job id, for the unfinished jobs it holds
        self._progress: dict[str, Progress] = {}
        self._watchers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._monitor: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()

    @classmethod
    def from_settings(cls, settings: StudioSettings) -> JobService:
        return cls(
            JobStore(settings.data_dir / "jobs.sqlite3"),
            WorkflowLibrary(settings.data_dir / "workflows", settings.workflow_seeds),
            ComfyProvider(settings.comfy_port),
            settings.comfy_output,
        )

    # Lifecycle

    @asynccontextmanager
    async def running(self) -> AsyncIterator[JobService]:
        """Settle what Studio itself left unfinished, then watch ComfyUI while any job is unfinished."""
        for job in self.store.unfinished():
            if job.provider_job_id is None:
                await self._move(job, "interrupted", error=LOST_BY_STUDIO)
            else:
                self._active[job.provider_job_id] = job.id
        self._ensure_monitor()
        try:
            yield self
        finally:
            if self._monitor is not None:
                self._monitor.cancel()
                with suppress(asyncio.CancelledError):
                    await self._monitor
            await self.comfy.aclose()
            self.store.close()

    def _ensure_monitor(self) -> None:
        if self._active and (self._monitor is None or self._monitor.done()):
            self._monitor = asyncio.create_task(self._watch_comfy())

    async def _watch_comfy(self) -> None:
        """Follow ComfyUI's WebSocket; on every (re)connect and after each quiet spell, reconcile with its history."""
        retry, reported = RETRY_MIN_S, False
        while True:
            if not self._active:  # checked and cleared without an await in between, so a new job restarts the monitor
                self._monitor = None
                return
            try:
                async with self.comfy.events() as events:
                    retry, reported = RETRY_MIN_S, False
                    await self.reconcile()
                    while self._active:
                        message = await events.receive(IDLE_RECONCILE_S)
                        await (self.reconcile() if message is None else self._on_message(message))
            except ComfyUnavailable as error:
                if not reported:
                    log.warning("ComfyUI unavailable (%s); unfinished jobs wait for it", error)
                reported = True
            except Exception:  # an answer Studio cannot read must not end the monitor for good
                log.exception("ComfyUI job monitor failed; retrying in %ss", retry)
            else:
                continue
            await asyncio.sleep(retry)
            retry = min(retry * 2, RETRY_MAX_S)

    # Reconciliation

    async def reconcile(self) -> None:
        """Bring every unfinished job in line with ComfyUI: its queue first, then its history."""
        if not self._active:
            return
        queue = await self.comfy.queue()
        for prompt_id in list(self._active):
            await self._reconcile_one(prompt_id, queue)

    async def _reconcile_one(self, prompt_id: str, queue: ComfyQueue) -> None:
        job = self._job(self._active.get(prompt_id))
        if job is None or job.finished:
            self._active.pop(prompt_id, None)
        elif prompt_id in queue.running:
            if job.state != "running":
                await self._move(job, "running")
        elif prompt_id not in queue.pending:
            # Off the queue: ComfyUI wrote its history entry in the same step, so a missing one means it was lost.
            entry = await self.comfy.history(prompt_id)
            await (self._apply_history(job, entry) if entry else self._move(job, "interrupted", error=LOST_BY_COMFY))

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

    async def _apply_history(self, job: Job, entry: dict[str, Any]) -> None:
        status = entry.get("status") if isinstance(entry.get("status"), dict) else {}
        messages = {
            item[0]: item[1] if isinstance(item[1], dict) else {}
            for item in status.get("messages", [])
            if isinstance(item, list) and len(item) == 2
        }
        times = {"started_at": _from_ms(messages.get("execution_start", {}).get("timestamp")) or job.started_at}
        if "execution_interrupted" in messages:
            finished = _from_ms(messages["execution_interrupted"].get("timestamp"))
            state: JobState = "cancelled" if job.cancel_requested else "interrupted"
            error = None if job.cancel_requested else "Interrupted in ComfyUI."
            await self._move(job, state, finished_at=finished, error=error, **times)
        elif status.get("status_str") == "error":
            failure = messages.get("execution_error", {})
            finished = _from_ms(failure.get("timestamp"))
            await self._move(job, "failed", finished_at=finished, error=_error_text(failure), **times)
        elif status.get("completed"):
            finished = _from_ms(messages.get("execution_success", {}).get("timestamp"))
            assets = await asyncio.to_thread(reference_outputs, self.output_root, entry.get("outputs") or {})
            await self._move(job, "succeeded", finished_at=finished, assets=assets, **times)

    async def _on_message(self, message: dict[str, Any]) -> None:
        kind, data = message.get("type"), message.get("data")
        if not isinstance(data, dict) or (job := self._job(self._active.get(data.get("prompt_id")))) is None:
            return
        prompt_id = data["prompt_id"]
        if kind == "execution_start" and job.started_at is None:
            # The queue may have shown it running first; ComfyUI's own start time arrives only here.
            await self._move(job, "running", started_at=_from_ms(data.get("timestamp")))
        elif kind == "executing" and isinstance(data.get("node"), str):
            self._set_progress(job, data["node"], None, None)
        elif kind == "progress" and isinstance(data.get("node"), str):
            self._set_progress(job, data["node"], data.get("value"), data.get("max"))
        elif kind in {"execution_success", "execution_error", "execution_interrupted"}:
            await self._settle(prompt_id)

    def _set_progress(self, job: Job, node: str, value: Any, maximum: Any) -> None:
        meta = job.prompt.get(node, {})
        label = meta.get("_meta", {}).get("title") or meta.get("class_type")
        numbers = [number if isinstance(number, int) and not isinstance(number, bool) else None for number in (value, maximum)]
        self._progress[job.id] = Progress(node=node, label=label, value=numbers[0], max=numbers[1])
        self._publish(job)

    # Store and watchers

    def _job(self, job_id: str | None) -> Job | None:
        return self.store.get(job_id) if job_id else None

    async def _move(self, job: Job, state: JobState, **changes: Any) -> Job:
        async with self._lock:
            current = self.store.get(job.id) or job
            if current.finished:
                return current
            moved = self.store.put(current.moved(state, **changes))
        if moved.finished:
            self._active = {prompt: job_id for prompt, job_id in self._active.items() if job_id != moved.id}
            self._progress.pop(moved.id, None)
        elif moved.provider_job_id:
            self._active[moved.provider_job_id] = moved.id
        self._publish(moved)
        return moved

    def view(self, job: Job) -> dict[str, Any]:
        progress = self._progress.get(job.id)
        return {**job.summary(), "progress": progress.model_dump(mode="json") if progress else None}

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

    async def submit(self, workflow: str | None, values: dict[str, Any] | None = None, prompt: Any = None) -> Job:
        """Run a library workflow (its prompt, or `prompt` edited from it) with form `values`; seeds of -1 are drawn."""
        try:
            source = self.library.get(workflow) if workflow else None
        except KeyError:
            raise JobNotFound(f"No workflow {workflow}") from None
        if prompt is None and source is None:
            raise WorkflowError("Give a workflow, an API prompt, or both.")
        requested = apply_values(parse_api(prompt) if prompt is not None else source.api, values or {})
        graph_source = (source.graph, source.api) if source else (None, requested)
        return await self._submit(workflow, requested, *graph_source)

    async def rerun(self, job_id: str) -> Job:
        """The same request again: the submitted prompt, with every seed asked as random drawn anew."""
        job = self.get(job_id)
        requested = copy.deepcopy(job.prompt)
        for key, value in job.parameters.items():
            node, _, name = key.rpartition("/")
            if value == RANDOM_SEED and key in job.seeds and node in requested:
                requested[node]["inputs"][name] = RANDOM_SEED
        return await self._submit(job.workflow, requested, job.graph, job.prompt)

    async def _submit(self, workflow: str | None, requested: dict, graph: dict | None, graph_base: dict) -> Job:
        prompt, seeds = resolve_seeds(requested)
        parameters = {control.key: requested[control.node]["inputs"][control.input] for control in detect_controls(requested)}
        job = Job(
            workflow=workflow,
            prompt=prompt,
            graph=graph_for(graph, graph_base, prompt),
            parameters=parameters,
            seeds=seeds,
        )
        self._publish(self.store.put(job))
        try:
            prompt_id = await self.comfy.submit(job.prompt, job.graph)
        except (ComfyRejected, ComfyUnavailable) as error:
            return await self._move(job, "failed", error=str(error))
        job = await self._move(job, "submitted", provider_job_id=prompt_id, submitted_at=now())
        self._ensure_monitor()
        return job

    async def cancel(self, job_id: str) -> Job:
        """Drop a queued job from ComfyUI's queue at once; interrupt a running one, which ends when ComfyUI says so."""
        job = self.get(job_id)
        if job.finished:
            raise JobConflict(f"Job {job_id} already ended: {job.state}")
        if job.provider_job_id is None:
            return await self._move(job, "cancelled")
        try:
            queue = await self.comfy.queue()
            if job.provider_job_id in queue.pending:
                await self.comfy.delete_queued(job.provider_job_id)
                return await self._move(job, "cancelled")
            if job.provider_job_id in queue.running:
                job = await self._move(job, job.state, cancel_requested=True)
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
        asset = job.assets[index]
        if self.output_root is None:
            raise AssetGone("Studio has no output folder configured")
        path = inside(self.output_root, asset.path)
        if path is None:
            raise AssetRefused(f"{asset.path} resolves outside the output folder")
        if not path.is_file():
            raise AssetGone(f"{asset.path} is no longer in the output folder")
        return path, asset
