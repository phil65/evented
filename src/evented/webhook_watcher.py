"""Webhook event source."""

import asyncio
import contextlib
from typing import TYPE_CHECKING, Self

from evented.base import EventSource
from evented.event_data import EventData, WebhookEventData
from evented.log import get_logger


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from types import TracebackType

    import uvicorn

    from evented_config import WebhookConfig


logger = get_logger(__name__)


def _is_loopback(host: str) -> bool:
    import ipaddress

    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class WebhookEventSource(EventSource):
    """Listens for webhook events on configured endpoint.

    Received events wait in a queue until `events()` takes them. When `max_queue` events
    wait, further requests are refused with HTTP 503. Bind to loopback or set a `secret` on
    public interfaces.
    """

    shutdown_timeout: int = 5
    """Seconds stopping waits for running requests before cancelling them.

    Without a limit, a client which sent half a request kept the source from stopping.
    """

    def __init__(self, config: WebhookConfig):
        from fastapi import FastAPI, Request
        from fastapi.responses import JSONResponse

        self.config = config
        self.app = FastAPI()
        self._queue = asyncio.Queue[EventData](maxsize=config.max_queue)
        self.server: uvicorn.Server | None = None
        self._server_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

        async def handle_webhook(request: Request):
            if self.config.secret:  # Verify signature if secret configured
                # GitHub & co. send `X-Hub-Signature-256: sha256=<hex>` (current) and
                # `X-Hub-Signature: sha1=<hex>` (legacy).
                signature = request.headers.get("X-Hub-Signature-256") or request.headers.get(
                    "X-Hub-Signature"
                )
                if not self._verify_signature(await request.body(), signature):
                    return JSONResponse({"status": "invalid signature"}, status_code=401)

            try:
                payload = await request.json()
            except ValueError:  # json.JSONDecodeError, UnicodeDecodeError
                return JSONResponse({"status": "invalid JSON"}, status_code=400)
            if not isinstance(payload, dict):
                return JSONResponse({"status": "JSON object expected"}, status_code=400)
            event = WebhookEventData.create(source=self.config.name, payload=payload)
            try:
                self._queue.put_nowait(event)
            except asyncio.QueueFull:
                logger.warning("Webhook %r refuses a request: queue is full", self.config.name)
                return JSONResponse(
                    {"status": "queue full"}, status_code=503, headers={"Retry-After": "60"}
                )
            return {"status": "ok"}

        self.app.post(config.path)(handle_webhook)

    async def __aenter__(self) -> Self:
        """Start webhook server."""
        import uvicorn

        self._stop_event.clear()
        host = self.config.host
        if not self.config.secret and not _is_loopback(host):
            logger.warning(
                "Webhook %r listens on %s without a secret: anyone who can reach it can "
                "inject events",
                self.config.name,
                host,
            )
        cfg = uvicorn.Config(
            self.app,
            host=host,
            port=self.config.port,
            log_level="error",
            timeout_graceful_shutdown=self.shutdown_timeout,
        )
        self.server = uvicorn.Server(config=cfg)
        # serve() only returns on shutdown, so run it in the background.
        self._server_task = asyncio.create_task(self._serve(self.server))
        try:
            while not self.server.started and not self._server_task.done():
                await asyncio.sleep(0.01)
        except BaseException:
            # Cancelled: a failed __aenter__ gets no __aexit__, and the server would keep
            # running (and its port bound).
            with contextlib.suppress(Exception):
                await asyncio.shield(self._stop_server())
            raise
        if self._server_task.done():
            task, self._server_task, self.server = self._server_task, None, None
            task.result()  # Re-raise startup errors
            msg = f"Webhook server failed to start on {host}:{self.config.port}"
            raise RuntimeError(msg)
        return self

    async def _serve(self, server: uvicorn.Server) -> None:
        try:
            await server.serve()
        except SystemExit as e:
            # uvicorn exits the process when it can't start (e.g. the port is in use).
            # Raised in a task, SystemExit would stop the caller's whole event loop.
            msg = f"Webhook server failed to start on {self.config.host}:{self.config.port}"
            raise RuntimeError(msg) from e

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Stop webhook server."""
        self._stop_event.set()
        await self._stop_server()

    async def _stop_server(self) -> None:
        server, task = self.server, self._server_task
        if server is None or task is None:
            return
        # uvicorn told to exit while it still starts up leaves its sockets open.
        while not server.started and not task.done():
            await asyncio.sleep(0.01)
        server.should_exit = True
        self.server = self._server_task = None
        await task

    async def events(self) -> AsyncGenerator[EventData]:
        """Yield events as they arrive."""
        stop = asyncio.ensure_future(self._stop_event.wait())
        get: asyncio.Future[EventData] | None = None
        try:
            while not self._stop_event.is_set():
                get = asyncio.ensure_future(self._queue.get())
                await asyncio.wait({get, stop}, return_when=asyncio.FIRST_COMPLETED)
                if not get.done():
                    break
                yield get.result()
        finally:
            stop.cancel()
            if get is not None:
                get.cancel()

    def _verify_signature(self, payload: bytes, signature: str | None) -> bool:
        """Verify an HMAC signature of the payload.

        Accepts `sha256=<hex>` (GitHub's `X-Hub-Signature-256`), `sha1=<hex>` (legacy
        `X-Hub-Signature`) and a bare SHA-256 hex digest.
        """
        import hashlib
        import hmac

        if not signature or not self.config.secret:
            return False
        algorithm, sep, digest = signature.strip().partition("=")
        if not sep:
            algorithm, digest = "sha256", signature.strip()
        if algorithm not in {"sha256", "sha1"}:
            return False
        key = self.config.secret.get_secret_value().encode()
        expected = hmac.new(key, payload, getattr(hashlib, algorithm)).hexdigest()
        # Bytes: compare_digest() raises TypeError for non-ASCII str (header values can be).
        return hmac.compare_digest(digest.encode(), expected.encode())
