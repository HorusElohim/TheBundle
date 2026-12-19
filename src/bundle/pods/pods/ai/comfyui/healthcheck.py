#!/usr/bin/env python3
"""Container health: ComfyUI's HTTP API answers `/system_stats` (over TLS when certificates are mounted)."""

import os
import ssl
import sys
import urllib.request

TLS = os.path.isfile("/etc/ssl/private/key.pem") and os.path.isfile("/etc/ssl/private/cert.pem")
URL = f"{'https' if TLS else 'http'}://127.0.0.1:8188/system_stats"

try:
    # The certificate names the public host, not loopback: verifying it here would only fail.
    context = ssl._create_unverified_context() if TLS else None
    with urllib.request.urlopen(URL, timeout=4, context=context) as response:
        sys.exit(0 if response.status == 200 else 1)
except Exception as error:
    print(f"unhealthy: {error}", file=sys.stderr)
    sys.exit(1)
