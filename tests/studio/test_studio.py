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

"""Studio through its production path: the site's hub, sources and websocket, with a stand-in nvidia-smi."""

import asyncio
import json
import os
import socket
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest
import uvicorn
from click.testing import CliRunner
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from bundle.core import logger, tracer
from bundle.studio import StudioSettings
from bundle.studio.telemetry import GPU_FIELDS, parse_gpu_line
from bundle.website import cli as website_cli
from bundle.website.core import app as website_app
from bundle.website.core import create_app
from bundle.website.sites.studio import site_manifest

GPU_ROW = "0, NVIDIA GeForce RTX 3090, 24576, 9216, 87, 64, 301.25, 350.00"
# nvidia-smi in loop mode: the same rows again every period, until it is stopped.
FAKE_NVIDIA_SMI = f"import sys, time\nwhile True:\n    print({GPU_ROW!r}, flush=True)\n    time.sleep(0.1)\n"
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="the stand-in docker is a POSIX script")


def settings(**overrides) -> StudioSettings:
    values = {
        "node_name": "atlas",
        "gpu_command": (sys.executable, "-c", FAKE_NVIDIA_SMI),
        "comfy_port": 9,  # discard port: nothing answers
        "host_period_s": 0.1,
        "comfy_period_s": 0.1,
    }
    return StudioSettings(**{**values, **overrides})


def client(**overrides) -> TestClient:
    return TestClient(create_app(site_manifest(settings(**overrides))))


def receive_until(socket, predicate, limit: int = 200) -> dict:
    for _ in range(limit):
        snapshot = json.loads(socket.receive_text())
        if predicate(snapshot):
            return snapshot
    raise AssertionError("the expected snapshot never arrived")


def test_gpu_rows_keep_unknown_values_unset():
    gpu = parse_gpu_line("1, NVIDIA A100, 81920, [N/A], 12, [N/A], [Not Supported], 400.00")
    assert gpu is not None
    assert (gpu.index, gpu.memory_total_mib, gpu.memory_used_mib, gpu.temperature_c, gpu.power_w) == (
        1,
        81920,
        None,
        None,
        None,
    )
    assert gpu.power_limit_w == 400.0
    assert parse_gpu_line("index, name, memory.total") is None


def test_default_gpu_command_streams_every_field_from_one_process():
    command = StudioSettings().gpu_command
    assert command[0] == "nvidia-smi"
    assert f"--query-gpu={','.join(GPU_FIELDS)}" in command
    assert any(argument.startswith("--loop-ms=") for argument in command)


def test_websocket_streams_live_gpu_and_host_telemetry():
    with client() as app, app.websocket_connect("/ws/telemetry") as socket:
        snapshot = receive_until(socket, lambda s: s["worker"]["status"] == "online" and s["host"])
    gpu = snapshot["worker"]["gpus"][0]
    assert gpu["name"] == "NVIDIA GeForce RTX 3090"
    assert (gpu["memory_used_mib"], gpu["utilization_pct"], gpu["temperature_c"], gpu["power_w"]) == (9216, 87, 64, 301.25)
    assert snapshot["host"]["name"] == "atlas"
    assert snapshot["comfy"]["status"] in {"connecting", "unavailable"}


def test_last_viewer_leaving_stops_the_sources_and_forgets_their_values():
    with client() as app:
        with app.websocket_connect("/ws/telemetry") as socket:
            receive_until(socket, lambda s: s["worker"]["status"] == "online")
        hub = app.app.state.studio_hub
        assert hub.snapshot.worker.status == "connecting" and hub.snapshot.host is None
        app.portal.call(asyncio.sleep, 0.5)
        assert hub._sources == set()


