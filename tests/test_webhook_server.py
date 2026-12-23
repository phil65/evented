import asyncio
from http import HTTPStatus
import logging
import socket
from typing import TYPE_CHECKING

from fastapi.testclient import TestClient

from evented.webhook_watcher import WebhookEventSource
from evented_config import WebhookConfig


if TYPE_CHECKING:
    import pytest


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def test_binds_loopback_by_default() -> None:
    config = WebhookConfig(name="w", port=_free_port(), path="/hook")
    assert config.host == "127.0.0.1"
    async with WebhookEventSource(config) as source:
        assert source.server is not None
        assert source.server.config.host == "127.0.0.1"


async def test_warns_without_secret_on_a_public_host(caplog: pytest.LogCaptureFixture) -> None:
    config = WebhookConfig(name="w", port=_free_port(), path="/hook", host="0.0.0.0")
    with caplog.at_level(logging.WARNING):
        async with WebhookEventSource(config):
            pass
    assert "without a secret" in caplog.text


def test_invalid_json_is_a_client_error() -> None:
    source = WebhookEventSource(WebhookConfig(name="w", port=8098, path="/hook"))
    response = TestClient(source.app).post("/hook", content=b"{not json")
    assert response.status_code == HTTPStatus.BAD_REQUEST


async def test_port_in_use_raises_instead_of_exiting() -> None:
    # uvicorn calls sys.exit() when it cannot bind; in a task that SystemExit stopped
    # the caller's whole event loop.
    import pytest

    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        config = WebhookConfig(name="w", port=busy.getsockname()[1], path="/hook")
        with pytest.raises(RuntimeError, match="failed to start"):
            async with WebhookEventSource(config):
                pass
    await asyncio.sleep(0)  # the loop is still alive


def test_non_object_json_is_a_client_error() -> None:
    source = WebhookEventSource(WebhookConfig(name="w", port=8098, path="/hook"))
    client = TestClient(source.app, raise_server_exceptions=False)
    for body in (b"[1, 2]", b"3", b"null"):
        response = client.post("/hook", content=body)
        assert response.status_code == HTTPStatus.BAD_REQUEST, body
    assert source._queue.qsize() == 0


async def test_stop_does_not_wait_for_a_stalled_request() -> None:
    # A client that sent half a request kept __aexit__ waiting until it went away:
    # uvicorn's graceful shutdown waits for running requests without a time limit.
    config = WebhookConfig(name="w", port=_free_port(), path="/hook")
    source = WebhookEventSource(config)
    source.shutdown_timeout = 1
    await source.__aenter__()
    _reader, writer = await asyncio.open_connection("127.0.0.1", config.port)
    headers = b"POST /hook HTTP/1.1\r\nHost: x\r\nContent-Length: 100\r\n\r\n"
    writer.write(headers + b'{"a":')
    await writer.drain()
    await asyncio.sleep(0.2)  # the request reads its body now
    try:
        await asyncio.wait_for(source.__aexit__(None, None, None), 5)
    finally:
        writer.close()
    assert source.server is None


async def test_full_queue_refuses_requests() -> None:
    config = WebhookConfig(name="w", port=8098, path="/hook", max_queue=2)
    source = WebhookEventSource(config)
    client = TestClient(source.app)
    codes = [client.post("/hook", json={"n": n}).status_code for n in range(3)]
    assert codes == [HTTPStatus.OK, HTTPStatus.OK, HTTPStatus.SERVICE_UNAVAILABLE]
    source._queue.get_nowait()
    assert client.post("/hook", json={"n": 3}).status_code == HTTPStatus.OK
