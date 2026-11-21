"""On Railway, access log lines name X-Real-IP, never the caller's X-Forwarded-For (CFG-006, #990)."""

from __future__ import annotations

import asyncio
import logging
import os
import socket

# Must set SECRET_KEY before importing backend.main — pydantic Settings validates it at import time.
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests!!")

import httpx  # noqa: E402
import pytest  # noqa: E402
import uvicorn  # noqa: E402

from backend.main import app  # noqa: E402


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


async def _access_log_line(http: str, headers: dict[str, str]) -> str:
    # The real app behind real uvicorn, configured as entrypoint.sh runs it on Railway,
    # so the middleware's outermost position is exercised.
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    host, port = sock.getsockname()
    config = uvicorn.Config(
        app, http=http, lifespan="off", proxy_headers=True, forwarded_allow_ips="*"
    )
    server = uvicorn.Server(config)
    serving = asyncio.create_task(server.serve(sockets=[sock]))
    capture = _Capture()

    async def _wait_started():
        while not server.started:
            if serving.done():
                serving.result()  # re-raise the startup failure
                raise AssertionError("uvicorn exited before starting")
            await asyncio.sleep(0.01)

    try:
        await asyncio.wait_for(_wait_started(), timeout=5)
        logging.getLogger("uvicorn.access").addHandler(capture)
        async with httpx.AsyncClient() as client:
            response = await client.get(f"http://{host}:{port}/health", headers=headers)
        assert response.status_code == 200
    finally:
        logging.getLogger("uvicorn.access").removeHandler(capture)
        server.should_exit = True
        await serving
        sock.close()
    assert len(capture.messages) == 1
    return capture.messages[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("http", ["h11", "httptools"])
async def test_railway_logs_edge_real_ip(http, monkeypatch):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")
    line = await _access_log_line(
        http, {"x-forwarded-for": "6.6.6.6", "x-real-ip": "203.0.113.9"}
    )
    assert line.startswith('203.0.113.9 - "GET /health')
    assert "6.6.6.6" not in line


@pytest.mark.asyncio
@pytest.mark.parametrize("http", ["h11", "httptools"])
async def test_railway_without_real_ip_logs_unknown(http, monkeypatch):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")
    line = await _access_log_line(http, {"x-forwarded-for": "6.6.6.6"})
    assert line.startswith('unknown - "GET /health')


@pytest.mark.asyncio
@pytest.mark.parametrize("http", ["h11", "httptools"])
async def test_off_railway_keeps_uvicorn_client(http, monkeypatch):
    monkeypatch.delenv("RAILWAY_ENVIRONMENT", raising=False)
    line = await _access_log_line(http, {"x-forwarded-for": "6.6.6.6"})
    assert line.startswith("6.6.6.6:")
