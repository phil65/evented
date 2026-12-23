"""Email event source."""

import asyncio
from collections import Counter
import contextlib
import re
from typing import TYPE_CHECKING, Any, Self

from evented.base import EventSource
from evented.email_state import EmailState
from evented.event_data import EmailEventData
from evented.log import get_logger


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from types import TracebackType

    import aioimaplib

    from evented.event_data import EventData
    from evented_config import EmailConfig

logger = get_logger(__name__)

MAX_REFUSED_FETCHES = 3
"""Give up on an email after the server refused (NO / BAD) to send it this often."""


class EmailEventSource(EventSource):
    """Monitors email inbox for events."""

    def __init__(self, config: EmailConfig):
        self.config = config
        self._stop_event = asyncio.Event()
        self._client: aioimaplib.IMAP4 | None = None
        # UIDs delivered (or failed to parse) in this session: with mark_seen=False the
        # mails stay UNSEEN on the server, and a mail that can't be processed must not be
        # retried on every poll.
        self._handled_uids: set[str] = set()
        self._uidvalidity: int | None = None
        self._state: EmailState | None = None
        if config.state_file:
            mailbox = f"{config.username}@{config.host}:{config.port}/{config.folder}"
            self._state = EmailState(config.state_file, key=f"{config.name}: {mailbox}")
        self._fetch_failures = Counter[str]()
        self._entered = False
        self._connection_lost = False
        self._reconnect_needed = False

    async def __aenter__(self) -> Self:
        """Connect to email server with configured protocol."""
        self._stop_event.clear()
        if self._state:
            self._uidvalidity = None  # load the file again: it lacks interrupted emails
        self._client = await self._open()
        self._entered = True
        return self

    async def _open(self) -> aioimaplib.IMAP4:
        """Connect and log in (a failed login closes the connection again)."""
        import ssl

        import aioimaplib

        self._connection_lost = self._reconnect_needed = False

        def lost(_exc: Exception | None) -> None:
            if self._client is client:
                self._connection_lost = True

        # aioimaplib connects in the constructor. IMAP4_SSL takes no conn_lost_cb:
        # IMAP4 with an SSL context is the same client.
        ssl_context = ssl.create_default_context() if self.config.ssl else None
        client = aioimaplib.IMAP4(
            self.config.host,
            self.config.port,
            conn_lost_cb=lost,
            ssl_context=ssl_context,  # ty: ignore[invalid-argument-type]  # None: plain IMAP
        )
        try:
            await self._connect(client)
        except TimeoutError, asyncio.CancelledError:
            _close_connection(client)  # LOGOUT would time out too, or hold up the caller
            raise
        except BaseException:
            # A failed __aenter__ gets no __aexit__: don't leave the connection open.
            await self._logout(client)
            raise
        return client

    async def _logout(self, client: aioimaplib.IMAP4) -> None:
        """Log out if the server still answers, and close the connection in any case."""
        try:
            with contextlib.suppress(Exception):
                await client.logout()
        finally:
            _close_connection(client)

    async def _reconnect(self) -> aioimaplib.IMAP4:
        """Replace a lost or failing connection by a new one."""
        old, self._client = self._client, None
        if old is not None and not self._connection_lost:
            await self._logout(old)
        logger.info("Reconnecting to IMAP server %s", self.config.host)
        self._client = await self._open()
        return self._client

    async def _connect(self, client: aioimaplib.IMAP4) -> None:
        # After the greeting aioimaplib asks for the capabilities while holding its state
        # lock. Without an answer neither its timeout nor a cancellation gets past that
        # lock (Condition.wait() takes it again first): wait from outside, and release it.
        hello = asyncio.ensure_future(client.wait_hello_from_server())
        try:
            await asyncio.wait({hello}, timeout=client.timeout)
        finally:
            if not hello.done():
                _cancel_tasks(client)
                hello.cancel()
                await asyncio.gather(hello, return_exceptions=True)
        try:
            hello.result()  # raises connection errors
        except (TimeoutError, asyncio.CancelledError) as e:
            address = f"{self.config.host}:{self.config.port}"
            msg = f"IMAP server {address} did not answer within {client.timeout:g} seconds"
            raise TimeoutError(msg) from e
        response = await client.login(self.config.username, self.config.password.get_secret_value())
        if response.result != "OK":
            msg = f"IMAP login failed: {_text(response.lines)}"
            raise RuntimeError(msg)
        response = await client.select(_quote_folder(self.config.folder))
        if response.result != "OK":
            msg = f"Cannot select folder {self.config.folder!r}: {_text(response.lines)}"
            raise RuntimeError(msg)
        match = re.search(r"\[UIDVALIDITY (\d+)\]", _text(response.lines), re.IGNORECASE)
        uidvalidity = int(match[1]) if match else None
        if uidvalidity is None:
            # UIDs may mean other emails in the next session.
            self._uidvalidity = None
            if self._state:
                logger.warning(
                    "IMAP server %s gives no UIDVALIDITY: %s is not used",
                    self.config.host,
                    self._state.path,
                )
        elif uidvalidity != self._uidvalidity:
            # First connection, or the server numbered the emails anew.
            self._handled_uids = self._state.load(uidvalidity) if self._state else set()
            self._fetch_failures.clear()
            self._uidvalidity = uidvalidity

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Close connection and cleanup."""
        self._stop_event.set()
        client, self._client = self._client, None
        self._entered = False
        if client is None or self._connection_lost:
            return  # a lost connection would only time out
        try:
            await client.close()
            await client.logout()
        except Exception:
            logger.exception("Error during email client cleanup")
        finally:
            _close_connection(client)

    def _build_search_criteria(self) -> str:
        """Build IMAP search string from filters."""
        # UNSEEN in both modes: with mark_seen the delivered mails are flagged \Seen,
        # without it the session remembers their UIDs.
        criteria = ["UNSEEN"]

        for key, value in self.config.filters.items():
            match key.upper():
                case "FROM" | "SUBJECT" | "TO" as criterion:
                    criteria.append(f"{criterion} {_quote(value)}")
                case _:
                    logger.warning("Unsupported email filter: %s", key)

        return " ".join(criteria)

    def _process_email(self, email_bytes: bytes) -> EventData:
        from email import policy
        from email.message import EmailMessage
        from email.parser import BytesParser

        if self.config.max_size and len(email_bytes) > self.config.max_size:
            msg = f"Email exceeds size limit of {self.config.max_size} bytes"
            raise ValueError(msg)

        # The default policy decodes RFC 2047 headers and the body's charset.
        email_msg = BytesParser(policy=policy.default).parsebytes(email_bytes)
        assert isinstance(email_msg, EmailMessage)
        body = email_msg.get_body(preferencelist=("plain", "html"))
        try:
            content = body.get_content() if body is not None else ""
        except LookupError:  # a charset Python doesn't know
            payload = body.get_payload(decode=True) if body is not None else b""
            content = payload.decode(errors="replace") if isinstance(payload, bytes) else ""

        meta = {"date": email_msg["date"], "message_id": email_msg["message-id"]}
        return EmailEventData(
            source=self.config.name,
            subject=str(email_msg["subject"] or ""),
            sender=str(email_msg["from"] or ""),
            body=content,
            metadata=meta,
        )

    def _save_state(self, uid: str) -> None:
        if self._state is None or self._uidvalidity is None or uid not in self._handled_uids:
            return
        try:
            self._state.save(self._uidvalidity, self._handled_uids)
        except OSError, ValueError:
            logger.exception("Cannot save the email state to %s", self._state.path)

    async def _take_email(self, client: aioimaplib.IMAP4, uid: str) -> EventData | None:
        """Fetch an email and mark it seen; None if it can't be turned into an event.

        Raises when the fetch itself fails: the email is fetched again after reconnecting.
        """
        try:
            # Not RFC822, which sets \\Seen on the server: an email whose transfer breaks
            # off would never be found again.
            fetched = await client.uid("fetch", uid, "(BODY.PEEK[])")
        except Exception:
            self._fetch_failures[uid] += 1
            raise
        if fetched.result != "OK":
            self._fetch_failures[uid] += 1
            logger.warning("Cannot fetch email %s: %s", uid, _text(fetched.lines))
            if self._fetch_failures[uid] >= MAX_REFUSED_FETCHES:
                self._handled_uids.add(uid)
            return None
        self._handled_uids.add(uid)
        email_bytes = next(
            (bytes(line) for line in fetched.lines if isinstance(line, bytearray)), None
        )
        if email_bytes is None:  # deleted meanwhile
            return None
        event = None
        try:
            event = self._process_email(email_bytes)
        except Exception:
            logger.exception("Error processing email %s", uid)
        if self.config.mark_seen:
            try:
                await client.uid("store", uid, "+FLAGS", "(\\Seen)")
            except Exception:
                # Deliver it anyway: at worst it comes again after a restart.
                logger.exception("Cannot mark email %s as seen", uid)
                self._reconnect_needed = True
        return event

    async def _wait(self, seconds: float) -> None:
        """Sleep until the next check, or until the source is stopped."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._stop_event.wait(), seconds)

    async def events(self) -> AsyncGenerator[EventData]:
        """Monitor inbox and yield new email events."""
        if not self._entered:
            msg = "EmailEventSource must be entered before iterating events"
            raise RuntimeError(msg)
        while not self._stop_event.is_set():
            try:
                # Servers drop idle or long-lived connections: connect anew then.
                client = self._client
                if client is None or self._connection_lost or self._reconnect_needed:
                    client = await self._reconnect()
                response = await client.uid_search(self._build_search_criteria())
                if response.result != "OK":
                    msg = f"IMAP search failed: {_text(response.lines)}"
                    raise RuntimeError(msg)  # noqa: TRY301
                uids = response.lines[0].decode().split() if response.lines else []

                # Emails whose fetch failed before come last: one that always fails must
                # not hold up the others.
                for uid in sorted(uids, key=lambda uid: self._fetch_failures[uid]):
                    if uid in self._handled_uids:
                        continue
                    if event := await self._take_email(client, uid):
                        yield event
                    self._save_state(uid)
                    if self._reconnect_needed:
                        break

                await self._wait(self.config.check_interval)

            except Exception:
                logger.exception("Error checking emails")
                # A timed-out or failed command may leave the connection unusable:
                # the next check connects anew.
                self._reconnect_needed = True
                await self._wait(self.config.check_interval)


def _cancel_tasks(client: aioimaplib.IMAP4) -> None:
    if client.protocol is not None:
        for task in tuple(client.protocol.tasks):
            task.cancel()


def _close_connection(client: aioimaplib.IMAP4) -> None:
    """Close the socket: aioimaplib leaves it open when LOGOUT fails."""
    if client.protocol is not None and client.protocol.transport is not None:
        client.protocol.transport.close()


def _quote(value: str) -> str:
    """Quote a value as an IMAP quoted string."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _quote_folder(folder: str) -> str:
    """Quote a mailbox name if it needs it (`[Gmail]/All Mail`) and isn't quoted already."""
    if len(folder) > 1 and folder.startswith('"') and folder.endswith('"'):
        return folder
    return folder if re.fullmatch(r'[^\s(){%*"\\]+', folder) else _quote(folder)


def _text(lines: list[Any]) -> str:
    return " ".join(
        line.decode(errors="replace") if isinstance(line, (bytes, bytearray)) else str(line)
        for line in lines
    )
