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

"""Site manifest contract for composing website applications."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import FastAPI

from .security import DEFAULT_SECURITY_HEADERS, SELF_ONLY_CSP

InitializePages = Callable[[FastAPI], None]
Lifespan = Callable[[FastAPI], AbstractAsyncContextManager[None]]


@dataclass(frozen=True)
class SiteManifest:
    """Minimal site contract consumed by the website core app factory."""

    title: str = "Bundle Website"
    static_mount_path: str = "/static"
    components_mount_path: str = "/components-static"
    static_path: Path | None = None
    components_path: Path | None = None
    initialize_pages: InitializePages | None = None
    lifespan: Lifespan | None = None  # entered when the server starts serving, left when it stops
    content_security_policy: str = SELF_ONLY_CSP
    route_content_security_policies: Mapping[str, str] = field(default_factory=dict)
    security_headers: Mapping[str, str] = field(default_factory=lambda: DEFAULT_SECURITY_HEADERS)
