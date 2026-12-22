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

"""Pod lifecycle states and the ComfyUI pod's configuration."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from bundle.pods import PodManager
from bundle.pods.manager import ContainerState, parse_compose_ps, pod_status

COMFYUI = Path(__file__).resolve().parents[2] / "src/bundle/pods/pods/ai/comfyui"
HEALTHY_ROW = {
    "Name": "thebundle.ai.comfyui",
    "Service": "comfyui",
    "State": "running",
    "Health": "healthy",
    "ExitCode": 0,
    "Status": "Up 3 minutes (healthy)",
    "Publishers": [
        {"URL": "127.0.0.1", "TargetPort": 8188, "PublishedPort": 8188, "Protocol": "tcp"},
        {"URL": "", "TargetPort": 9000, "PublishedPort": 0, "Protocol": "tcp"},
    ],
}
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="the stand-in docker is a POSIX script")
needs_docker = pytest.mark.skipif(shutil.which("docker") is None, reason="docker CLI not installed")


def container(state: str, health: str = "", exit_code: int = 0) -> ContainerState:
    return ContainerState(name="c", state=state, health=health, exit_code=exit_code)


def test_compose_ps_reads_line_and_array_formats():
    for output in (json.dumps(HEALTHY_ROW), json.dumps([HEALTHY_ROW])):
        [parsed] = parse_compose_ps(output)
        assert (parsed.name, parsed.state, parsed.health) == ("thebundle.ai.comfyui", "running", "healthy")
        assert parsed.ports == ["127.0.0.1:8188->8188/tcp"]
    assert parse_compose_ps("") == []


@pytest.mark.parametrize(
    ("containers", "expected"),
    [
        ([], "absent"),
        ([container("created")], "stopped"),
        ([container("exited")], "stopped"),
        ([container("exited", exit_code=137)], "failing"),
        ([container("restarting")], "failing"),
        ([container("running", "healthy"), container("dead")], "failing"),
        ([container("running", "starting")], "starting"),
        ([container("running", "unhealthy")], "unhealthy"),
        ([container("running", "healthy"), container("running")], "healthy"),
        ([container("running")], "running"),
    ],
)
def test_pod_status_prefers_failures_then_health(containers, expected):
    assert pod_status(containers) == expected


def fake_docker(directory: Path, rows: list[dict]) -> Path:
    """A `docker` that records its arguments and prints `rows` as `compose ps --format json` does."""
    calls = directory / "calls"
    script = directory / "docker"
    script.write_text(f"#!/bin/sh\necho \"$@\" >> {calls}\ncat <<'EOF'\n{chr(10).join(json.dumps(row) for row in rows)}\nEOF\n")
    script.chmod(0o755)
    return calls


@posix_only
@pytest.mark.asyncio
async def test_state_reads_every_container_of_the_pod(tmp_path, monkeypatch):
    calls = fake_docker(tmp_path, [HEALTHY_ROW])
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    manager = PodManager.create()
    state = await manager.state(manager.get("ai/comfyui"))
    assert state.pod == "ai/comfyui" and state.status == "healthy"
    assert state.containers[0].ports == ["127.0.0.1:8188->8188/tcp"]
    assert calls.read_text().strip().endswith("ps --all --format json comfyui")


@needs_docker
def test_comfyui_defaults_are_private_pinned_and_opt_in():
    rendered = subprocess.run(
        ["docker", "compose", "config", "--format", "json"], cwd=COMFYUI, capture_output=True, text=True, check=True
    )
    service = json.loads(rendered.stdout)["services"]["comfyui"]
    assert [(port["host_ip"], port["target"]) for port in service["ports"]] == [("127.0.0.1", 8188)]
    assert service["image"] == f"thebundle/ai/comfyui:{service['build']['args']['COMFYUI_VERSION']}"
    assert service["build"]["args"]["COMFYUI_VERSION"].startswith("v")
    assert service["environment"]["INSTALL_CUSTOM_NODES"] == "0"
    assert service["environment"]["CORS_HEADER"] == ""
    [data] = service["volumes"]
    # Some Compose releases omit create_host_path when false, the long-syntax default.
    assert data["target"] == "/opt/content" and data.get("bind", {}).get("create_host_path", False) is False


def test_comfyui_image_pins_its_inputs_and_checks_health():
    dockerfile = (COMFYUI / "Dockerfile").read_text()
    for pin in ("ARG PYTHON_IMAGE=python:3.12.", "ARG COMFYUI_VERSION=v", "ARG TORCH_VERSION=", "ARG TORCHVISION_VERSION="):
        assert pin in dockerfile
    assert "HEALTHCHECK" in dockerfile and "USER comfy" in dockerfile
