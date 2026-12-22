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

"""One-click production: a project's collection made into a finished montage by one `production` job.

The job runs Montage's own steps in order (import, analysis, soundtrack, direction, render), each through the same
service call the project page makes, and writes a checkpoint on the job after each: the stage's key (its version and
the configuration it read) and what it made. A restarted Studio resumes the job after its last checkpoint, and a
stage that started a job of its own (the analyses, the render) records it before waiting for it, so a restart follows
that job rather than starting another. A production resumes on the stages it recorded: a Studio upgraded between
two stages does not revisit the ones already done. Nothing leaves this host: the engines are local or conventional.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from bundle.core import logger
from bundle.core.data import Data, Field, model_validator

from . import bridges, director, youtube
from .assets import sha256
from .effects import EffectsConfig
from .jobs import Asset, Checkpoint, Job, Progress, now
from .render import QC_VERSION, Grade, RenderRequest, Transition
from .service import JobError

if TYPE_CHECKING:
    from .montage import MontageService

log = logger.get_logger(__name__)

VERSION = "production-2"
POLL_S = 1.0
STAGES = ("import", "analysis", "soundtrack", "direction", "render")
SETTLED = ("succeeded", "failed", "unsupported", "cancelled", "interrupted")  # an analysis no longer running
ASPECTS: dict[str, tuple[int, int]] = {"9:16": (1080, 1920), "1:1": (1080, 1080), "4:5": (1080, 1350), "16:9": (1920, 1080)}
DURATIONS = (15, 30, 60)
Engine = Literal["local", "conventional"]
ENGINES: dict[str, str] = {
    "local": "Local AI on this host: one generated 25-frame transition at the plain cut where it fits best, a normal "
    "cut when it is refused or unavailable (profiles that dip through black keep their dips); no cost, nothing leaves "
    "Atlas.",
    "conventional": "Deterministic: cuts, grade and effects only, no model; the same inputs give the same file.",
}


class ProductionFailed(Exception):
    """A stage that cannot go on, with why, in words for the owner."""


class CreativeProfile(Data):
    """A creative direction: how the director cuts and the renderer looks, each value explicit."""

    label: str
    summary: str  # how it differs from the others, as the page shows it
    director: director.DirectorConfig
    grade: Grade
    transition: Transition


def _profile(label: str, summary: str, grade: Grade, transition: Transition, **cutting: Any) -> CreativeProfile:
    effects = cutting.pop("effects", {})
    config = director.DirectorConfig(**cutting, effects=EffectsConfig(**effects))
    return CreativeProfile(label=label, summary=summary, director=config, grade=grade, transition=transition)


PROFILES: dict[str, CreativeProfile] = {
    "cinematic": _profile(
        "Cinematic",
        "Long, steady shots (1.5 to 5 s, a cut every 8 beats when calm), a dip through black, deep contrast, muted colour.",
        Grade(contrast=1.12, saturation=0.92, gamma=0.95),
        Transition(kind="dip", frames=6),
        min_shot_s=1.5,
        max_shot_s=5.0,
        calm_beats=8,
        lively_beats=4,
        peak_beats=2,
        effects={"max_pulses": 0, "max_throughs": 0, "push_scale": 1.04},
    ),
    "festival": _profile(
        "Festival",
        "Fast cuts on every beat at the peak (0.6 to 2.5 s), zooms through cuts, pulses and a flash at the drop, vivid colour.",
        Grade(contrast=1.1, saturation=1.25),
        Transition(),
        min_shot_s=0.6,
        max_shot_s=2.5,
        calm_beats=2,
        lively_beats=1,
        peak_beats=1,
        effects={"max_pulses": 12, "max_throughs": 3},
    ),
    "travel": _profile(
        "Travel",
        "Even pace (0.8 to 3.5 s), places held long enough to read, bright natural colour, clean cuts.",
        Grade(brightness=0.02, contrast=1.05, saturation=1.15),
        Transition(),
        max_shot_s=3.5,
        effects={"max_pulses": 4},
    ),
    "emotional": _profile(
        "Emotional",
        "Slow shots (1.2 to 6 s), half-speed at the drop, soft dips, gentle low-contrast colour, no flash or pulses.",
        Grade(contrast=0.95, saturation=0.9, gamma=1.05),
        Transition(kind="dip", frames=10),
        min_shot_s=1.2,
        max_shot_s=6.0,
        calm_beats=8,
        lively_beats=4,
        peak_beats=2,
        effects={"max_pulses": 0, "max_throughs": 0, "slow_beats": 4},
    ),
    "commercial": _profile(
        "Commercial",
        "Punchy and tight (0.6 to 2 s), strong contrast and colour, zooms on the downbeats, clean cuts.",
        Grade(contrast=1.15, saturation=1.15),
        Transition(),
        min_shot_s=0.6,
        max_shot_s=2.0,
        calm_beats=2,
        lively_beats=2,
        peak_beats=1,
        effects={"max_throughs": 2, "max_pulses": 6},
    ),
}


class ProductionRequest(Data):
    """What to make of a project: the creative direction, length, frame, engine and soundtrack. `soundtrack` is a
    sound file of the project, or `auto`: its longest sound file, else its longest video with sound; a
    `soundtrack_link` (a YouTube video) is fetched as a sound file of the project and used instead."""

    project: str
    profile: Literal["cinematic", "festival", "travel", "emotional", "commercial"] = "festival"
    duration_s: int = Field(default=30, ge=5, le=120)
    aspect: Literal["9:16", "1:1", "4:5", "16:9"] = "9:16"
    engine: Engine = "local"
    soundtrack: str = "auto"
    soundtrack_link: str | None = Field(default=None, max_length=300)
    output: Literal["preview", "final"] = "final"
    title: str | None = Field(default=None, max_length=80)

    @model_validator(mode="after")
    def _youtube(self) -> ProductionRequest:
        if self.soundtrack_link:
            try:
                youtube.video_id(self.soundtrack_link)
            except youtube.FetchRefused as error:
                raise ValueError(str(error)) from None
        return self

    @property
    def summary(self) -> str:
        return f"{PROFILES[self.profile].label} · {self.duration_s}s · {self.aspect}"


def stage_key(stage: str, *parts: Any) -> str:
    text = json.dumps([VERSION, stage, *parts], sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


class Productions:
    """The production jobs' one runner, over Montage and the job runtime."""

    def __init__(self, montage: MontageService, poll_s: float | None = None) -> None:
        self.montage, self.poll_s = montage, poll_s or POLL_S

    @property
    def jobs(self):
        return self.montage.jobs

    def resume(self) -> None:
        """Follow every production Studio left unfinished, from its last checkpoint."""
        for job in self.jobs.store.unfinished():
            if job.provider == "production":
                self.jobs.follow(job.id, self.run)

    async def submit(self, request: ProductionRequest) -> Job:
        """A production job for `request`; while one for the same request is unfinished, that one."""
        project = self.montage.project(request.project)
        prompt = request.model_dump(mode="json")
        for job in self.jobs.store.unfinished():
            if job.provider == "production" and job.prompt == prompt:
                return job
        name = f"{project.name or 'Montage'} · {request.summary}"
        job = Job(provider="production", model=name, prompt=prompt, parameters={"project": project.id, **_shown(request)})
        job = await self.jobs.put(job)
        self.jobs.follow(job.id, self.run)
        return job

    async def run(self, job_id: str) -> None:
        """Each stage after the job's last checkpoint, in order; a stage that cannot go on fails the job with why."""
        job = self.jobs.get(job_id)
        if job.finished:
            return
        request = ProductionRequest.model_validate(job.prompt)
        steps: dict[str, Callable[[Job, ProductionRequest], Awaitable[tuple[str, dict[str, Any]]]]] = {
            "import": self._import,
            "analysis": self._analysis,
            "soundtrack": self._soundtrack,
            "direction": self._direction,
            "render": self._render,
        }
        try:
            if job.state == "queued":
                job = await self.jobs.move(job, "submitted", submitted_at=now())
            if job.state == "submitted":
                job = await self.jobs.move(job, "running", started_at=now())
            for index, stage in enumerate(STAGES):
                job = self.jobs.get(job_id)
                if (done := _checkpoint(job, stage)) is not None and done.state == "done":
                    if stage == "render":  # stopped after the export checkpoint, before production success
                        await self._verified_render(self.jobs.get(done.result["job"]))
                    continue
                self._report(job, stage, index, "Starting")
                key, result = await steps[stage](job, request)
                job = await self._checkpoint(job, Checkpoint(stage=stage, key=key, state="done", result=result))
                log.info("production %s: %s done", job_id, stage)
        except ProductionFailed as error:
            log.warning("production %s failed: %s", job_id, error)
            await self.jobs.move(self.jobs.get(job_id), "failed", error=str(error))
            return
        except Exception as error:  # a Montage refusal or a Studio defect: never left running with nobody following
            log.exception("production %s failed", job_id)
            await self.jobs.move(self.jobs.get(job_id), "failed", error=str(error) or type(error).__name__)
            return
        job = self.jobs.get(job_id)
        render = _checkpoint(job, "render").result
        await self.jobs.move(job, "succeeded", assets=self.jobs.get(render["job"]).assets)

    # Stages

    async def _import(self, job: Job, request: ProductionRequest) -> tuple[str, dict[str, Any]]:
        """Every non-empty file of the collection verified in the library and described (Import once, as the page
        asks)."""
        while True:
            project = self.montage.project(request.project)
            view = self.montage.view(project)
            wanted = [item for item in view["media"] if item["bytes"] > 0]
            complete = view["state"] == "complete"
            if complete and all(item["info"] is not None for item in wanted):
                media = {item["id"]: item["bytes"] for item in wanted}
                return stage_key("import", media), {"media": media}
            if self.montage.receiver_starting:
                label = "Waiting for the Portalis receiver"
            elif self.montage.unavailable is not None:
                raise ProductionFailed("The Portalis receiver is unavailable. Check its status in Montage, then try again.")
            elif complete:
                label = "Preparing verified files"
            elif view["state"] == "detached":
                raise ProductionFailed("Studio could not find this collection in the receiver: paste its link again.")
            else:
                if project.import_requested_at is None:
                    self.montage.request_import(project.id)
                done = sum(item["state"] == "verified" for item in wanted)
                label = f"Receiving {done} of {len(wanted)} files"
            self._report(job, "import", 0, label, view["progress"]["fraction"])
            await asyncio.sleep(self.poll_s)

    async def _analysis(self, job: Job, request: ProductionRequest) -> tuple[str, dict[str, Any]]:
        """Every verified picture and sound file analysed; a file already analysed is kept as it is, one whose
        analysis was cancelled or interrupted is analysed again. A file that fails is left out with why, and not
        analysed again by the next production (Analyze or Re-run on the project retries it); one cancelled while
        the production waits is left out too. With no footage at all, the production stops."""
        items = self.montage.view(self.montage.project(request.project))["media"]
        if any(_analysable(item) and _unsettled(item["analysis"]) for item in items):
            await self.montage.analyze(request.project, retry_failed=False)
        while True:
            items = self.montage.view(self.montage.project(request.project))["media"]
            analyses = {item["id"]: item["analysis"] for item in items if item["analysis"] is not None}
            pending = [a for a in analyses.values() if a["state"] not in SETTLED]
            if not pending:
                break
            finished = len(analyses) - len(pending)
            self._report(job, "analysis", 1, f"Analysing {finished + 1} of {len(analyses)} files", finished / len(analyses))
            await asyncio.sleep(self.poll_s)
        names = {item["id"]: item["name"] for item in items}
        jobs = {media_id: analysis.get("job") for media_id, analysis in analyses.items()}
        left_out = [
            {"media": media_id, "name": names[media_id], "reason": analysis.get("error") or analysis["state"]}
            for media_id, analysis in analyses.items()
            if analysis["state"] != "succeeded"
        ]
        footage = [
            item
            for item in items
            if (item["info"] or {}).get("kind") in ("video", "image") and (item["analysis"] or {}).get("state") == "succeeded"
        ]
        if not footage:
            raise ProductionFailed("No picture of this collection could be analysed: " + _reasons(left_out))
        config = self.jobs.analyzer.config.model_dump(mode="json")
        return stage_key("analysis", config, jobs), {"jobs": jobs, "left_out": left_out}

    async def _soundtrack(self, job: Job, request: ProductionRequest) -> tuple[str, dict[str, Any]]:
        """The music: the one asked for, or the project's longest sound file, else its longest video with sound."""
        if request.soundtrack_link:
            self._report(job, "soundtrack", 2, "Fetching the soundtrack from YouTube")
            fetched = await self.montage.fetch_soundtrack(request.project, request.soundtrack_link)
            request = request.model_copy(update={"soundtrack": fetched.id})
            while self.montage.store.medium(fetched.id).info is None:  # described like any other file, for its length
                await asyncio.sleep(self.poll_s)
        items = [
            item for item in self.montage.view(self.montage.project(request.project))["media"] if item["state"] == "verified"
        ]
        if request.soundtrack != "auto":
            chosen = next((item for item in items if item["id"] == request.soundtrack), None)
            if chosen is None:
                raise ProductionFailed(f"No verified file {request.soundtrack} in this project to use as the soundtrack.")
            reason = "fetched from its YouTube link" if request.soundtrack_link else "chosen"
        else:
            chosen, reason = _music(items, request.duration_s)
            if chosen is None:
                raise ProductionFailed("No sound to cut to: share a music file in the collection or choose a soundtrack.")
        result = {"media": chosen["id"], "name": chosen["name"], "reason": reason, "link": request.soundtrack_link}
        return stage_key("soundtrack", request.soundtrack_link, chosen["id"], chosen["bytes"]), result

    async def _direction(self, job: Job, request: ProductionRequest) -> tuple[str, dict[str, Any]]:
        """The plan, directed by the profile's rules; the same inputs find the revision they made before."""
        from .montage import DirectRequest, TimelineRefused

        music = _checkpoint(job, "soundtrack").result["media"]
        width, height = ASPECTS[request.aspect]
        config = PROFILES[request.profile].director
        target = director.Target(width=width, height=height, duration_s=request.duration_s)
        fallback = None
        try:
            saved, _ = await self.montage.direct(
                request.project, DirectRequest(soundtrack=music, target=target, title=request.title, config=config)
            )
        except TimelineRefused as error:
            shorter = self._shorter(request, music)
            if shorter is None:
                raise ProductionFailed(f"The montage cannot be planned: {error}") from None
            fallback = {"stage": "direction", "reason": str(error), "duration_s": shorter}
            target = target.model_copy(update={"duration_s": shorter})
            saved, _ = await self.montage.direct(
                request.project, DirectRequest(soundtrack=music, target=target, title=request.title, config=config)
            )
        timeline = saved.timeline
        actual = timeline.output.duration / timeline.ticks_per_second
        if actual < round(target.duration_s * target.fps) / target.fps:
            reason = f"{fallback['reason']} {director.SHORT_PICTURE}" if fallback else director.SHORT_PICTURE
            fallback = {"stage": "direction", "reason": reason, "duration_s": actual}
        result = {
            "revision": saved.revision,
            "key": timeline.provenance.key,
            "clips": len(timeline.video),
            "fallback": fallback,
        }
        return stage_key("direction", timeline.provenance.key), result

    def _shorter(self, request: ProductionRequest, music: str) -> int | None:
        """The longest whole-second montage the soundtrack's own length allows, for a soundtrack shorter than asked."""
        item = self.montage.store.medium(music)
        length = item.info.duration_s if item and item.info else None
        return int(length) - 1 if length and 5 <= int(length) - 1 < request.duration_s else None

    async def _render(self, job: Job, request: ProductionRequest) -> tuple[str, dict[str, Any]]:
        """The plan rendered: an identical render that already succeeded is the result; otherwise one render job,
        recorded before it is waited for, so a restart follows it instead of starting another."""
        revision = _checkpoint(job, "direction").result["revision"]
        profile = PROFILES[request.profile]
        render = RenderRequest(
            revision=revision,
            profile=request.output,
            grade=profile.grade,
            transition=profile.transition,
            generated=bridges.GeneratedTransition() if request.engine == "local" and profile.transition.kind == "cut" else None,
        )
        child, record = await self._finish_render(job, request.project, render)
        video = child.assets[0]
        bridge = record.get("generated_transition")
        if request.engine == "local" and render.generated is None:  # the profile's dips are its look: kept
            bridge = {
                "status": "not used",
                "reason": f"{profile.label} dips through black at every cut; a generated transition only replaces a plain cut",
            }
        result = {
            "job": child.id,
            "file": video.path,
            "sha256": video.sha256,
            "bytes": video.size,
            "units": record["units"],
            "qc": {"status": record["qc"]["status"], "repaired_sections": len(record["qc"]["repairs"])},
            "generated": {"status": bridge.get("status"), "reason": bridge.get("reason")} if isinstance(bridge, dict) else None,
        }
        return stage_key("render", child.prompt), result

    async def _finish_render(self, job: Job, project_id: str, request: RenderRequest) -> tuple[Job, dict[str, Any]]:
        started = _checkpoint(job, "render")
        child = self.jobs.store.get(started.result["job"]) if started else None
        if child is None or child.state in ("failed", "interrupted", "cancelled"):
            if cached := await self._rendered(project_id, request):
                return cached
            child = await self.montage.render(project_id, request)
            job = await self._checkpoint(
                job,
                Checkpoint(stage="render", key=stage_key("render", child.prompt), state="started", result={"job": child.id}),
            )
        while not (child := self.jobs.get(child.id)).finished:
            progress = self.jobs.view(child)["progress"] or {}
            fraction = progress["done"] / progress["total"] if progress.get("total") else None
            self._report(job, "render", 4, progress.get("label") or "Rendering", fraction)
            await asyncio.sleep(self.poll_s)
        if child.state != "succeeded":
            raise ProductionFailed(f"The render {child.state}: {child.error or 'no reason given'}")
        return child, await self._verified_render(child)

    async def _rendered(self, project_id: str, request: RenderRequest) -> tuple[Job, dict[str, Any]] | None:
        """The newest successful render of this request whose video and provenance still match the committed assets."""
        wanted = request.model_dump(mode="json", exclude={"revision"})
        for job in self.jobs.store.renders(project_id):
            same = job.prompt.get("revision") == request.revision and all(job.prompt.get(k) == v for k, v in wanted.items())
            if same and job.state == "succeeded":
                try:
                    return job, await self._verified_render(job)
                except ProductionFailed as error:
                    log.warning("production cache skipped render %s: %s", job.id, error)
        return None

    async def _verified_render(self, job: Job) -> dict[str, Any]:
        """Resolve persisted assets on the job store's thread; read and hash only files in the worker."""
        try:
            video = self.jobs.asset(job.id, 0)
            provenance = self.jobs.asset(job.id, 1)
        except (JobError, OSError):
            raise ProductionFailed("Render video or provenance is unavailable. Produce again to rebuild the export.") from None
        return await asyncio.to_thread(_verify_export, video, provenance)

    # Records

    async def _checkpoint(self, job: Job, checkpoint: Checkpoint) -> Job:
        kept = [entry for entry in self.jobs.get(job.id).checkpoints if entry.stage != checkpoint.stage]
        return await self.jobs.move(job, job.state, checkpoints=[*kept, checkpoint])

    def _report(self, job: Job, stage: str, index: int, label: str, fraction: float | None = None) -> None:
        value = None if fraction is None else round(fraction * 100)
        progress = Progress(node=stage, label=label, value=value, max=100 if value is not None else None)
        self.jobs.report(job, progress.model_copy(update={"done": index, "total": len(STAGES)}))


