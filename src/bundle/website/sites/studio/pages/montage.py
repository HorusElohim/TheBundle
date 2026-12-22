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

"""Montage: the projects page with its share-link form, each project's media library, their API and live stream.

A share link travels only in a request body: never in a URL, a page, a log line or an answer.
"""

import json

from fastapi import Depends, Request, WebSocket
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import ConfigDict
from starlette.requests import HTTPConnection

from bundle.core.data import Data
from bundle.studio import production
from bundle.studio.moments import Reference
from bundle.studio.montage import DirectRequest, InvalidLink, MontageService
from bundle.studio.render import RenderRequest
from bundle.website.core.templating import PageModule, base_context

from .origin import refuse_cross_site, same_origin
from .stream import stream

page = PageModule(__file__, "Montage", slug="montage")
guarded = [Depends(refuse_cross_site)]


class LinkRequest(Data):
    """A pasted Portalis share link, and the name for a new project (an existing one keeps its name). Unknown fields
    are ignored rather than refused, so no refusal can echo a link sent under another name."""

    model_config = ConfigDict(extra="ignore")

    link: str = ""  # missing: refused like an empty paste, never echoed back
    name: str = ""


class ProduceRequest(production.ProductionRequest):
    """One click: a pasted share link (or a project already open) and what to make of it. Like a link alone, unknown
    fields are ignored and the link is never echoed."""

    model_config = ConfigDict(extra="ignore")

    link: str = ""
    name: str = ""
    project: str = ""


def montage(connection: HTTPConnection) -> MontageService:
    return connection.app.state.studio_montage


@page.router.get("/montage", response_class=HTMLResponse)
async def montage_page(request: Request) -> HTMLResponse:
    return page.templates.TemplateResponse(request, "montage.html", base_context(request, {"active": "montage"}))


@page.router.get("/montage/{project_id}", response_class=HTMLResponse)
async def project_page(request: Request, project_id: str) -> HTMLResponse:
    montage(request).project(project_id)
    context = base_context(request, {"active": "montage", "project_id": project_id})
    return page.templates.TemplateResponse(request, "montage_project.html", context)


@page.router.get("/api/montage", dependencies=guarded)
async def overview(request: Request):
    """Whether the receiver is open (and why not), and every project, newest first."""
    service = montage(request)
    return {**service.status(), "projects": [service.view(project) for project in service.store.projects()]}


@page.router.post("/api/montage/links", dependencies=guarded)
async def open_link(request: Request, body: LinkRequest) -> JSONResponse:
    """Open the project of the collection the link invites to: `201` new, `200` the collection's existing project;
    `422` a text the receiver refuses, `503` without a receiver. Nothing is downloaded until Import."""
    service = montage(request)
    project, created = await service.open_link(body.link, body.name)
    return JSONResponse(service.view(project), status_code=201 if created else 200)


@page.router.get("/api/montage/production", dependencies=guarded)
async def production_options(request: Request):
    """The creative profiles with every value they set, the durations, frames and engines a production offers, and
    what each engine costs: nothing, on this host."""
    return {
        "profiles": {name: profile.model_dump(mode="json") for name, profile in production.PROFILES.items()},
        "durations": production.DURATIONS,
        "aspects": {name: {"width": w, "height": h} for name, (w, h) in production.ASPECTS.items()},
        "engines": production.ENGINES,
        "defaults": production.ProductionRequest(project="").model_dump(mode="json", exclude={"project"}),
        "stages": production.STAGES,
    }


@page.router.post("/api/montage/productions", dependencies=guarded)
async def produce(request: Request, body: ProduceRequest) -> JSONResponse:
    """Open the link's project (or take `project`), import it and make the montage, as one `production` job: `202`
    with the job; the same request while it is unfinished is that job."""
    service = montage(request)
    if body.link.strip():
        project, _ = await service.open_link(body.link, body.name)
    elif body.project:
        project = service.project(body.project)
    else:
        raise InvalidLink("Paste a Portalis share link.")
    fields = body.model_dump(exclude={"link", "name", "project"})
    job = await service.productions.submit(production.ProductionRequest(project=project.id, **fields))
    return JSONResponse(service.jobs.view(job), status_code=202)


@page.router.get("/api/montage/projects/{project_id}/productions", dependencies=guarded)
async def productions(request: Request, project_id: str):
    service = montage(request)
    service.project(project_id)
    return [service.jobs.view(job) for job in service.jobs.store.renders(project_id, "production")]


@page.router.get("/api/montage/projects/{project_id}", dependencies=guarded)
async def get_project(request: Request, project_id: str):
    service = montage(request)
    return service.view(service.project(project_id))


@page.router.post("/api/montage/projects/{project_id}/import", dependencies=guarded)
async def import_project(request: Request, project_id: str):
    """Import every file of the collection; a repeat changes nothing. `409` when the receiver no longer holds it."""
    service = montage(request)
    return service.view(service.request_import(project_id))


