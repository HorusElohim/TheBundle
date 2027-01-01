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

import json
import logging
from contextlib import asynccontextmanager

from fastapi.responses import PlainTextResponse
from fastapi.testclient import TestClient

from bundle.website.core import app as website_app
from bundle.website.core.app import create_app, serve
from bundle.website.core.manifest import SiteManifest
from bundle.website.core.security import DEFAULT_SECURITY_HEADERS, SELF_ONLY_CSP


def test_create_app_uses_manifest_and_mounts_assets(tmp_path):
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "favicon.ico").write_bytes(b"ico")
    (static_dir / "site.webmanifest").write_text('{"name":"test"}', encoding="utf-8")

    components_dir = tmp_path / "components"
    component_subdir = components_dir / "demo"
    component_subdir.mkdir(parents=True)
    (component_subdir / "component.js").write_text("console.log('ok');", encoding="utf-8")
    (component_subdir / "component.py").write_text("print('secret')", encoding="utf-8")

    called = {"initialized": False}

    def initialize_pages(app):
        called["initialized"] = True

        @app.get("/custom", response_class=PlainTextResponse)
        async def custom():
            return "custom-page"

    manifest = SiteManifest(
        title="Custom Test Site",
        static_mount_path="/assets",
        components_mount_path="/widgets-static",
        static_path=static_dir,
        components_path=components_dir,
        initialize_pages=initialize_pages,
    )
    app = create_app(manifest)

    assert app.title == "Custom Test Site"
    assert called["initialized"] is True
    assert app.state.asset_version.isdigit()
    assert app.state.static_mount_path == "/assets"
    assert app.state.components_mount_path == "/widgets-static"

    with TestClient(app) as client:
        assert client.get("/custom").text == "custom-page"
        assert client.get("/favicon.ico").status_code == 200
        webmanifest = client.get("/site.webmanifest")
        assert webmanifest.status_code == 200
        assert webmanifest.json() == {"name": "test"}

        allowed = client.get("/widgets-static/demo/component.js")
        assert allowed.status_code == 200
        assert "console.log" in allowed.text

        blocked = client.get("/widgets-static/demo/component.py")
        assert blocked.status_code == 404

        csp_json = client.post("/csp-report", json={"csp-report": {"blocked-uri": "inline"}})
        assert csp_json.status_code == 204

        csp_raw = client.post(
            "/csp-report",
            content=json.dumps({"sample": "raw"}).encode("utf-8"),
            headers={"content-type": "application/csp-report"},
        )
        assert csp_raw.status_code == 204


def _site(tmp_path, **manifest_fields):
    static_dir = tmp_path / "static"
    static_dir.mkdir()

    def initialize_pages(app):
        @app.get("/{path:path}", response_class=PlainTextResponse)
        async def any_page(path: str):
            return path

    return create_app(SiteManifest(static_path=static_dir, initialize_pages=initialize_pages, **manifest_fields))


def test_site_without_a_policy_allows_only_its_own_origin(tmp_path):
    with TestClient(_site(tmp_path)) as client:
        response = client.get("/home")

    assert response.headers["Content-Security-Policy"] == SELF_ONLY_CSP


def test_site_policy_applies_to_every_route_without_an_override(tmp_path):
    app = _site(
        tmp_path,
        content_security_policy="default-src 'self'; img-src https://cdn.example",
        route_content_security_policies={"/embed": "default-src https://embed.example"},
    )

    with TestClient(app) as client:
        page = client.get("/home")
        embed = client.get("/embed/frame")

    assert page.headers["Content-Security-Policy"] == "default-src 'self'; img-src https://cdn.example"
    assert embed.headers["Content-Security-Policy"] == "default-src https://embed.example"


def test_longest_route_override_wins(tmp_path):
    app = _site(
        tmp_path,
        route_content_security_policies={"/docs": "default-src 'none'", "/docs/live": "default-src 'self'"},
    )

    with TestClient(app) as client:
        response = client.get("/docs/live/page")

    assert response.headers["Content-Security-Policy"] == "default-src 'self'"


def test_serve_runs_the_site_on_the_requested_address(tmp_path, monkeypatch):
    served = {}
    monkeypatch.setattr(
        website_app.uvicorn, "run", lambda app, host, port: served.update(title=app.title, host=host, port=port)
    )

    serve(SiteManifest(title="Served Site", static_path=tmp_path), host="0.0.0.0", port=8100)

    assert served == {"title": "Served Site", "host": "0.0.0.0", "port": 8100}


def test_website_logs_go_through_the_host_logging_configuration():
    app_logger = logging.getLogger(website_app.__name__)

    assert app_logger.handlers == []
    assert app_logger.propagate is True
    assert app_logger.level == logging.NOTSET


def test_site_without_favicon_or_web_manifest_answers_not_found(tmp_path):
    with TestClient(_site(tmp_path)) as client:
        assert client.get("/favicon.ico").status_code == 404
        assert client.get("/site.webmanifest").status_code == 404


def test_csp_report_logs_at_most_the_report_limit(tmp_path, caplog):
    app_logger = logging.getLogger(website_app.__name__)
    app_logger.addHandler(caplog.handler)
    try:
        with TestClient(_site(tmp_path)) as client:
            response = client.post("/csp-report", json={"csp-report": {"blocked-uri": "x" * 200_000}})
    finally:
        app_logger.removeHandler(caplog.handler)

    assert response.status_code == 204
    assert caplog.records
    assert all(len(record.getMessage()) <= len("CSP report: ") + website_app.CSP_REPORT_LOG_LIMIT for record in caplog.records)


def test_site_sends_the_default_security_headers(tmp_path):
    with TestClient(_site(tmp_path)) as client:
        response = client.get("/home")

    for name, value in DEFAULT_SECURITY_HEADERS.items():
        assert response.headers[name] == value
    assert "camera=()" in response.headers["Permissions-Policy"]
    assert response.headers["Cross-Origin-Opener-Policy"] == "same-origin"


def test_site_replaces_the_default_security_headers(tmp_path):
    app = _site(tmp_path, security_headers={"X-Content-Type-Options": "nosniff"})

    with TestClient(app) as client:
        response = client.get("/home")

    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert "Permissions-Policy" not in response.headers


def test_manifest_lifespan_runs_while_the_app_serves(tmp_path):
    events = []

    @asynccontextmanager
    async def lifespan(app):
        events.append("start")
        app.state.resource = "open"
        yield
        events.append("stop")

    with TestClient(create_app(SiteManifest(static_path=tmp_path, lifespan=lifespan))) as client:
        assert (events, client.app.state.resource) == (["start"], "open")
    assert events == ["start", "stop"]
