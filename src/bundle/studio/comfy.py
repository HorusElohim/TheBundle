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

"""The ComfyUI provider: its HTTP API and WebSocket on the host's loopback port, nothing else."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, NamedTuple
from urllib.parse import quote

import httpx
from websockets import ConnectionClosed, InvalidHandshake
from websockets.asyncio.client import ClientConnection, connect

CLIENT_ID = "thebundle-studio"  # stable, so ComfyUI keeps addressing Studio's jobs to Studio across its restarts
TIMEOUT = httpx.Timeout(10.0, read=60.0)  # ComfyUI answers slowly while it writes a large video
MAX_MESSAGE_BYTES = 16 * 1024**2


class ComfyUnavailable(Exception):
    """ComfyUI did not answer on its loopback port."""


class UnreadableHistory(ComfyUnavailable):
    """ComfyUI answered, but its history cannot be used to settle the job."""


class ComfyRejected(Exception):
    """ComfyUI answered and refused the prompt; the message is its own explanation."""


class QueuedPrompt(NamedTuple):
    """A prompt another client queued (ComfyUI's own page, a script), as the queue and the history list it."""

    prompt_id: str
    prompt: dict[str, Any]
    graph: dict[str, Any] | None
    created_ms: int | None


class ComfyQueue(NamedTuple):
    running: frozenset[str]
    pending: frozenset[str]
    foreign: tuple[QueuedPrompt, ...] = ()  # the queued prompts of clients other than Studio, running first


def queued_by_another(item: Any, client_id: str) -> QueuedPrompt | None:
    """The prompt of a queue or history item `[number, prompt_id, prompt, extra_data, outputs]`, if a client other
    than `client_id` queued it."""
    if not (isinstance(item, list) and len(item) > 3 and isinstance(item[2], dict) and isinstance(item[3], dict)):
        return None
    extra = item[3]
    if extra.get("client_id") == client_id:
        return None
    info = extra.get("extra_pnginfo")
    graph = info.get("workflow") if isinstance(info, dict) else None
    created = extra.get("create_time")
    return QueuedPrompt(
        prompt_id=item[1],
        prompt=item[2],
        graph=graph if isinstance(graph, dict) else None,
        created_ms=created if isinstance(created, int) and not isinstance(created, bool) else None,
    )


def _foreign(items: Any, client_id: str) -> list[QueuedPrompt]:
    return [queued for item in items or () if (queued := queued_by_another(item, client_id))]


def _rejection(body: Any) -> str:
    """ComfyUI's validation answer as one line: the error, then each failing node."""
    if not isinstance(body, dict):
        return "ComfyUI refused the prompt"
    error = body.get("error") if isinstance(body.get("error"), dict) else {}
    parts = [str(error.get("message") or "ComfyUI refused the prompt")]
    for node_id, node in (body.get("node_errors") or {}).items():
        for item in node.get("errors", []) if isinstance(node, dict) else ():
            details = f" ({item['details']})" if item.get("details") else ""
            parts.append(f"{node.get('class_type', 'node')} {node_id}: {item.get('message')}{details}")
    return "; ".join(parts)


class ComfyEvents:
    """ComfyUI's WebSocket for Studio's client id: JSON messages only (binary previews are skipped)."""

    def __init__(self, connection: ClientConnection) -> None:
        self._connection = connection

    async def receive(self, timeout_s: float) -> dict[str, Any] | None:
        """The next message, or None after `timeout_s` of silence; a closed socket is `ComfyUnavailable`."""
        try:
            while True:
                message = await asyncio.wait_for(self._connection.recv(), timeout_s)
                if isinstance(message, str):
                    return json.loads(message)
        except asyncio.TimeoutError:
            return None
        except ConnectionClosed as error:
            raise ComfyUnavailable(f"ComfyUI closed its WebSocket ({error})") from None


def _readable_history(entry: dict[str, Any]) -> bool:
    """Check the fields Studio consumes; a nonterminal reply may omit outputs or events."""
    status = entry.get("status")
    if not isinstance(status, dict) or not isinstance(entry.get("outputs", {}), dict):
        return False
    messages = status.get("messages", [])
    return (
        isinstance(status.get("completed", False), bool)
        and isinstance(status.get("status_str", ""), str)
        and isinstance(messages, list)
        and all(
            isinstance(item, list) and len(item) == 2 and isinstance(item[0], str) and isinstance(item[1], dict)
            for item in messages
        )
    )


class ComfyProvider:
    def __init__(self, port: int, client_id: str = CLIENT_ID) -> None:
        self.port, self.client_id = port, client_id
        self._http = httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", timeout=TIMEOUT, trust_env=False, follow_redirects=False
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            return await self._http.request(method, path, **kwargs)
        except httpx.HTTPError as error:
            raise ComfyUnavailable(f"ComfyUI is not reachable ({type(error).__name__})") from None

    async def _json(self, method: str, path: str, **kwargs: Any) -> Any:
        response = await self._request(method, path, **kwargs)
        if response.status_code != 200:
            raise ComfyUnavailable(f"ComfyUI answered {response.status_code} to {path}")
        return response.json()

    async def submit(self, prompt: dict[str, Any], graph: dict[str, Any] | None) -> str:
        """Queue the prompt and return its prompt_id; the editor graph rides along as ComfyUI's own UI sends it."""
        payload: dict[str, Any] = {"prompt": prompt, "client_id": self.client_id}
        if graph is not None:
            payload["extra_data"] = {"extra_pnginfo": {"workflow": graph}}
        response = await self._request("POST", "/prompt", json=payload)
        try:
            body = response.json()
        except ValueError:
            body = None
        if response.status_code != 200 or not isinstance(body, dict) or not isinstance(body.get("prompt_id"), str):
            raise ComfyRejected(_rejection(body))
        return body["prompt_id"]

    async def history(self, prompt_id: str) -> dict[str, Any] | None:
        """The prompt's history entry, or None: ComfyUI writes one when a prompt ends and forgets all on restart."""
        try:
            body = await self._json("GET", f"/history/{quote(prompt_id, safe='')}")
        except ValueError:
            body = None
        if isinstance(body, dict):
            if not body:
                return None
            entry = body.get(prompt_id)
            if isinstance(entry, dict) and entry and _readable_history(entry):
                return entry
        raise UnreadableHistory("ComfyUI returned unreadable prompt history")

    async def finished(self, limit: int) -> list[tuple[str, int | None]]:
        """The `limit` most recently created prompts ComfyUI has finished, as (prompt_id, create time in ms), newest
        first; none from a ComfyUI without its jobs API."""
        response = await self._request("GET", "/api/jobs", params={"status": "completed,failed,cancelled", "limit": str(limit)})
        try:
            body = response.json() if response.status_code == 200 else {}
        except ValueError:
            body = {}
        jobs = body.get("jobs") if isinstance(body, dict) else None
        return [
            (job["id"], job.get("create_time") if isinstance(job.get("create_time"), int) else None)
            for job in jobs or ()
            if isinstance(job, dict) and isinstance(job.get("id"), str)
        ]

    async def queue(self) -> ComfyQueue:
        try:
            queue = await self._json("GET", "/queue")
        except ValueError:
            queue = None
        if not isinstance(queue, dict) or any(not isinstance(queue.get(k), list) for k in ("queue_running", "queue_pending")):
            raise ComfyUnavailable("ComfyUI returned an unreadable queue")

        def ids(items: Any) -> frozenset[str]:
            return frozenset(item[1] for item in items or () if isinstance(item, list) and len(item) > 1)

        running, pending = queue.get("queue_running"), queue.get("queue_pending")
        return ComfyQueue(
            running=ids(running),
            pending=ids(pending),
            foreign=(*_foreign(running, self.client_id), *_foreign(pending, self.client_id)),
        )

    async def delete_queued(self, prompt_id: str) -> None:
        await self._request("POST", "/queue", json={"delete": [prompt_id]})

    async def interrupt(self, prompt_id: str) -> None:
        """Interrupt the prompt only if it is the one executing."""
        await self._request("POST", "/interrupt", json={"prompt_id": prompt_id})

    async def system_stats(self) -> dict[str, Any]:
        return await self._json("GET", "/system_stats")

    async def node_info(self, node: str) -> dict[str, Any]:
        """ComfyUI's description of node class `node`: its inputs, with the files each loader can choose from."""
        return (await self._json("GET", f"/object_info/{quote(node, safe='')}")).get(node) or {}

    async def upload_image(self, data: bytes, name: str, subfolder: str) -> str:
        """Put `data` in ComfyUI's input folder as `<subfolder>/<name>` (replacing an older one), for LoadImage."""
        media_type = "image/png" if name.endswith(".png") else "image/jpeg"
        files = {"image": (name, data, media_type)}
        form = {"subfolder": subfolder, "overwrite": "true", "type": "input"}
        response = await self._request("POST", "/upload/image", files=files, data=form)
        try:
            body = response.json()
        except ValueError:
            body = None
        if response.status_code != 200 or not isinstance(body, dict) or not isinstance(body.get("name"), str):
            raise ComfyRejected(f"ComfyUI refused the image upload ({response.status_code})")
        return f"{body['subfolder']}/{body['name']}" if body.get("subfolder") else body["name"]

    async def open_workflow(self, folder: str, name: str, graph: dict[str, Any]) -> None:
        """Make `workflows/<folder>/` hold just this graph, which ComfyUI opens from `/?workflows=<folder>`."""
        directory = f"workflows/{folder}"
        listing = await self._request("GET", "/userdata", params={"dir": directory})
        for stale in listing.json() if listing.status_code == 200 else ():
            await self._request("DELETE", f"/userdata/{quote(f'{directory}/{stale}', safe='')}")
        response = await self._request(
            "POST",
            f"/userdata/{quote(f'{directory}/{name}.json', safe='')}",
            params={"overwrite": "true"},
            content=json.dumps(graph).encode(),
        )
        if response.status_code != 200:
            raise ComfyUnavailable(f"ComfyUI refused to store the workflow ({response.status_code})")

    @asynccontextmanager
    async def events(self) -> AsyncIterator[ComfyEvents]:
        url = f"ws://127.0.0.1:{self.port}/ws?clientId={quote(self.client_id)}"
        try:
            connection = await connect(url, open_timeout=5, max_size=MAX_MESSAGE_BYTES, proxy=None)
        except (OSError, TimeoutError, InvalidHandshake) as error:
            raise ComfyUnavailable(f"ComfyUI WebSocket is not reachable ({type(error).__name__})") from None
        async with connection:
            yield ComfyEvents(connection)
