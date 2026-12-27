"""Email, through Resend's HTTP API. The fallback channel.

The API key is in RESEND_API_KEY and the sender address in
SB_NOTIFY_EMAIL_FROM (an address on a domain verified in Resend). The
destination is one or more recipient addresses, comma-separated.

The Sink contract carries one string per message, so an email's subject
travels as the text's first line. `format_event` writes that line as
`<marker> [LEVEL] source: title`; sending takes it, without the marker, as
the subject and also keeps it as the body's heading. Plain text from `send`
has no such line, so its subject is `sb-notify: ` plus the content's first
line. Every message goes as `text` plus a minimal HTML copy: escaped, with
paragraphs kept and bare http(s) URLs made into links that show their own
address, so no anchor text can disguise where it points.

Free-plan quota (100 a day, 3,000 a month, one per recipient) is enforced by
Resend with a 429 that `classify_failure` treats as final.
"""

from __future__ import annotations

import html
import os
import re
from dataclasses import replace
from typing import Any, ClassVar

from sb_notify.event import Event, MessageFormat
from sb_notify.formatting import LEVEL_MARKERS, Style, compose, truncate
from sb_notify.markup import Target, render, to_text
from sb_notify.sinks.base import DeliveryResult, NotificationConfigError, Sink

API_KEY_ENV = "RESEND_API_KEY"
FROM_ENV = "SB_NOTIFY_EMAIL_FROM"
_API = "https://api.resend.com/emails"

SUBJECT_MAX = 200
PLAIN_SUBJECT = "sb-notify"

# One address: no spaces, commas, quotes or angle brackets, and a dot in the
# domain. Deliberately loose; Resend has the final say on the address itself.
_ADDRESS = r"[^\s@,<>\"]+@[^\s@,<>\"]+\.[^\s@,<>\"]+"
# A URL in already-escaped HTML, minus punctuation that ends a sentence.
_URL = re.compile(r"https?://\S+?(?=[.,;:!?)]*(?:\s|$))")


def _link(label: str, url: str) -> str:
    return f"{' '.join(label.split())}: {url.replace(' ', '%20').replace(chr(10), '')}"


STYLE = Style(escape=lambda text: text, bold=lambda text: text, link=_link)


def recipients(destination: str) -> list[str]:
    return [address.strip() for address in destination.split(",")]


def subject_line(text: str) -> str:
    """The subject an email-formatted text carries: its first line, sans marker."""
    line = " ".join(text.split("\n", 1)[0].split())
    for marker in LEVEL_MARKERS.values():
        if line.startswith(marker):
            line = line[len(marker) :].lstrip()
            break
    return truncate(line, SUBJECT_MAX)


def to_html(text: str) -> str:
    """Plain text as minimal HTML: escaped, paragraphs and line breaks kept."""
    paragraphs = []
    for block in text.split("\n\n"):
        escaped = _URL.sub(lambda m: f'<a href="{m[0]}">{m[0]}</a>', html.escape(block))
        paragraphs.append(f"<p>{escaped.replace(chr(10), '<br>')}</p>")
    return "\n".join(paragraphs)


# A pre-rendered HTML message (SB-2325) rebuilt as HTML: only the subset's
# tags survive, every text and URL is escaped, and newlines become <br>.
MARKUP = Target(
    escape=lambda text: html.escape(text).replace("\n", "<br>\n"),
    bold=lambda text: f"<b>{text}</b>",
    italic=lambda text: f"<i>{text}</i>",
    underline=lambda text: f"<u>{text}</u>",
    strike=lambda text: f"<s>{text}</s>",
    code=lambda text: f"<code>{text}</code>",
    pre=lambda text: f"<pre>{text}</pre>",
    link=lambda label, url: f'<a href="{html.escape(url)}">{html.escape(label)}</a>',
    quote=lambda text: f"<blockquote>{text}</blockquote>",
    code_escape=html.escape,
    rule="<hr>",
)


class EmailSink(Sink):
    id: ClassVar[str] = "email"
    label: ClassVar[str] = "Email"
    destination_pattern: ClassVar[str] = rf"^{_ADDRESS}( *, *{_ADDRESS})*$"
    destination_error: ClassVar[str] = (
        "Email destination must be one or more addresses, comma-separated"
    )
    # Email has no practical length limit; this keeps a runaway log readable.
    message_limit: ClassVar[int] = 100_000

    def check_config(self) -> None:
        for name in (API_KEY_ENV, FROM_ENV):
            if not os.getenv(name):
                raise NotificationConfigError(
                    f"{name} is not set: cannot send email notifications."
                )

    def format_event(self, event: Event) -> str:
        title = " ".join(event.title.split())
        source = " ".join(event.source.split())
        heading = f"[{event.level.value.upper()}] {source}: {title}"
        return compose(replace(event, title=heading), STYLE, self.message_limit)

    def _deliver(self, destination: str, content: str) -> DeliveryResult:
        first = " ".join(content.split("\n", 1)[0].split())
        subject = truncate(f"{PLAIN_SUBJECT}: {first}" if first else PLAIN_SUBJECT, SUBJECT_MAX)
        return self._send(destination, subject, content)

    def _deliver_formatted(self, destination: str, text: str) -> DeliveryResult:
        return self._send(destination, subject_line(text), text)

    def _deliver_message(self, destination: str, event: Event) -> DeliveryResult:
        """A pre-rendered message (SB-2325): the event's title is the subject."""
        subject = truncate(" ".join(event.title.split()), SUBJECT_MAX)
        message = event.message or ""
        if event.message_format is MessageFormat.HTML:
            return self._send(destination, subject, to_text(message), render(message, MARKUP))
        return self._send(destination, subject, message)

    def _send(
        self, destination: str, subject: str, text: str, html_part: str | None = None
    ) -> DeliveryResult:
        self.check_config()
        payload = {
            "from": os.environ[FROM_ENV],
            "to": recipients(destination),
            "subject": subject,
            "text": text,
            "html": html_part if html_part is not None else to_html(text),
        }
        headers = {"Authorization": f"Bearer {os.environ[API_KEY_ENV]}"}
        response = self._post(_API, payload, headers=headers)
        try:
            data: Any = response.json()
        except ValueError:
            # Sent: a 2xx without the usual body must not read as a failure.
            data = None
        message_id = data.get("id") if isinstance(data, dict) else None
        return DeliveryResult(message_ref=None if message_id is None else str(message_id))
