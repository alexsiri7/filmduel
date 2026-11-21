"""uvicorn access log lines must not carry OAuth ``code``/``state`` query params (AUD-19, #701)."""

from __future__ import annotations

import logging
import logging.config
import os

# Must set SECRET_KEY before importing backend.main — pydantic Settings validates it at import time.
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests!!")

import pytest  # noqa: E402
from uvicorn.config import LOGGING_CONFIG  # noqa: E402

import backend.main  # noqa: E402, F401 — installs the access-log filter
from backend.tests.uvicorn_harness import Capture, access_log_lines  # noqa: E402


@pytest.fixture
def access_log():
    # uvicorn applies its own dictConfig at startup; the filter must survive it.
    logging.config.dictConfig(LOGGING_CONFIG)
    logger = logging.getLogger("uvicorn.access")
    capture = Capture()
    logger.addHandler(capture)
    yield logger, capture.messages
    logger.removeHandler(capture)


def _log_request(logger: logging.Logger, path: str) -> None:
    # Same format string and argument order uvicorn's HTTP protocols use.
    logger.info('%s - "%s %s HTTP/%s" %d', "203.0.113.7:5000", "GET", path, "1.1", 307)


@pytest.mark.parametrize("path", ["/auth/callback", "/auth/simkl/callback"])
def test_oauth_callback_code_and_state_are_dropped(access_log, path):
    logger, messages = access_log
    _log_request(logger, f"{path}?code=SECRET-CODE&state=SECRET-STATE")
    assert messages == [f'203.0.113.7:5000 - "GET {path} HTTP/1.1" 307']


def test_path_without_query_is_unchanged(access_log):
    logger, messages = access_log
    _log_request(logger, "/api/rankings")
    assert messages == ['203.0.113.7:5000 - "GET /api/rankings HTTP/1.1" 307']


def test_other_access_logger_records_pass_through(access_log):
    logger, messages = access_log
    logger.info("plain message %s", "?kept")
    assert messages == ["plain message ?kept"]


async def _ok_app(scope, receive, send):
    if scope["type"] != "http":
        return
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b""})


@pytest.mark.asyncio
@pytest.mark.parametrize("http", ["h11", "httptools"])
async def test_real_uvicorn_request_drops_query(http):
    # Drives uvicorn's own protocol code so a change in its access-log call shape fails here.
    [line] = await access_log_lines(
        _ok_app, [("/auth/callback?code=SECRET-CODE&state=SECRET-STATE", {})], http=http
    )
    assert line.endswith('"GET /auth/callback HTTP/1.1" 200')
