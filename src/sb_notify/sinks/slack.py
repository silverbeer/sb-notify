"""Slack, through a per-channel incoming webhook. The default alert channel."""

from __future__ import annotations

import re
from typing import Any, ClassVar

from sb_notify.event import Action, ActionStyle, Event
from sb_notify.formatting import Style, compose, compose_compact
from sb_notify.markup import Target, render
from sb_notify.sinks.base import Capability, DeliveryResult, Sink, current_actions

# Slack parses <...> as links and mentions, so text containing "<!channel>"
# would ping the room. Ampersand first, or it would re-escape the other two.
_ESCAPES = (("&", "&amp;"), ("<", "&lt;"), (">", "&gt;"))
# Inside <url|label> a "|" or ">" would end the URL early.
_URL_ESCAPES = (("&", "&amp;"), ("<", "%3C"), (">", "%3E"), ("|", "%7C"), (" ", "%20"))


def escape(text: str) -> str:
    for char, entity in _ESCAPES:
        text = text.replace(char, entity)
    return text


def _link(label: str, url: str) -> str:
    for char, entity in _URL_ESCAPES:
        url = url.replace(char, entity)
    return f"<{url}|{escape(label)}>"


STYLE = Style(escape=escape, bold=lambda text: f"*{text}*", link=_link)

# A pre-rendered HTML message (SB-2325) as mrkdwn. Slack has no underline.
MARKUP = Target(
    escape=escape,
    bold=lambda text: f"*{text}*",
    italic=lambda text: f"_{text}_",
    underline=lambda text: text,
    strike=lambda text: f"~{text}~",
    code=lambda text: f"`{text}`",
    pre=lambda text: f"```{text}```",
    link=_link,
    quote=lambda text: "\n".join(f"> {line}" for line in text.split("\n")),
    code_escape=escape,
    rule="\x1e",  # a section break (SB-2328); never in escaped text
)
BREAK = "\x1e"


# A section block's text is at most 3000 characters
# (https://docs.slack.dev/reference/block-kit/blocks/section-block).
SECTION_LIMIT = 3000


def _sections(text: str, kind: str) -> list[dict[str, Any]]:
    """`text` as section blocks of at most SECTION_LIMIT, cut at line ends
    where it can be (a line longer than the limit is cut where it must)."""
    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        while len(line) > SECTION_LIMIT:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:SECTION_LIMIT])
            line = line[SECTION_LIMIT:]
        joined = f"{current}\n{line}" if current else line
        if len(joined) > SECTION_LIMIT:
            chunks.append(current)
            current = line
        else:
            current = joined
    if current.strip():
        chunks.append(current)
    return [{"type": "section", "text": {"type": kind, "text": chunk}} for chunk in chunks]


# A header block's text is plain_text of at most 150 characters
# (https://docs.slack.dev/reference/block-kit/blocks/header-block).
HEADER_LIMIT = 150
# A message holds at most 50 blocks.
BLOCK_LIMIT = 50
_BOLD_LINE = re.compile(r"^\*([^*\n]+)\*$")
_UNESCAPES = (("&lt;", "<"), ("&gt;", ">"), ("&amp;", "&"))


def _plain(text: str) -> str:
    for entity, char in _UNESCAPES:
        text = text.replace(entity, char)
    return text


def sectioned(text: str) -> list[dict[str, Any]]:
    """A message with section breaks (SB-2328) as Block Kit: each section its
    own section block(s), a divider between sections, and a first line that is
    bold and nothing else as a header block. Past BLOCK_LIMIT the dividers go
    first, then the text is sent as plain sections."""
    parts = [part.strip("\n") for part in text.split(BREAK)]
    parts = [part for part in parts if part.strip()]
    blocks: list[dict[str, Any]] = []
    if parts:
        first, _, rest = parts[0].partition("\n")
        match = _BOLD_LINE.match(first.strip())
        if match and len(_plain(match[1])) <= HEADER_LIMIT:
            blocks.append(
                {
                    "type": "header",
                    "text": {"type": "plain_text", "text": _plain(match[1]), "emoji": True},
                }
            )
            parts[0] = rest.strip("\n")
    for index, part in enumerate(parts):
        if not part.strip():
            continue
        if index and blocks:
            blocks.append({"type": "divider"})
        blocks.extend(_sections(part, "mrkdwn"))
    if len(blocks) > BLOCK_LIMIT:
        blocks = [b for b in blocks if b["type"] != "divider"]
    if len(blocks) > BLOCK_LIMIT:
        blocks = _sections(text.replace(BREAK, ""), "mrkdwn")
    return blocks[:BLOCK_LIMIT]


