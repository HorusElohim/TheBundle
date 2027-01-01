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
from bundle.studio.audio import AudioError, AudioService
from bundle.studio.exchange import ExchangeError, ExchangeService
from bundle.studio.montage import MontageError, MontageService
from bundle.studio.service import JobError, JobService
from bundle.studio.storyboards import StoryboardError, StoryboardStore
from bundle.studio.workflows import WorkflowError

from ...core import SiteManifest, initialize_pages
from ...core.security import DEFAULT_SECURITY_HEADERS
from .pages import audio, budget, comfy, dashboard, devices, jobs, models, montage, portalis, storyboards, workflows


async def refusal(request: Request, error: Exception) -> JSONResponse:
    """A refused job, workflow, storyboard, Montage or audio request: the status says why, the detail what to do."""
    return JSONResponse({"detail": str(error)}, status_code=getattr(error, "status", 422))


@asynccontextmanager
async def serve_jobs(app: FastAPI) -> AsyncIterator[None]:
    """Jobs, storyboards, the Portalis exchange, Montage and the audio library live while the server does: opened (jobs
    reconciled, the Portalis receiver reopened) when it starts, closed when it stops."""
    settings = app.state.studio_hub.settings
    async with (
        JobService.from_settings(settings).running() as service,
        ExchangeService.from_settings(settings, service).running() as exchange,
        MontageService.from_settings(settings, exchange, service).running() as montage_service,
    ):
        app.state.studio_jobs = service
        app.state.studio_exchange = exchange
        app.state.studio_montage = montage_service
        app.state.studio_storyboards = StoryboardStore(settings.data_dir / "storyboards.sqlite3")
        app.state.studio_audio = AudioService.from_settings(settings)
        try:
            yield
        finally:
            app.state.studio_audio.close()
            app.state.studio_storyboards.close()


def site_manifest(settings: StudioSettings | None = None) -> SiteManifest:
    """Return the Studio manifest; `settings` defaults to the host's environment."""

    def initialize(app: FastAPI) -> None:
        app.state.studio_hub = StudioHub(settings or StudioSettings.from_env())
        app.add_exception_handler(JobError, refusal)
        app.add_exception_handler(WorkflowError, refusal)
        app.add_exception_handler(StoryboardError, refusal)
        app.add_exception_handler(ExchangeError, refusal)
        app.add_exception_handler(MontageError, refusal)
        app.add_exception_handler(AudioError, refusal)
        pages = [
            dashboard.page,
            portalis.page,
            montage.page,
            storyboards.page,
            workflows.page,
            audio.page,
            devices.page,
            models.page,
            jobs.page,
            budget.page,
            comfy.page,
        ]
        initialize_pages(app, pages)

    return SiteManifest(
        title="TheBundle Studio",
        static_path=Path(__file__).parent / "static",
        initialize_pages=initialize,
        lifespan=serve_jobs,
        route_content_security_policies={
            f"{comfy.PREFIX}/": comfy.CONTENT_SECURITY_POLICY,
            audio.PREFIX: audio.CONTENT_SECURITY_POLICY,
        },
        security_headers={**DEFAULT_SECURITY_HEADERS, "Cache-Control": "no-store"},
    )
