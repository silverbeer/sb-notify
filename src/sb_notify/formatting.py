"""Turn an Event into one platform's message text.

Each sink supplies a `Style` (how to escape, bold and link on its platform)
and its message limit; `compose` does the layout and the truncation, so every
platform lays an event out the same way:

    <marker> *title*

    body

    link
    link

    source · kind

`compose_compact` is the layout for a feed people read, not an alert an
operator acts on (a sink with `format = "compact"`): no marker, no footer,
and the links on the body's last line:

    *title*
    body · link · link

Limits are measured in UTF-16 code units, which is how Telegram and Discord
count, so an emoji marker costs what the platform says it costs.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from sb_notify.event import Event, Level

LEVEL_MARKERS: dict[Level, str] = {
    Level.INFO: "\u2139\ufe0f",  # information source
    Level.WARN: "⚠️",
    Level.ERROR: "🔴",
    Level.CRITICAL: "🚨",
}

ELLIPSIS = "…"
# A title is one line; past this it is a body, so it is cut regardless of limit.
TITLE_MAX = 256
FOOTER_SEPARATOR = " · "


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def defang_mentions(text: str) -> str:
    """Stop text from pinging anyone on Discord.

    A zero-width space after "@" keeps "@everyone", "@here" and "<@123>" in
    caller- or user-typed text from notifying a whole server (as MT does).
    """
    return text.replace("@", "@​")


def truncate(text: str, limit: int) -> str:
    """Plain text cut to `limit` UTF-16 units, ending in an ellipsis when cut."""
    if utf16_len(text) <= limit:
        return text
    return _fit(text, limit, lambda s: s)


@dataclass(frozen=True)
class Style:
    """One platform's markup. `escape` makes plain text literal."""

    escape: Callable[[str], str]
    bold: Callable[[str], str]
    link: Callable[[str, str], str]


def compose(event: Event, style: Style, limit: int) -> str:
    """The event as `style` markup, at most `limit` UTF-16 units.

    The footer (where the event came from) is never cut: it is reserved
    first. Links get room before the body does, since a run URL is worth more
    than the tail of a log; a link that cannot fit is dropped whole rather than
    cut, because half a link is broken markup. The body is cut before it is
    escaped, so an escape sequence is never split.
    """
    title = truncate(" ".join(event.title.split()), TITLE_MAX)
    header = f"{LEVEL_MARKERS[event.level]} {style.bold(style.escape(title))}"
    footer = style.escape(footer_text(event))
    used = utf16_len(header) + 2 + utf16_len(footer)

    links: list[str] = []
    for label, url in event.links:
        line = style.link(label, url)
        cost = utf16_len(line) + (2 if not links else 1)
        if used + cost <= limit:
            links.append(line)
            used += cost

    sections = [header]
    budget = limit - used - 2
    if event.body and event.body.strip() and budget > utf16_len(ELLIPSIS):
        sections.append(_fit(event.body.strip(), budget, style.escape))
    if links:
        sections.append("\n".join(links))
    sections.append(footer)
    return "\n\n".join(sections)


def compose_compact(event: Event, style: Style, limit: int) -> str:
    """The event as a two-line feed item, at most `limit` UTF-16 units.

    Same title, escaping and truncation rules as `compose`, without the level
    marker or the footer. Links follow the body on its last line, separated
    by `FOOTER_SEPARATOR`; a link that cannot fit is dropped whole.
    """
    title = truncate(" ".join(event.title.split()), TITLE_MAX)
    header = style.bold(style.escape(title))
    used = utf16_len(header)

    links: list[str] = []
    for label, url in event.links:
        line = style.link(label, url)
        cost = utf16_len(line) + utf16_len(FOOTER_SEPARATOR)
        if used + 1 + cost <= limit:
            links.append(line)
            used += cost

    body = ""
    budget = limit - used - 1
    if event.body and event.body.strip() and budget > utf16_len(ELLIPSIS):
        body = _fit(event.body.strip(), budget, style.escape)
    second = FOOTER_SEPARATOR.join([body, *links] if body else links)
    return f"{header}\n{second}" if second else header


def footer_text(event: Event) -> str:
    """Plain `source · kind`, or just `source`. Each part is capped like a title."""
    parts = [event.source, *([event.kind] if event.kind else [])]
    return FOOTER_SEPARATOR.join(truncate(part.strip(), TITLE_MAX) for part in parts)


def _fit(text: str, budget: int, escape: Callable[[str], str]) -> str:
    rendered = escape(text)
    if utf16_len(rendered) <= budget:
        return rendered
    # Longest prefix whose escaped form still fits: escaping a longer prefix
    # never renders shorter, so a binary search finds it.
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if utf16_len(escape(text[:mid].rstrip()) + ELLIPSIS) <= budget:
            low = mid
        else:
            high = mid - 1
    return escape(text[:low].rstrip()) + ELLIPSIS
