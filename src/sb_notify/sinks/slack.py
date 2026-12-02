"""Slack, through a per-channel incoming webhook. The default alert channel."""

from __future__ import annotations

from typing import ClassVar

from sb_notify.event import Event
from sb_notify.formatting import Style, compose, compose_compact
from sb_notify.sinks.base import DeliveryResult, Sink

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

    def format_event(self, event: Event) -> str:
        return compose(event, STYLE, self.message_limit)

    def format_compact(self, event: Event) -> str:
        return compose_compact(event, STYLE, self.message_limit)

    def _deliver(self, destination: str, content: str) -> DeliveryResult:
        # mrkdwn off: plain text shows literally, "*" and "_" included.
        self._post(destination, {"text": escape(content), "mrkdwn": False})
        return DeliveryResult(message_ref=None)

    def _deliver_formatted(self, destination: str, text: str) -> DeliveryResult:
        self._post(destination, {"text": text, "mrkdwn": True})
        return DeliveryResult(message_ref=None)
