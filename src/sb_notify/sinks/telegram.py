"""Telegram, through a bot whose token is in TELEGRAM_BOT_TOKEN."""

from __future__ import annotations

import os
import re
from typing import Any, ClassVar

import httpx

from sb_notify.event import Event, MessageFormat
from sb_notify.formatting import Style, compose, compose_compact, truncate, utf16_len
from sb_notify.markup import to_text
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

    def __init__(
        self, *, transport: httpx.BaseTransport | None = None, token: str | None = None
    ) -> None:
        """`token` is for an app that holds its own bot token (direct send);
        without it the sink reads TELEGRAM_BOT_TOKEN at send time.
        """
        super().__init__(transport=transport)
        self._token = token

    def _bot_token(self) -> str | None:
        return self._token or os.getenv(TOKEN_ENV)

    def check_config(self) -> None:
        if not self._bot_token():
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
        return self._send_message(
            {"chat_id": destination, "text": text, "parse_mode": "MarkdownV2"}
        )

    def _deliver_message(self, destination: str, event: Event) -> DeliveryResult:
        """A pre-rendered message (SB-2325), with no link preview.

        HTML is Telegram's own, so it goes as written. Past the limit, or
        refused by Telegram as markup it cannot parse (HTTP 400), it goes again
        as its plain text: an alert that arrives unformatted beats one lost.
        Text goes with no parse mode at all, so nothing in it needs escaping.
        """
        message = event.message or ""
        base: dict[str, Any] = {"chat_id": destination, "disable_web_page_preview": True}
        if event.message_format is MessageFormat.HTML:
            if utf16_len(message) <= self.message_limit:
                try:
                    return self._send_message({**base, "text": message, "parse_mode": "HTML"})
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code != 400:
                        raise
            message = to_text(message)
        return self._send_message({**base, "text": truncate(message, self.message_limit)})

    def _send_message(self, payload: dict[str, Any]) -> DeliveryResult:
        self.check_config()
        url = _API.format(token=self._bot_token())
        data: Any = self._post(url, payload).json()
        if not isinstance(data, dict) or not data.get("ok"):
            raise ProviderError(data if isinstance(data, dict) else {})
        result = data.get("result")
        message_id = result.get("message_id") if isinstance(result, dict) else None
        return DeliveryResult(message_ref=None if message_id is None else str(message_id))
