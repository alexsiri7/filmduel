"""Drive an ASGI app through real uvicorn and capture its ``uvicorn.access`` lines."""

from __future__ import annotations

import asyncio
import logging
import socket

import httpx
import uvicorn


class Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


async def access_log_lines(
    app, requests: list[tuple[str, dict[str, str]]], **config: object
) -> list[str]:
    """Serve ``app`` with ``uvicorn.Config(**config)``, send the requests concurrently,
    and return one access log line per request."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    host, port = sock.getsockname()
    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", **config))
    serving = asyncio.create_task(server.serve(sockets=[sock]))
    capture = Capture()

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
