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

"""Read-only monitor and independent site regression tests."""

import json
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from subprocess import CompletedProcess, TimeoutExpired
from threading import Thread

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from bundle.studio import StudioMonitor, StudioSnapshot
from bundle.studio.monitor import ComfyStats, ControlStats, GPUStats, WorkerStats
from bundle.website import cli as website_cli
from bundle.website.core import app as website_app
from bundle.website.core import create_app
from bundle.website.sites.studio import site_manifest
from bundle.website.sites.studio.pages import dashboard


def test_worker_is_opt_in(monkeypatch):
    monkeypatch.delenv("BUNDLE_STUDIO_WORKER_SSH", raising=False)
    assert StudioMonitor.from_env().worker_stats().status == "not_configured"


@pytest.mark.parametrize("alias", ["-oProxyCommand=bad", "atlas;ls", "atlas example", ""])
def test_ssh_alias_is_validated(alias):
    with pytest.raises(ValueError):
        StudioMonitor(worker_alias=alias)


def test_worker_reads_gpu_without_interactive_auth(monkeypatch):
    def run(args, **kwargs):
        assert args[0] == "ssh"
        assert "BatchMode=yes" in args
        assert "StrictHostKeyChecking=yes" in args
        assert "atlas" in args
        assert "nvidia-smi" in args
        assert kwargs["timeout"] == 5
        return CompletedProcess(args, 0, stdout="NVIDIA GeForce RTX 3090, 24576, 512, 3, 42\n", stderr="")

    monkeypatch.setattr("bundle.studio.monitor.subprocess.run", run)
    result = StudioMonitor(worker_alias="atlas").worker_stats()
    assert result.status == "online"
    assert result.gpus[0].memory_total_mib == 24576
    assert result.gpus[0].temperature_c == 42


def test_worker_timeout_is_not_reported_as_offline_gpu(monkeypatch):
    def run(*args, **kwargs):
        raise TimeoutExpired("ssh", 5)

    monkeypatch.setattr("bundle.studio.monitor.subprocess.run", run)
    assert StudioMonitor(worker_alias="atlas").worker_stats() == WorkerStats(status="unavailable")


def test_comfy_queue_and_model_inventory(monkeypatch):
    routes = {
        "/prompt": {"exec_info": {"queue_remaining": 2}},
        "/models/diffusion_models": ["wan.safetensors"],
        "/models/checkpoints": ["image.safetensors", "wan.safetensors"],
    }
    mon = StudioMonitor()
    monkeypatch.setattr(mon, "_comfy_get", routes.__getitem__)
    assert mon.comfy_stats() == ComfyStats(status="online", queue_remaining=2, models=["image.safetensors", "wan.safetensors"])


def test_comfy_unavailable_and_empty_are_distinct(monkeypatch):
    mon = StudioMonitor()
    monkeypatch.setattr(mon, "_comfy_get", lambda _: {})
    assert mon.comfy_stats() == ComfyStats(status="unavailable")
    monkeypatch.setattr(mon, "_comfy_get", lambda path: {"exec_info": {"queue_remaining": 0}} if path == "/prompt" else [])
    assert mon.comfy_stats() == ComfyStats(status="online", queue_remaining=0, models=[])


def test_comfy_invalid_inventory_does_not_hide_queue(monkeypatch):
    mon = StudioMonitor()
    monkeypatch.setattr(mon, "_comfy_get", lambda path: {"exec_info": {"queue_remaining": 1}} if path == "/prompt" else {})
    assert mon.comfy_stats() == ComfyStats(status="online", queue_remaining=1)


@pytest.fixture
def snapshot():
    return StudioSnapshot(
        observed_at=datetime(2026, 12, 19, 0, 0, tzinfo=timezone.utc),
        control=ControlStats(
            cpu_count=6, ram_total_bytes=8 * 1024**3, ram_available_bytes=4 * 1024**3, disk_total_bytes=500, disk_free_bytes=300
        ),
        worker=WorkerStats(
            status="online",
            gpus=[GPUStats(name="RTX 3090", memory_total_mib=24576, memory_used_mib=1024, utilization_pct=5, temperature_c=40)],
        ),
        comfy=ComfyStats(status="online", queue_remaining=0, models=["wan.safetensors", "<script>alert(1)</script>"]),
    )


def test_studio_site_is_read_only_and_escapes_worker_data(monkeypatch, snapshot):
    monkeypatch.setattr(dashboard, "get_snapshot", lambda: snapshot)
    with TestClient(create_app(site_manifest())) as client:
        page = client.get("/")
        assert page.status_code == 200
        assert "TheBundle Studio" in page.text
        assert "RTX 3090" in page.text
        assert "wan.safetensors" in page.text
        assert "<script>alert(1)</script>" not in page.text
        assert page.headers["Cache-Control"] == "no-store"
        assert "default-src 'self'" in page.headers["Content-Security-Policy"]
        assert client.get("/static/studio.css").status_code == 200
        assert client.get("/site.webmanifest").status_code == 200
        api = client.get("/api/status")
        assert api.json()["comfy"]["queue_remaining"] == 0
        assert client.post("/api/status", json={"command": "run"}).status_code == 405
        assert client.post("/prompt").status_code == 404


def test_unavailable_site_renders_without_invented_metrics(monkeypatch, snapshot):
    snapshot.worker = WorkerStats(status="not_configured")
    snapshot.comfy = ComfyStats(status="unavailable")
    monkeypatch.setattr(dashboard, "get_snapshot", lambda: snapshot)
    with TestClient(create_app(site_manifest())) as client:
        page = client.get("/")
        assert page.status_code == 200
        assert "Not configured" in page.text
        assert "Unavailable" in page.text
        assert "wan.safetensors" not in page.text


def test_cli_studio_is_independent(monkeypatch):
    captured = {}
    monkeypatch.setattr(website_app.uvicorn, "run", lambda app, **kwargs: captured.update(title=app.title, **kwargs))
    result = CliRunner().invoke(website_cli.website, ["site", "start", "studio", "--port", "8100"])
    assert result.exit_code == 0, result.output
    assert captured == {"title": "TheBundle Studio", "host": "127.0.0.1", "port": 8100}


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "8.8.8.8", "public.example"])
def test_cli_rejects_public_studio_bind(host):
    result = CliRunner().invoke(website_cli.website, ["site", "start", "studio", "--host", host])
    assert result.exit_code != 0
    assert "Studio" in result.output


def test_comfy_reads_native_http_routes():
    responses = {
        "/prompt": {"exec_info": {"queue_remaining": 3}},
        "/models/diffusion_models": ["test.safetensors"],
        "/models/checkpoints": [],
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path not in responses:
                self.send_error(404)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(responses[self.path]).encode())

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            monitor = StudioMonitor(comfy_port=server.server_port)
            assert monitor.comfy_stats() == ComfyStats(status="online", queue_remaining=3, models=["test.safetensors"])
        finally:
            server.shutdown()
            worker.join(timeout=2)
