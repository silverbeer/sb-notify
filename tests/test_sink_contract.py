"""The contract every registered sink must meet.

Parametrized over the registry, so a newly registered platform is held to all
of this without touching this file (it only needs entries in conftest's
DESTINATIONS / SECRETS / OK_BODIES).
"""

from __future__ import annotations

import json
import logging
import re

import httpx
import pytest
from conftest import DESTINATIONS, OK_BODIES, SECRETS, Recorder, answer

from sb_notify import Event, Level, registry
from sb_notify.formatting import LEVEL_MARKERS, utf16_len
from sb_notify.sinks.base import (
    Capability,
    DeliveryError,
    DeliveryResult,
    InvalidDestinationError,
    Sink,
)

SINKS = registry.all_sinks()
IDS = [sink.id for sink in SINKS]

pytestmark = pytest.mark.usefixtures("telegram_token", "resend_env")


def _fresh(sink: Sink, recorder: Recorder) -> Sink:
    return type(sink)(transport=recorder.transport)


def _assert_no_secret(sink: Sink, text: str) -> None:
    for secret in SECRETS[sink.id]:
        assert secret not in text, f"{sink.id} leaked {secret!r}"


def test_every_sink_has_test_fixtures() -> None:
    for sink_id in registry.sink_ids():
        assert sink_id in DESTINATIONS, f"add {sink_id} to conftest DESTINATIONS"
        assert sink_id in SECRETS and sink_id in OK_BODIES


@pytest.mark.parametrize("sink", SINKS, ids=IDS)
class TestDeclarations:
    def test_declares_its_metadata(self, sink: Sink) -> None:
        for name in ("id", "label", "destination_error"):
            assert getattr(sink, name), f"{sink.id} has no {name}"
        assert re.fullmatch(r"[a-z][a-z0-9_-]*", sink.id)
        assert sink.message_limit > 0
        assert sink.timeout_seconds > 0
        assert all(isinstance(cap, Capability) for cap in sink.capabilities)

    def test_pattern_is_anchored_and_compiles(self, sink: Sink) -> None:
        re.compile(sink.destination_pattern)
        assert sink.destination_pattern.startswith("^")
        assert sink.destination_pattern.endswith("$")

    def test_accepts_its_example_destination(self, sink: Sink) -> None:
        sink.validate_destination(DESTINATIONS[sink.id])

    @pytest.mark.parametrize("junk", ["", "not a destination", "https://example.com/x"])
    def test_rejects_junk(self, sink: Sink, junk: str) -> None:
        with pytest.raises(InvalidDestinationError):
            sink.validate_destination(junk)

    def test_error_does_not_echo_the_destination(self, sink: Sink) -> None:
        value = "do-not-echo"
        with pytest.raises(InvalidDestinationError) as exc:
            sink.validate_destination(value)
        assert value not in str(exc.value)

    def test_rejects_a_trailing_newline(self, sink: Sink) -> None:
        with pytest.raises(InvalidDestinationError):
            sink.validate_destination(DESTINATIONS[sink.id] + "\n")


@pytest.mark.parametrize("sink", SINKS, ids=IDS)
class TestFormatEvent:
    @pytest.mark.parametrize("level", list(Level))
    def test_has_the_level_marker_and_title(self, sink: Sink, level: Level) -> None:
        text = sink.format_event(Event(source="jt", level=level, title="Disk full"))
        assert text.startswith(LEVEL_MARKERS[level])
        assert "Disk full" in text

    def test_ends_with_a_footer_that_is_never_cut(self, sink: Sink) -> None:
        event = Event(
            source="cycle_runner",
            kind="cycle.failed",
            title="T" * 10_000,
            body="*_[]()<>&@.!-\n" * 5_000,
            links=tuple((f"link {i}", f"https://x.test/{i}") for i in range(500)),
        )
        text = sink.format_event(event)
        assert utf16_len(text) <= sink.message_limit
        footer = text.rsplit("\n\n", 1)[1]
        assert "cycle" in footer and "runner" in footer and " · " in footer
        assert footer.endswith("failed")

    def test_includes_body_and_links(self, sink: Sink) -> None:
        event = Event(
            source="jt",
            title="Disk full",
            body="39 GB free",
            links=(("Dashboard", "https://grafana.test/d/1"),),
        )
        text = sink.format_event(event)
        assert "39 GB free" in text
        assert "Dashboard" in text and "https://grafana.test/d/1" in text

    def test_fits_the_limit_however_long_the_event(self, sink: Sink) -> None:
        event = Event(
            source="jt",
            title="T" * 10_000,
            body="*_[]()<>&@.!-\n" * 5_000,
            links=tuple((f"link {i}", f"https://x.test/{i}") for i in range(500)),
        )
        text = sink.format_event(event)
        assert utf16_len(text) <= sink.message_limit
        assert "…" in text

    def test_counts_emoji_as_the_platform_does(self, sink: Sink) -> None:
        text = sink.format_event(Event(source="jt", title="x", body="🚨" * 10_000))
        assert utf16_len(text) <= sink.message_limit

    def test_title_is_one_line(self, sink: Sink) -> None:
        text = sink.format_event(Event(source="jt", title="a\nb"))
        assert text.split("\n\n") == [text.split("\n\n")[0], "jt"]
        assert "a b" in text.split("\n")[0]


