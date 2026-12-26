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


class ActionStyle(StrEnum):
    """How a button looks. Slack colours PRIMARY green and DANGER red; Telegram
    draws every button alike."""

    DEFAULT = "default"
    PRIMARY = "primary"
    DANGER = "danger"


# Telegram's callback_data is 1-64 bytes, the tightest of the platforms
# (https://core.telegram.org/bots/api#inlinekeyboardbutton).
CALLBACK_MAX_BYTES = 64
# Slack's button text is at most 75 characters, its actions block at most 25
# elements (https://docs.slack.dev/reference/block-kit/block-elements/button-element).
LABEL_MAX = 75
MAX_ACTIONS = 25
# Between action_id and payload in callback data. action_id cannot hold it.
CALLBACK_SEPARATOR = "|"
# The action of a button that already did its work (SB-2323): a press on it
# is answered and goes nowhere.
SETTLED_ACTION = "sb_notify.settled"
_URL = re.compile(r"^https?://\S+$")


@dataclass(frozen=True)
class Action:
    """A follow-up button on an event (SB-2322): the app says what can be done
    next, each sink draws it in its own platform's way.

    Exactly one of:

    - `action_id` (+ optional `payload`): a button that calls back. `action_id`
      is a dotted identifier namespaced by the app (`trd.run`,
      `mt.motw.approve`); `payload` says which thing (`NFLX`). Both travel
      inside the button as `callback_data` (`trd.run|NFLX`), so the receiver
      needs no state to read a press; together they fit in 64 bytes. An app
      with more to carry stores it itself and sends a key.
    - `url`: a button that opens a link. Needs no receiver.

    Platforms with no buttons show a `url` action as a link and leave a
    callback action out (it would do nothing there).
    """

    label: str
    action_id: str | None = None
    payload: str = ""
    url: str | None = None
    style: ActionStyle = ActionStyle.DEFAULT

    def __post_init__(self) -> None:
        if not isinstance(self.label, str) or not self.label.strip():
            raise ValueError("Action label must be a non-empty string")
        if len(self.label) > LABEL_MAX:
            raise ValueError(f"Action label must be at most {LABEL_MAX} characters")
        object.__setattr__(self, "style", ActionStyle(self.style))
        if not isinstance(self.payload, str):
            raise ValueError("Action payload must be a string")
        if (self.action_id is None) == (self.url is None):
            raise ValueError("Action needs exactly one of action_id or url")
        if self.url is not None:
            if not isinstance(self.url, str) or not _URL.fullmatch(self.url):
                raise ValueError("Action url must be an http(s) URL")
            if self.payload:
                raise ValueError("Action payload is for action_id buttons, not url ones")
            return
        if not isinstance(self.action_id, str) or not re.fullmatch(
            KIND_PATTERN, self.action_id, flags=re.ASCII
        ):
            raise ValueError("Action action_id must be a dotted identifier, e.g. 'trd.run'")
        size = len(self.callback_data.encode())
        if size > CALLBACK_MAX_BYTES:
            raise ValueError(
                f"Action action_id + payload is {size} bytes; at most "
                f"{CALLBACK_MAX_BYTES} fit in a button"
            )

    @property
    def callback_data(self) -> str:
        """What the button carries back: `action_id`, then `|payload` if any.
        Empty for a url action."""
        if self.action_id is None:
            return ""
        if not self.payload:
            return self.action_id
        return f"{self.action_id}{CALLBACK_SEPARATOR}{self.payload}"


def parse_callback_data(data: str) -> tuple[str, str]:
    """(action_id, payload) from a press's callback data; the inverse of
    `Action.callback_data`. Raises ValueError on data no Action wrote."""
    action_id, _, payload = data.partition(CALLBACK_SEPARATOR)
    if not re.fullmatch(KIND_PATTERN, action_id, flags=re.ASCII):
        raise ValueError("callback data does not start with an action_id")
    return action_id, payload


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
    # Follow-up buttons (SB-2322), in order. See Action.
    actions: tuple[Action, ...] = ()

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
        object.__setattr__(self, "actions", _actions(self.actions))
        object.__setattr__(self, "tags", MappingProxyType(dict(self.tags)))


def _links(links: Iterable[tuple[str, str]]) -> tuple[tuple[str, str], ...]:
    pairs = []
    for link in links:
        label, url = link
        if not isinstance(label, str) or not isinstance(url, str):
            raise ValueError("Event links must be (label, url) string pairs")
        pairs.append((label, url))
    return tuple(pairs)


def _actions(actions: Iterable[Action]) -> tuple[Action, ...]:
    chosen = tuple(actions)
    if any(not isinstance(action, Action) for action in chosen):
        raise ValueError("Event actions must be Action values")
    if len(chosen) > MAX_ACTIONS:
        raise ValueError(f"Event has more than {MAX_ACTIONS} actions")
    keys = [action.callback_data or action.url for action in chosen]
    if len(set(keys)) != len(keys):
        raise ValueError("Event actions must not repeat the same button")
    return chosen