def test_failing_gpu_command_is_reported_unavailable_without_values():
    failing = (sys.executable, "-c", "import sys; sys.stderr.write('NVIDIA-SMI has failed\\n'); sys.exit(9)")
    with client(gpu_command=failing) as app, app.websocket_connect("/ws/telemetry") as socket:
        snapshot = receive_until(socket, lambda s: s["worker"]["status"] == "unavailable")
    assert snapshot["worker"]["gpus"] == []


def test_a_computer_without_an_nvidia_gpu_is_told_once_and_quietly(caplog, monkeypatch):
    monkeypatch.setattr(tracer, "DEFAULT_LOG_EXC_LEVEL", logger.Level.ERROR)  # as shipped; the tests' own setup hides it
    with client(gpu_command=("no-such-nvidia-smi",)) as app, app.websocket_connect("/ws/telemetry") as socket:
        receive_until(socket, lambda s: s["worker"]["status"] == "unavailable")
        app.portal.call(asyncio.sleep, 2.5)  # past the first retry
    told = [record for record in caplog.records if "no-such-nvidia-smi" in record.getMessage()]
    assert [record.levelname for record in told] == ["WARNING"]


def test_websocket_refuses_other_origins():
    with (
        client() as app,
        pytest.raises(WebSocketDisconnect) as refused,
        app.websocket_connect("/ws/telemetry", headers={"origin": "https://attacker.example"}) as socket,
    ):
        socket.receive_text()
    assert refused.value.code == 1008


def test_status_api_waits_for_every_source_and_reads_comfy():
    class ComfyUI(BaseHTTPRequestHandler):
        routes = {
            "/prompt": {"exec_info": {"queue_remaining": 2}},
            "/models/diffusion_models": ["wan2.2.safetensors"],
            "/models/checkpoints": ["sdxl.safetensors"],
        }

        def do_GET(self):
            body = json.dumps(self.routes[self.path]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), ComfyUI) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            with client(comfy_port=server.server_port) as app:
                status = app.get("/api/status").json()
        finally:
            server.shutdown()
    assert status["worker"]["status"] == "online"
    assert status["comfy"] == {"status": "online", "queue_remaining": 2, "models": ["sdxl.safetensors", "wan2.2.safetensors"]}


def test_dashboard_is_a_shell_fed_by_the_websocket():
    with client() as app:
        page = app.get("/")
    assert page.status_code == 200
    assert "studio.js" in page.text and "gpu-template" in page.text and 'href="/comfy/"' in page.text
    assert "'unsafe-inline'" not in page.headers["content-security-policy"]


def docker_on_path(directory: Path, monkeypatch, script: str) -> None:
    (directory / "docker").write_text(f"#!/bin/sh\n{script}\n")
    (directory / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ['PATH']}")


@posix_only
def test_pods_stream_their_lifecycle_through_bundle_pods(tmp_path, monkeypatch):
    row = {"Name": "thebundle.ai.comfyui", "Service": "comfyui", "State": "running", "Health": "starting"}
    docker_on_path(tmp_path, monkeypatch, f"echo '{json.dumps(row)}'")
    with client(pods=("ai/comfyui",), pods_period_s=0.1) as app, app.websocket_connect("/ws/telemetry") as socket:
        snapshot = receive_until(socket, lambda s: s["pods"]["status"] == "online")
    [pod] = snapshot["pods"]["pods"]
    assert (pod["pod"], pod["status"], pod["containers"][0]["health"]) == ("ai/comfyui", "starting", "starting")


@posix_only
def test_pods_are_unavailable_while_docker_does_not_answer(tmp_path, monkeypatch):
    docker_on_path(tmp_path, monkeypatch, "echo 'Cannot connect to the Docker daemon' >&2; exit 1")
    with client(pods=("ai/comfyui",)) as app:
        status = app.get("/api/status").json()
    assert status["pods"] == {"status": "unavailable", "pods": []}


def test_pods_are_absent_from_the_snapshot_unless_configured():
    with client() as app:
        assert app.get("/api/status").json()["pods"] is None


def test_cli_starts_studio_on_loopback_by_default(monkeypatch):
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