@pytest.mark.parametrize("sink", SINKS, ids=IDS)
class TestSend:
    def test_returns_a_result(self, sink: Sink) -> None:
        recorder = answer(OK_BODIES[sink.id])
        result = _fresh(sink, recorder).send(DESTINATIONS[sink.id], "hello")
        assert isinstance(result, DeliveryResult)
        assert len(recorder.requests) == 1
        assert recorder.last.method == "POST"

    def test_send_event_posts_the_formatted_event(self, sink: Sink) -> None:
        recorder = answer(OK_BODIES[sink.id])
        fresh = _fresh(sink, recorder)
        event = Event(source="jt", title="Disk full")
        assert isinstance(fresh.send_event(DESTINATIONS[sink.id], event), DeliveryResult)
        assert fresh.format_event(event) in json.loads(recorder.last.content).values()

    def test_uses_a_timeout(self, sink: Sink) -> None:
        recorder = answer(OK_BODIES[sink.id])
        _fresh(sink, recorder).send(DESTINATIONS[sink.id], "hello")
        assert all(value for value in recorder.last.extensions["timeout"].values())

    @pytest.mark.parametrize(
        ("status", "retryable"), [(400, False), (404, False), (429, True), (503, True)]
    )
    def test_http_failure_is_sanitized(self, sink: Sink, status: int, retryable: bool) -> None:
        recorder = answer(httpx.Response(status, text="nope"))
        with pytest.raises(DeliveryError) as exc:
            _fresh(sink, recorder).send(DESTINATIONS[sink.id], "hello")
        assert str(exc.value) == f"{sink.id} send failed: HTTP {status}"
        assert exc.value.retryable is retryable
        assert exc.value.__cause__ is None
        assert exc.value.__suppress_context__ is True
        _assert_no_secret(sink, str(exc.value))

    def test_honours_retry_after(self, sink: Sink) -> None:
        recorder = answer(httpx.Response(429, headers={"Retry-After": "7"}))
        with pytest.raises(DeliveryError) as exc:
            _fresh(sink, recorder).send(DESTINATIONS[sink.id], "hello")
        assert exc.value.retry_after == 7.0

    def test_transport_failure_is_retryable_and_sanitized(self, sink: Sink) -> None:
        def boom(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError(f"cannot reach {request.url}", request=request)

        with pytest.raises(DeliveryError) as exc:
            _fresh(sink, Recorder(boom)).send(DESTINATIONS[sink.id], "hello")
        assert exc.value.retryable is True
        assert "ConnectError" in str(exc.value)
        _assert_no_secret(sink, str(exc.value))

    def test_does_not_follow_redirects(self, sink: Sink) -> None:
        recorder = answer(httpx.Response(302, headers={"Location": "https://evil.test/"}))
        with pytest.raises(DeliveryError):
            _fresh(sink, recorder).send(DESTINATIONS[sink.id], "hello")
        assert len(recorder.requests) == 1

    @pytest.mark.parametrize("status", [200, 500])
    def test_logs_carry_no_secret(
        self, sink: Sink, status: int, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG)
        response = OK_BODIES[sink.id] if status == 200 else httpx.Response(status)
        recorder = answer(response)
        try:
            _fresh(sink, recorder).send(DESTINATIONS[sink.id], "hello")
        except DeliveryError:
            logging.getLogger("app").exception("send failed")
        assert "HTTP Request" in caplog.text, "httpx request line should still be logged"
        _assert_no_secret(sink, caplog.text)


@pytest.mark.parametrize("sink", SINKS, ids=IDS)
def test_threads_follow_the_capability(sink: Sink) -> None:
    if Capability.THREADS in sink.capabilities:
        recorder = answer(httpx.Response(200, json={"id": 1, "channel_id": 2}))
        result = _fresh(sink, recorder).send_in_thread(DESTINATIONS[sink.id], "x", None, "Match")
        assert result.thread_ref is not None
    else:
        with pytest.raises(NotImplementedError):
            sink.send_in_thread(DESTINATIONS[sink.id], "x", None, "Match")
