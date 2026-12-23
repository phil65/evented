import asyncio
import contextlib
from typing import TYPE_CHECKING, Any

from pydantic import SecretStr
import pytest

from evented.email_state import _format_ranges, _parse_ranges
from evented.email_watcher import EmailEventSource
from evented_config import EmailConfig


if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from aioimaplib.imap_testing_server import MockImapServer

    from evented.base import EventSource
    from evented.event_data import EmailEventData


USER = "user@example.com"


def _mock() -> Any:
    # The module calls asyncio.get_event_loop() at import (a default argument), which
    # fails without a running loop on Python >= 3.14: import it inside the tests.
    from aioimaplib import imap_testing_server

    return imap_testing_server


@pytest.fixture
async def imap(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[MockImapServer, int]]:
    mock = _mock()
    search = mock.ImapProtocol.search

    def search_unseen(self: Any, tag: str, *args: str) -> None:
        # The mock knows no UNSEEN: map it to the equivalent UNKEYWORD \Seen.
        mapped = [
            a for arg in args for a in (("UNKEYWORD", "\\Seen") if arg == "UNSEEN" else (arg,))
        ]
        search(self, tag, *mapped)

    monkeypatch.setattr(mock.ImapProtocol, "search", search_unseen)
    connection_made = mock.ImapProtocol.connection_made

    def fixed_uidvalidity(self: Any, transport: Any) -> None:
        # The mock takes the time of each connection: real servers keep the value.
        self.uidvalidity = getattr(server, "uidvalidity", 1)
        connection_made(self, transport)

    monkeypatch.setattr(mock.ImapProtocol, "connection_made", fixed_uidvalidity)
    server = mock.MockImapServer(loop=asyncio.get_running_loop())
    srv = await server.run_server(host="127.0.0.1", port=0)
    port = srv.sockets[0].getsockname()[1]
    yield server, port
    srv.close()
    await srv.wait_closed()


def _config(port: int, **kwargs: Any) -> EmailConfig:
    return EmailConfig(
        name="mail",
        host="127.0.0.1",
        port=port,
        username=USER,
        password=SecretStr("pw"),
        ssl=False,
        check_interval=1,
        **kwargs,
    )


async def _collect(source: EmailEventSource, count: int, timeout: float = 3) -> list[Any]:
    events: list[Any] = []

    async def run() -> None:
        async for event in source.events():
            events.append(event)
            if len(events) >= count:
                return

    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(run(), timeout)
    return events


async def test_delivers_an_email_and_marks_it_seen(imap: tuple[MockImapServer, int]) -> None:
    server, port = imap
    server.receive(
        _mock().Mail.create(
            [USER], mail_from="alice@example.com", subject="héllo", content="body text"
        )
    )
    async with EmailEventSource(_config(port)) as source:
        events = await _collect(source, 1)
        assert len(events) == 1
        event: EmailEventData = events[0]
        assert event.subject == "héllo"
        assert "alice@example.com" in event.sender
        assert event.body.strip() == "body text"
        # Marked seen: the next poll delivers nothing.
        assert await _collect(source, 1, timeout=1.5) == []


async def test_mark_seen_false_delivers_each_email_once(
    imap: tuple[MockImapServer, int],
) -> None:
    server, port = imap
    server.receive(_mock().Mail.create([USER], mail_from="a@example.com", subject="s", content="x"))
    async with EmailEventSource(_config(port, mark_seen=False)) as source:
        assert len(await _collect(source, 1)) == 1
        assert await _collect(source, 1, timeout=1.5) == []
    # Not flagged \Seen on the server.
    async with EmailEventSource(_config(port, mark_seen=False)) as source:
        assert len(await _collect(source, 1)) == 1


async def test_latin1_email_is_decoded(imap: tuple[MockImapServer, int]) -> None:
    server, port = imap
    server.receive(
        _mock().Mail.create(
            [USER], mail_from="a@example.com", subject="s", content="café", encoding="latin-1"
        )
    )
    async with EmailEventSource(_config(port)) as source:
        events = await _collect(source, 1)
    assert events[0].body.strip() == "café"


async def test_search_criteria() -> None:
    source = EmailEventSource(_config(1, filters={"from": 'a"b\\c', "subject": "hi"}))
    assert source._build_search_criteria() == 'UNSEEN FROM "a\\"b\\\\c" SUBJECT "hi"'
    assert EmailEventSource(_config(1))._build_search_criteria() == "UNSEEN"
    assert EmailEventSource(_config(1, mark_seen=False))._build_search_criteria() == "UNSEEN"