@page.router.post("/api/montage/projects/{project_id}/analyze", dependencies=guarded)
async def analyze_project(request: Request, project_id: str):
    """Analyse every verified picture and sound file of the project, as jobs; files already analysed are kept."""
    service = montage(request)
    return service.view(await service.analyze(project_id))


@page.router.get("/api/montage/projects/{project_id}/analysis", dependencies=guarded)
async def project_analysis(request: Request, project_id: str):
    """The project's versioned analysis manifest: its sources by media id, each scene a range of source time."""
    return montage(request).analysis_manifest(project_id)


@page.router.get("/api/montage/projects/{project_id}/moments", dependencies=guarded)
async def project_moments(request: Request, project_id: str):
    """The ranked source-time segments with their score components, cues and rejections; the reference selection;
    and, once the reference has highlights, how the ranked selection and the cue-free baseline compare with it."""
    return await montage(request).moments(project_id)


@page.router.get("/api/montage/projects/{project_id}/reference", dependencies=guarded)
async def get_reference(request: Request, project_id: str):
    """The owner's reference selection and its revision, whether or not the footage is ranked yet."""
    return montage(request).reference(project_id)


@page.router.put("/api/montage/projects/{project_id}/reference", dependencies=guarded)
async def put_reference(request: Request, project_id: str, body: Reference):
    """Replace the owner's reference selection, edited from `revision` (`409` when it has changed since, `422` for a
    range of no verified file of the project)."""
    return montage(request).set_reference(project_id, body)


@page.router.post("/api/montage/projects/{project_id}/timeline", dependencies=guarded)
async def direct(request: Request, project_id: str, body: DirectRequest) -> JSONResponse:
    """Plan the montage: the ranked moments cut to the project's sound file `soundtrack`, for `target` (1080x1920 at
    30 fps for 30 s by default). `201` a new revision, `200` the revision the same inputs made before; `422` with why
    it cannot be planned (no usable segment, a soundtrack shorter than the montage, no sound in it)."""
    saved, created = await montage(request).direct(project_id, body)
    return JSONResponse(saved.model_dump(mode="json"), status_code=201 if created else 200)


@page.router.get("/api/montage/projects/{project_id}/timeline", dependencies=guarded)
async def latest_timeline(request: Request, project_id: str):
    """The project's latest timeline revision (`404` before the first)."""
    return montage(request).timeline(project_id)


@page.router.get("/api/montage/projects/{project_id}/timelines", dependencies=guarded)
async def timeline_revisions(request: Request, project_id: str):
    return montage(request).timeline_revisions(project_id)


@page.router.get("/api/montage/projects/{project_id}/timelines/{revision}", dependencies=guarded)
async def timeline_revision(request: Request, project_id: str, revision: int):
    return montage(request).timeline(project_id, revision)


@page.router.post("/api/montage/projects/{project_id}/renders", dependencies=guarded)
async def render(request: Request, project_id: str, body: RenderRequest) -> JSONResponse:
    """Render timeline revision `revision` as a job: `profile` `preview` (a third of the frame, fast) or `final` (the
    timeline's frame), on the acceleration this host proved (`auto`) or the `cpu`, with a `grade` and a `transition`.
    `202` with the job (an unfinished job of the same request is that job); its assets are the MP4 and `render.json`."""
    job = await montage(request).render(project_id, body)
    return JSONResponse(montage(request).jobs.view(job), status_code=202)


@page.router.get("/api/montage/projects/{project_id}/renders", dependencies=guarded)
async def renders(request: Request, project_id: str):
    return montage(request).renders(project_id)


@page.router.get("/api/montage/media/{media_id}/keyframes/{index}", dependencies=guarded)
async def media_keyframe(request: Request, media_id: str, index: int) -> FileResponse:
    return FileResponse(montage(request).keyframe(media_id, index), media_type="image/jpeg")


@page.router.get("/api/montage/media/{media_id}", dependencies=guarded)
async def media_file(request: Request, media_id: str, download: bool = False) -> FileResponse:
    """A verified original where the receiver put it, with range requests for seeking; `download` asks to save it."""
    path, item = montage(request).media_file(media_id)
    media_type = item.info.media_type if item.info and item.info.media_type else "application/octet-stream"
    disposition = "attachment" if download else "inline"
    return FileResponse(path, media_type=media_type, filename=item.name, content_disposition_type=disposition)


@page.router.get("/api/montage/media/{media_id}/thumbnail", dependencies=guarded)
async def media_thumbnail(request: Request, media_id: str) -> FileResponse:
    return FileResponse(montage(request).thumbnail(media_id), media_type="image/jpeg")


@page.router.websocket("/ws/montage")
async def montage_events(websocket: WebSocket) -> None:
    """Each change of any project, as the project view the API returns, until the client leaves."""
    if not same_origin(websocket):
        await websocket.close(code=1008)
        return
    async with montage(websocket).watch() as watcher:  # watching before the client hears it is accepted
        await websocket.accept()
        await stream(websocket, watcher, json.dumps)