def _button(index: int, action: Action) -> dict[str, Any]:
    button: dict[str, Any] = {
        "type": "button",
        "text": {"type": "plain_text", "text": action.label, "emoji": True},
    }
    if action.url is not None:
        # Slack wants an action_id on every element; a link's is never read.
        button["action_id"] = f"sb_notify.link.{index}"
        button["url"] = action.url
    else:
        # Unique in the message (Event refuses a repeated button), and carries
        # the same `action_id|payload` a Telegram press does.
        button["action_id"] = action.callback_data
        button["value"] = action.payload or action.callback_data
    if action.style is not ActionStyle.DEFAULT:
        button["style"] = action.style.value
    return button


def with_buttons(payload: dict[str, Any], kind: str) -> dict[str, Any]:
    """`payload` with the current event's actions as Block Kit: the text in
    section blocks, then one actions block. `text` stays as the notification
    fallback. Presses need a Slack app with interactivity (the receiver,
    SB-2323); an incoming webhook only draws them.
    """
    actions = current_actions()
    text = payload["text"]
    if BREAK in text:
        blocks = sectioned(text)
        payload = {**payload, "text": text.replace(BREAK, "")}
        if actions:
            blocks = blocks[: BLOCK_LIMIT - 1]
            blocks.append(
                {"type": "actions", "elements": [_button(i, a) for i, a in enumerate(actions)]}
            )
        return {**payload, "blocks": blocks}
    if not actions:
        return payload
    blocks = _sections(text, kind)
    blocks.append({"type": "actions", "elements": [_button(i, a) for i, a in enumerate(actions)]})
    return {**payload, "blocks": blocks}


class SlackSink(Sink):
    id: ClassVar[str] = "slack"
    label: ClassVar[str] = "Slack"
    # Exact host and shape: the sink POSTs here, so this is the SSRF guard.
    destination_pattern: ClassVar[str] = (
        r"^https://hooks\.slack\.com/services/[A-Za-z0-9]+/[A-Za-z0-9]+/[A-Za-z0-9]+$"
    )
    destination_error: ClassVar[str] = "Slack destination must be an incoming webhook URL"
    # Slack cuts `text` off far later (40k); 4000 is its advice for readable
    # messages and keeps an alert a glance, not a scroll.
    message_limit: ClassVar[int] = 4000
    timeout_seconds: ClassVar[float] = 5.0
    # No Capability.THREADS: a webhook does not return the `ts` a thread needs.
    capabilities: ClassVar[frozenset[Capability]] = frozenset({Capability.BUTTONS})

    def format_event(self, event: Event) -> str:
        return compose(event, STYLE, self.message_limit)

    def format_compact(self, event: Event) -> str:
        return compose_compact(event, STYLE, self.message_limit)

    def format_message(self, event: Event) -> str | None:
        return render(event.message or "", MARKUP)

    def _deliver(self, destination: str, content: str) -> DeliveryResult:
        # mrkdwn off: plain text shows literally, "*" and "_" included. In a
        # section that is plain_text, which Slack never parses.
        payload = with_buttons({"text": content, "mrkdwn": False}, "plain_text")
        self._post(destination, {**payload, "text": escape(content)})
        return DeliveryResult(message_ref=None)

    def _deliver_formatted(self, destination: str, text: str) -> DeliveryResult:
        self._post(destination, with_buttons({"text": text, "mrkdwn": True}, "mrkdwn"))
        return DeliveryResult(message_ref=None)
