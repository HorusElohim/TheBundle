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

from pathlib import Path

from fastapi import FastAPI

from bundle.studio import StudioHub, StudioSettings

from ...core import SiteManifest, initialize_pages
from ...core.security import DEFAULT_SECURITY_HEADERS
from .pages import comfy, dashboard


def site_manifest(settings: StudioSettings | None = None) -> SiteManifest:
    """Return the Studio manifest; `settings` defaults to the host's environment."""

    def initialize(app: FastAPI) -> None:
        app.state.studio_hub = StudioHub(settings or StudioSettings.from_env())
        initialize_pages(app, [dashboard.page, comfy.page])

    return SiteManifest(
        title="TheBundle Studio",
        static_path=Path(__file__).parent / "static",
        initialize_pages=initialize,
        route_content_security_policies={f"{comfy.PREFIX}/": comfy.CONTENT_SECURITY_POLICY},
        security_headers={**DEFAULT_SECURITY_HEADERS, "Cache-Control": "no-store"},
    )
