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

"""Server-rendered Studio dashboard and typed telemetry API."""

from fastapi import Request
from fastapi.responses import HTMLResponse

from bundle.studio import StudioMonitor, StudioSnapshot
from bundle.studio.monitor import GIB
from bundle.website.core.templating import PageModule, base_context

page = PageModule(__file__, "Studio", href="/")


def get_snapshot() -> StudioSnapshot:
    """Construct the monitor from host configuration, not browser input."""
    return StudioMonitor.from_env().snapshot()


@page.router.get("/", response_class=HTMLResponse)
def dashboard(request: Request) -> HTMLResponse:
    """Render current observations; a manual refresh requests a new snapshot."""
    return page.templates.TemplateResponse(
        request,
        "dashboard.html",
        base_context(request, {"snapshot": get_snapshot(), "gib": GIB}),
    )


@page.router.get("/api/status", response_model=StudioSnapshot)
def status() -> StudioSnapshot:
    """Return telemetry only: this site has no execution or proxy endpoint."""
    return get_snapshot()
