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

"""Security policies and middleware for website HTTP responses."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

SELF_ONLY_CSP = "; ".join(
    [
        "default-src 'self'",
        "base-uri 'self'",
        "object-src 'none'",
        "frame-ancestors 'self'",
        "frame-src 'self'",
        "img-src 'self' data: blob:",
        "font-src 'self' data:",
        "style-src 'self'",
        "script-src 'self' 'report-sample'",
        "worker-src 'self'",
        "connect-src 'self' ws: wss:",
        "report-uri /csp-report",
    ]
)

DEFAULT_SECURITY_HEADERS: Mapping[str, str] = MappingProxyType(
    {
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "strict-origin-when-cross-origin",
        "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
        "Cross-Origin-Opener-Policy": "same-origin",
    }
)


class SecurityHeadersMiddleware:
    """Apply the site's headers and CSP (or the longest matching route override) to every HTTP response."""

    def __init__(
        self,
        app: ASGIApp,
        policy: str = SELF_ONLY_CSP,
        route_policies: Mapping[str, str] | None = None,
        headers: Mapping[str, str] = DEFAULT_SECURITY_HEADERS,
    ):
        self.app = app
        self.headers = headers
        self.policy = policy
        self.route_policies = sorted((route_policies or {}).items(), key=lambda item: len(item[0]), reverse=True)

    def policy_for(self, path: str) -> str:
        """Return the policy of the longest route prefix matching ``path``, else the site policy."""
        return next((policy for prefix, policy in self.route_policies if path.startswith(prefix)), self.policy)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        policy = self.policy_for(scope["path"])

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.update(self.headers)
                headers["Content-Security-Policy"] = policy
            await send(message)

        await self.app(scope, receive, send_with_headers)
