"""On Railway, access log lines name X-Real-IP, never the caller's X-Forwarded-For (CFG-006, #990)."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import socket
from pathlib import Path

# Must set SECRET_KEY before importing backend.main — pydantic Settings validates it at import time.
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests!!")

import httpx  # noqa: E402
import pytest  # noqa: E402
import uvicorn  # noqa: E402

from backend.config import get_settings  # noqa: E402
from backend.main import app  # noqa: E402

_ENTRYPOINT_UVICORN = re.search(
    r"^uvicorn backend\.main:app .*?&$",
    (Path(__file__).parents[2] / "entrypoint.sh").read_text(),
    re.MULTILINE | re.DOTALL,
).group()


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


async def _access_log_lines(
    http: str, requests: list[tuple[str, dict[str, str]]], **config: object
) -> list[str]:
    # The real app behind real uvicorn, configured as entrypoint.sh runs it on Railway,
    # so the middleware's outermost position is exercised. The requests run concurrently.
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    host, port = sock.getsockname()
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            http=http,
            lifespan="off",
            proxy_headers="--proxy-headers" in _ENTRYPOINT_UVICORN,
            forwarded_allow_ips="*",
            reset_contextvars="--reset-contextvars" in _ENTRYPOINT_UVICORN,
            **config,
        )
    )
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
        async with httpx.AsyncClient(base_url=f"http://{host}:{port}") as client:
            await asyncio.gather(
                *(client.get(path, headers=headers) for path, headers in requests)
            )
    finally:
        logging.getLogger("uvicorn.access").removeHandler(capture)
        server.should_exit = True
        await serving
        sock.close()
    assert len(capture.messages) == len(requests)
    return capture.messages


async def _health_log_line(http: str, headers: dict[str, str], **config: object) -> str:
    [line] = await _access_log_lines(http, [("/health", headers)], **config)
    return line


def test_entrypoint_gives_each_request_a_fresh_context():
    # Without it, a response uvicorn writes without calling the app (the --limit-concurrency
    # 503) can inherit the previous pipelined request's client in its access log line.
    assert "--reset-contextvars" in _ENTRYPOINT_UVICORN


@pytest.fixture
def on_railway(monkeypatch):
    # Settings built with RAILWAY_ENVIRONMENT set fail closed on the test BASE_URL and
    # CORS_ORIGINS; build them first, as the deployed app does at import time.
    get_settings()
    monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")


@pytest.mark.asyncio
@pytest.mark.parametrize("http", ["h11", "httptools"])
async def test_railway_logs_edge_real_ip(http, on_railway):
    line = await _health_log_line(
        http, {"x-forwarded-for": "6.6.6.6", "x-real-ip": "203.0.113.9"}
    )
    assert line == '203.0.113.9 - "GET /health HTTP/1.1" 200'


@pytest.mark.asyncio
@pytest.mark.parametrize("http", ["h11", "httptools"])
async def test_railway_without_real_ip_logs_unknown(http, on_railway):
    line = await _health_log_line(http, {"x-forwarded-for": "6.6.6.6"})
    assert line == 'unknown - "GET /health HTTP/1.1" 200'


@pytest.mark.asyncio
@pytest.mark.parametrize("http", ["h11", "httptools"])
async def test_railway_response_bypassing_app_logs_unknown(http, on_railway):
    # A single connection already reaches the limit, so uvicorn answers 503 itself.
    line = await _health_log_line(
        http, {"x-forwarded-for": "6.6.6.6", "x-real-ip": "203.0.113.9"}, limit_concurrency=1
    )
    assert line == 'unknown - "GET /health HTTP/1.1" 503'


@pytest.mark.asyncio
@pytest.mark.parametrize("http", ["h11", "httptools"])
async def test_railway_concurrent_requests_each_log_their_own_real_ip(http, on_railway):
    clients = {f"/health/{n}": f"203.0.113.{n}" for n in range(1, 21)}
    lines = await _access_log_lines(
        http, [(path, {"x-real-ip": ip}) for path, ip in clients.items()]
    )
    assert sorted(line.split('"')[:2] for line in lines) == sorted(
        [f"{ip} - ", f"GET {path} HTTP/1.1"] for path, ip in clients.items()
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("http", ["h11", "httptools"])
async def test_off_railway_keeps_uvicorn_client(http, monkeypatch):
    monkeypatch.delenv("RAILWAY_ENVIRONMENT", raising=False)
    line = await _health_log_line(http, {"x-forwarded-for": "6.6.6.6"})
    assert line.startswith("6.6.6.6:")
