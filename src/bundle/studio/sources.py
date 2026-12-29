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

"""Long-running telemetry sources; each publishes typed state into the hub until cancelled."""

from __future__ import annotations

import asyncio
import http.client
import json
import shutil
import subprocess
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

from click import ClickException

from bundle.core import logger
from bundle.core.data import Field
from bundle.core.process import Command, ProcessError, ProcessResult, ProcessStream
from bundle.pods import PodManager

from .telemetry import ComfyState, CPUMeter, GPUSample, PodsState, WorkerState, host_sample, parse_gpu_line

log = logger.get_logger(__name__)

Publish = Callable[..., None]
RETRY_MIN_S, RETRY_MAX_S = 2.0, 60.0
MAX_RESPONSE_BYTES = 1024**2
EXIT_REPORT_LINES = 20


class GPUStream(ProcessStream):
    """nvidia-smi in loop mode: one process for every viewer, a CSV row per GPU each period."""

    on_sample: Callable[[GPUSample], None] = Field(exclude=True, repr=False)

    async def __call__(self, command: Command, **kwargs) -> ProcessResult:
        """Stream without end: keep only the last lines for the exit report; the source logs transitions."""
        return await self._internal_call_(command, deque(maxlen=EXIT_REPORT_LINES), deque(maxlen=EXIT_REPORT_LINES), **kwargs)

    async def callback_stdout(self, line: str) -> None:
        if sample := parse_gpu_line(line):
            self.on_sample(sample)

    async def callback_stderr(self, line: str) -> None:
        """Kept for the exit report only."""


async def _stream_once(command: Command, publish: Publish, on_online: Callable[[], None]) -> str:
    """Run one nvidia-smi stream until it ends and return why it ended."""
    if shutil.which(command[0]) is None:  # a computer without an NVIDIA GPU, such as a Mac: normal, not an error
        return f"{command[0]} is not installed"
    gpus: dict[int, GPUSample] = {}

    def on_sample(sample: GPUSample) -> None:
        if not gpus:
            on_online()
        gpus[sample.index] = sample
        publish(worker=WorkerState(status="online", gpus=[gpus[index] for index in sorted(gpus)]))

    stream = GPUStream(name="studio-gpu", on_sample=on_sample)
    try:
        await stream(command, stdin=subprocess.DEVNULL)
        return "stream ended"
    except ProcessError as error:
        return (error.result.stderr.strip().splitlines() or [f"exit {error.result.returncode}"])[-1]
    except OSError as error:
        return str(error)
    finally:
        if stream._process is not None and stream._process.returncode is None:
            stream._process.kill()
            await stream._process.wait()


async def stream_gpus(command: Command, publish: Publish) -> None:
    """Keep the GPU stream alive: restart it with growing back-off and report every outage once."""
    retry, online = RETRY_MIN_S, None

    def on_online() -> None:
        nonlocal retry, online
        if not online:
            log.info("GPU telemetry online")
        retry, online = RETRY_MIN_S, True

    while True:
        reason = await _stream_once(command, publish, on_online)
        publish(worker=WorkerState(status="unavailable"))
        if online is not False:
            log.warning("GPU telemetry unavailable (%s); retrying with back-off up to %ss", reason, RETRY_MAX_S)
        online = False
        await asyncio.sleep(retry)
        retry = min(retry * 2, RETRY_MAX_S)


async def sample_host(name: str, disk_path: Path, period_s: float, publish: Publish) -> None:
    cpu = CPUMeter()
    while True:
        publish(host=host_sample(name, cpu, disk_path))
        await asyncio.sleep(period_s)


def _comfy_get(port: int, path: str) -> Any:
    """Bounded GET on loopback only, without redirects or proxies; the path is never from a browser."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1.5)
    try:
        connection.request("GET", path, headers={"Accept": "application/json"})
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError(f"ComfyUI answered {response.status}")
        payload = response.read(MAX_RESPONSE_BYTES + 1)
        if len(payload) > MAX_RESPONSE_BYTES:
            raise ValueError("ComfyUI response exceeds limit")
        return json.loads(payload)
    finally:
        connection.close()


def _comfy_models(port: int) -> list[str] | None:
    try:
        lists = [_comfy_get(port, path) for path in ("/models/diffusion_models", "/models/checkpoints")]
    except (OSError, http.client.HTTPException, ValueError):
        return None
    if not all(isinstance(items, list) and all(isinstance(item, str) for item in items) for items in lists):
        return None
    return sorted(set(lists[0] + lists[1]))


def _comfy_queue(port: int) -> int | None:
    try:
        queue = _comfy_get(port, "/prompt")["exec_info"]["queue_remaining"]
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
        return None
    return queue if type(queue) is int and queue >= 0 else None


async def poll_comfy(port: int, period_s: float, publish: Publish) -> None:
    """Poll the queue; read the model inventory once each time ComfyUI comes online."""
    models: list[str] | None = None
    while True:
        queue = await asyncio.to_thread(_comfy_queue, port)
        if queue is None:
            models = None
            publish(comfy=ComfyState(status="unavailable"))
        else:
            if models is None:
                models = await asyncio.to_thread(_comfy_models, port)
            publish(comfy=ComfyState(status="online", queue_remaining=queue, models=models))
        await asyncio.sleep(period_s)


async def poll_pods(names: tuple[str, ...], period_s: float, publish: Publish) -> None:
    """Read the configured pods' lifecycle through `bundle.pods`, read-only; back off while Docker is unreachable."""
    manager: PodManager | None = None
    retry, available = period_s, None
    while True:
        try:
            manager = manager or PodManager.create()
            pods = [await manager.state(manager.get(name)) for name in names]
        except (ClickException, OSError) as error:
            manager = None
            publish(pods=PodsState(status="unavailable"))
            if available is not False:
                log.warning("pod telemetry unavailable (%s); retrying with back-off up to %ss", error, RETRY_MAX_S)
            available = False
            await asyncio.sleep(retry)
            retry = min(retry * 2, RETRY_MAX_S)
            continue
        publish(pods=PodsState(status="online", pods=pods))
        if not available:
            log.info("pod telemetry online")
        retry, available = period_s, True
        await asyncio.sleep(period_s)
