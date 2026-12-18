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

"""Read-only Studio telemetry, independent of the web interface."""

from __future__ import annotations

import csv
import http.client
import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from bundle.core.data import Data, Field

Status = Literal["online", "unavailable", "not_configured"]
GIB = 1024**3
MAX_RESPONSE_BYTES = 1024**2
_SSH_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")


class GPUStats(Data):
    """Values reported by NVIDIA SMI, with unavailable values left unset."""

    name: str
    memory_total_mib: int | None = None
    memory_used_mib: int | None = None
    utilization_pct: int | None = None
    temperature_c: int | None = None


class ControlStats(Data):
    """Resources of the host running Studio."""

    cpu_count: int | None = None
    ram_total_bytes: int | None = None
    ram_available_bytes: int | None = None
    disk_total_bytes: int
    disk_free_bytes: int


class WorkerStats(Data):
    """GPU worker telemetry over an existing authenticated SSH connection."""

    status: Status
    gpus: list[GPUStats] = Field(default_factory=list)


class ComfyStats(Data):
    """Only queue counts and model identifiers, never workflow payloads."""

    status: Status
    queue_remaining: int | None = None
    models: list[str] | None = None


class StudioSnapshot(Data):
    """A fresh, typed observation of the local production infrastructure."""

    observed_at: datetime
    control: ControlStats
    worker: WorkerStats
    comfy: ComfyStats


def _optional_int(value: str) -> int | None:
    try:
        return int(value)
    except ValueError:
        return None


def _control_stats() -> ControlStats:
    memory: dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            name, _, value = line.partition(":")
            if name in {"MemTotal", "MemAvailable"}:
                memory[name] = int(value.split()[0]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    disk = shutil.disk_usage(Path.home())
    return ControlStats(
        cpu_count=os.cpu_count(),
        ram_total_bytes=memory.get("MemTotal"),
        ram_available_bytes=memory.get("MemAvailable"),
        disk_total_bytes=disk.total,
        disk_free_bytes=disk.free,
    )


def _gpu_stats(output: str) -> list[GPUStats]:
    gpus = []
    for row in csv.reader(output.splitlines(), skipinitialspace=True):
        if len(row) != 5:
            continue
        name, total, used, utilization, temperature = row
        gpus.append(
            GPUStats(
                name=name.strip(),
                memory_total_mib=_optional_int(total),
                memory_used_mib=_optional_int(used),
                utilization_pct=_optional_int(utilization),
                temperature_c=_optional_int(temperature),
            )
        )
    return gpus


class StudioMonitor:
    """Probe a fixed SSH alias and a loopback-only ComfyUI API; never submit jobs."""

    def __init__(self, *, worker_alias: str | None = None, comfy_port: int = 8188) -> None:
        if worker_alias is not None and not _SSH_ALIAS.fullmatch(worker_alias):
            raise ValueError("worker_alias must be an existing SSH host alias")
        if not 1 <= comfy_port <= 65535:
            raise ValueError("comfy_port must be between 1 and 65535")
        self.worker_alias = worker_alias
        self.comfy_port = comfy_port

    @classmethod
    def from_env(cls) -> StudioMonitor:
        """Read operator-owned configuration; no destination comes from a web request."""
        return cls(
            worker_alias=os.getenv("BUNDLE_STUDIO_WORKER_SSH") or None,
            comfy_port=int(os.getenv("BUNDLE_STUDIO_COMFY_PORT", "8188")),
        )

    def worker_stats(self) -> WorkerStats:
        """Run one fixed, non-interactive GPU query using an established SSH alias."""
        if self.worker_alias is None:
            return WorkerStats(status="not_configured")
        try:
            result = subprocess.run(
                [
                    "ssh",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "StrictHostKeyChecking=yes",
                    "-o",
                    "ConnectTimeout=3",
                    "-o",
                    "ConnectionAttempts=1",
                    "-o",
                    "ClearAllForwardings=yes",
                    "-o",
                    "RequestTTY=no",
                    self.worker_alias,
                    "nvidia-smi",
                    "--query-gpu=name,memory.total,memory.used,utilization.gpu,temperature.gpu",
                    "--format=csv,noheader,nounits",
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=5,
                check=True,
            )
            gpus = _gpu_stats(result.stdout)
        except (OSError, subprocess.SubprocessError):
            return WorkerStats(status="unavailable")
        return WorkerStats(status="online" if gpus else "unavailable", gpus=gpus)

    def _comfy_get(self, path: str) -> Any:
        """Bound the response size and use direct loopback HTTP without redirects or proxies."""
        connection = http.client.HTTPConnection("127.0.0.1", self.comfy_port, timeout=1.5)
        try:
            connection.request("GET", path, headers={"Accept": "application/json"})
            response = connection.getresponse()
            if response.status != 200:
                raise ValueError("ComfyUI endpoint unavailable")
            payload = response.read(MAX_RESPONSE_BYTES + 1)
            if len(payload) > MAX_RESPONSE_BYTES:
                raise ValueError("ComfyUI response exceeds limit")
            return json.loads(payload)
        finally:
            connection.close()

    def comfy_stats(self) -> ComfyStats:
        """Read the native ComfyUI queue and installed model names."""
        try:
            queue = self._comfy_get("/prompt")["exec_info"]["queue_remaining"]
            if type(queue) is not int or queue < 0:
                raise ValueError("Invalid ComfyUI queue count")
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
            return ComfyStats(status="unavailable")
        models: list[str] | None = None
        try:
            diffusion = self._comfy_get("/models/diffusion_models")
            checkpoints = self._comfy_get("/models/checkpoints")
            if not all(
                isinstance(items, list) and all(isinstance(item, str) for item in items) for items in (diffusion, checkpoints)
            ):
                raise ValueError("Invalid ComfyUI model list")
            models = sorted(set(diffusion + checkpoints))
        except (OSError, http.client.HTTPException, ValueError):
            pass
        return ComfyStats(status="online", queue_remaining=queue, models=models)

    def snapshot(self) -> StudioSnapshot:
        """Collect a current snapshot, reporting failures as unavailable rather than guessing."""
        return StudioSnapshot(
            observed_at=datetime.now(timezone.utc),
            control=_control_stats(),
            worker=self.worker_stats(),
            comfy=self.comfy_stats(),
        )
