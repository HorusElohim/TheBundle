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

"""ComfyUI under `/comfy/`: the pod stays on loopback and Studio is the one private entry point.

Every request is forwarded to the configured loopback port only; requests from pages of other sites are refused, since
ComfyUI's own cross-site guard covers loopback hosts only and a forwarded request would otherwise pass it.
"""

import asyncio
import json

import httpx
from fastapi import Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import RedirectResponse, StreamingResponse
from starlette.background import BackgroundTask
from starlette.requests import HTTPConnection
from websockets import ConnectionClosed, InvalidHandshake
from websockets.asyncio.client import ClientConnection, connect

from bundle.studio.service import JobService
from bundle.website.core.templating import PageModule

from .dashboard import hub
from .jobs import jobs
from .origin import same_origin

PREFIX = "/comfy"
METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"]
# Hop-by-hop headers, and what identifies the browser's site: ComfyUI sees a loopback client with no origin.
DROPPED_HEADERS = frozenset(
    {"connection", "keep-alive", "proxy-authorization", "te", "trailer", "transfer-encoding", "upgrade"}
    | {"host", "origin", "referer", "cookie", "set-cookie"}
)
TIMEOUT = httpx.Timeout(10.0, read=120.0)
MAX_MESSAGE_BYTES = 16 * 1024**2
# The ComfyUI frontend injects styles and compiles extension code at runtime.
CONTENT_SECURITY_POLICY = "; ".join(
    [
        "default-src 'self'",
        "base-uri 'self'",
        "object-src 'none'",
        "frame-ancestors 'self'",
        "img-src 'self' data: blob:",
        "media-src 'self' blob:",
        "font-src 'self' data:",
        "style-src 'self' 'unsafe-inline'",
        "script-src 'self' 'unsafe-inline' 'unsafe-eval'",
        "worker-src 'self' blob:",
        "connect-src 'self' ws: wss:",
    ]
)

page = PageModule(__file__, "ComfyUI", slug="comfy", href=f"{PREFIX}/", show_on_home=False)


def comfy_port(connection: HTTPConnection) -> int:
    return hub(connection).settings.comfy_port


def forwarded_headers(headers) -> list[tuple[str, str]]:
    return [(name, value) for name, value in headers.items() if name.lower() not in DROPPED_HEADERS]


def comfy_target(connection: HTTPConnection, scheme: str) -> str:
    """The same path and query on ComfyUI's loopback port, still percent-encoded as the browser sent them."""
    path = connection.scope["raw_path"].decode("latin-1")[len(PREFIX) :]
    query = connection.scope["query_string"].decode("latin-1")
    return f"{scheme}://127.0.0.1:{comfy_port(connection)}{path}" + (f"?{query}" if query else "")


def response_headers(upstream: httpx.Response) -> list[tuple[str, str]]:
    """Upstream headers for the browser, with ComfyUI's root-relative redirects kept under the prefix."""
    headers = forwarded_headers(upstream.headers)
    return [
        (name, PREFIX + value if name.lower() == "location" and value.startswith("/") else value) for name, value in headers
    ]


@page.router.get(PREFIX, include_in_schema=False)
async def comfy_root() -> RedirectResponse:
    """The frontend resolves its assets and API against the trailing slash."""
    return RedirectResponse(f"{PREFIX}/", status_code=308)


@page.router.api_route(PREFIX + "/{path:path}", methods=METHODS, include_in_schema=False)
async def comfy_http(request: Request) -> Response:
    if not same_origin(request):
        return Response("Cross-site request refused", status_code=403)
    has_body = "content-length" in request.headers or "transfer-encoding" in request.headers
    client = httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=False, trust_env=False)
    outgoing = client.build_request(
        request.method,
        comfy_target(request, "http"),
        headers=forwarded_headers(request.headers),
        content=request.stream() if has_body else None,
    )
    try:
        upstream = await client.send(outgoing, stream=True)
    except httpx.HTTPError:
        await client.aclose()
        return Response("ComfyUI is not reachable on this host", status_code=502)
    return StreamingResponse(
        upstream.aiter_raw(),
        status_code=upstream.status_code,
        headers=dict(response_headers(upstream)),
        background=BackgroundTask(client.aclose),
    )


async def _browser_to_comfy(websocket: WebSocket, upstream: ClientConnection) -> None:
    while (message := await websocket.receive())["type"] != "websocket.disconnect":
        await upstream.send(message["text"] if message.get("text") is not None else message["bytes"])


async def _comfy_to_browser(websocket: WebSocket, upstream: ClientConnection) -> None:
    service = jobs(websocket)
    async for message in upstream:
        if isinstance(message, str):
            await websocket.send_text(message)
            await _observe(service, message)
        else:
            await websocket.send_bytes(message)


async def _observe(service: JobService, text: str) -> None:
    """Show Studio what ComfyUI tells its page; a message Studio cannot read is the page's business, not Studio's."""
    try:
        message = json.loads(text)
    except ValueError:
        return
    if isinstance(message, dict):
        await service.observe(message)


@page.router.websocket(PREFIX + "/ws")
async def comfy_ws(websocket: WebSocket) -> None:
    """ComfyUI's progress and preview stream, relayed both ways until either side closes."""
    if not same_origin(websocket):
        await websocket.close(code=1008)
        return
    try:
        upstream = await connect(comfy_target(websocket, "ws"), open_timeout=5, max_size=MAX_MESSAGE_BYTES, proxy=None)
    except (OSError, TimeoutError, InvalidHandshake):
        await websocket.close(code=1011)
        return
    await websocket.accept()
    async with upstream:
        relays = [asyncio.create_task(relay(websocket, upstream)) for relay in (_browser_to_comfy, _comfy_to_browser)]
        try:
            await asyncio.wait(relays, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for relay in relays:
                relay.cancel()
            results = await asyncio.gather(*relays, return_exceptions=True)
    for result in results:
        closed = (asyncio.CancelledError, ConnectionClosed, WebSocketDisconnect, OSError)
        if isinstance(result, BaseException) and not isinstance(result, closed):
            raise result
    if websocket.client_state.name == "CONNECTED":
        await websocket.close()
