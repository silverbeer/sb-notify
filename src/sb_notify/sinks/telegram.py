"""Telegram, through a bot whose token is in TELEGRAM_BOT_TOKEN."""

from __future__ import annotations

import os
import re
from typing import Any, ClassVar

from sb_notify.event import Event
from sb_notify.formatting import Style, compose, compose_compact
from sb_notify.sinks.base import DeliveryResult, NotificationConfigError, ProviderError, Sink

TOKEN_ENV = "TELEGRAM_BOT_TOKEN"
_API = "https://api.telegram.org/bot{token}/sendMessage"

# MarkdownV2's reserved characters, as in telegram-notify's `escape`:
# https://core.telegram.org/bots/api#markdownv2-style
_ESCAPE_CHARS = r"_*[]()~`>#+-=|{}.!\\"
_ESCAPE_RE = re.compile(f"([{re.escape(_ESCAPE_CHARS)}])")
# Inside the (...) of a link only ")" and "\" are special.
_URL_ESCAPE_RE = re.compile(r"([)\\])")


def escape(text: str) -> str:
    """Escape text for Telegram MarkdownV2 so it shows literally."""
    return _ESCAPE_RE.sub(r"\\\1", text)


def _link(label: str, url: str) -> str:
    return f"[{escape(label)}]({_URL_ESCAPE_RE.sub(r'\\\1', url)})"


STYLE = Style(escape=escape, bold=lambda text: f"*{text}*", link=_link)


class TelegramSink(Sink):
    id: ClassVar[str] = "telegram"
    label: ClassVar[str] = "Telegram"
    destination_pattern: ClassVar[str] = r"^(@\w+|-?\d+)$"
    destination_error: ClassVar[str] = (
        "Telegram destination must be a numeric chat_id (e.g. -1001234567890) or @channel"
    )
    message_limit: ClassVar[int] = 4096

    def check_config(self) -> None:
        if not os.getenv(TOKEN_ENV):
            raise NotificationConfigError(
                f"{TOKEN_ENV} is not set: cannot send Telegram notifications."
            )

    def format_event(self, event: Event) -> str:
        return compose(event, STYLE, self.message_limit)

    def format_compact(self, event: Event) -> str:
        return compose_compact(event, STYLE, self.message_limit)

    def _deliver(self, destination: str, content: str) -> DeliveryResult:
        return self._deliver_formatted(destination, escape(content))

    def _deliver_formatted(self, destination: str, text: str) -> DeliveryResult:
        self.check_config()
        url = _API.format(token=os.environ[TOKEN_ENV])
        payload = {"chat_id": destination, "text": text, "parse_mode": "MarkdownV2"}
        data: Any = self._post(url, payload).json()
        if not isinstance(data, dict) or not data.get("ok"):
            raise ProviderError(data if isinstance(data, dict) else {})
        result = data.get("result")
        message_id = result.get("message_id") if isinstance(result, dict) else None
        return DeliveryResult(message_ref=None if message_id is None else str(message_id))
