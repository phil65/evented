"""Time-based event source for scheduling agent actions."""

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta, tzinfo
from typing import TYPE_CHECKING, Self, override

from evented.base import EventSource
from evented.event_data import TimeEventData


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from types import TracebackType

    from evented.event_data import EventData
    from evented_config import TimeEventConfig


class _SystemTimezone(tzinfo):
    """The system's timezone with its DST rules.

    `datetime.astimezone()` only attaches the current UTC offset, and naive datetimes
    leave croniter unaware of DST changes.
    """

    @override
    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        return dt.replace(tzinfo=None).astimezone().utcoffset() if dt else None

    @override
    def dst(self, dt: datetime | None) -> timedelta | None:
        return None

    @override
    def tzname(self, dt: datetime | None) -> str | None:
        return dt.replace(tzinfo=None).astimezone().tzname() if dt else None

    @override
    def fromutc(self, dt: datetime) -> datetime:
        local = dt.replace(tzinfo=UTC).astimezone()
        result = local.replace(tzinfo=self, fold=0)
        # Clocks going back: the same wall time a second time.
        return result if result.utcoffset() == local.utcoffset() else result.replace(fold=1)


def _seconds_between(start: datetime, end: datetime) -> float:
    """Elapsed seconds (subtracting datetimes of one timezone ignores DST changes)."""
    return end.timestamp() - start.timestamp()


class TimeEventSource(EventSource):
    """Generates events based on cron schedule."""

    def __init__(self, config: TimeEventConfig):
        import zoneinfo

        self.config = config
        self._stop_event = asyncio.Event()
        self._tz: tzinfo = (
            zoneinfo.ZoneInfo(config.timezone) if config.timezone else _SystemTimezone()
        )

    async def __aenter__(self) -> Self:
        """Validate cron expression."""
        from croniter import croniter

        self._stop_event.clear()
        try:
            now = datetime.now(self._tz)
            croniter(self.config.schedule, now)
        except Exception as e:
            msg = f"Invalid cron expression: {e}"
            raise ValueError(msg) from e
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Stop event generation."""
        self._stop_event.set()

    async def events(self) -> AsyncGenerator[EventData]:
        """Generate events based on schedule."""
        from croniter import croniter

        while not self._stop_event.is_set():
            now = datetime.now(self._tz)
            cron = croniter(self.config.schedule, now)
            next_run = cron.get_next(datetime)
            # Sleep until next run; wake up early when stopped instead of yielding one
            # more event.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), _seconds_between(now, next_run))
            if self._stop_event.is_set():
                break

            late = _seconds_between(next_run, datetime.now(self._tz))
            if late < 0:
                # The timer woke up early or the clock was set back: firing now would
                # fire a second time at next_run.
                continue
            # Skip if we missed the schedule and skip_missed is True
            if self.config.skip_missed and late > 1:
                continue

            yield TimeEventData(
                source=self.config.name,
                schedule=self.config.schedule,
                prompt=self.config.prompt,
            )
