import asyncio
import threading
from typing import TYPE_CHECKING

import pytest

from evented.event_data import FunctionResultEventData, WebhookEventData
from evented.event_manager import EventManager
from evented.helpers import execute
from evented_config import TimeEventConfig


if TYPE_CHECKING:
    from pathlib import Path

    from evented.event_data import EventData


async def test_default_template_keeps_line_breaks() -> None:
    """Timestamp, header, metadata and content each start a new line."""
    event = FunctionResultEventData(source="src", result="hello", metadata={"k": "v"})
    config = TimeEventConfig(name="t", schedule="* * * * *", prompt="p")
    text = await event.format(config)
    assert text.splitlines() == [
        f"at {event.timestamp}",
        "Event from src:",
        "Metadata:",
        "k: v",
        "hello",
    ]
    bare = config.model_copy(update={"include_metadata": False, "include_timestamp": False})
    assert (await event.format(bare)).splitlines() == ["Event from src:", "hello"]


async def test_format_renders_the_config_template() -> None:
    event = FunctionResultEventData(source="src", result="hello", metadata={"k": "v"})
    config = TimeEventConfig(name="t", schedule="* * * * *", prompt="p")
    text = await event.format(config)
    assert "Event from src:" in text
    assert "k: v" in text
    assert "hello" in text
    assert str(event.timestamp) in text

    bare = config.model_copy(update={"include_metadata": False, "include_timestamp": False})
    text = await event.format(bare)
    assert "k: v" not in text
    assert str(event.timestamp) not in text
    custom = config.model_copy(update={"template": "{{ source }}|{{ content }}"})
    assert await event.format(custom) == "src|hello"


def test_webhook_prompt_contains_the_payload_as_json() -> None:
    event = WebhookEventData(source="w", payload={"action": "opened", "n": 1})
    prompt = event.to_prompt()
    assert prompt.startswith("Webhook received:")
    assert '"action": "opened"' in prompt


async def test_failing_callback_does_not_stop_the_others() -> None:
    received: list[EventData] = []

    def broken(event: EventData) -> None:
        raise RuntimeError("boom")

    manager = EventManager(event_callbacks=[broken, received.append])
    await manager.emit_event(FunctionResultEventData(source="s", result=1))
    assert len(received) == 1


async def test_tracked_async_error_emits_an_error_event() -> None:
    received: list[EventData] = []
    manager = EventManager(event_callbacks=[received.append])

    @manager.track("job", team="a")
    async def job() -> None:
        raise ValueError("nope")

    with pytest.raises(ValueError, match="nope"):
        await job()
    assert len(received) == 1
    assert received[0].metadata["status"] == "error"
    assert received[0].metadata["error"] == "nope"
    assert received[0].metadata["team"] == "a"


async def test_tracked_sync_function_in_another_thread_emits_on_the_loop() -> None:
    received: list[tuple[EventData, threading.Thread]] = []

    def callback(event: EventData) -> None:
        received.append((event, threading.current_thread()))

    manager = EventManager(event_callbacks=[callback])
    # The manager remembers its loop when a source is added.
    await manager.add_source(TimeEventConfig(name="t", schedule="0 0 1 1 *", prompt="x"))

    @manager.track("work")
    def work() -> int:
        return 7

    assert await asyncio.to_thread(work) == 7  # noqa: PLR2004
    for _ in range(100):
        if received:
            break
        await asyncio.sleep(0.01)
    await manager.cleanup()
    assert len(received) == 1
    event, thread = received[0]
    assert event.to_prompt() == "7"
    assert thread is threading.current_thread()  # the callback ran on the loop's thread


async def test_tracked_disabled_manager_emits_nothing() -> None:
    received: list[EventData] = []
    manager = EventManager(event_callbacks=[received.append], enable_events=False)

    @manager.track()
    async def job() -> int:
        return 1

    assert await job() == 1
    assert received == []


async def test_poll_emits_the_return_value() -> None:
    received: list[EventData] = []
    manager = EventManager(event_callbacks=[received.append])

    @manager.poll("disk")
    def usage() -> float:
        return 0.5

    assert await usage() == 0.5  # noqa: PLR2004
    assert len(received) == 1
    assert received[0].source == "disk"
    assert received[0].metadata == {"type": "function_result", "result_type": "float"}
    assert len(manager._observers["disk"]) == 1


async def test_execute_handles_sync_async_and_threads() -> None:
    async def coro(x: int) -> int:
        return x + 1

    def returns_awaitable(x: int):
        return coro(x)

    assert await execute(lambda x: x * 2, 2) == 4  # noqa: PLR2004
    assert await execute(coro, 1) == 2  # noqa: PLR2004
    assert await execute(returns_awaitable, 2) == 3  # noqa: PLR2004
    main = threading.current_thread()
    assert await execute(threading.current_thread, use_thread=True) is not main


async def test_convenience_adders_build_their_configs(tmp_path: Path) -> None:
    import socket

    from pydantic import SecretStr

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    manager = EventManager()
    try:
        files = await manager.add_file_watch(str(tmp_path), extensions=[".md"])
        assert files.config.paths == [str(tmp_path)]
        assert files.config.name == "file_watch_0"
        hook = await manager.add_webhook("/hook", port=port, secret="s")
        assert isinstance(hook.config.secret, SecretStr)
        assert hook.config.host == "127.0.0.1"
        assert set(manager._sources) == {"file_watch_0", "webhook_1"}
    finally:
        await manager.cleanup()
    assert manager._sources == {}
