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

"""Devices: the controllers Studio knows. The browser talks to them over Web MIDI; this serves their descriptions."""

from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse

from bundle.studio.devices import Device, devices
from bundle.website.core.templating import PageModule, base_context

from .origin import refuse_cross_site

page = PageModule(__file__, "Devices", slug="devices")
guarded = [Depends(refuse_cross_site)]


def known(device_id: str) -> Device:
    if (device := devices().get(device_id)) is None:
        raise HTTPException(status_code=404, detail=f"No device {device_id}")
    return device


@page.router.get("/devices", response_class=HTMLResponse)
async def devices_page(request: Request) -> HTMLResponse:
    return page.templates.TemplateResponse(request, "devices.html", base_context(request, {"active": "devices"}))


@page.router.get("/devices/{device_id}", response_class=HTMLResponse)
async def device_page(request: Request, device_id: str) -> HTMLResponse:
    context = base_context(request, {"active": "devices", "device": known(device_id)})
    return page.templates.TemplateResponse(request, "device.html", context)


@page.router.get("/api/devices", dependencies=guarded)
async def list_devices():
    return list(devices().values())
