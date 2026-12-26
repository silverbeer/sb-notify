"""Discord, through a per-channel webhook."""

from __future__ import annotations

import re
from typing import Any, ClassVar

import httpx

from sb_notify.event import Event
from sb_notify.formatting import Style, compose, compose_compact, compose_feed, defang_mentions
from sb_notify.markup import Target, render
from sb_notify.sinks.base import Capability, DeliveryResult, Sink

# Inline markup, plus "[" "]" so text cannot make a masked link that shows one
# URL and opens another. "<" stops <#channel> and <t:...> tags.
_INLINE = re.compile(r"([\\*_~`|\[\]()<])")
# Quote, heading and list markers only mean something at the start of a line.
_LINE_START = re.compile(r"^(\s*)([>#+-]|\d+(?=\.))", flags=re.MULTILINE)
_URL_ESCAPES = (("(", "%28"), (")", "%29"), (" ", "%20"), ("\n", ""))
# Sent with every message: Discord then pings nobody, whatever the text says.
# A second guard behind `escape`'s defanging, and the only one for `send`.
NO_MENTIONS: dict[str, list[str]] = {"parse": []}


def escape(text: str) -> str:
    """Markdown-literal text that cannot mention anyone."""
    text = _INLINE.sub(r"\\\1", defang_mentions(text))
    return _LINE_START.sub(r"\1\\\2", text)


def _link(label: str, url: str) -> str:
    for char, entity in _URL_ESCAPES:
        url = url.replace(char, entity)
    return f"[{escape(label)}]({url})"


def _code(text: str) -> str | None:
    """Inline code, which shows its text literally; None if it holds a backtick."""
    if "`" in text or not text.strip():
        return None
    return f"`{defang_mentions(text)}`"


STYLE = Style(
    escape=escape,
    bold=lambda text: f"**{text}**",
    link=_link,
    code=_code,
    # Discord's small grey "subtext" line.
    subtext=lambda text: f"-# {text}",
)


def _code_block(text: str) -> str:
    # A run of three backticks would close the block early.
    return f"```\n{defang_mentions(text).replace('```', '`\u200b``')}\n```"


# A pre-rendered HTML message (SB-2325) as Discord markdown.
MARKUP = Target(
    escape=escape,
    bold=lambda text: f"**{text}**",
    italic=lambda text: f"*{text}*",
    underline=lambda text: f"__{text}__",
    strike=lambda text: f"~~{text}~~",
    code=lambda text: _code(text) or escape(text),
    pre=_code_block,
    link=_link,
    quote=lambda text: "\n".join(f"> {line}" for line in text.split("\n")),
)


class DiscordSink(Sink):
    id: ClassVar[str] = "discord"
    label: ClassVar[str] = "Discord"
    destination_pattern: ClassVar[str] = r"^https://discord(app)?\.com/api/webhooks/\d+/[\w-]+$"
    destination_error: ClassVar[str] = "Discord destination must be a webhook URL"
    message_limit: ClassVar[int] = 2000
    # Threads: a webhook in a forum channel.
    capabilities: ClassVar[frozenset[Capability]] = frozenset({Capability.THREADS})

    def format_event(self, event: Event) -> str:
        return compose(event, STYLE, self.message_limit)

    def format_compact(self, event: Event) -> str:
        return compose_compact(event, STYLE, self.message_limit)

    def format_feed(self, event: Event) -> str:
        return compose_feed(event, STYLE, self.message_limit)

    def format_message(self, event: Event) -> str | None:
        return render(event.message or "", MARKUP)

    def _deliver(self, destination: str, content: str) -> DeliveryResult:
        # Discord-flavored markdown is permissive, so plain text goes as-is.
        return self._post_content(destination, content)

    def _deliver_formatted(self, destination: str, text: str) -> DeliveryResult:
        return self._post_content(destination, text)

    def _post_content(self, destination: str, content: str) -> DeliveryResult:
        # A webhook answers 204 with no body unless asked to wait.
        data = _json(
            self._post(destination, {"content": content, "allowed_mentions": NO_MENTIONS})
        )
        message_id = data.get("id")
        return DeliveryResult(message_ref=None if message_id is None else str(message_id))

    def _deliver_in_thread(
        self, destination: str, content: str, thread_ref: str | None, thread_name: str | None
    ) -> DeliveryResult:
        """POST to the webhook with wait=true so Discord returns the message.

        `thread_name` makes a new forum post (forum and media channels only);
        `thread_ref` posts into an existing one. A message posted in a thread
        carries the thread as its channel_id, which is how the new post's id
        comes back for follow-ups.
        """
        params: dict[str, str] = {"wait": "true"}
        body: dict[str, Any] = {"content": content, "allowed_mentions": NO_MENTIONS}
        if thread_ref:
            params["thread_id"] = thread_ref
        elif thread_name:
            body["thread_name"] = thread_name[:100]
        data = _json(self._post(destination, body, params=params))
        message_id = data.get("id")
        thread = data.get("channel_id") or thread_ref
        return DeliveryResult(
            message_ref=None if message_id is None else str(message_id),
            thread_ref=None if thread is None else str(thread),
        )


def _json(response: httpx.Response) -> dict[str, Any]:
    if not response.content:
        return {}
    data = response.json()
    return data if isinstance(data, dict) else {}
