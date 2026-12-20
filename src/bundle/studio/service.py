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

"""Studio's generation jobs: submission, approval, the provider monitors, reconciliation and assets, in one owner.

Every state change is decided here, written to the store, then published. The provider is the authority on what
happened: ComfyUI's WebSocket says when and its history how it ended; Higgsfield's request status says both. Nothing
is resubmitted on Studio's own initiative, and no paid request leaves the host before the owner approved it and its
estimate was reserved inside the budget.
"""

from __future__ import annotations

import asyncio
import copy
import random
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from bundle.core import logger

from . import budget
from .assets import inside, reference, reference_outputs
from .comfy import ComfyProvider, ComfyQueue, ComfyRejected, ComfyUnavailable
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
from .jobs import Asset, Job, JobState, JobStore, Progress, Quote, now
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


def _from_ms(value: Any) -> datetime | None:
    return datetime.fromtimestamp(value / 1000, timezone.utc) if isinstance(value, (int, float)) else None


def _error_text(error: dict[str, Any]) -> str:
    node = " ".join(str(part) for part in (error.get("node_type"), error.get("node_id")) if part)
    message = error.get("exception_message") or "ComfyUI reported an error"
    return f"{node}: {message}".strip(": ") if node else str(message).strip()


class JobService:
    def __init__(
        self,
        store: JobStore,
        library: WorkflowLibrary,
        comfy: ComfyProvider,
        higgsfield: HiggsfieldProvider,
        output_root: Path | None,
        poll_s: tuple[float, float],
    ) -> None:
        self.store, self.library, self.comfy, self.higgsfield = store, library, comfy, higgsfield
        self.output_root, self.poll_s = output_root, poll_s
        self._active: dict[str, str] = {}  # ComfyUI prompt_id -> job id, for the unfinished jobs it holds
        self._followers: dict[str, asyncio.Task[None]] = {}  # job id -> its Higgsfield follower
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
            HiggsfieldProvider(settings.higgsfield_key_id, settings.higgsfield_key_secret, settings.higgsfield_url),
            settings.comfy_output,
            settings.higgsfield_poll_s,
        )

    # Lifecycle

    @asynccontextmanager
    async def running(self) -> AsyncIterator[JobService]:
        """Settle what Studio itself left unfinished, then follow each provider while it holds an unfinished job.

        A paid job still awaiting approval keeps waiting for the owner; an approved one is followed by its request id,
        or, if Studio stopped before Higgsfield answered the submit, by asking again under the same idempotency key,
        which returns the original request instead of starting another."""
        for job in self.store.unfinished():
            if job.provider == "higgsfield":
                if job.state != "awaiting_approval":
                    self._follow(job.id)
            elif job.provider_job_id is None:
                await self._move(job, "interrupted", error=LOST_BY_STUDIO)
            else:
                self._active[job.provider_job_id] = job.id
        self._ensure_monitor()
        try:
            yield self
        finally:
            tasks = [task for task in (self._monitor, *self._followers.values()) if task is not None]
            for task in tasks:
                task.cancel()
            for task in tasks:
                with suppress(asyncio.CancelledError):
                    await task
            await self.comfy.aclose()
            await self.higgsfield.aclose()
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
        elif moved.provider == "comfyui" and moved.provider_job_id:
            self._active[moved.provider_job_id] = moved.id
        self._publish(moved)
        return moved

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
        """The same request again: the submitted prompt, with every seed asked as random drawn anew. A paid job comes
        back as a new job awaiting approval, at a fresh estimate."""
        job = self.get(job_id)
        if job.provider == "higgsfield":
            return await self.quote(job.model, job.parameters)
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
        if job.provider == "higgsfield":
            return await self._cancel_paid(job)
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
        return await self._move(job, job.state, quote=await self._estimate(job.model, job.prompt))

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
        self._follow(job_id)
        return job

    def _follow(self, job_id: str) -> None:
        if job_id not in self._followers:
            task = asyncio.create_task(self._follow_paid(job_id))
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
            await self._move(job, "failed", error=str(error))
            return
        log.info("paid job %s accepted by Higgsfield as request %s", job.id, request_id)
        await self._move(job, "submitted", provider_job_id=request_id, submitted_at=now())

    async def _poll(self, job: Job) -> None:
        try:
            status = await self.higgsfield.status(job.provider_job_id)
        except HiggsfieldGone:
            await self._move(job, "interrupted", error=LOST_BY_HIGGSFIELD)
            return
        await self._apply_status(job, status)

    async def _apply_status(self, job: Job, status: Status) -> None:
        if status.status == "in_progress" and job.state != "running":
            await self._move(job, "running", started_at=now())  # Higgsfield reports no times: when Studio saw it
        elif status.status == "completed":
            await self._move(job, "succeeded", assets=await self._download(job, status.outputs))
        elif status.status == "failed":
            await self._move(job, "failed", error=status.error or "Higgsfield reported the generation failed.")
        elif status.status == "nsfw":
            await self._move(job, "failed", error=MODERATED)
        elif status.status == "canceled":
            await self._move(job, "cancelled")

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
            return await self._move(job, "cancelled")
        if job.provider_job_id is None:
            raise JobConflict("This job is being sent to Higgsfield; cancel it once it is queued there.")
        try:
            cancelled = await self.higgsfield.cancel(job.provider_job_id)
        except HiggsfieldGone:
            return await self._move(job, "interrupted", error=LOST_BY_HIGGSFIELD)
        except HiggsfieldUnavailable as error:
            raise ProviderUnavailable(str(error)) from None
        if cancelled:
            return await self._move(job, "cancelled")
        if job.state != "running":
            await self._move(job, "running", started_at=now())
        raise JobConflict("Higgsfield has started this job; it can no longer be cancelled.")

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
