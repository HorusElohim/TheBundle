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

"""Budget: the owner's switch and caps for paid generation, the spend they admit, and the ledger."""

from fastapi import Depends, Request
from fastapi.responses import HTMLResponse

from bundle.studio.budget import Budget
from bundle.website.core.templating import PageModule, base_context

from .jobs import jobs
from .origin import refuse_cross_site

page = PageModule(__file__, "Budget", slug="budget")
guarded = [Depends(refuse_cross_site)]


@page.router.get("/budget", response_class=HTMLResponse)
async def budget_page(request: Request) -> HTMLResponse:
    return page.templates.TemplateResponse(request, "budget.html", base_context(request, {"active": "budget"}))


@page.router.get("/api/budget", dependencies=guarded)
async def get_budget(request: Request):
    """The switch and caps, committed spend today and this month, what is left, and the newest ledger entries."""
    return jobs(request).budget_view()


@page.router.put("/api/budget", dependencies=guarded)
async def set_budget(request: Request, body: Budget):
    return jobs(request).set_budget(body)
