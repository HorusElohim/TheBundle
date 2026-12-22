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

"""The one cross-site guard of every Studio route that acts or streams."""

from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from starlette.requests import HTTPConnection

MAX_BODY_BYTES = 32 * 1024**2  # a large ComfyUI workflow with its editor graph is a few MB


def same_origin(connection: HTTPConnection) -> bool:
    """Refuse pages of other sites (CSRF, CSWSH); a client without Origin, such as a script, is not a browser page."""
    if connection.headers.get("sec-fetch-site") == "cross-site":
        return False
    origin = connection.headers.get("origin")
    return origin is None or urlsplit(origin).netloc == connection.headers.get("host")


def refuse_cross_site(request: Request) -> None:
    """Route dependency: `same_origin`, and a bounded body, for every Studio API that reads or acts."""
    if not same_origin(request):
        raise HTTPException(status_code=403, detail="Cross-site request refused")
    if int(request.headers.get("content-length") or 0) > MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="Request body too large")
