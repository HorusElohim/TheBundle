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

"""Typed telemetry of the Studio host: what was measured, never a guess."""

from __future__ import annotations

import csv
import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import Literal

from bundle.core.data import Data, Field
from bundle.pods import PodState

Status = Literal["connecting", "online", "unavailable"]

GPU_FIELDS = (
    "index",
    "name",
    "memory.total",
    "memory.used",
    "utilization.gpu",
    "temperature.gpu",
    "power.draw",
    "power.limit",
)


class GPUSample(Data):
    """One GPU as reported by nvidia-smi; a value the driver does not report stays unset."""

    index: int
    name: str
    memory_total_mib: int | None = None
    memory_used_mib: int | None = None
    utilization_pct: int | None = None
    temperature_c: int | None = None
    power_w: float | None = None
    power_limit_w: float | None = None


class WorkerState(Data):
    """The GPUs of this host, or why they cannot be read."""

    status: Status = "connecting"
    gpus: list[GPUSample] = Field(default_factory=list)


class HostSample(Data):
    """CPU, memory and storage of this host."""

    name: str
    cpu_count: int | None = None
    cpu_load_pct: float | None = None
    ram_total_bytes: int | None = None
    ram_available_bytes: int | None = None
    disk_total_bytes: int
    disk_free_bytes: int


class ComfyState(Data):
    """The local ComfyUI queue length and model names; never workflow payloads."""

    status: Status = "connecting"
    queue_remaining: int | None = None
    models: list[str] | None = None


class PodsState(Data):
    """The configured pods' lifecycle, as `bundle.pods` reads it; `status` says whether Docker answered."""

    status: Status = "connecting"
    pods: list[PodState] = Field(default_factory=list)


class StudioSnapshot(Data):
    """The latest observation of every source, stamped when any of them changed."""

    observed_at: datetime
    host: HostSample | None = None
    worker: WorkerState = Field(default_factory=WorkerState)
    comfy: ComfyState = Field(default_factory=ComfyState)
    pods: PodsState | None = None  # None: no pod is configured

    @property
    def settled(self) -> bool:
        """Every source answered at least once since watching started."""
        statuses = (self.worker.status, self.comfy.status, *((self.pods.status,) if self.pods else ()))
        return self.host is not None and "connecting" not in statuses


def _number(text: str, kind: type[int] | type[float]) -> int | float | None:
    """nvidia-smi reports what it cannot read as `[N/A]` or `[Not Supported]`."""
    try:
        return kind(text)
    except ValueError:
        return None


def parse_gpu_line(line: str) -> GPUSample | None:
    """Read one `--format=csv,noheader,nounits` row of `GPU_FIELDS`; anything else is ignored."""
    row = [value.strip() for value in next(csv.reader([line], skipinitialspace=True), [])]
    if len(row) != len(GPU_FIELDS) or not row[0].isdigit():
        return None
    index, name, total, used, utilization, temperature, power, limit = row
    return GPUSample(
        index=int(index),
        name=name,
        memory_total_mib=_number(total, int),
        memory_used_mib=_number(used, int),
        utilization_pct=_number(utilization, int),
        temperature_c=_number(temperature, int),
        power_w=_number(power, float),
        power_limit_w=_number(limit, float),
    )


class CPUMeter:
    """CPU load between two reads of /proc/stat; unknown on the first read and off Linux."""

    def __init__(self) -> None:
        self._previous: tuple[int, int] | None = None

    def load_pct(self) -> float | None:
        try:
            ticks = [int(value) for value in Path("/proc/stat").read_text(encoding="utf-8").split("\n", 1)[0].split()[1:9]]
        except (OSError, ValueError):
            return None
        idle, total = ticks[3] + ticks[4], sum(ticks)
        previous, self._previous = self._previous, (idle, total)
        if previous is None or total <= previous[1]:
            return None
        return round(100 * (1 - (idle - previous[0]) / (total - previous[1])), 1)


def _memory() -> dict[str, int]:
    memory: dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            name, _, value = line.partition(":")
            if name in {"MemTotal", "MemAvailable"}:
                memory[name] = int(value.split()[0]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return memory


def host_sample(name: str, cpu: CPUMeter, disk_path: Path) -> HostSample:
    memory = _memory()
    disk = shutil.disk_usage(disk_path)
    return HostSample(
        name=name,
        cpu_count=os.cpu_count(),
        cpu_load_pct=cpu.load_pct(),
        ram_total_bytes=memory.get("MemTotal"),
        ram_available_bytes=memory.get("MemAvailable"),
        disk_total_bytes=disk.total,
        disk_free_bytes=disk.free,
    )