def _verify_export(video: tuple[Path, Asset], provenance: tuple[Path, Asset]) -> dict[str, Any]:
    video_path, movie = video
    try:
        if video_path.stat().st_size != movie.size or sha256(video_path) != movie.sha256:
            raise ValueError
    except (OSError, ValueError):
        raise ProductionFailed("Render video failed its checksum. Produce again to rebuild the export.") from None
    record_path, manifest = provenance
    try:
        if record_path.stat().st_size != manifest.size:
            raise ValueError
        data = record_path.read_bytes()
        if hashlib.sha256(data).hexdigest() != manifest.sha256:
            raise ValueError
        record = json.loads(data)
        output = record["output"]
        if output["path"] != video_path.name or output["bytes"] != movie.size or not isinstance(record["units"], dict):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError):
        raise ProductionFailed("The render provenance could not be verified. Produce again to rebuild the export.") from None
    qc = record.get("qc")
    if (
        not isinstance(qc, dict)
        or qc.get("version") != QC_VERSION
        or qc.get("status") != "passed"
        or not isinstance(qc.get("repairs"), list)
        or output.get("sha256") != movie.sha256
    ):
        raise ProductionFailed("This export has no current QC pass for its bytes. Produce again to validate a new export.")
    return record


def _checkpoint(job: Job, stage: str) -> Checkpoint | None:
    return next((entry for entry in job.checkpoints if entry.stage == stage), None)


