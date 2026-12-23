import asyncio
import socket
from typing import TYPE_CHECKING

import pytest

from evented.event_data import WebhookEventData
from evented.event_manager import EventManager
from evented.webhook_watcher import WebhookEventSource
from evented_config import TimeEventConfig, WebhookConfig


if TYPE_CHECKING:
    from evented.event_data import EventData


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _processor_tasks() -> list[asyncio.Task[object]]:
    return [
        t
        for t in asyncio.all_tasks()
        if t.get_name().startswith("event_processor_") and not t.done()
    ]


async def test_cleanup_stops_every_processing_task() -> None:
    manager = EventManager()
    await manager.add_source(WebhookConfig(name="w1", port=_free_port(), path="/hook"))
    await manager.add_source(WebhookConfig(name="w2", port=_free_port(), path="/hook"))
    assert len(_processor_tasks()) == 2  # noqa: PLR2004
    await manager.cleanup()
    assert _processor_tasks() == []


async def test_removed_time_source_emits_nothing() -> None:
    events: list[EventData] = []
    manager = EventManager(event_callbacks=[events.append])
    await manager.add_source(TimeEventConfig(name="t", schedule="* * * * * *", prompt="tick"))
    await asyncio.sleep(0.1)
    await manager.remove_source("t")
    count = len(events)
    await asyncio.sleep(1.2)
    assert len(events) == count
    assert _processor_tasks() == []


async def test_manager_can_be_entered_again_after_cleanup() -> None:
    config = TimeEventConfig(name="t", schedule="0 0 1 1 *", prompt="x")
    manager = EventManager([config])
    async with manager:
        assert "t" in manager._sources
    async with manager:
        assert "t" in manager._sources
        assert manager.enabled


async def test_callback_removing_itself_does_not_skip_the_next() -> None:
    from evented.event_data import FunctionResultEventData

    manager = EventManager()
    calls: list[str] = []

    def once(event: EventData) -> None:
        calls.append("once")
        manager.remove_callback(once)

    manager.add_callback(once)
    manager.add_callback(lambda event: calls.append("other"))
    await manager.emit_event(FunctionResultEventData(source="s", result=1))
    assert calls == ["once", "other"]


async def test_generated_names_do_not_collide_after_removal() -> None:
    manager = EventManager()
    first = await manager.add_timed_event("0 0 1 1 *", "a")
    await manager.add_timed_event("0 0 1 1 *", "b")
    await manager.remove_source(first.config.name)
    await manager.add_timed_event("0 0 1 1 *", "c")  # raised "already exists"
    assert len(manager._sources) == 2  # noqa: PLR2004
    await manager.cleanup()


async def test_tracked_sync_function_keeps_its_emit_task() -> None:
    import gc

    from evented import helpers

    manager = EventManager()
    events: list[EventData] = []

    async def slow(event: EventData) -> None:
        await asyncio.sleep(0.05)
        events.append(event)

    manager.add_callback(slow)

    @manager.track("sync")
    def work() -> int:
        return 1

    work()
    assert helpers._background_tasks
    gc.collect()
    await asyncio.sleep(0.1)
    assert len(events) == 1


async def test_failed_enter_stops_the_sources_already_started() -> None:
    good = TimeEventConfig(name="good", schedule="0 0 1 1 *", prompt="x")
    bad = TimeEventConfig(name="bad", schedule="not a cron", prompt="x")
    manager = EventManager([good, bad])
    with pytest.raises(RuntimeError, match="bad"):
        async with manager:
            pass
    # `async with` never calls __aexit__ when __aenter__ raises.
    assert manager._sources == {}
    assert _processor_tasks() == []


async def test_disabled_configs_are_not_started() -> None:
    # One disabled config made entering the manager fail.
    off = TimeEventConfig(name="off", schedule="0 0 1 1 *", prompt="x", enabled=False)
    on = TimeEventConfig(name="on", schedule="0 0 1 1 *", prompt="x")
    async with EventManager([off, on]) as manager:
        assert list(manager._sources) == ["on"]


async def test_same_name_added_concurrently_is_refused() -> None:
    # Both sources started and the first was never stopped.
    manager = EventManager()
    configs = [WebhookConfig(name="same", port=_free_port(), path="/hook") for _ in range(2)]
    results = await asyncio.gather(*map(manager.add_source, configs), return_exceptions=True)
    assert isinstance(results[0], WebhookEventSource)
    assert isinstance(results[1], ValueError)
    await manager.cleanup()
    assert results[0].server is None


async def test_name_is_free_again_after_a_failed_start() -> None:
    manager = EventManager()
    with pytest.raises(RuntimeError):
        await manager.add_timed_event("not a cron", "x", name="t")
    await manager.add_timed_event("0 0 1 1 *", "x", name="t")
    await manager.cleanup()


@pytest.mark.parametrize("failing", [["a"], ["a", "b"]])
async def test_cleanup_stops_all_sources_when_some_fail(
    monkeypatch: pytest.MonkeyPatch, failing: list[str]
) -> None:
    manager = EventManager()
    stopped: list[str] = []
    for name in ("a", "b", "c"):
        source = await manager.add_timed_event("0 0 1 1 *", "x", name=name)

        async def stop(*_: object, name: str = name) -> None:
            stopped.append(name)
            if name in failing:
                raise OSError(name)

        monkeypatch.setattr(source, "__aexit__", stop)
    # One error is raised as it is, several as a group.
    expected = OSError if len(failing) == 1 else ExceptionGroup
    with pytest.raises(expected):
        await manager.cleanup()
    assert stopped == ["a", "b", "c"]
    assert manager._sources == {}
    assert _processor_tasks() == []


async def test_callers_callback_list_is_not_changed() -> None:
    callbacks = [lambda _event: None]
    EventManager(event_callbacks=callbacks).add_callback(print)
    assert len(callbacks) == 1


async def test_cancelled_webhook_start_stops_the_server() -> None:
    # The server task went on and kept the port bound.
    config = WebhookConfig(name="w", port=_free_port(), path="/hook")
    task = asyncio.create_task(WebhookEventSource(config).__aenter__())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with WebhookEventSource(config):  # the port is free
        pass


async def test_slow_callback_does_not_hold_up_other_sources() -> None:
    fast: list[EventData] = []
    release = asyncio.Event()

    async def callback(event: EventData) -> None:
        if event.source == "slow":
            await release.wait()
        else:
            fast.append(event)

    async with EventManager(event_callbacks=[callback]) as manager:
        slow = await manager.add_webhook("/hook", name="slow", port=_free_port())
        other = await manager.add_webhook("/hook", name="fast", port=_free_port())
        for source in (slow, other):
            assert isinstance(source, WebhookEventSource)
            for _ in range(2):
                source._queue.put_nowait(WebhookEventData(source=source.config.name, payload={}))
        await asyncio.sleep(0.1)
        assert len(fast) == 2  # noqa: PLR2004
        assert slow._queue.qsize() == 1  # one at a time, in order
        release.set()
