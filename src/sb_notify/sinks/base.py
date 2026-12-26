"""The contract every delivery platform implements.

A sink owns everything specific to one platform: what a valid destination
looks like, how text is escaped, what configuration it needs, and how a message
is sent. Adding a platform is a new module plus a line in `sb_notify/registry.py`.

Destination values are sensitive (a webhook URL is a credential, a chat id
says where to post) and must never appear in logs or in the messages of
exceptions raised here. Provider URLs are worse: a Telegram request URL holds
the bot token. Two things enforce that:

- `send` replaces every provider exception with a `DeliveryError` that names
  only the platform and the HTTP status, and drops the original from the
  traceback.
- httpx logs every request URL at INFO; while a sink is sending, a filter on
  the `httpx` logger cuts those URLs down to scheme and host.

Applications subclass a sink to add their own metadata (MT adds setup-UI text
and invite-link rules). Everything here is class-level configuration plus
methods, with no required constructor arguments, so such a subclass only
declares ClassVars.
"""

from __future__ import annotations

import dataclasses
import html
import logging
import re
from abc import ABC, abstractmethod
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, ClassVar

import httpx

from sb_notify.event import Action, Event, MessageFormat
from sb_notify.formatting import truncate, utf16_len
from sb_notify.markup import to_text


class Capability(StrEnum):
    """Optional features a platform supports. Callers degrade when one is absent."""

    THREADS = "threads"
    # Draws Event.actions as buttons (SB-2322). Without it, url actions become
    # links and callback actions are left out.
    BUTTONS = "buttons"


logger = logging.getLogger(__name__)


class NotificationConfigError(RuntimeError):
    """The sink is missing required config (e.g. a bot token)."""


class UnsupportedPlatformError(ValueError):
    """No sink is registered under this platform id."""


class InvalidDestinationError(ValueError):
    """A destination does not match the platform's format."""


