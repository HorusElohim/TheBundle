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

"""Jobs: the list and detail pages, the job API for the pages and for scripts, and the live job stream."""

import json
from decimal import Decimal
from typing import Any, get_args

from fastapi import Depends, Query, Request, WebSocket
from fastapi.responses import FileResponse, HTMLResponse
from starlette.requests import HTTPConnection

from bundle.core.data import Data, Field
from bundle.studio.jobs import FINAL_STATES, TRANSITIONS, Provider
from bundle.studio.service import InvalidRequest, JobService
from bundle.website.core.templating import PageModule, base_context

from .origin import refuse_cross_site, same_origin
from .stream import stream

page = PageModule(__file__, "Jobs", slug="jobs")
STATES = {*TRANSITIONS, *FINAL_STATES}
PROVIDERS = set(get_args(Provider))
guarded = [Depends(refuse_cross_site)]


class SubmitRequest(Data):
    """On ComfyUI, run library workflow `workflow`, or the API `prompt` (edited from it, or standalone), with form
    `values`. On Higgsfield, estimate curated `model` with input `values`: the job waits for the owner's approval,
    which this request cannot give. As a download, install catalog entry `model` into ComfyUI's models folder."""

    provider: Provider = "comfyui"
    workflow: str | None = None
    model: str | None = None
    values: dict[str, Any] = Field(default_factory=dict)
    prompt: dict[str, Any] | None = None


class ApproveRequest(Data):
    """The amount the owner was shown and agrees to spend."""

    usd: Decimal


def jobs(connection: HTTPConnection) -> JobService:
    return connection.app.state.studio_jobs


def detail(service: JobService, job_id: str) -> dict[str, Any]:
    """Everything the job detail shows: the summary, the submitted prompt, whether an editor graph is kept, and for
    a paid job its approval (while it awaits one) and its ledger entry."""
    job = service.get(job_id)
    [charge] = service.store.ledger(job_id) or [None]
    return {
        **service.view(job),
        "prompt": job.prompt,
        "has_graph": job.graph is not None,
        "approval": service.approval(job),
        "charge": charge.model_dump(mode="json") if charge else None,
    }


@page.router.get("/jobs", response_class=HTMLResponse)
async def jobs_page(request: Request) -> HTMLResponse:
    context = base_context(request, {"active": "jobs"})
    return page.templates.TemplateResponse(request, "jobs.html", context)


@page.router.get("/jobs/{job_id}", response_class=HTMLResponse)
async def job_page(request: Request, job_id: str) -> HTMLResponse:
    jobs(request).get(job_id)
    context = base_context(request, {"active": "jobs", "job_id": job_id})
    return page.templates.TemplateResponse(request, "job.html", context)


@page.router.get("/api/jobs", dependencies=guarded)
async def list_jobs(
    request: Request,
    state: list[str] = Query(default=[]),
    provider: list[str] = Query(default=[]),
    limit: int = Query(100, ge=1, le=500),
):
    """The newest jobs, of any of the given states and providers."""
    service = jobs(request)
    found = service.store.recent(set(state) & STATES or None, limit, set(provider) & PROVIDERS or None)
    return [service.view(job) for job in found]


@page.router.post("/api/jobs", status_code=201, dependencies=guarded)
async def submit_job(request: Request, body: SubmitRequest):
    service = jobs(request)
    if body.provider == "higgsfield":
        job = await service.quote(body.model, body.values)
    elif body.provider == "download":
        job = await service.install(body.model)
    elif body.provider in ("analysis", "render"):
        raise InvalidRequest("Analyses and renders start from their Montage project.")
    else:
        job = await service.submit(body.workflow, body.values, body.prompt)
    return detail(service, job.id)


@page.router.get("/api/jobs/{job_id}", dependencies=guarded)
async def get_job(request: Request, job_id: str):
    return detail(jobs(request), job_id)


@page.router.post("/api/jobs/{job_id}/cancel", dependencies=guarded)
async def cancel_job(request: Request, job_id: str):
    service = jobs(request)
    return detail(service, (await service.cancel(job_id)).id)


@page.router.post("/api/jobs/{job_id}/estimate", dependencies=guarded)
async def estimate_job(request: Request, job_id: str):
    """Ask Higgsfield again for the price of a job awaiting approval."""
    service = jobs(request)
    return detail(service, (await service.requote(job_id)).id)


@page.router.post("/api/jobs/{job_id}/approve", dependencies=guarded)
async def approve_job(request: Request, job_id: str, body: ApproveRequest):
    """Spend `usd` on this paid job: 403 outside the budget, 409 if the estimate is no longer `usd`."""
    service = jobs(request)
    return detail(service, (await service.approve(job_id, body.usd)).id)


@page.router.post("/api/jobs/{job_id}/rerun", status_code=201, dependencies=guarded)
async def rerun_job(request: Request, job_id: str):
    service = jobs(request)
    return detail(service, (await service.rerun(job_id)).id)


@page.router.post("/api/jobs/{job_id}/open-in-comfy", dependencies=guarded)
async def open_in_comfy(request: Request, job_id: str):
    return {"url": await jobs(request).open_in_comfy(job_id)}


@page.router.get("/api/jobs/{job_id}/assets/{index}", dependencies=guarded)
async def job_asset(request: Request, job_id: str, index: int, download: bool = False) -> FileResponse:
    """An output file where ComfyUI wrote it, with range requests for seeking; `download` asks to save it."""
    path, asset = jobs(request).asset(job_id, index)
    disposition = "attachment" if download else "inline"
    return FileResponse(path, media_type=asset.media_type, filename=path.name, content_disposition_type=disposition)


@page.router.websocket("/ws/jobs")
async def job_events(websocket: WebSocket) -> None:
    """Each change of any job, as the job view the API returns, until the client leaves."""
    if not same_origin(websocket):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    async with jobs(websocket).watch() as watcher:
        await stream(websocket, watcher, json.dumps)
