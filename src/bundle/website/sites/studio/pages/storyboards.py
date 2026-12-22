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

"""Storyboards: the list and editor pages, and their API. Submitting a shot is a job of the job service; a shot's
attempts are read back from the job store, with their state, progress and outputs."""

from typing import Any

from fastapi import Depends, Request
from fastapi.responses import HTMLResponse
from starlette.requests import HTTPConnection

from bundle.core.data import Data, Field
from bundle.studio.storyboards import Shot, Storyboard, StoryboardConflict, StoryboardStore
from bundle.studio.workflows import apply_values
from bundle.website.core.templating import PageModule, base_context

from .jobs import detail, jobs
from .origin import refuse_cross_site
from .workflows import workflow_named

page = PageModule(__file__, "Storyboards", slug="storyboards")
guarded = [Depends(refuse_cross_site)]
NO_WORKFLOW = "Choose a workflow for this shot and save it before submitting it."


class NameRequest(Data):
    name: str


class ShotRequest(Data):
    """A shot as the editor saves it: the whole shot, so what is stored is what the operator sees."""

    title: str = ""
    notes: str = ""
    workflow: str | None = None
    values: dict[str, Any] = Field(default_factory=dict)


class OrderRequest(Data):
    shots: list[str]


def storyboards(connection: HTTPConnection) -> StoryboardStore:
    return connection.app.state.studio_storyboards


def checked(request: Request, body: ShotRequest, shot_id: str | None = None) -> Shot:
    """The shot `body` describes, once its workflow is in the library and its values fit that workflow's inputs."""
    if body.workflow is not None:
        apply_values(workflow_named(request, body.workflow).api, body.values)
    shot = Shot(**body.model_dump())
    return shot if shot_id is None else shot.model_copy(update={"id": shot_id})


def view(request: Request, board: Storyboard) -> dict[str, Any]:
    """The board with each shot's attempts, oldest first, as the job API shows them."""
    service = jobs(request)
    return {
        **board.model_dump(mode="json"),
        "shots": [
            {**shot.model_dump(mode="json"), "attempts": [service.view(job) for job in service.store.attempts(shot.id)]}
            for shot in board.shots
        ],
    }


@page.router.get("/storyboards", response_class=HTMLResponse)
async def storyboards_page(request: Request) -> HTMLResponse:
    context = base_context(request, {"active": "storyboards"})
    return page.templates.TemplateResponse(request, "storyboards.html", context)


@page.router.get("/storyboards/{board_id}", response_class=HTMLResponse)
async def storyboard_page(request: Request, board_id: str) -> HTMLResponse:
    board = storyboards(request).get(board_id)
    context = base_context(request, {"active": "storyboards", "board": board})
    return page.templates.TemplateResponse(request, "storyboard.html", context)


@page.router.get("/api/storyboards", dependencies=guarded)
async def list_storyboards(request: Request):
    return [
        {"id": board.id, "name": board.name, "shots": len(board.shots), "updated_at": board.updated_at.isoformat()}
        for board in storyboards(request).boards()
    ]


@page.router.post("/api/storyboards", status_code=201, dependencies=guarded)
async def create_storyboard(request: Request, body: NameRequest):
    return view(request, storyboards(request).create(body.name))


@page.router.get("/api/storyboards/{board_id}", dependencies=guarded)
async def get_storyboard(request: Request, board_id: str):
    return view(request, storyboards(request).get(board_id))


@page.router.patch("/api/storyboards/{board_id}", dependencies=guarded)
async def rename_storyboard(request: Request, board_id: str, body: NameRequest):
    return view(request, storyboards(request).change(board_id, lambda board: board.renamed(body.name)))


@page.router.post("/api/storyboards/{board_id}/shots", status_code=201, dependencies=guarded)
async def add_shot(request: Request, board_id: str, body: ShotRequest):
    shot = checked(request, body)
    return view(request, storyboards(request).change(board_id, lambda board: board.with_shots([*board.shots, shot])))


@page.router.put("/api/storyboards/{board_id}/shots/{shot_id}", dependencies=guarded)
async def save_shot(request: Request, board_id: str, shot_id: str, body: ShotRequest):
    storyboards(request).get(board_id).shot(shot_id)  # an unknown shot is 404 before its workflow is looked at
    shot = checked(request, body, shot_id)
    return view(request, storyboards(request).change(board_id, lambda board: board.replaced(shot)))


@page.router.delete("/api/storyboards/{board_id}/shots/{shot_id}", dependencies=guarded)
async def remove_shot(request: Request, board_id: str, shot_id: str):
    """Take the shot off the board; the jobs it ran stay on the Jobs page."""
    return view(request, storyboards(request).change(board_id, lambda board: board.without(shot_id)))


@page.router.put("/api/storyboards/{board_id}/order", dependencies=guarded)
async def order_shots(request: Request, board_id: str, body: OrderRequest):
    return view(request, storyboards(request).change(board_id, lambda board: board.reordered(body.shots)))


@page.router.post("/api/storyboards/{board_id}/shots/{shot_id}/jobs", status_code=201, dependencies=guarded)
async def submit_shot(request: Request, board_id: str, shot_id: str):
    """Run the saved shot as a new job, its next attempt; earlier attempts and their outputs stay as they are."""
    shot = storyboards(request).get(board_id).shot(shot_id)
    if shot.workflow is None:
        raise StoryboardConflict(NO_WORKFLOW)
    service = jobs(request)
    return detail(service, (await service.submit(shot.workflow, shot.values, shot=shot.id)).id)
