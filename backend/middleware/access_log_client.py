"""Access-log client attribution on Railway (CFG-006, #990).

On Railway uvicorn trusts every X-Forwarded-For (``--forwarded-allow-ips='*'``),
so the client in its access log lines is whatever the caller put leftmost in
that header. This middleware records the address Railway's edge vouches for
(X-Real-IP, the same rule rate limiting keys on) or ``unknown``, and the
``uvicorn.access`` filter in ``backend.observability`` logs it instead.
``request.client`` is left untouched.

It must be the outermost app middleware: a BaseHTTPMiddleware runs the rest of
the app in a child task, so a ContextVar set inside one is not visible where
uvicorn writes the access log. The value is deliberately not reset on the way
out — ServerErrorMiddleware sends the 500 after this returns, and each request
runs in its own task with a fresh context, so nothing leaks between requests.
"""

from __future__ import annotations

import os

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from backend.observability import access_log_client
from backend.rate_limit import UNKNOWN_CLIENT, railway_real_ip


class AccessLogClientMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and os.environ.get("RAILWAY_ENVIRONMENT"):
            access_log_client.set(railway_real_ip(Headers(scope=scope)) or UNKNOWN_CLIENT)
        await self.app(scope, receive, send)
