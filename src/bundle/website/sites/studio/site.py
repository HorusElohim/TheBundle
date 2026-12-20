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

"""Wire the private Studio site into the common website framework."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from bundle.studio import StudioHub, StudioSettings
from bundle.studio.service import JobError, JobService
from bundle.studio.workflows import WorkflowError

from ...core import SiteManifest, initialize_pages
from ...core.security import DEFAULT_SECURITY_HEADERS
from .pages import budget, comfy, dashboard, jobs, models, workflows


async def refusal(request: Request, error: Exception) -> JSONResponse:
    """A refused job or workflow request: the status says why, the detail what to do."""
    return JSONResponse({"detail": str(error)}, status_code=getattr(error, "status", 422))


@asynccontextmanager
async def serve_jobs(app: FastAPI) -> AsyncIterator[None]:
    """Jobs live while the server does: opened (and reconciled) when it starts, closed when it stops."""
    async with JobService.from_settings(app.state.studio_hub.settings).running() as service:
        app.state.studio_jobs = service
        yield


def site_manifest(settings: StudioSettings | None = None) -> SiteManifest:
    """Return the Studio manifest; `settings` defaults to the host's environment."""

    def initialize(app: FastAPI) -> None:
        app.state.studio_hub = StudioHub(settings or StudioSettings.from_env())
        app.add_exception_handler(JobError, refusal)
        app.add_exception_handler(WorkflowError, refusal)
        initialize_pages(app, [dashboard.page, workflows.page, models.page, jobs.page, budget.page, comfy.page])

    return SiteManifest(
        title="TheBundle Studio",
        static_path=Path(__file__).parent / "static",
        initialize_pages=initialize,
        lifespan=serve_jobs,
        route_content_security_policies={f"{comfy.PREFIX}/": comfy.CONTENT_SECURITY_POLICY},
        security_headers={**DEFAULT_SECURITY_HEADERS, "Cache-Control": "no-store"},
    )
