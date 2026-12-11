import asyncio
from pathlib import PurePath
import sys
from typing import TYPE_CHECKING

import pytest

from evented.file_watcher import ExtensionFilter, FileSystemEventSource
from evented_config import FileWatchConfig


if TYPE_CHECKING:
    from pathlib import Path

    from evented.event_data import FileEventData


async def _changes_until(
    source: FileSystemEventSource, last: Path, write: list[Path], timeout: float = 10
) -> list[FileEventData]:
    """Write the files in order, collect events until `last` shows up."""
    events: list[FileEventData] = []

    async def collect() -> None:
        async for event in source.events():
            events.append(event)
            if event.path == str(last):
                return

    task = asyncio.create_task(collect())
    await asyncio.sleep(0.3)  # let the watcher start
    for path in write:
        path.write_text("x")
    await asyncio.wait_for(task, timeout)
    return events


async def test_reports_changes_with_their_type(tmp_path: Path) -> None:
    config = FileWatchConfig(name="f", paths=[str(tmp_path)], debounce=50)
    target = tmp_path / "a.txt"
    async with FileSystemEventSource(config) as source:
        events = await _changes_until(source, target, [target])
    assert events[-1].path == str(target)
    assert events[-1].type in {"added", "modified"}
    assert events[-1].source == "f"


async def test_extension_filter(tmp_path: Path) -> None:
    config = FileWatchConfig(name="f", paths=[str(tmp_path)], extensions=["md"], debounce=50)
    async with FileSystemEventSource(config) as source:
        events = await _changes_until(
            source, tmp_path / "b.md", [tmp_path / "a.txt", tmp_path / "b.md"]
        )
    assert [e.path for e in events] == [str(tmp_path / "b.md")]


async def test_ignore_paths_without_extensions(tmp_path: Path) -> None:
    # ignore_paths only took effect together with `extensions`.
    skip = tmp_path / "skip"
    skip.mkdir()
    config = FileWatchConfig(name="f", paths=[str(tmp_path)], ignore_paths=[str(skip)], debounce=50)
    keep = tmp_path / "keep.txt"
    async with FileSystemEventSource(config) as source:
        events = await _changes_until(source, keep, [skip / "a.txt", keep])
    assert all(not e.path.startswith(str(skip)) for e in events)


@pytest.mark.skipif(
    sys.platform == "darwin",
    reason="FSEvents reports a differently spelled path on CI runners (flaky in tag builds)",
)
async def test_default_ignores_without_filters(tmp_path: Path) -> None:
    # Without `extensions` / `ignore_paths` no filter at all was passed to watchfiles
    # (None disables its default filter): changes in .git or editor swap files
    # triggered events (and agent runs).
    git = tmp_path / ".git"
    git.mkdir()
    config = FileWatchConfig(name="f", paths=[str(tmp_path)], debounce=50)
    async with FileSystemEventSource(config) as source:
        events = await _changes_until(
            source, tmp_path / "a.txt", [git / "index", tmp_path / "a.txt.swp", tmp_path / "a.txt"]
        )
    assert {e.path for e in events} == {str(tmp_path / "a.txt")}


def test_extension_filter_normalizes_dots() -> None:
    from watchfiles import Change

    watch_filter = ExtensionFilter(["py", ".md"])
    assert watch_filter.extensions == (".py", ".md")
    # watchfiles splits paths on os.sep: build them with the platform's separator
    assert watch_filter(Change.modified, str(PurePath("x", "a.py")))
    assert not watch_filter(Change.modified, str(PurePath("x", "a.txt")))
    assert not watch_filter(Change.modified, str(PurePath("x", "__pycache__", "a.py")))


async def test_events_before_enter_raise() -> None:
    source = FileSystemEventSource(FileWatchConfig(name="f", paths=["."]))
    with pytest.raises(RuntimeError, match="not connected"):
        await anext(source.events())


async def test_enter_without_paths_raises() -> None:
    source = FileSystemEventSource(FileWatchConfig(name="f", paths=[]))
    with pytest.raises(ValueError, match="No paths"):
        await source.__aenter__()