async def test_cancelling_the_event_iteration_propagates(
    imap: tuple[MockImapServer, int],
) -> None:
    _, port = imap
    async with EmailEventSource(_config(port)) as source:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(_drain(source), 0.3)


async def test_failed_enter_logs_out(
    imap: tuple[MockImapServer, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    server, port = imap

    def select_missing(self: Any, tag: str, *args: str) -> None:
        self.send_tagged_line(tag, "NO Mailbox does not exist")

    monkeypatch.setattr(_mock().ImapProtocol, "select", select_missing)
    source = EmailEventSource(_config(port, folder="Missing"))
    with pytest.raises(RuntimeError, match="Missing"):
        await source.__aenter__()
    # The connection was left open (logged in) before.
    await asyncio.wait_for(server.wait_state("LOGOUT", USER), 2)


async def test_reconnects_after_the_server_dropped_the_connection(
    imap: tuple[MockImapServer, int],
) -> None:
    # IMAP servers close idle or long-lived connections: the source logged the failed
    # search on every poll and never delivered an email again.
    server, port = imap
    async with EmailEventSource(_config(port)) as source:
        connection = server.get_connection(USER)
        connection.transport.close()
        server._server_state.connections.pop(USER)
        await asyncio.sleep(0.1)
        server.receive(
            _mock().Mail.create([USER], mail_from="a@example.com", subject="late", content="x")
        )
        events = await _collect(source, 1, timeout=4)
    assert [e.subject for e in events] == ["late"]


async def test_exit_after_a_dropped_connection_does_not_wait_for_timeouts(
    imap: tuple[MockImapServer, int],
) -> None:
    # CLOSE and LOGOUT on a dead connection waited for aioimaplib's 10 s command timeout.
    server, port = imap
    source = EmailEventSource(_config(port))
    await source.__aenter__()
    server.get_connection(USER).transport.close()
    await asyncio.sleep(0.1)
    await asyncio.wait_for(source.__aexit__(None, None, None), 2)


async def test_silent_server_times_out_with_a_message(monkeypatch: pytest.MonkeyPatch) -> None:
    import aioimaplib

    init = aioimaplib.IMAP4.__init__

    def quick(self: Any, *args: Any, **kwargs: Any) -> None:
        init(self, *args, timeout=0.2, **kwargs)

    monkeypatch.setattr(aioimaplib.IMAP4, "__init__", quick)
    disconnected = asyncio.Event()

    async def silent(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read()
        disconnected.set()
        writer.close()

    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    with pytest.raises(TimeoutError, match=f"127.0.0.1:{port} did not answer"):
        await asyncio.wait_for(EmailEventSource(_config(port)).__aenter__(), 5)
    await asyncio.wait_for(disconnected.wait(), 2)  # the connection was left open before
    server.close()


async def test_server_going_quiet_after_its_greeting_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Hung forever, uncancellable: aioimaplib waits for the capabilities holding a lock.
    import aioimaplib

    init = aioimaplib.IMAP4.__init__

    def quick(self: Any, *args: Any, **kwargs: Any) -> None:
        init(self, *args, timeout=0.2, **kwargs)

    monkeypatch.setattr(aioimaplib.IMAP4, "__init__", quick)
    disconnected = asyncio.Event()

    async def greeting_only(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"* OK IMAP4rev1 ready\r\n")
        await reader.read()
        disconnected.set()
        writer.close()

    server = await asyncio.start_server(greeting_only, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    with pytest.raises(TimeoutError, match="did not answer"):
        await asyncio.wait_for(EmailEventSource(_config(port)).__aenter__(), 5)
    await asyncio.wait_for(disconnected.wait(), 2)
    server.close()


async def test_failed_fetch_is_retried_after_the_other_emails(
    imap: tuple[MockImapServer, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The UID was remembered before the fetch: a timed-out fetch lost the email.
    import aioimaplib

    server, port = imap
    for subject in ("first", "second"):
        server.receive(
            _mock().Mail.create([USER], mail_from="a@example.com", subject=subject, content="x")
        )
    uid = aioimaplib.IMAP4.uid
    failures = iter([True])

    async def flaky(self: Any, command: str, *args: str) -> Any:
        if command == "fetch" and next(failures, False):
            raise aioimaplib.CommandTimeout(None)
        return await uid(self, command, *args)

    monkeypatch.setattr(aioimaplib.IMAP4, "uid", flaky)
    async with EmailEventSource(_config(port)) as source:
        events = await _collect(source, 2, timeout=5)
    assert [e.subject for e in events] == ["second", "first"]


async def test_email_is_delivered_when_marking_it_seen_fails(
    imap: tuple[MockImapServer, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    import aioimaplib

    server, port = imap
    server.receive(_mock().Mail.create([USER], mail_from="a@example.com", subject="s", content="x"))
    uid = aioimaplib.IMAP4.uid
    commands: list[tuple[str, ...]] = []

    async def no_store(self: Any, command: str, *args: str) -> Any:
        commands.append((command, *args))
        if command == "store":
            raise aioimaplib.CommandTimeout(None)
        return await uid(self, command, *args)

    monkeypatch.setattr(aioimaplib.IMAP4, "uid", no_store)
    async with EmailEventSource(_config(port)) as source:
        assert len(await _collect(source, 2, timeout=2.5)) == 1
    # Never RFC822: the server flags the email as seen before its transfer is complete.
    assert [c[2] for c in commands if c[0] == "fetch"] == ["(BODY.PEEK[])"]


async def test_unknown_charset_does_not_lose_the_email() -> None:
    raw = b"Subject: s\r\nContent-Type: text/plain; charset=unknown-8bit\r\n\r\ncaf\xc3\xa9"
    event = EmailEventSource(_config(1))._process_email(raw)
    assert event.to_prompt().endswith("café")


async def test_cancelling_the_start_does_not_wait_for_the_server() -> None:
    async def greeting_only(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"* OK IMAP4rev1 ready\r\n")
        await reader.read()
        writer.close()

    server = await asyncio.start_server(greeting_only, "127.0.0.1", 0)
    source = EmailEventSource(_config(server.sockets[0].getsockname()[1]))
    task = asyncio.create_task(source.__aenter__())
    await asyncio.sleep(0.2)
    task.cancel()
    done, _ = await asyncio.wait({task}, timeout=2)  # aioimaplib's timeout: 10 s
    assert done
    assert task.cancelled()
    server.close()


@pytest.mark.parametrize(("refusals", "delivered"), [(1, 1), (99, 0)])
async def test_refused_fetch_is_retried_a_few_times(
    imap: tuple[MockImapServer, int],
    monkeypatch: pytest.MonkeyPatch,
    refusals: int,
    delivered: int,
) -> None:
    import aioimaplib

    server, port = imap
    server.receive(_mock().Mail.create([USER], mail_from="a@example.com", subject="s", content="x"))
    uid = aioimaplib.IMAP4.uid
    fetches = 0

    async def refusing(self: Any, command: str, *args: str) -> Any:
        nonlocal fetches
        if command == "fetch":
            fetches += 1
            if fetches <= refusals:
                return aioimaplib.Response("NO", [b"[SERVERBUG] try again"])
        return await uid(self, command, *args)

    monkeypatch.setattr(aioimaplib.IMAP4, "uid", refusing)
    async with EmailEventSource(_config(port)) as source:
        source.config = source.config.model_copy(update={"check_interval": 0.05})
        assert len(await _collect(source, 1, timeout=1)) == delivered
    assert fetches == (2 if delivered else 3)


async def test_failed_flagging_ends_the_batch(
    imap: tuple[MockImapServer, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The connection may be unusable: the next email is fetched over a new one.
    import aioimaplib

    server, port = imap
    for subject in ("first", "second"):
        server.receive(
            _mock().Mail.create([USER], mail_from="a@example.com", subject=subject, content="x")
        )
    uid = aioimaplib.IMAP4.uid
    clients: list[object] = []

    async def no_store(self: Any, command: str, *args: str) -> Any:
        if command == "store":
            raise aioimaplib.CommandTimeout(None)
        clients.append(self)
        return await uid(self, command, *args)

    monkeypatch.setattr(aioimaplib.IMAP4, "uid", no_store)
    async with EmailEventSource(_config(port)) as source:
        events = await _collect(source, 2, timeout=5)
    assert [e.subject for e in events] == ["first", "second"]
    assert clients[0] is not clients[1]


@pytest.mark.parametrize(
    ("folder", "sent"),
    [
        ("INBOX", "INBOX"),
        ("[Gmail] All Mail", '"[Gmail] All Mail"'),  # the mock rejects slashes
        ('"All Mail"', '"All Mail"'),
    ],
)
async def test_folder_names_are_quoted_when_needed(
    imap: tuple[MockImapServer, int], monkeypatch: pytest.MonkeyPatch, folder: str, sent: str
) -> None:
    _, port = imap
    selected: list[str] = []
    select = _mock().ImapProtocol.select

    def record(self: Any, tag: str, *args: str) -> None:
        selected.append(" ".join(args))
        select(self, tag, *args)

    monkeypatch.setattr(_mock().ImapProtocol, "select", record)
    async with EmailEventSource(_config(port, folder=folder)):
        pass
    assert selected == [sent]


def _receive(server: MockImapServer, *subjects: str) -> None:
    for subject in subjects:
        server.receive(
            _mock().Mail.create([USER], mail_from="a@example.com", subject=subject, content="x")
        )


async def _subjects(config: EmailConfig, count: int, timeout: float = 0.5) -> list[str]:
    async with EmailEventSource(config) as source:
        return [e.subject for e in await _collect(source, count, timeout=timeout)]


async def test_state_file_remembers_emails_across_restarts(
    imap: tuple[MockImapServer, int], tmp_path: Path
) -> None:
    server, port = imap
    path = tmp_path / "new" / "state.json"
    config = _config(port, mark_seen=False, state_file=str(path))
    _receive(server, "one", "two")
    # One more than there are: the consumer has to ask for the next email.
    assert await _subjects(config, 3) == ["one", "two"]
    _receive(server, "three")
    assert await _subjects(config, 3) == ["three"]
    # Another source keeps its own list in the same file.
    other = config.model_copy(update={"name": "other"})
    assert await _subjects(other, 4) == ["one", "two", "three"]
    assert await _subjects(config, 1) == []
    assert "pw" not in path.read_text()


async def test_interrupted_email_is_delivered_again(
    imap: tuple[MockImapServer, int], tmp_path: Path
) -> None:
    server, port = imap
    config = _config(port, mark_seen=False, state_file=str(tmp_path / "state.json"))
    _receive(server, "one", "two")
    assert await _subjects(config, 2) == ["one", "two"]  # stops while handling "two"
    assert await _subjects(config, 2) == ["two"]


async def test_new_uidvalidity_forgets_the_handled_uids(
    imap: tuple[MockImapServer, int], tmp_path: Path
) -> None:
    server, port = imap
    config = _config(port, mark_seen=False, state_file=str(tmp_path / "state.json"))
    _receive(server, "one")
    assert await _subjects(config, 2) == ["one"]
    server.uidvalidity = 2  # type: ignore[attr-defined]
    assert await _subjects(config, 2) == ["one"]


async def test_entering_again_delivers_an_interrupted_email(
    imap: tuple[MockImapServer, int], tmp_path: Path
) -> None:
    server, port = imap
    _receive(server, "one", "two")
    source = EmailEventSource(
        _config(port, mark_seen=False, state_file=str(tmp_path / "state.json"))
    )
    async with source:
        assert len(await _collect(source, 2)) == 2  # noqa: PLR2004  # stops at "two"
    async with source:
        assert [e.subject for e in await _collect(source, 2, timeout=0.5)] == ["two"]


async def test_state_file_is_not_used_without_uidvalidity(
    imap: tuple[MockImapServer, int],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    server, port = imap
    send = _mock().ImapProtocol.send_untagged_line

    def without_uidvalidity(self: Any, line: str, *args: Any, **kwargs: Any) -> None:
        if "UIDVALIDITY" not in line:
            send(self, line, *args, **kwargs)

    monkeypatch.setattr(_mock().ImapProtocol, "send_untagged_line", without_uidvalidity)
    path = tmp_path / "state.json"
    config = _config(port, mark_seen=False, state_file=str(path))
    _receive(server, "one")
    assert await _subjects(config, 2) == ["one"]
    assert await _subjects(config, 2) == ["one"]
    assert not path.exists()
    assert "gives no UIDVALIDITY" in caplog.text


@pytest.mark.parametrize("content", ["not json", "{}", '{"token": "x"}'])
async def test_other_file_as_state_file_fails_the_start(
    imap: tuple[MockImapServer, int], tmp_path: Path, content: str
) -> None:
    path = tmp_path / "state.json"
    path.write_text(content)
    with pytest.raises(ValueError, match=r"state\.json is not an evented email state file"):
        await _subjects(_config(imap[1], state_file=str(path)), 1)
    assert path.read_text() == content


def test_uid_ranges() -> None:
    uids = {"1", "2", "3", "7", "9", "10"}
    assert _format_ranges(uids) == "1-3,7,9-10"
    assert _parse_ranges("1-3,7,9-10") == uids
    assert _parse_ranges(_format_ranges(set())) == set()


async def _drain(source: EventSource) -> None:
    async for _ in source.events():
        pass