async def echo_request(request: Request) -> JSONResponse:
    """Stand-in ComfyUI route: report exactly what reached it."""
    return JSONResponse(
        {
            "method": request.method,
            "path": request.scope["raw_path"].decode(),
            "query": request.scope["query_string"].decode(),
            "body": (await request.body()).decode(),
            "headers": dict(request.headers),
        }
    )


async def redirect_home(request: Request) -> Response:
    return Response(status_code=302, headers={"Location": "/?from=login"})


async def echo_socket(websocket: WebSocket) -> None:
    await websocket.accept()
    await websocket.send_text(json.dumps({"type": "status", "sid": websocket.query_params["clientId"]}))
    await websocket.send_bytes(await websocket.receive_bytes())
    await websocket.close()


@pytest.fixture
def comfy_port():
    """A real HTTP and WebSocket server on a loopback port, as the ComfyUI pod publishes it."""
    routes = [
        Route("/login", redirect_home),
        WebSocketRoute("/ws", echo_socket),
        Route("/{path:path}", echo_request, methods=["GET", "POST"]),
    ]
    server = uvicorn.Server(uvicorn.Config(Starlette(routes=routes), log_level="warning"))
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    while not server.started:
        thread.join(0.01)
    yield listener.getsockname()[1]
    server.should_exit = True
    thread.join(5)


def test_comfy_is_forwarded_under_studio_as_a_loopback_client(comfy_port):
    with client(comfy_port=comfy_port) as app:
        answer = app.post(
            "/comfy/api/prompt?name=a%2Fb",
            content=b'{"prompt": {}}',
            headers={"origin": "http://testserver", "cookie": "session=secret", "content-type": "application/json"},
        )
    assert answer.status_code == 200
    seen = answer.json()
    assert (seen["method"], seen["path"], seen["query"], seen["body"]) == (
        "POST",
        "/api/prompt",
        "name=a%2Fb",
        '{"prompt": {}}',
    )
    assert seen["headers"]["host"] == f"127.0.0.1:{comfy_port}"
    assert not {"origin", "cookie", "referer"} & seen["headers"].keys()
    assert "'unsafe-eval'" in answer.headers["content-security-policy"]


def test_comfy_redirects_stay_under_the_prefix(comfy_port):
    with client(comfy_port=comfy_port) as app:
        root = app.get("/comfy", follow_redirects=False)
        login = app.get("/comfy/login", follow_redirects=False)
    assert (root.status_code, root.headers["location"]) == (308, "/comfy/")
    assert (login.status_code, login.headers["location"]) == (302, "/comfy/?from=login")


@pytest.mark.parametrize("headers", [{"origin": "https://attacker.example"}, {"sec-fetch-site": "cross-site"}])
def test_comfy_refuses_requests_from_other_sites(comfy_port, headers):
    with client(comfy_port=comfy_port) as app:
        assert app.post("/comfy/api/prompt", content=b"{}", headers=headers).status_code == 403


def test_comfy_unreachable_is_a_bad_gateway():
    with client() as app:
        assert app.get("/comfy/").status_code == 502


def test_comfy_websocket_relays_both_ways(comfy_port):
    with client(comfy_port=comfy_port) as app, app.websocket_connect("/comfy/ws?clientId=studio-1") as socket:
        status = json.loads(socket.receive_text())
        socket.send_bytes(b"\x00preview")
        echoed = socket.receive_bytes()
    assert status == {"type": "status", "sid": "studio-1"}
    assert echoed == b"\x00preview"


def test_comfy_websocket_refuses_other_origins(comfy_port):
    with (
        client(comfy_port=comfy_port) as app,
        pytest.raises(WebSocketDisconnect) as refused,
        app.websocket_connect("/comfy/ws?clientId=x", headers={"origin": "https://attacker.example"}) as socket,
    ):
        socket.receive_text()
    assert refused.value.code == 1008
