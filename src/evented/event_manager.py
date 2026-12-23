"""Event manager for handling multiple event sources."""

import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import wraps
import inspect
import itertools
from typing import TYPE_CHECKING, Any, Self

from pydantic import SecretStr

from evented.event_data import EventData, FunctionResultEventData
from evented.helpers import execute, run_background
from evented.log import get_logger
from evented.now import get_now
from evented_config import EmailConfig, FileWatchConfig, TimeEventConfig, WebhookConfig


if TYPE_CHECKING:
    from collections.abc import Coroutine, Sequence
    from datetime import datetime, timedelta

    from evented.base import EventSource
    from evented.timed_watcher import TimeEventSource
    from evented_config import EventConfig


logger = get_logger(__name__)


type EventCallback = Callable[[EventData], Awaitable[None] | None]


class EventManager:
    """Manages multiple event sources and their lifecycles."""

    def __init__(
        self,
        configs: list[EventConfig] | None = None,
        event_callbacks: list[EventCallback] | None = None,
        enable_events: bool = True,
    ) -> None:
        """Initialize event manager.

        Args:
            configs: List of event configurations (disabled ones are not started)
            event_callbacks: List of event callbacks
            enable_events: Whether to enable event processing
        """
        self.configs = configs or []
        self.enabled = enable_events
        self._sources: dict[str, EventSource] = {}
        self._starting: set[str] = set()
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._name_counter = itertools.count()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._callbacks = list(event_callbacks or [])
        self._observers = defaultdict[str, list[EventObserver]](list)

    def add_callback(self, callback: EventCallback) -> None:
        """Register an event callback."""
        self._callbacks.append(callback)

    def remove_callback(self, callback: EventCallback) -> None:
        """Remove a previously registered callback."""
        self._callbacks.remove(callback)

    def _new_name(self, prefix: str) -> str:
        """Return an unused source name (a count of the sources collides after removals)."""
        while (name := f"{prefix}_{next(self._name_counter)}") in self._sources:
            pass
        return name

    async def emit_event(self, event: EventData) -> None:
        """Emit event to all callbacks.

        Callbacks run one after another, in registration order: an async callback is
        awaited before the next one starts (they are not run concurrently), so a slow
        callback delays the others and the source's next event. Other sources go on
        meanwhile, so an async callback may run several times at once.
        """
        if not self.enabled:
            return

        # A copy: a callback may remove itself (one-shot handlers).
        for callback in tuple(self._callbacks):
            try:
                result = callback(event)
                if isinstance(result, Awaitable):
                    await result
            except Exception:
                logger.exception(
                    "Error in event callback %r", getattr(callback, "__name__", "unknown")
                )

    async def add_file_watch(
        self,
        paths: str | Sequence[str],
        *,
        name: str | None = None,
        extensions: list[str] | None = None,
        ignore_paths: list[str] | None = None,
        recursive: bool = True,
        debounce: int = 1600,
    ) -> EventSource:
        """Add file system watch event source.

        Args:
            paths: Paths or patterns to watch
            name: Optional source name (default: generated from paths)
            extensions: File extensions to monitor
            ignore_paths: Paths to ignore
            recursive: Whether to watch subdirectories
            debounce: Minimum time between events (ms)
        """
        path_list = [paths] if isinstance(paths, str) else list(paths)
        config = FileWatchConfig(
            name=name or self._new_name("file_watch"),
            paths=path_list,
            extensions=extensions,
            ignore_paths=ignore_paths,
            recursive=recursive,
            debounce=debounce,
        )
        return await self.add_source(config)

    async def add_webhook(
        self,
        path: str,
        *,
        name: str | None = None,
        port: int = 8000,
        secret: str | SecretStr | None = None,
        host: str = "127.0.0.1",
        max_queue: int = 1000,
    ) -> EventSource:
        """Add webhook event source.

        Args:
            path: URL path to listen on
            name: Optional source name
            port: Port to listen on
            secret: Optional secret for request validation
            host: Interface to bind to (loopback by default)
            max_queue: Waiting events at most; further requests get HTTP 503
        """
        name = name or self._new_name("webhook")
        sec = SecretStr(secret) if isinstance(secret, str) else secret
        config = WebhookConfig(
            name=name, path=path, port=port, secret=sec, host=host, max_queue=max_queue
        )
        return await self.add_source(config)

    async def add_timed_event(
        self,
        schedule: str,
        prompt: str,
        *,
        name: str | None = None,
        timezone: str | None = None,
        skip_missed: bool = False,
    ) -> TimeEventSource:
        """Add time-based event source.

        Args:
            schedule: Cron expression (e.g. "0 9 * * 1-5" for weekdays at 9am)
            prompt: Prompt to send when triggered
            name: Optional source name
            timezone: Optional timezone (system default if None)
            skip_missed: Whether to skip missed executions
        """
        config = TimeEventConfig(
            name=name or self._new_name("timed"),
            schedule=schedule,
            prompt=prompt,
            timezone=timezone,
            skip_missed=skip_missed,
        )
        return await self.add_source(config)  # type: ignore

    async def add_email_watch(
        self,
        host: str,
        username: str,
        password: str,
        *,
        name: str | None = None,
        port: int = 993,
        folder: str = "INBOX",
        ssl: bool = True,
        check_interval: int = 60,
        mark_seen: bool = True,
        filters: dict[str, str] | None = None,
        max_size: int | None = None,
        state_file: str | None = None,
    ) -> EventSource:
        """Add email monitoring event source.

        Args:
            host: IMAP server hostname
            username: Email account username
            password: Account password or app password
            name: Optional source name
            port: Server port (default: 993 for IMAP SSL)
            folder: Mailbox to monitor
            ssl: Whether to use SSL/TLS
            check_interval: Seconds between checks
            mark_seen: Whether to mark processed emails as seen
            filters: Optional email filtering criteria
            max_size: Maximum email size in bytes
            state_file: JSON file to remember handled emails in across restarts
        """
        config = EmailConfig(
            name=name or self._new_name("email"),
            host=host,
            username=username,
            password=SecretStr(password),
            port=port,
            folder=folder,
            ssl=ssl,
            check_interval=check_interval,
            mark_seen=mark_seen,
            filters=filters or {},
            max_size=max_size,
            state_file=state_file,
        )
        return await self.add_source(config)

    async def add_source(self, config: EventConfig) -> EventSource:
        """Add and start a new event source.

        Args:
            config: Event source configuration

        Raises:
            ValueError: If source already exists or is invalid
        """
        logger.debug("Setting up event source: %s (%s)", config.name, config.type)
        from evented.base import EventSource

        if config.name in self._sources or config.name in self._starting:
            msg = f"Event source already exists: {config.name}"
            raise ValueError(msg)

        self._starting.add(config.name)
        try:
            source = EventSource.from_config(config)
            await source.__aenter__()
            self._sources[config.name] = source
            self._loop = asyncio.get_running_loop()
            # Start processing events
            name = f"event_processor_{config.name}"
            task = asyncio.create_task(self._process_events(source), name=name)
            self._tasks[config.name] = task
            logger.debug("Added event source: %s", config.name)
        except Exception as e:
            msg = f"Failed to add event source {config.name}"
            logger.exception(msg)
            raise RuntimeError(msg) from e
        else:
            return source
        finally:
            self._starting.discard(config.name)

    async def remove_source(self, name: str) -> None:
        """Stop and remove an event source.

        Args:
            name: Name of source to remove
        """
        # Stop the processing task first: a source whose events() doesn't end on exit
        # (webhook queue, a sleeping schedule) would otherwise keep it alive or emit once
        # more.
        if task := self._tasks.pop(name, None):
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if source := self._sources.pop(name, None):
            await source.__aexit__(None, None, None)
            logger.debug("Removed event source: %s", name)

    async def _process_events(self, source: EventSource) -> None:
        """Process events from a source.

        Args:
            source: Event source to process
        """
        try:
            # Get the async iterator from the coroutine
            async for event in source.events():
                if not self.enabled:
                    logger.debug("Event processing disabled, skipping event")
                    continue
                await self.emit_event(event)

        except asyncio.CancelledError:
            logger.debug("Event processing cancelled")
            raise

        except Exception:
            logger.exception("Error processing events")

    async def cleanup(self) -> None:
        """Clean up all event sources and tasks.

        The manager stays usable: entering it again starts the configured sources anew.

        A source that fails to stop does not keep the others running: its error is raised
        after all of them were stopped (several errors as an `ExceptionGroup`).
        """
        errors: list[Exception] = []
        for name in list(self._sources):
            try:
                await self.remove_source(name)
            except Exception as e:  # noqa: BLE001
                e.add_note(f"While stopping event source {name!r}")
                errors.append(e)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            msg = "Several event sources failed to stop"
            raise ExceptionGroup(msg, errors)

    async def __aenter__(self) -> Self:
        """Allow using manager as async context manager."""
        if not self.enabled:
            return self
        try:
            for trigger in self.configs:
                if trigger.enabled:
                    await self.add_source(trigger)
        except BaseException:
            # `async with` calls no __aexit__ when __aenter__ raises: stop what started.
            try:
                await self.cleanup()
            except Exception:
                logger.exception("Error while stopping the event sources already started")
            raise
        return self

    async def __aexit__(self, *exc: object):
        """Clean up when exiting context."""
        await self.cleanup()

    def track[T](
        self,
        event_name: str | None = None,
        **event_metadata: Any,
    ) -> (
        Callable[[Callable[..., Coroutine[Any, Any, T]]], Callable[..., Coroutine[Any, Any, T]]]
        | Callable[[Callable[..., T]], Callable[..., T]]
    ):
        """Track function calls as events.

        Args:
            event_name: Optional name for the event (defaults to function name)
            **event_metadata: Additional metadata to include with event

        Example:
            @event_manager.track("user_search")
            async def search_docs(query: str) -> list[Doc]:
                results = await search(query)
                return results  # This result becomes event data
        """

        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            name = event_name or getattr(func, "__name__", "unknown")
            assert isinstance(name, str)

            @wraps(func)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                start_time = get_now()
                meta = {"args": args, "kwargs": kwargs, **event_metadata}
                try:
                    result = await func(*args, **kwargs)
                    if self.enabled:
                        meta |= {"status": "success", "duration": get_now() - start_time}
                        event = FunctionResultEventData.create(name, result=result, metadata=meta)
                        await self.emit_event(event)
                except Exception as e:
                    if self.enabled:
                        dur = get_now() - start_time
                        meta |= {"status": "error", "error": str(e), "duration": dur}
                        event = FunctionResultEventData.create(name, result=str(e), metadata=meta)
                        await self.emit_event(event)
                    raise
                else:
                    return result

            @wraps(func)
            def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
                start_time = get_now()
                meta = {"args": args, "kwargs": kwargs, **event_metadata}
                try:
                    result = func(*args, **kwargs)
                    if self.enabled:
                        meta |= {"status": "success", "duration": get_now() - start_time}
                        event = FunctionResultEventData.create(name, result=result, metadata=meta)
                        run_background(self.emit_event(event), loop=self._loop)
                except Exception as e:
                    if self.enabled:
                        dur = get_now() - start_time
                        meta |= {"status": "error", "error": str(e), "duration": dur}
                        event = FunctionResultEventData.create(name, result=str(e), metadata=meta)
                        run_background(self.emit_event(event), loop=self._loop)
                    raise
                else:
                    return result

            return async_wrapper if inspect.iscoroutinefunction(func) else sync_wrapper

        return decorator

    def poll[T](
        self,
        event_type: str,
        interval: timedelta | None = None,
    ) -> (
        Callable[[Callable[..., Coroutine[Any, Any, T]]], Callable[..., Coroutine[Any, Any, T]]]
        | Callable[[Callable[..., T]], Callable[..., T]]
    ):
        """Decorator that emits a function's return value as an event.

        Each call of the decorated function emits a `FunctionResultEventData`
        with `source=event_type` and the return value as `result`.

        Args:
            event_type: Event source name for the emitted events
            interval: Optional polling interval (stored on the registered observer)

        Example:
            @event_manager.poll("disk_usage")
            async def check_disk() -> float:
                return shutil.disk_usage("/").used / shutil.disk_usage("/").total
        """

        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            observer = EventObserver(func, interval=interval)
            self._observers[event_type].append(observer)

            @wraps(func)
            async def wrapper(*args: Any, **kwargs: Any) -> Any:
                result = await execute(func, *args, **kwargs)
                # Convert result to event and emit
                if self.enabled:
                    typ = type(result).__name__
                    meta = {"type": "function_result", "result_type": typ}
                    event = FunctionResultEventData(result=result, source=event_type, metadata=meta)
                    await self.emit_event(event)
                return result

            return wrapper

        return decorator


@dataclass
class EventObserver:
    """Registered event observer."""

    callback: Callable[..., Any]
    interval: timedelta | None = None
    last_run: datetime | None = None

    async def __call__(self, event: EventData) -> None:
        """Handle an event."""
        try:
            await execute(self.callback, event)
        except Exception:
            logger.exception("Error in event observer")
