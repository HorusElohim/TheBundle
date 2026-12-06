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

from starlette.middleware.base import BaseHTTPMiddleware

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


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Apply the site's CSP, or the longest matching route override, to every response."""

    def __init__(self, app, policy: str = SELF_ONLY_CSP, route_policies: Mapping[str, str] | None = None):
        super().__init__(app)
        self.policy = policy
        self.route_policies = sorted((route_policies or {}).items(), key=lambda item: len(item[0]), reverse=True)

    def policy_for(self, path: str) -> str:
        """Return the policy of the longest route prefix matching ``path``, else the site policy."""
        return next((policy for prefix, policy in self.route_policies if path.startswith(prefix)), self.policy)

    async def dispatch(self, request, call_next):
        """Attach CSP and baseline security headers to each response."""
        response = await call_next(request)
        policy = self.policy_for(request.url.path)
        response.headers["Content-Security-Policy"] = policy
        response.headers["Content-Security-Policy-Report-Only"] = policy
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        return response