def _unsettled(analysis: dict[str, Any] | None) -> bool:
    """No analysis yet, or one that was stopped before it finished: what a production analyses."""
    return analysis is None or analysis["state"] in ("cancelled", "interrupted")


def _analysable(item: dict[str, Any]) -> bool:
    """A verified file of the collection with a picture or sound: what Analyze analyses."""
    kind = (item["info"] or {}).get("kind")
    return item["state"] == "verified" and item["origin"] == "portalis" and kind in ("video", "image", "audio")


def _shown(request: ProductionRequest) -> dict[str, Any]:
    return {"profile": request.profile, "summary": request.summary, "engine": request.engine}


def _reasons(left_out: list[dict[str, Any]]) -> str:
    return "; ".join(f"{entry['name']}: {entry['reason']}" for entry in left_out[:5]) or "nothing to analyse"


def _music(items: list[dict[str, Any]], duration_s: int) -> tuple[dict[str, Any] | None, str]:
    """The project's longest sound file, else its longest video with sound, each by its decoded duration."""

    def length(item: dict[str, Any]) -> float:
        return (item.get("info") or {}).get("duration_s") or 0.0

    def sounds(item: dict[str, Any]) -> bool:
        analysis = item.get("analysis") or {}
        return analysis.get("state") == "succeeded" and analysis.get("silent") is False

    audio = [item for item in items if (item.get("info") or {}).get("kind") == "audio"]
    if audio:
        return max(audio, key=length), "the longest sound file of the collection"
    videos = [item for item in items if (item.get("info") or {}).get("kind") == "video" and sounds(item)]
    if videos:
        best = max(videos, key=length)
        note = "" if length(best) >= duration_s else f" (shorter than {duration_s} s)"
        return best, f"no sound file: the sound of the longest video with sound{note}"
    return None, "no sound"