class DeliveryError(RuntimeError):
    """A send failed. Safe to log.

    Provider errors can't be: an httpx error's text carries the request URL,
    which holds the Telegram bot token or a webhook's secret path.

    `retryable` says whether trying again later could work (rate limit, server
    error, network); `retry_after` is the provider's own wait, in seconds, when
    it gave one.
    """

    def __init__(
        self, message: str, retryable: bool = False, retry_after: float | None = None
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.retry_after = retry_after


class ProviderError(Exception):
    """The provider answered, but said the send failed (e.g. Telegram's ok=false).

    `response` is the provider's parsed body, which `classify_failure` reads
    for a rate-limit wait. Never surfaced: `send` turns it into DeliveryError.
    """

    def __init__(self, response: dict[str, Any]) -> None:
        super().__init__("provider rejected the message")
        self.response = response


def _seconds(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        seconds = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return seconds if seconds >= 0 else None


def _body_wait(body: object) -> float | None:
    if not isinstance(body, dict):
        return None
    parameters = body.get("parameters")
    nested = parameters.get("retry_after") if isinstance(parameters, dict) else None
    return _seconds(body.get("retry_after") or nested)


# 429 bodies that mean a quota is used up, not a rate limit (Resend's error
# `name`). The provider drops the message, and a retry fails the same way until
# the day or month resets, so they are final.
_QUOTA_EXHAUSTED = frozenset({"daily_quota_exceeded", "monthly_quota_exceeded"})


def classify_failure(exc: BaseException) -> tuple[bool, float | None]:
    """(retryable, retry_after seconds) for a provider failure. Pure.

    Retryable: HTTP 429 and 5xx, timeouts and other transport errors, and a
    provider error body that names a wait (Discord's and Telegram's rate
    limits). Anything else, e.g. a deleted webhook (404), a bad chat ID
    (400) or a 429 saying a send quota is used up, will fail the same way
    again, so it is final.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        try:
            body = exc.response.json()
        except Exception:
            body = None
        wait = _seconds(exc.response.headers.get("Retry-After"))
        if wait is None:
            wait = _body_wait(body)
        if code == 429 and isinstance(body, dict) and body.get("name") in _QUOTA_EXHAUSTED:
            return False, wait
        return (code == 429 or code >= 500), wait
    if isinstance(exc, httpx.TransportError):
        return True, None
    wait = _body_wait(getattr(exc, "response", None))
    if wait is not None:
        return True, wait
    return False, None


@dataclass(frozen=True)
class DeliveryResult:
    """Outcome of a successful send; failures raise.

    `message_ref` is the provider's id for the posted message, or None when the
    provider does not return one (e.g. a webhook answering 204).
    """

    message_ref: str | None = None
    # The thread the message went into, when posted with `send_in_thread`.
    thread_ref: str | None = None


# The buttons of the event being sent, set by `send_event` around a
# Capability.BUTTONS sink's delivery and read where it builds its request, so
# every delivery path (layout, pre-rendered, plain-text fallback) carries them
# without each method growing a parameter that app subclasses would miss.
_ACTIONS: ContextVar[tuple[Action, ...]] = ContextVar("sb_notify_actions", default=())


def current_actions() -> tuple[Action, ...]:
    """The buttons to attach to the message being sent now; () for none."""
    return _ACTIONS.get()


def without_buttons(event: Event) -> tuple[Event, int]:
    """The event for a platform with no buttons, and how many actions were
    left out: url actions join the links (or the end of a pre-rendered
    message), callback actions are dropped, since they would do nothing.
    """
    urls = [(action.label, action.url) for action in event.actions if action.url is not None]
    dropped = len(event.actions) - len(urls)
    if event.message is None:
        return dataclasses.replace(event, links=event.links + tuple(urls), actions=()), dropped
    message = event.message
    if urls and event.message_format is MessageFormat.HTML:
        message += "\n\n" + " · ".join(
            f'<a href="{html.escape(url)}">{html.escape(label, quote=False)}</a>'
            for label, url in urls
        )
    elif urls:
        message += "\n\n" + "\n".join(f"{label}: {url}" for label, url in urls)
    return dataclasses.replace(event, message=message, actions=()), dropped


# Set while a sink's own request is in flight, so the log filter below touches
# only sb-notify's requests and leaves the host application's alone.
_SENDING: ContextVar[bool] = ContextVar("sb_notify_sending", default=False)


class _RedactRequestURLs(logging.Filter):
    """Cut the URL in httpx's 'HTTP Request: ...' line to scheme and host."""

    def filter(self, record: logging.LogRecord) -> bool:
        if _SENDING.get() and isinstance(record.args, tuple):
            record.args = tuple(
                f"{arg.scheme}://{arg.host}/[redacted]" if isinstance(arg, httpx.URL) else arg
                for arg in record.args
            )
        return True


def _install_url_redaction() -> None:
    logger = logging.getLogger("httpx")
    if not any(isinstance(f, _RedactRequestURLs) for f in logger.filters):
        logger.addFilter(_RedactRequestURLs())


_install_url_redaction()


class Sink(ABC):
    """A platform sb-notify can deliver to.

    `transport` replaces httpx's network transport, for tests
    (`httpx.MockTransport`) or a proxy; the default sends over the network.
    """

    id: ClassVar[str]
    label: ClassVar[str]
    # Anchors are required. For a webhook platform the pattern is also the
    # SSRF guard, because the sink POSTs to whatever destination it is given.
    # Kept to syntax Python and JavaScript read the same way, so an
    # application can reuse it in a browser form.
    destination_pattern: ClassVar[str]
    destination_error: ClassVar[str]
    capabilities: ClassVar[frozenset[Capability]] = frozenset()
    # Longest message the platform accepts, in UTF-16 code units.
    message_limit: ClassVar[int]
    timeout_seconds: ClassVar[float] = 10.0

    def __init__(self, *, transport: httpx.BaseTransport | None = None) -> None:
        self._transport = transport

    def validate_destination(self, destination: str) -> None:
        """Raise InvalidDestinationError unless `destination` fits this platform.

        ASCII mode keeps `\\d` and `\\w` identical to a browser's check.
        """
        if not re.fullmatch(self.destination_pattern, destination, flags=re.ASCII):
            raise InvalidDestinationError(self.destination_error)

    def check_config(self) -> None:  # noqa: B027 - optional hook; most platforms need no config
        """Raise NotificationConfigError if the platform cannot send right now."""

    @abstractmethod
    def format_event(self, event: Event) -> str:
        """The event as this platform's markup, escaped and within `message_limit`."""

    def format_compact(self, event: Event) -> str:
        """The event as a two-line feed item (`format = "compact"`).

        Platforms without a compact layout send the full one.
        """
        return self.format_event(event)

    def format_feed(self, event: Event) -> str:
        """The event as a spaced feed item (`format = "feed"`).

        Platforms without a feed layout send the compact one.
        """
        return self.format_compact(event)

    def send(self, destination: str, content: str) -> DeliveryResult:
        """Deliver plain text; the sink escapes it so it shows literally.

        Raises NotificationConfigError or DeliveryError.
        """
        return self._guarded(lambda: self._deliver(destination, content))

    def send_event(
        self, destination: str, event: Event, *, compact: bool = False, layout: str | None = None
    ) -> DeliveryResult:
        """Deliver `format_event(event)` as markup. Same errors as `send`.

        `layout` is a sink format: "compact" sends `format_compact(event)`,
        "feed" `format_feed(event)`. `compact=True` is the older spelling of
        `layout="compact"`.

        `event.actions` go as buttons on a Capability.BUTTONS platform; see
        `without_buttons` for the rest.
        """
        if event.actions and Capability.BUTTONS not in self.capabilities:
            event, dropped = without_buttons(event)
            if dropped:
                logger.info(
                    "%s has no buttons: left out %d action(s) of a %s event",
                    self.id,
                    dropped,
                    event.kind or event.source,
                )
        token = _ACTIONS.set(event.actions)
        try:
            return self._send_event(destination, event, compact=compact, layout=layout)
        finally:
            _ACTIONS.reset(token)

    def _send_event(
        self, destination: str, event: Event, *, compact: bool, layout: str | None
    ) -> DeliveryResult:
        if event.message is not None:
            # Pre-rendered (SB-2325): the caller's own words; no layout applies.
            return self._guarded(lambda: self._deliver_message(destination, event))
        layout = layout or ("compact" if compact else "full")
        if layout == "feed":
            text = self.format_feed(event)
        elif layout == "compact":
            text = self.format_compact(event)
        else:
            text = self.format_event(event)
        return self._guarded(lambda: self._deliver_formatted(destination, text))

    def format_message(self, event: Event) -> str | None:
        """An HTML `event.message` in this platform's markup; None = send it as text.

        Sinks override this; the default sends the plain text.
        """
        return None

    def _deliver_message(self, destination: str, event: Event) -> DeliveryResult:
        """Send a pre-rendered message. An HTML one goes as `format_message`, or,
        when the platform has no markup for it or it runs past `message_limit`,
        as its plain text cut to fit: a long message still arrives, and no tag
        is ever split.
        """
        message = event.message or ""
        if event.message_format is MessageFormat.HTML:
            formatted = self.format_message(event)
            if formatted is not None and utf16_len(formatted) <= self.message_limit:
                return self._deliver_formatted(destination, formatted)
            message = to_text(message)
        return self._deliver(destination, truncate(message, self.message_limit))

    def send_in_thread(
        self, destination: str, content: str, thread_ref: str | None, thread_name: str | None
    ) -> DeliveryResult:
        """Post plain text into a thread: a new one named `thread_name`, or `thread_ref`.

        Only for platforms with Capability.THREADS (NotImplementedError
        otherwise); the result carries the thread's id. Same errors as `send`.
        """
        if Capability.THREADS not in self.capabilities:
            raise NotImplementedError(f"{self.id} has no threads")
        return self._guarded(
            lambda: self._deliver_in_thread(destination, content, thread_ref, thread_name)
        )

    def _guarded(self, deliver: Callable[[], DeliveryResult]) -> DeliveryResult:
        """Run a provider call, replacing any failure with a safe DeliveryError.

        `from None` drops the provider exception from the traceback as well,
        since `logger.exception` would otherwise print its URL.
        """
        try:
            return deliver()
        except NotificationConfigError:
            raise
        except Exception as exc:
            detail = type(exc).__name__
            if isinstance(exc, httpx.HTTPStatusError):
                detail = f"HTTP {exc.response.status_code}"
            retryable, retry_after = classify_failure(exc)
            raise DeliveryError(
                f"{self.id} send failed: {detail}", retryable, retry_after
            ) from None

    def _post(
        self,
        url: str,
        payload: dict[str, Any],
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        """POST JSON and raise on a non-2xx answer. Redirects are not followed.

        `headers` carry credentials (an API key); httpx does not log them.
        """
        token = _SENDING.set(True)
        try:
            with httpx.Client(
                transport=self._transport, timeout=self.timeout_seconds, follow_redirects=False
            ) as client:
                response = client.post(url, json=payload, params=params, headers=headers)
        finally:
            _SENDING.reset(token)
        response.raise_for_status()
        return response

    @abstractmethod
    def _deliver(self, destination: str, content: str) -> DeliveryResult:
        """Send plain text. Exceptions are sanitized by `send`."""

    @abstractmethod
    def _deliver_formatted(self, destination: str, text: str) -> DeliveryResult:
        """Send text that is already this platform's markup. Sanitized by `send_event`."""

    def _deliver_in_thread(
        self, destination: str, content: str, thread_ref: str | None, thread_name: str | None
    ) -> DeliveryResult:
        raise NotImplementedError(f"{self.id} has no threads")
