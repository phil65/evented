"""Tests for time-based event source."""

import asyncio
from datetime import datetime, tzinfo
import time
from typing import TYPE_CHECKING, Any, override
import zoneinfo

import pytest

from evented import timed_watcher
from evented.timed_watcher import TimeEventSource, _SystemTimezone
from evented_config import TimeEventConfig


if TYPE_CHECKING:
    from evented.base import EventSource


@pytest.mark.asyncio
async def test_invalid_cron_expression_raises_error():
    """Test that invalid cron expressions are caught during context entry."""
    config = TimeEventConfig(
        name="invalid_cron",
        schedule="invalid cron expression",
        prompt="Should fail",
    )

    source = TimeEventSource(config)

    with pytest.raises(ValueError, match="Invalid cron expression"):
        async with source:
            pass


@pytest.mark.asyncio
async def test_valid_cron_expression_passes():
    """Test that valid cron expressions validate successfully."""
    config = TimeEventConfig(
        name="valid_cron",
        schedule="0 9 * * 1-5",  # 9 AM on weekdays
        prompt="Daily standup",
    )

    source = TimeEventSource(config)

    # Should not raise
    async with source:
        pass


@pytest.mark.asyncio
async def test_timezone_handling():
    """Test timezone is properly set during initialization."""
    import zoneinfo

    # Skip test if timezone data is not available (e.g., Windows CI)
    try:
        zoneinfo.ZoneInfo("UTC")
        timezone_name = "UTC"
    except zoneinfo.ZoneInfoNotFoundError:
        pytest.skip("Timezone data not available on this system")

    config = TimeEventConfig(
        name="tz_test",
        schedule="0 12 * * *",
        prompt="Lunch reminder",
        timezone=timezone_name,
    )

    source = TimeEventSource(config)
    assert source._tz is not None
    assert str(source._tz) == timezone_name


def test_no_timezone_uses_the_system_one():
    config = TimeEventConfig(
        name="no_tz",
        schedule="0 0 * * *",
        prompt="Midnight task",
    )

    source = TimeEventSource(config)
    assert isinstance(source._tz, _SystemTimezone)
    assert datetime.now(source._tz).utcoffset() == datetime.now().astimezone().utcoffset()


@pytest.mark.asyncio
async def test_stop_event_mechanism():
    """Test that stop event properly terminates event generation."""
    config = TimeEventConfig(
        name="stop_test",
        schedule="* * * * * *",  # Every second
        prompt="Quick test",
    )

    source = TimeEventSource(config)

    async with source:
        # Manually trigger stop
        source._stop_event.set()

        # Events should stop quickly
        events = []
        async for event in source.events():
            events.append(event)
            if len(events) >= 1:  # Should not reach this due to stop
                break

        # Should have no events due to immediate stop
        assert len(events) == 0


@pytest.mark.asyncio
async def test_event_data_structure():
    """Test that generated events have correct structure."""
    config = TimeEventConfig(
        name="structure_test",
        schedule="* * * * * *",  # Every second for quick test
        prompt="Test prompt content",
    )

    source = TimeEventSource(config)

    async with source:
        event = await asyncio.wait_for(anext(source.events()), timeout=2.0)

        # Verify event structure
        assert event.source == "structure_test"
        assert event.schedule == "* * * * * *"
        assert event.prompt == "Test prompt content"

        # Verify content contains key information
        content = event.to_prompt()
        assert "* * * * * *" in content
        assert "Test prompt content" in content


def test_complex_cron_expressions():
    """Test various complex but valid cron expressions validate."""
    valid_expressions = [
        "0 0 * * *",  # Daily at midnight
        "*/15 * * * *",  # Every 15 minutes
        "0 9-17 * * 1-5",  # Business hours on weekdays
        "0 0 1 * *",  # First day of month
        "0 0 * * 0",  # Sundays
        "30 2 * * 1",  # Mondays at 2:30 AM
    ]

    for schedule in valid_expressions:
        config = TimeEventConfig(
            name=f"test_{schedule.replace(' ', '_').replace('*', 'star')}",
            schedule=schedule,
            prompt="Test",
        )

        source = TimeEventSource(config)

        # Should initialize without error
        assert source.config.schedule == schedule


