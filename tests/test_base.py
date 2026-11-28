"""The sink base: failure classification, sanitizing, log redaction, subclassing."""

from __future__ import annotations

import logging
from typing import ClassVar

import httpx
import pytest
from conftest import SLACK_URL, answer

from sb_notify import Event
from sb_notify.sinks import base
from sb_notify.sinks.base import (
    DeliveryError,
    DeliveryResult,
    InvalidDestinationError,
    NotificationConfigError,
    ProviderError,
    Sink,
    classify_failure,
)
from sb_notify.sinks.slack import SlackSink


def _status_error(
    status: int, *, headers: dict[str, str] | None = None, **kwargs: object
) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://provider.test/SECRET/send")
    response = httpx.Response(status, headers=headers, request=request, **kwargs)  # type: ignore[arg-type]
    return httpx.HTTPStatusError("boom", request=request, response=response)


class TestClassifyFailure:
    @pytest.mark.parametrize(
        ("status", "retryable"),
        [(400, False), (403, False), (404, False), (429, True), (500, True)],
    )
    def test_by_status(self, status: int, retryable: bool) -> None:
        assert classify_failure(_status_error(status)) == (retryable, None)

    def test_retry_after_header_wins(self) -> None:
        exc = _status_error(429, headers={"Retry-After": "4"}, json={"retry_after": 9})
        assert classify_failure(exc) == (True, 4.0)

    @pytest.mark.parametrize(
        ("body", "wait"),
        [
            ({"retry_after": 2.5}, 2.5),
            ({"parameters": {"retry_after": 6}}, 6.0),
            ({"retry_after": -1}, None),
            ({"retry_after": "soon"}, None),
            ({"retry_after": True}, None),
            ({"parameters": "x"}, None),
            ([1, 2], None),
        ],
    )
    def test_wait_from_the_body(self, body: object, wait: float | None) -> None:
        assert classify_failure(_status_error(429, json=body)) == (True, wait)

    @pytest.mark.parametrize("name", ["daily_quota_exceeded", "monthly_quota_exceeded"])
    def test_quota_exhausted_429_is_final(self, name: str) -> None:
        exc = _status_error(429, headers={"Retry-After": "60"}, json={"name": name})
        assert classify_failure(exc) == (False, 60.0)

    def test_other_named_429_is_retryable(self) -> None:
        assert classify_failure(_status_error(429, json={"name": "rate_limit_exceeded"})) == (
            True,
            None,
        )

    def test_unparseable_body(self) -> None:
        assert classify_failure(_status_error(503, text="<html>")) == (True, None)

    def test_transport_errors_are_retryable(self) -> None:
        assert classify_failure(httpx.ReadTimeout("slow")) == (True, None)
        assert classify_failure(httpx.ConnectError("down")) == (True, None)

    def test_provider_body_with_a_wait(self) -> None:
        assert classify_failure(ProviderError({"parameters": {"retry_after": 5}})) == (True, 5.0)

    def test_anything_else_is_final(self) -> None:
        assert classify_failure(ProviderError({"ok": False})) == (False, None)
        assert classify_failure(ValueError("x")) == (False, None)


class TestDeliveryError:
    def test_defaults(self) -> None:
        exc = DeliveryError("x")
        assert (exc.retryable, exc.retry_after) == (False, None)


class _Broken(Sink):
    id: ClassVar[str] = "broken"
    label: ClassVar[str] = "Broken"
    destination_pattern: ClassVar[str] = r"^x$"
    destination_error: ClassVar[str] = "must be x"
    message_limit: ClassVar[int] = 10

    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error = error

    def format_event(self, event: Event) -> str:
        return event.title

    def _deliver(self, destination: str, content: str) -> DeliveryResult:
        raise self.error

    def _deliver_formatted(self, destination: str, text: str) -> DeliveryResult:
        raise self.error


class TestSanitizing:
    def test_config_error_passes_through(self) -> None:
        with pytest.raises(NotificationConfigError, match="no token"):
            _Broken(NotificationConfigError("no token")).send("x", "y")

    def test_any_other_error_becomes_a_delivery_error(self) -> None:
        with pytest.raises(DeliveryError) as exc:
            _Broken(RuntimeError("secret https://hooks.test/abc")).send_event(
                "x", Event(source="s", title="t")
            )
        assert str(exc.value) == "broken send failed: RuntimeError"
        assert exc.value.__suppress_context__ is True

    def test_base_has_no_threads(self) -> None:
        with pytest.raises(NotImplementedError):
            _Broken(RuntimeError()).send_in_thread("x", "y", None, None)
        with pytest.raises(NotImplementedError):
            _Broken(RuntimeError())._deliver_in_thread("x", "y", None, None)


class TestLogRedaction:
    def test_only_sink_requests_are_redacted(self, caplog: pytest.LogCaptureFixture) -> None:
        """The host app's own httpx logging is left alone."""
        caplog.set_level(logging.INFO, logger="httpx")
        transport = httpx.MockTransport(lambda _r: httpx.Response(200))
        with httpx.Client(transport=transport) as client:
            client.post("https://app.test/own/path")
        SlackSink(transport=transport).send(SLACK_URL, "x")
        assert "https://app.test/own/path" in caplog.text
        assert "https://hooks.slack.com/[redacted]" in caplog.text
        assert "slacksecret3" not in caplog.text

    def test_filter_is_installed_once(self) -> None:
        base._install_url_redaction()
        filters = logging.getLogger("httpx").filters
        assert sum(isinstance(f, base._RedactRequestURLs) for f in filters) == 1


class TestApplicationSubclass:
    """MT keeps its UI metadata by subclassing a sink and adding ClassVars."""

    def test_subclass_adds_metadata_and_keeps_delivery(self) -> None:
        class ChannelAdapter(Sink):
            placeholder: ClassVar[str]
            invite_pattern: ClassVar[str]

            def validate_invite_url(self, url: str) -> None:
                if not url.startswith("https://"):
                    raise InvalidDestinationError("bad invite")

        class MTSlack(SlackSink, ChannelAdapter):
            placeholder: ClassVar[str] = "https://hooks.slack.com/services/..."
            invite_pattern: ClassVar[str] = r"^https://join\.slack\.com/.+$"

        recorder = answer(httpx.Response(200, text="ok"))
        adapter = MTSlack(transport=recorder.transport)
        assert adapter.id == "slack" and adapter.placeholder.startswith("https://")
        adapter.validate_destination(SLACK_URL)
        with pytest.raises(InvalidDestinationError):
            adapter.validate_invite_url("http://x")
        assert adapter.send(SLACK_URL, "hi") == DeliveryResult()
