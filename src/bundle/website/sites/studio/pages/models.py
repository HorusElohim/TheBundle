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

"""Models: the catalog with each entry's state on this host, and its API. Installing is a job (`POST /api/jobs` with
provider `download`); nothing here deletes a model."""

from fastapi import Depends, Request
from fastapi.responses import HTMLResponse

from bundle.website.core.templating import PageModule, base_context

from .jobs import jobs
from .origin import refuse_cross_site

page = PageModule(__file__, "Models", slug="models")
guarded = [Depends(refuse_cross_site)]


@page.router.get("/models", response_class=HTMLResponse)
async def models_page(request: Request) -> HTMLResponse:
    return page.templates.TemplateResponse(request, "models.html", base_context(request, {"active": "models"}))


@page.router.get("/api/catalog", dependencies=guarded)
async def catalog(request: Request):
    """Every catalog entry with its license, files, state on this host, the workflows that load it and its running
    install job; then the model files on disk the catalog does not declare."""
    return jobs(request).model_library()


@page.router.post("/api/catalog/verify", dependencies=guarded)
async def verify(request: Request):
    """Hash, in the background, the catalogued files on disk not verified yet."""
    service = jobs(request)
    service.verify_models()
    return service.model_library()
