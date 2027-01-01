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

"""Workflows: the library page, a run page per workflow, and the library API (list, read, upload or save)."""

from typing import Any

from fastapi import Depends, Request
from fastapi.responses import HTMLResponse

from bundle.core.data import Data
from bundle.studio.graph import graph_for
from bundle.studio.service import JobNotFound
from bundle.studio.workflows import Workflow, WorkflowLibrary, parse_api
from bundle.website.core.templating import PageModule, base_context

from .jobs import jobs
from .origin import refuse_cross_site

page = PageModule(__file__, "Workflows", slug="workflows")
guarded = [Depends(refuse_cross_site)]


class SaveRequest(Data):
    """An API prompt to store, with its editor graph; without one, the graph of workflow `based_on` is carried
    along when the prompt still matches it."""

    api: Any
    graph: Any = None
    based_on: str | None = None


def library(request: Request) -> WorkflowLibrary:
    return jobs(request).library


def workflow_named(request: Request, name: str) -> Workflow:
    try:
        return library(request).get(name)
    except KeyError:
        raise JobNotFound(f"No workflow {name}") from None


def read(request: Request, name: str) -> dict[str, Any]:
    """The workflow, whether it keeps an editor graph, and the models it loads (None: no models folder to check)."""
    workflow = workflow_named(request, name)
    requirements = jobs(request).requirements(workflow.api, workflow.graph)
    return {
        **workflow.model_dump(mode="json", exclude={"graph"}),
        "has_graph": workflow.graph is not None,
        "requirements": None if requirements is None else [item.model_dump(mode="json") for item in requirements],
    }


@page.router.get("/workflows", response_class=HTMLResponse)
async def workflows_page(request: Request) -> HTMLResponse:
    return page.templates.TemplateResponse(request, "workflows.html", base_context(request, {"active": "workflows"}))


@page.router.get("/workflows/{name}", response_class=HTMLResponse)
async def workflow_page(request: Request, name: str) -> HTMLResponse:
    read(request, name)
    context = base_context(request, {"active": "workflows", "workflow": name})
    return page.templates.TemplateResponse(request, "workflow.html", context)


@page.router.get("/models/{slug:path}", response_class=HTMLResponse)
async def model_page(request: Request, slug: str) -> HTMLResponse:
    """The run page of one curated paid model."""
    model = next((model for model in jobs(request).models() if model.slug == slug), None)
    if model is None:
        raise JobNotFound(f"No curated Higgsfield model {slug}")
    context = base_context(request, {"active": "workflows", "model": model})
    return page.templates.TemplateResponse(request, "model.html", context)


@page.router.get("/api/models", dependencies=guarded)
async def list_models(request: Request):
    """The curated Higgsfield models with their inputs, and whether Higgsfield is configured on this host."""
    service = jobs(request)
    return {
        "higgsfield": {
            "configured": service.higgsfield.configured,
            "models": [model.model_dump(mode="json") for model in service.models()],
        }
    }


@page.router.get("/api/workflows", dependencies=guarded)
async def list_workflows(request: Request):
    return [summary.model_dump(mode="json") for summary in library(request).summaries()]


@page.router.get("/api/workflows/{name}", dependencies=guarded)
async def get_workflow(request: Request, name: str):
    return read(request, name)


@page.router.put("/api/workflows/{name}", dependencies=guarded)
async def save_workflow(request: Request, name: str, body: SaveRequest):
    """Create or replace a workflow; an editor-only document is refused with the export hint (422)."""
    api, graph = parse_api(body.api), body.graph
    if graph is None and body.based_on:
        source = workflow_named(request, body.based_on)
        graph = graph_for(source.graph, source.api, api)
    library(request).save(name, api, graph)
    return read(request, name)
