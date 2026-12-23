"""Remembers handled emails across restarts."""

import os
from pathlib import Path
import tempfile

from pydantic import BaseModel, ConfigDict, ValidationError


class _Mailbox(BaseModel):
    uidvalidity: int
    """UIDs only identify emails as long as the mailbox keeps this value."""

    handled: str = ""
    """UIDs as ranges, e.g. "1-500,503"."""


class _StateFile(BaseModel):
    # Strict: another JSON file given by mistake must not be overwritten.
    model_config = ConfigDict(extra="forbid")

    mailboxes: dict[str, _Mailbox]


class EmailState:
    """Handled UIDs of one mailbox in a JSON file, which several sources may share.

    Sources of different processes need files of their own.
    """

    def __init__(self, path: str | Path, key: str) -> None:
        """Initialize the state.

        Args:
            path: JSON file, created when first saved
            key: Identifies the source and its mailbox within the file
        """
        self.path = Path(path).expanduser()
        self.key = key

    def load(self, uidvalidity: int) -> set[str]:
        """The handled UIDs; none if the server numbered the mailbox anew.

        Raises:
            ValueError: The file is not a state file
        """
        mailbox = self._read().mailboxes.get(self.key)
        if mailbox is None or mailbox.uidvalidity != uidvalidity:
            return set()
        return _parse_ranges(mailbox.handled)

    def save(self, uidvalidity: int, uids: set[str]) -> None:
        """Replace the handled UIDs of this mailbox (atomically; others stay)."""
        state = self._read()
        state.mailboxes[self.key] = _Mailbox(uidvalidity=uidvalidity, handled=_format_ranges(uids))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix=f".{self.path.name}.", dir=self.path.parent)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                file.write(state.model_dump_json(indent=2))
                file.flush()
                os.fsync(file.fileno())  # else a power cut may leave an empty file
            Path(temporary).replace(self.path)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise

    def _read(self) -> _StateFile:
        try:
            return _StateFile.model_validate_json(self.path.read_bytes())
        except FileNotFoundError:
            return _StateFile(mailboxes={})
        except ValidationError as e:
            msg = f"{self.path} is not an evented email state file: {e}"
            raise ValueError(msg) from e


def _format_ranges(uids: set[str]) -> str:
    ranges: list[list[int]] = []
    for uid in sorted(map(int, uids)):
        if ranges and uid == ranges[-1][1] + 1:
            ranges[-1][1] = uid
        else:
            ranges.append([uid, uid])
    return ",".join(str(a) if a == b else f"{a}-{b}" for a, b in ranges)


def _parse_ranges(text: str) -> set[str]:
    uids: set[str] = set()
    for part in filter(None, text.split(",")):
        first, _, last = part.partition("-")
        uids.update(map(str, range(int(first), int(last or first) + 1)))
    return uids
