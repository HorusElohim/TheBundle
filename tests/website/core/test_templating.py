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

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

from bundle.website.core import SiteManifest, create_app
from bundle.website.core.pages import initialize_pages
from bundle.website.core.templating import PageModule


def test_page_templates_extend_the_site_layout(tmp_path):
    site_templates = tmp_path / "layouts"
    site_templates.mkdir()
    (site_templates / "layout.html").write_text("<main>{% block content %}{% endblock %}</main>", encoding="utf-8")
    page_dir = tmp_path / "home"
    (page_dir / "templates").mkdir(parents=True)
    (page_dir / "templates" / "home.html").write_text(
        '{% extends "layout.html" %}{% block content %}hello{% endblock %}', encoding="utf-8"
    )
    page = PageModule(page_dir / "page.py", "Home", href="/", template_paths=(site_templates,))

    @page.router.get("/", response_class=HTMLResponse)
    async def home(request: Request):
        return page.templates.TemplateResponse(request, "home.html")

    app = create_app(SiteManifest(static_path=tmp_path, initialize_pages=lambda app: initialize_pages(app, [page])))
    with TestClient(app) as client:
        assert client.get("/").text == "<main>hello</main>"
