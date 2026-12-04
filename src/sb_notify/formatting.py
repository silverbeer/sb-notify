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

`compose_feed` is the compact layout for a fast-moving feed (`format =
"feed"`), on platforms whose `Style` has `code` and `subtext`: the title
plain with its `highlight` boxed, the body small, and an empty line after it
so posts that arrive together stay apart:

    title with `highlight`
    -# body · link
    <zero-width space>

Limits are measured in UTF-16 code units, which is how Telegram and Discord
count, so an emoji marker costs what the platform says it costs.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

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
# A line with only a zero-width space: chat apps trim blank lines at the end of
# a message, but keep this one, so it shows as a gap before the next post.
FEED_SPACER = "\u200b"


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
    # Feed layout only; a platform without them gets the compact layout.
    # `code` returns None when it cannot box this text literally.
    code: Callable[[str], str | None] | None = field(default=None)
    subtext: Callable[[str], str] | None = field(default=None)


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


def compose_feed(event: Event, style: Style, limit: int) -> str:
    """The event as a spaced feed item, at most `limit` UTF-16 units.

    The title is plain, not bold, with its `highlight` boxed by `style.code`;
    each body line goes through `style.subtext`, links on the last one. A
    title cut to `TITLE_MAX`, or a highlight `code` cannot box, is shown
    without the box. Falls back to `compose_compact` when the style has no
    `code` or `subtext`.
    """
    if style.code is None or style.subtext is None:
        return compose_compact(event, style, limit)
    title = truncate(" ".join(event.title.split()), TITLE_MAX)
    header = style.escape(title)
    if event.highlight and event.highlight in title:
        boxed = style.code(event.highlight)
        if boxed is not None:
            before, _, after = title.partition(event.highlight)
            header = f"{style.escape(before)}{boxed}{style.escape(after)}"

    body_lines = event.body.strip().splitlines() if event.body and event.body.strip() else []
    prefix = utf16_len(style.subtext(""))
    # Header, each line's subtext marker and newline, the spacer line.
    used = utf16_len(header) + (prefix + 1) * max(len(body_lines), 1) + 1 + utf16_len(FEED_SPACER)

    links: list[str] = []
    for label, url in event.links:
        line = style.link(label, url)
        cost = utf16_len(line) + utf16_len(FOOTER_SEPARATOR)
        if used + cost <= limit:
            links.append(line)
            used += cost

    lines: list[str] = []
    budget = limit - used
    if body_lines and budget > utf16_len(ELLIPSIS):
        # Fitted as one text so a cut lands at the end, never mid-escape.
        fitted = _fit("\n".join(line.strip() for line in body_lines), budget, style.escape)
        lines = fitted.split("\n")
    if links:
        last = FOOTER_SEPARATOR.join([lines.pop(), *links] if lines else links)
        lines.append(last)
    return "\n".join([header, *(style.subtext(line) for line in lines), FEED_SPACER])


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
