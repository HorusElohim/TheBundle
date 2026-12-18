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

"""Studio dashboard: a static shell fed by a live telemetry websocket, plus a one-shot status API."""

import asyncio
from urllib.parse import urlsplit

from fastapi import Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from starlette.requests import HTTPConnection

from bundle.studio import StudioHub, StudioSnapshot
from bundle.website.core.templating import PageModule, base_context

page = PageModule(__file__, "Studio", href="/")


def hub(connection: HTTPConnection) -> StudioHub:
    return connection.app.state.studio_hub


def same_origin(websocket: WebSocket) -> bool:
    """Browsers always send Origin: refuse pages of other sites reading the stream (CSWSH)."""
    origin = websocket.headers.get("origin")
    return origin is None or urlsplit(origin).netloc == websocket.headers.get("host")


@page.router.get("/", response_class=HTMLResponse)
async def dashboard(request: Request) -> HTMLResponse:
    return page.templates.TemplateResponse(request, "dashboard.html", base_context(request))


@page.router.get("/api/status", response_model=StudioSnapshot)
async def status(request: Request) -> StudioSnapshot:
    """One settled snapshot, for scripts; the dashboard uses the websocket."""
    return await hub(request).settled_snapshot()


async def _send_snapshots(websocket: WebSocket, viewer: asyncio.Queue[StudioSnapshot]) -> None:
    while True:
        await websocket.send_text((await viewer.get()).model_dump_json())


async def _until_closed(websocket: WebSocket) -> None:
    """The client only listens; its next message is the close, which must stop the sources at once."""
    while (await websocket.receive())["type"] != "websocket.disconnect":
        pass


@page.router.websocket("/ws/telemetry")
async def telemetry(websocket: WebSocket) -> None:
    if not same_origin(websocket):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    async with hub(websocket).watch() as viewer:
        tasks = [asyncio.create_task(_send_snapshots(websocket, viewer)), asyncio.create_task(_until_closed(websocket))]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
    for task in done:
        error = task.exception()
        if error is not None and not isinstance(error, (WebSocketDisconnect, OSError)):
            raise error
