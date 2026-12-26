"""What happened: the one value every caller hands to sb-notify.

An event says what happened, never where it goes. Routing config picks the
sinks; each sink formats the event for its platform (`Sink.format_event`).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType

# Dotted identifiers: `jt.disk`, `mt.invite_request`. One segment is allowed.
KIND_PATTERN = r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$"


class Level(StrEnum):
    """How bad it is. Compares by severity, not alphabetically."""

    INFO = "info"
    WARN = "warn"
    ERROR = "error"
    CRITICAL = "critical"

    @property
    def severity(self) -> int:
        return _SEVERITY[self]

    def _rank(self, other: object) -> int | None:
        if not isinstance(other, str):
            return None
        try:
            return Level(other).severity
        except ValueError:
            # Returning NotImplemented here would let str compare alphabetically.
            raise TypeError(f"cannot compare Level with {other!r}") from None

    def __lt__(self, other: str) -> bool:
        rank = self._rank(other)
        return NotImplemented if rank is None else self.severity < rank

    def __le__(self, other: str) -> bool:
        rank = self._rank(other)
        return NotImplemented if rank is None else self.severity <= rank

    def __gt__(self, other: str) -> bool:
        rank = self._rank(other)
        return NotImplemented if rank is None else self.severity > rank

    def __ge__(self, other: str) -> bool:
        rank = self._rank(other)
        return NotImplemented if rank is None else self.severity >= rank


_SEVERITY = {Level.INFO: 0, Level.WARN: 1, Level.ERROR: 2, Level.CRITICAL: 3}


class MessageFormat(StrEnum):
    """What an event's pre-rendered `message` is written in.

    TEXT shows literally on every platform. HTML is Telegram's HTML subset
    (b/strong, i/em, u/ins, s/strike/del, code, pre, a href, blockquote, with
    `&`, `<` and `>` in text escaped); each sink converts it to its own markup.
    """

    TEXT = "text"
    HTML = "html"


@dataclass(frozen=True)
class Event:
    """One notification. Immutable; `links` and `tags` are copied on creation.

    `level` also accepts its string value ("warn"), so a CLI or config value
    can be passed straight through; anything else raises ValueError.
    """

    source: str
    title: str
    level: Level = Level.INFO
    kind: str | None = None
    body: str | None = None
    dedupe_key: str | None = None
    links: tuple[tuple[str, str], ...] = ()
    # Not hashed: a mapping has no hash. Events still compare by tags.
    tags: Mapping[str, str] = field(default_factory=dict, hash=False)
    # A span of `title` a feed layout shows boxed, such as the score "4-0" in
    # "IFA 4-0 NEFC". Every other layout ignores it.
    highlight: str | None = None
    # The whole message, already written by the caller (SB-2325). When set,
    # sinks send it as-is instead of laying out title/body/links, and a
    # route's format does not apply; `title` still names the event (email
    # subject, digest line, logs).
    message: str | None = None
    message_format: MessageFormat = MessageFormat.TEXT

    def __post_init__(self) -> None:
        if not isinstance(self.source, str) or not self.source.strip():
            raise ValueError("Event source must be a non-empty string")
        if not isinstance(self.title, str) or not self.title.strip():
            raise ValueError("Event title must be a non-empty string")
        if self.kind is not None and not re.fullmatch(KIND_PATTERN, self.kind, flags=re.ASCII):
            raise ValueError("Event kind must be a dotted identifier, e.g. 'mt.invite_request'")
        if self.highlight is not None:
            highlight = " ".join(str(self.highlight).split())
            if not highlight or highlight not in " ".join(self.title.split()):
                raise ValueError("Event highlight must be a non-empty part of the title")
            object.__setattr__(self, "highlight", highlight)
        object.__setattr__(self, "level", Level(self.level))
        object.__setattr__(self, "message_format", MessageFormat(self.message_format))
        if self.message is not None and (
            not isinstance(self.message, str) or not self.message.strip()
        ):
            raise ValueError("Event message must be a non-empty string when given")
        if self.message is None and self.message_format is not MessageFormat.TEXT:
            raise ValueError("Event message_format needs a message")
        object.__setattr__(self, "links", _links(self.links))
        object.__setattr__(self, "tags", MappingProxyType(dict(self.tags)))


def _links(links: Iterable[tuple[str, str]]) -> tuple[tuple[str, str], ...]:
    pairs = []
    for link in links:
        label, url = link
        if not isinstance(label, str) or not isinstance(url, str):
            raise ValueError("Event links must be (label, url) string pairs")
        pairs.append((label, url))
    return tuple(pairs)
