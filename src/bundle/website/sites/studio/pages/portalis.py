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

"""Portalis: the page that receives and shares collections, its API and its live stream.

An invitation travels only in a request or answer body: never in a URL, a log line or a stored record.
"""

import json
from pathlib import PurePosixPath

from fastapi import Depends, Request, WebSocket
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import ConfigDict
from starlette.requests import HTTPConnection

from bundle.core.data import Data
from bundle.studio.exchange import ExchangeService, Source
from bundle.website.core.templating import PageModule, base_context

from .origin import refuse_cross_site, same_origin
from .stream import stream

page = PageModule(__file__, "Portalis", slug="portalis")
guarded = [Depends(refuse_cross_site)]


class LinkRequest(Data):
    """A pasted share link. Unknown fields are ignored rather than refused, so no refusal can echo a link."""

    model_config = ConfigDict(extra="ignore")

    link: str = ""


class DownloadRequest(Data):
    entries: list[int]


class PauseRequest(Data):
    paused: bool


class ShareRequest(Data):
    name: str
    sources: list[Source]


def exchange(connection: HTTPConnection) -> ExchangeService:
    return connection.app.state.studio_exchange


@page.router.get("/portalis", response_class=HTMLResponse)
async def portalis_page(request: Request) -> HTMLResponse:
    return page.templates.TemplateResponse(request, "portalis.html", base_context(request, {"active": "portalis"}))


@page.router.get("/api/portalis", dependencies=guarded)
async def overview(request: Request):
    """Whether the peer is open (and why not), whether it may share, where received files go, and every collection."""
    service = exchange(request)
    found = await service.collections() if service.receiver else []
    return {**service.status(), "collections": [service.view(facts) for facts in found]}


@page.router.post("/api/portalis/links", dependencies=guarded)
async def open_link(request: Request, body: LinkRequest):
    """The collection the link invites to; the same collection again is the same one. Nothing downloads yet."""
    service = exchange(request)
    return service.view(await service.open_link(body.link))


@page.router.post("/api/portalis/collections/{key}/download", dependencies=guarded)
async def download(request: Request, key: str, body: DownloadRequest) -> dict[str, bool]:
    await exchange(request).download(key, body.entries)
    return {"ok": True}


@page.router.post("/api/portalis/collections/{key}/pause", dependencies=guarded)
async def pause(request: Request, key: str, body: PauseRequest) -> dict[str, bool]:
    await exchange(request).set_paused(key, body.paused)
    return {"ok": True}


@page.router.delete("/api/portalis/collections/{key}", dependencies=guarded)
async def remove(request: Request, key: str) -> dict[str, bool]:
    """Forget a collection. No file is deleted."""
    await exchange(request).remove(key)
    return {"ok": True}


@page.router.post("/api/portalis/collections/{key}/montage", dependencies=guarded)
async def use_in_montage(request: Request, key: str) -> dict[str, str]:
    """The Montage project of a received collection, created on first use."""
    return {"project": (await request.app.state.studio_montage.adopt(key)).id}


@page.router.get("/api/portalis/collections/{key}/files/{entry}", dependencies=guarded)
async def received_file(request: Request, key: str, entry: int) -> FileResponse:
    """A verified file, for the device showing the page. Always a download: a sender chose its name and content, so
    the browser must never open it as a page of Studio."""
    path, facts = await exchange(request).file(key, entry)
    return FileResponse(path, media_type="application/octet-stream", filename=PurePosixPath(facts.name).name)


@page.router.get("/api/portalis/sources", dependencies=guarded)
async def sources(request: Request):
    """The files of this Studio that can be shared."""
    return await exchange(request).sources()


@page.router.post("/api/portalis/shares", dependencies=guarded, status_code=201)
async def share(request: Request, body: ShareRequest):
    """Share files Studio knows, by their ids, as one collection. `403` when this host only receives."""
    service = exchange(request)
    return service.view(await service.share(body.name, body.sources))


@page.router.post("/api/portalis/collections/{key}/invitation", dependencies=guarded)
async def invitation(request: Request, key: str) -> dict[str, str]:
    """A fresh link and its QR code. Whoever holds either can download the collection."""
    import segno  # only here: a Studio updated without its new dependency still starts

    link = await exchange(request).invitation(key)
    return {"link": link, "qr": segno.make(link, error="l", micro=False).svg_data_uri(border=4, light="white")}


@page.router.websocket("/ws/portalis")
async def portalis_events(websocket: WebSocket) -> None:
    """The whole list of collections, at each change, until the client leaves."""
    if not same_origin(websocket):
        await websocket.close(code=1008)
        return
    async with exchange(websocket).watch() as watcher:
        await websocket.accept()
        await stream(websocket, watcher, json.dumps)