def test_invalid_cron_expressions():
    """Test various invalid cron expressions are rejected."""
    invalid_expressions = [
        "60 * * * *",  # Invalid minute (0-59)
        "* 25 * * *",  # Invalid hour (0-23)
        "* * 32 * *",  # Invalid day (1-31)
        "* * * 13 *",  # Invalid month (1-12)
        "* * * * 8",  # Invalid day of week (0-7, but 7=0)
        "not a cron",  # Invalid format
        "",  # Empty string
        "* * *",  # Too few fields
    ]

    for schedule in invalid_expressions:
        config = TimeEventConfig(
            name="invalid_test",
            schedule=schedule,
            prompt="Test",
        )

        source = TimeEventSource(config)

        # Validation should happen in __aenter__
        with pytest.raises(ValueError):  # noqa: PT011
            asyncio.run(source.__aenter__())


async def test_cancelling_the_event_iteration_propagates() -> None:
    # The generator swallowed the CancelledError and ended normally, so an
    # asyncio.timeout() around the iteration never raised.
    config = TimeEventConfig(name="t", schedule="0 0 1 1 *", prompt="x")
    async with TimeEventSource(config) as source:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(_drain(source), 0.05)


def _berlin() -> zoneinfo.ZoneInfo:
    try:
        return zoneinfo.ZoneInfo("Europe/Berlin")
    except zoneinfo.ZoneInfoNotFoundError:
        pytest.skip("Timezone data not available on this system")


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs time.tzset()")
@pytest.mark.parametrize("schedule", ["0 9 * * *", "*/30 * * * *", "30 2 * * *"])
@pytest.mark.parametrize("start", [datetime(2026, 3, 28, 10), datetime(2026, 10, 24, 10)])
def test_system_timezone_follows_its_dst_rules(
    monkeypatch: pytest.MonkeyPatch, schedule: str, start: datetime
) -> None:
    from croniter import croniter

    berlin = _berlin()
    monkeypatch.setenv("TZ", "Europe/Berlin")
    time.tzset()
    try:
        runs = []
        for tz in (berlin, _SystemTimezone()):
            now, times = start.replace(tzinfo=tz), []
            for _ in range(60):
                now = croniter(schedule, now).get_next(datetime)
                times.append(now.isoformat())
            runs.append(times)
        assert runs[0] == runs[1]
    finally:
        monkeypatch.undo()
        time.tzset()


class _Clock:
    """Replaces the clock of `timed_watcher`: waiting advances it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, start: datetime) -> None:
        clock = self
        self.timestamp = start.timestamp()
        self.wake_early = 0.0

        class FakeDatetime(datetime):
            @classmethod
            @override
            def now(cls, tz: tzinfo | None = None) -> Any:
                return datetime.fromtimestamp(clock.timestamp, tz)

        async def wait_for(awaitable: Any, timeout: float) -> None:
            awaitable.close()
            clock.timestamp += timeout - clock.wake_early
            clock.wake_early = 0.0
            raise TimeoutError

        monkeypatch.setattr(timed_watcher, "datetime", FakeDatetime)
        monkeypatch.setattr(timed_watcher.asyncio, "wait_for", wait_for)


async def _fire_times(clock: _Clock, count: int, **kwargs: Any) -> list[str]:
    berlin = _berlin()
    config = TimeEventConfig(name="t", prompt="x", timezone="Europe/Berlin", **kwargs)
    times: list[str] = []
    async with TimeEventSource(config) as source:
        async for _ in source.events():
            times.append(datetime.fromtimestamp(clock.timestamp, berlin).strftime("%d. %H:%M:%S"))
            if len(times) == count:
                break
    return times


@pytest.mark.parametrize("skip_missed", [False, True])
@pytest.mark.parametrize(
    ("start", "expected"),
    [
        # An hour late (and skipped with skip_missed) before: the delay was the
        # difference of the wall times.
        (datetime(2026, 3, 28, 10), ["29. 09:00:00", "30. 09:00:00"]),
        # An hour early, then again at 9:00.
        (datetime(2026, 10, 24, 10), ["25. 09:00:00", "26. 09:00:00"]),
    ],
)
async def test_fires_on_time_across_dst_changes(
    monkeypatch: pytest.MonkeyPatch, start: datetime, expected: list[str], skip_missed: bool
) -> None:
    clock = _Clock(monkeypatch, start.replace(tzinfo=_berlin()))
    assert await _fire_times(clock, 2, schedule="0 9 * * *", skip_missed=skip_missed) == expected


async def test_waking_up_early_does_not_fire_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _Clock(monkeypatch, datetime(2026, 6, 1, 8, tzinfo=_berlin()))
    clock.wake_early = 0.01
    assert await _fire_times(clock, 2, schedule="0 9 * * *") == ["01. 09:00:00", "02. 09:00:00"]


async def _drain(source: EventSource) -> None:
    async for _ in source.events():
        pass
