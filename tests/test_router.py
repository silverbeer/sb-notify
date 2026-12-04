"""notify(): fan-out, retry, fallback, results, logging and secret safety.

Sinks are stubs registered for the test (or a real sink on a MockTransport),
and retries get a fake sleep, so nothing touches the network or the clock.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any, ClassVar

import httpx
import pytest
from conftest import SLACK_URL, answer

from sb_notify import (
    Config,
    ConfigError,
    Event,
    NotifyError,
    NotifyResult,
    NotifyStatus,
    SinkOutcome,
    StateError,
    StateStore,
    SuppressReason,
    notify,
    registry,
    router,
)
from sb_notify.config import Match, Route, SinkConfig, parse_config
from sb_notify.sinks.base import DeliveryError, DeliveryResult, NotificationConfigError, Sink
from sb_notify.sinks.slack import SlackSink
from sb_notify.state import STATE_ENV

SECRET_A = "dest-secret-a"
SECRET_B = "dest-secret-b"
SECRET_FB = "dest-secret-fb"


class StubSink(Sink):
    """Records sends; each send pops the next scripted failure, if any."""

    id: ClassVar[str] = "stub"
    label: ClassVar[str] = "Stub"
    destination_pattern: ClassVar[str] = r"^dest-[a-z-]+$"
    destination_error: ClassVar[str] = "Stub destination must look like dest-x"
    message_limit: ClassVar[int] = 100

    def __init__(self, *failures: BaseException) -> None:
        super().__init__()
        self.failures = list(failures)
        self.sent: list[tuple[str, Event]] = []

    def format_event(self, event: Event) -> str:
        return event.title

    def send_event(self, destination: str, event: Event) -> DeliveryResult:
        self.sent.append((destination, event))
        if self.failures:
            raise self.failures.pop(0)
        return DeliveryResult()

    def _deliver(self, destination: str, content: str) -> DeliveryResult:  # pragma: no cover
        raise NotImplementedError

    def _deliver_formatted(
        self, destination: str, text: str
    ) -> DeliveryResult:  # pragma: no cover
        raise NotImplementedError


def retryable(after: float | None = None) -> DeliveryError:
    return DeliveryError("stub send failed: HTTP 503", retryable=True, retry_after=after)


FINAL = DeliveryError("stub send failed: HTTP 404")


class Sleeps(list[float]):
    def __call__(self, seconds: float) -> None:
        self.append(seconds)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    router.clear_config_cache()
    monkeypatch.setenv("SB_A", SECRET_A)
    monkeypatch.setenv("SB_B", SECRET_B)
    monkeypatch.setenv("SB_FB", SECRET_FB)
    yield
    router.clear_config_cache()


def stubs(monkeypatch: pytest.MonkeyPatch, **sinks: StubSink) -> None:
    """Register each stub under its own platform id: `stub-a`, `stub-b`, ..."""
    for name, sink in sinks.items():
        monkeypatch.setitem(registry._sinks, f"stub-{name}", sink)


def config(
    routes: list[dict[str, Any]] | None = None, fallback: str | None = None, **sinks: str
) -> Config:
    data: dict[str, Any] = {
        "sinks": {
            name: {"type": f"stub-{name}", "destination_env": env} for name, env in sinks.items()
        },
        "routes": routes if routes is not None else [{"sinks": list(sinks)}],
    }
    if fallback:
        data["defaults"] = {"fallback_sink": fallback}
    return parse_config(data)


def send(cfg: Config, sleep: Sleeps | None = None, **kwargs: Any) -> NotifyResult:
    return notify(
        config=cfg, sleep=sleep if sleep is not None else Sleeps(), **{**EVENT_FIELDS, **kwargs}
    )


EVENT_FIELDS: dict[str, Any] = {"source": "jt", "kind": "jt.disk", "level": "warn", "title": "t"}


class TestFanOut:
    def test_delivers_to_every_routed_sink(self, monkeypatch: pytest.MonkeyPatch) -> None:
        a, b = StubSink(), StubSink()
        stubs(monkeypatch, a=a, b=b)
        result = send(config(a="SB_A", b="SB_B"))
        assert result.status is NotifyStatus.DELIVERED
        assert result.delivered
        assert result.outcomes == (
            SinkOutcome(sink="a", type="stub-a", delivered=True, attempts=1),
            SinkOutcome(sink="b", type="stub-b", delivered=True, attempts=1),
        )
        assert a.sent[0][0] == SECRET_A
        assert b.sent[0][0] == SECRET_B

    def test_one_failing_sink_does_not_block_the_others(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        a, b = StubSink(FINAL), StubSink()
        stubs(monkeypatch, a=a, b=b)
        result = send(config(a="SB_A", b="SB_B"))
        assert result.status is NotifyStatus.DELIVERED
        assert [(o.sink, o.delivered, o.error) for o in result.outcomes] == [
            ("a", False, "stub send failed: HTTP 404"),
            ("b", True, None),
        ]

    def test_unexpected_exception_is_contained(self, monkeypatch: pytest.MonkeyPatch) -> None:
        a, b = StubSink(RuntimeError(f"boom {SECRET_A}")), StubSink()
        stubs(monkeypatch, a=a, b=b)
        result = send(config(a="SB_A", b="SB_B"))
        assert result.outcomes[0].error == "unexpected RuntimeError"
        assert result.outcomes[1].delivered

    def test_sink_config_error_is_final(self, monkeypatch: pytest.MonkeyPatch) -> None:
        a = StubSink(NotificationConfigError("TELEGRAM_BOT_TOKEN is not set"))
        stubs(monkeypatch, a=a)
        sleeps = Sleeps()
        result = send(config(a="SB_A"), sleep=sleeps)
        assert result.outcomes[0].error == "TELEGRAM_BOT_TOKEN is not set"
        assert result.outcomes[0].attempts == 1
        assert sleeps == []

    def test_missing_env_fails_only_that_sink(self, monkeypatch: pytest.MonkeyPatch) -> None:
        a, b = StubSink(), StubSink()
        stubs(monkeypatch, a=a, b=b)
        monkeypatch.delenv("SB_A")
        result = send(config(a="SB_A", b="SB_B"))
        assert result.status is NotifyStatus.DELIVERED
        assert result.outcomes[0] == SinkOutcome(
            sink="a",
            type="stub-a",
            delivered=False,
            attempts=0,
            error="sink a: environment variable SB_A is not set",
        )
        assert a.sent == []

    def test_invalid_destination_is_not_sent_and_not_echoed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        a = StubSink()
        stubs(monkeypatch, a=a)
        monkeypatch.setenv("SB_A", "https://evil.test/secret-path")
        result = send(config(a="SB_A"))
        assert result.status is NotifyStatus.FAILED
        assert result.outcomes[0].error == StubSink.destination_error
        assert result.outcomes[0].attempts == 0
        assert a.sent == []

    def test_sink_type_unregistered_at_send_time(self) -> None:
        cfg = Config(
            sinks={"a": SinkConfig(name="a", type="gone", destination_env="SB_A")},
            routes=(Route(match=Match(), sinks=("a",)),),
        )
        result = send(cfg)
        assert result.outcomes[0].error == "Unsupported platform: gone"


class TestRetry:
    def test_retryable_is_retried_with_backoff(self, monkeypatch: pytest.MonkeyPatch) -> None:
        a = StubSink(retryable(), retryable())
        stubs(monkeypatch, a=a)
        sleeps = Sleeps()
        result = send(config(a="SB_A"), sleep=sleeps)
        assert result.outcomes[0].delivered
        assert result.outcomes[0].attempts == 3
        assert sleeps == [0.5, 1.0]

    def test_gives_up_after_three_attempts(self, monkeypatch: pytest.MonkeyPatch) -> None:
        a = StubSink(retryable(), retryable(), retryable(), retryable())
        stubs(monkeypatch, a=a)
        sleeps = Sleeps()
        result = send(config(a="SB_A"), sleep=sleeps)
        assert result.status is NotifyStatus.FAILED
        assert result.outcomes[0].attempts == 3
        assert result.outcomes[0].error == "stub send failed: HTTP 503"
        assert len(a.sent) == 3
        assert sleeps == [0.5, 1.0]

    def test_non_retryable_is_not_retried(self, monkeypatch: pytest.MonkeyPatch) -> None:
        a = StubSink(FINAL)
        stubs(monkeypatch, a=a)
        sleeps = Sleeps()
        result = send(config(a="SB_A"), sleep=sleeps)
        assert result.outcomes[0].attempts == 1
        assert sleeps == []

    def test_retry_after_is_honoured(self, monkeypatch: pytest.MonkeyPatch) -> None:
        a = StubSink(retryable(after=7.0), retryable(after=0.0))
        stubs(monkeypatch, a=a)
        sleeps = Sleeps()
        assert send(config(a="SB_A"), sleep=sleeps).outcomes[0].delivered
        assert sleeps == [7.0, 0.0]

    def test_wait_beyond_the_budget_gives_up(self, monkeypatch: pytest.MonkeyPatch) -> None:
        a = StubSink(retryable(after=31.0))
        stubs(monkeypatch, a=a)
        sleeps = Sleeps()
        result = send(config(a="SB_A"), sleep=sleeps)
        assert result.status is NotifyStatus.FAILED
        assert result.outcomes[0].attempts == 1
        assert "exceeds the retry budget" in (result.outcomes[0].error or "")
        assert sleeps == []

    def test_budget_is_shared_across_sinks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        a = StubSink(retryable(after=20.0))
        b = StubSink(retryable(after=20.0))
        stubs(monkeypatch, a=a, b=b)
        sleeps = Sleeps()
        result = send(config(a="SB_A", b="SB_B"), sleep=sleeps)
        assert [o.delivered for o in result.outcomes] == [True, False]
        assert sleeps == [20.0]
        assert sum(sleeps) <= router.MAX_RETRY_WAIT_SECONDS


class TestFallback:
    def test_used_when_every_routed_sink_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        a, b, fb = StubSink(FINAL), StubSink(FINAL), StubSink()
        stubs(monkeypatch, a=a, b=b, fb=fb)
        cfg = config([{"sinks": ["a", "b"]}], fallback="fb", a="SB_A", b="SB_B", fb="SB_FB")
        result = send(cfg)
        assert result.status is NotifyStatus.DELIVERED
        assert result.outcomes[-1] == SinkOutcome(
            sink="fb", type="stub-fb", delivered=True, attempts=1, used_fallback=True
        )
        assert fb.sent[0][0] == SECRET_FB

    def test_not_used_when_one_delivers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        a, b, fb = StubSink(FINAL), StubSink(), StubSink()
        stubs(monkeypatch, a=a, b=b, fb=fb)
        cfg = config([{"sinks": ["a", "b"]}], fallback="fb", a="SB_A", b="SB_B", fb="SB_FB")
        send(cfg)
        assert fb.sent == []

    def test_tried_once_without_retry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        a, fb = StubSink(FINAL), StubSink(retryable(), retryable())
        stubs(monkeypatch, a=a, fb=fb)
        sleeps = Sleeps()
        cfg = config([{"sinks": ["a"]}], fallback="fb", a="SB_A", fb="SB_FB")
        result = send(cfg, sleep=sleeps)
        assert result.status is NotifyStatus.FAILED
        assert len(fb.sent) == 1
        assert result.outcomes[-1].used_fallback
        assert sleeps == []

    def test_not_retried_when_it_was_a_routed_sink(self, monkeypatch: pytest.MonkeyPatch) -> None:
        a = StubSink(FINAL)
        stubs(monkeypatch, a=a)
        result = send(config([{"sinks": ["a"]}], fallback="a", a="SB_A"))
        assert result.status is NotifyStatus.FAILED
        assert len(a.sent) == 1
        assert len(result.outcomes) == 1

    def test_not_used_when_unrouted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fb = StubSink()
        stubs(monkeypatch, fb=fb)
        result = send(config([], fallback="fb", fb="SB_FB"))
        assert result.status is NotifyStatus.UNROUTED
        assert fb.sent == []


class TestUnrouted:
    def test_no_route_means_no_sends(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        a = StubSink()
        stubs(monkeypatch, a=a)
        caplog.set_level(logging.DEBUG, logger="sb_notify")
        cfg = config([{"match": {"level": ["critical"]}, "sinks": ["a"]}], a="SB_A")
        result = send(cfg)
        assert result == NotifyResult(NotifyStatus.UNROUTED)
        assert not result.delivered
        assert a.sent == []
        assert len(caplog.records) == 1
        assert "outcome=unrouted" in caplog.records[0].getMessage()


class TestNeverRaise:
    def test_config_error_becomes_failed(self, tmp_path: Path) -> None:
        result = notify(config=tmp_path / "missing.toml", **EVENT_FIELDS)
        assert result.status is NotifyStatus.FAILED
        assert result.outcomes == ()
        assert "config file not found" in (result.error or "")

    def test_invalid_event_becomes_failed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stubs(monkeypatch, a=StubSink())
        result = notify(config=config(a="SB_A"), source="jt", title="  ")
        assert result.status is NotifyStatus.FAILED
        assert result.error == "invalid event: Event title must be a non-empty string"

    def test_unknown_field_becomes_failed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stubs(monkeypatch, a=StubSink())
        result = notify(config=config(a="SB_A"), source="jt", title="t", colour="red")
        assert result.status is NotifyStatus.FAILED
        assert "colour" in (result.error or "")

    def test_event_and_fields_together(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stubs(monkeypatch, a=StubSink())
        result = notify(Event(source="jt", title="t"), config=config(a="SB_A"), title="x")
        assert result.error == "invalid event: pass an Event or event fields, not both"

    def test_unexpected_internal_error_becomes_failed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def broken(*_args: object, **_kwargs: object) -> NotifyResult:
            raise KeyError(SECRET_A)

        monkeypatch.setattr(router, "_route", broken)
        result = notify(config=Config(), **EVENT_FIELDS)
        assert result == NotifyResult(NotifyStatus.FAILED, error="unexpected KeyError")


class TestStrict:
    def test_config_error_raises_after_logging(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG, logger="sb_notify")
        seen: list[NotifyResult] = []
        with pytest.raises(ConfigError, match="config file not found"):
            notify(
                config=tmp_path / "missing.toml",
                strict=True,
                on_result=seen.append,
                **EVENT_FIELDS,
            )
        assert len(caplog.records) == 1
        assert seen[0].status is NotifyStatus.FAILED

    def test_invalid_event_raises(self) -> None:
        with pytest.raises(ValueError, match="title"):
            notify(config=Config(), strict=True, source="jt", title="")

    def test_unexpected_error_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def broken(*_args: object, **_kwargs: object) -> NotifyResult:
            raise KeyError("x")

        monkeypatch.setattr(router, "_route", broken)
        with pytest.raises(KeyError):
            notify(config=Config(), strict=True, **EVENT_FIELDS)

    def test_all_failed_raises_notify_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stubs(monkeypatch, a=StubSink(FINAL), b=StubSink())
        monkeypatch.delenv("SB_B")
        with pytest.raises(NotifyError) as exc:
            notify(config=config(a="SB_A", b="SB_B"), strict=True, **EVENT_FIELDS)
        assert str(exc.value) == (
            "notify failed: a: stub send failed: HTTP 404; "
            "b: sink b: environment variable SB_B is not set"
        )
        assert exc.value.result.status is NotifyStatus.FAILED

    def test_notify_error_with_top_level_error(self) -> None:
        result = NotifyResult(NotifyStatus.FAILED, error="bad config")
        assert str(NotifyError(result)) == "notify failed: bad config"
        assert str(NotifyError(NotifyResult(NotifyStatus.FAILED))) == (
            "notify failed: no sink delivered"
        )

    def test_partial_delivery_does_not_raise(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stubs(monkeypatch, a=StubSink(FINAL), b=StubSink())
        cfg = config(a="SB_A", b="SB_B")
        assert notify(config=cfg, strict=True, **EVENT_FIELDS).delivered

    def test_unrouted_does_not_raise(self) -> None:
        result = notify(config=Config(), strict=True, **EVENT_FIELDS)
        assert result.status is NotifyStatus.UNROUTED


class TestCallStyles:
    def test_event_and_kwargs_are_equivalent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        a = StubSink()
        stubs(monkeypatch, a=a)
        cfg = config(a="SB_A")
        notify(Event(source="jt", kind="jt.disk", level="warn", title="t"), config=cfg)
        notify(config=cfg, **EVENT_FIELDS)
        assert a.sent[0][1] == a.sent[1][1]

    def test_kwargs_accept_every_event_field(self, monkeypatch: pytest.MonkeyPatch) -> None:
        a = StubSink()
        stubs(monkeypatch, a=a)
        notify(
            config=config(a="SB_A"),
            source="jt",
            title="t",
            body="b",
            dedupe_key="jt:disk",
            links=(("run", "https://ci.test/1"),),
            tags={"env": "prod"},
        )
        assert a.sent[0][1].tags == {"env": "prod"}


class TestConfigCache:
    TOML = '[sinks.a]\ntype = "stub-a"\ndestination_env = "SB_A"\n\n[[routes]]\nsinks = ["a"]\n'

    def test_loaded_once_per_path(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        stubs(monkeypatch, a=StubSink())
        path = tmp_path / "config.toml"
        path.write_text(self.TOML)
        calls: list[Path] = []
        real = router.load_config

        def counting(p: Path) -> Config:
            calls.append(p)
            return real(p)

        monkeypatch.setattr(router, "load_config", counting)
        assert notify(config=path, **EVENT_FIELDS).delivered
        assert notify(config=str(path), **EVENT_FIELDS).delivered
        assert len(calls) == 1
        router.clear_config_cache()
        notify(config=path, **EVENT_FIELDS)
        assert len(calls) == 2

    def test_env_path_is_used_and_cached(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stubs(monkeypatch, a=StubSink())
        path = tmp_path / "config.toml"
        path.write_text(self.TOML)
        monkeypatch.setenv("SB_NOTIFY_CONFIG", str(path))
        assert notify(**EVENT_FIELDS).delivered
        path.write_text("[bogus]\n")
        assert notify(**EVENT_FIELDS).delivered  # cached

    def test_failed_load_is_not_cached(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stubs(monkeypatch, a=StubSink())
        path = tmp_path / "config.toml"
        assert notify(config=path, **EVENT_FIELDS).status is NotifyStatus.FAILED
        path.write_text(self.TOML)
        assert notify(config=path, **EVENT_FIELDS).delivered


class TestHook:
    def test_on_result_sees_the_result(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stubs(monkeypatch, a=StubSink())
        seen: list[NotifyResult] = []
        result = notify(config=config(a="SB_A"), on_result=seen.append, **EVENT_FIELDS)
        assert seen == [result]

    def test_hook_exception_is_swallowed_and_logged(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        stubs(monkeypatch, a=StubSink())

        def hook(_result: NotifyResult) -> None:
            raise RuntimeError(SECRET_A)

        caplog.set_level(logging.DEBUG, logger="sb_notify")
        assert notify(config=config(a="SB_A"), on_result=hook, **EVENT_FIELDS).delivered
        assert "on_result hook raised RuntimeError" in caplog.text
        assert SECRET_A not in caplog.text

    def test_hook_runs_before_strict_raise(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stubs(monkeypatch, a=StubSink(FINAL))
        seen: list[NotifyResult] = []
        with pytest.raises(NotifyError):
            notify(config=config(a="SB_A"), strict=True, on_result=seen.append, **EVENT_FIELDS)
        assert seen[0].status is NotifyStatus.FAILED


class TestLogging:
    def _records(self, caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
        return [r for r in caplog.records if r.name == "sb_notify"]

    def test_one_line_with_the_fields(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        stubs(monkeypatch, a=StubSink(retryable()), b=StubSink(FINAL))
        caplog.set_level(logging.DEBUG)
        send(config(a="SB_A", b="SB_B"))
        (record,) = self._records(caplog)
        assert record.levelno == logging.INFO
        message = record.getMessage()
        assert message.startswith(
            "notify outcome=delivered source=jt kind=jt.disk level=warn sinks=a,b delivered=a "
        )
        assert "latency_ms=" in message
        assert "errors='b: stub send failed: HTTP 404'" in message
        fields = record.sb_notify
        assert fields["source"] == "jt"
        assert fields["kind"] == "jt.disk"
        assert fields["level"] == "warn"
        assert fields["sinks"] == ["a", "b"]
        assert fields["delivered"] == ["a"]
        assert fields["outcome"] == "delivered"
        assert isinstance(fields["latency_ms"], int)

    def test_failed_is_a_warning(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        stubs(monkeypatch, a=StubSink(FINAL), fb=StubSink(FINAL))
        caplog.set_level(logging.DEBUG)
        send(config([{"sinks": ["a"]}], fallback="fb", a="SB_A", fb="SB_FB"))
        (record,) = self._records(caplog)
        assert record.levelno == logging.WARNING
        assert record.sb_notify["fallback"] == "fb"

    def test_invalid_event_logs_the_given_fields(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.DEBUG)
        notify(config=Config(), source="jt", level="warn", title="")
        (record,) = self._records(caplog)
        assert "source=jt kind=- level=warn" in record.getMessage()
        assert "errors='invalid event" in record.getMessage()

    def test_secrets_never_logged_or_returned(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Real Slack sink on a MockTransport: the webhook URL is the secret."""
        recorder = answer(httpx.Response(500, text=SLACK_URL))
        monkeypatch.setitem(registry._sinks, "slack", SlackSink(transport=recorder.transport))
        monkeypatch.setenv("SB_SLACK", SLACK_URL)
        stubs(monkeypatch, b=StubSink(RuntimeError(SECRET_B)))
        monkeypatch.delenv("SB_A")
        cfg = parse_config(
            {
                "sinks": {
                    "slack": {"type": "slack", "destination_env": "SB_SLACK"},
                    "b": {"type": "stub-b", "destination_env": "SB_B"},
                    "gone": {"type": "stub-b", "destination_env": "SB_A"},
                },
                "routes": [{"sinks": ["slack", "b"]}],
                "defaults": {"fallback_sink": "gone"},
            }
        )
        caplog.set_level(logging.DEBUG)
        seen: list[NotifyResult] = []
        result = notify(config=cfg, sleep=Sleeps(), on_result=seen.append, **EVENT_FIELDS)
        assert len(recorder.requests) == 3  # 500 is retryable
        assert result.status is NotifyStatus.FAILED
        text = caplog.text + repr(result) + repr(seen)
        for secret in (SLACK_URL, "slacksecret3", SECRET_B, SECRET_A):
            assert secret not in text
        assert "slack send failed: HTTP 500" in text


class TestDeliverTo:
    def test_sends_to_the_named_sink_only(self, monkeypatch: pytest.MonkeyPatch) -> None:
        a, b = StubSink(), StubSink()
        stubs(monkeypatch, a=a, b=b)
        event = Event(source="sb-notify", title="t")
        result = router.deliver_to("b", event, config=config(a="SB_A", b="SB_B"))
        assert result.status is NotifyStatus.DELIVERED
        assert result.outcomes == (
            SinkOutcome(sink="b", type="stub-b", delivered=True, attempts=1),
        )
        assert not a.sent
        assert b.sent == [(SECRET_B, event)]

    def test_retries_then_fails_without_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        a, fb = StubSink(retryable(), FINAL), StubSink()
        stubs(monkeypatch, a=a, fb=fb)
        sleeps = Sleeps()
        result = router.deliver_to(
            "a",
            Event(source="s", title="t"),
            config=config(fallback="fb", a="SB_A", fb="SB_FB"),
            sleep=sleeps,
        )
        assert result.status is NotifyStatus.FAILED
        assert result.outcomes[0].attempts == 2
        assert sleeps == [0.5]
        assert not fb.sent

    def test_unknown_sink_raises_config_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stubs(monkeypatch, a=StubSink())
        cfg = config(a="SB_A")
        with pytest.raises(ConfigError, match="no sink named 'nosuch'"):
            router.deliver_to("nosuch", Event(source="s", title="t"), config=cfg)


class Clock:
    """A wall clock the test moves by hand."""

    def __init__(self, at: float = 1_000_020.0) -> None:  # the start of an epoch minute
        self.at = at

    def __call__(self) -> float:
        return self.at


def guarded(routes: list[dict[str, Any]] | None = None, **tables: dict[str, Any]) -> Config:
    """One sink `a`; `tables` are [dedupe], [rate_limit], ... as dicts."""
    data: dict[str, Any] = {
        "sinks": {"a": {"type": "stub-a", "destination_env": "SB_A"}},
        "routes": routes if routes is not None else [{"sinks": ["a"]}],
        **tables,
    }
    return parse_config(data)


class TestDedupe:
    @pytest.fixture
    def store(self) -> StateStore:
        return StateStore.memory()

    def go(self, cfg: Config, store: StateStore, clock: Clock, **fields: Any) -> NotifyResult:
        return send(cfg, state=store, now=clock, **{"dedupe_key": "jt:disk", **fields})

    def test_repeat_within_window_is_suppressed_and_counted(
        self, monkeypatch: pytest.MonkeyPatch, store: StateStore
    ) -> None:
        a = StubSink()
        stubs(monkeypatch, a=a)
        clock, cfg = Clock(), guarded()
        assert self.go(cfg, store, clock).status is NotifyStatus.DELIVERED
        clock.at += 3599
        result = self.go(cfg, store, clock)
        assert result == NotifyResult(NotifyStatus.SUPPRESSED, reason=SuppressReason.DUPLICATE)
        assert not result.delivered
        self.go(cfg, store, clock)
        assert len(a.sent) == 1
        entry = store.dedupe_entry("jt:disk")
        assert entry is not None
        assert entry.suppressed == 2

    def test_after_the_window_it_is_sent_again(
        self, monkeypatch: pytest.MonkeyPatch, store: StateStore
    ) -> None:
        a = StubSink()
        stubs(monkeypatch, a=a)
        clock, cfg = Clock(), guarded(dedupe={"window": "15m"})
        self.go(cfg, store, clock)
        clock.at += 900
        assert self.go(cfg, store, clock).status is NotifyStatus.DELIVERED
        assert len(a.sent) == 2

    def test_route_override(self, monkeypatch: pytest.MonkeyPatch, store: StateStore) -> None:
        stubs(monkeypatch, a=StubSink())
        clock = Clock()
        cfg = guarded([{"sinks": ["a"], "dedupe_window": "6h"}])
        self.go(cfg, store, clock)
        clock.at += 5 * 3600
        assert self.go(cfg, store, clock).reason is SuppressReason.DUPLICATE

    def test_no_key_is_never_deduped(
        self, monkeypatch: pytest.MonkeyPatch, store: StateStore
    ) -> None:
        a = StubSink()
        stubs(monkeypatch, a=a)
        clock, cfg = Clock(), guarded()
        for _ in range(3):
            assert send(cfg, state=store, now=clock).status is NotifyStatus.DELIVERED
        assert len(a.sent) == 3

    def test_failed_send_is_not_recorded(
        self, monkeypatch: pytest.MonkeyPatch, store: StateStore
    ) -> None:
        a = StubSink(FINAL)
        stubs(monkeypatch, a=a)
        clock, cfg = Clock(), guarded()
        assert self.go(cfg, store, clock).status is NotifyStatus.FAILED
        assert store.dedupe_entry("jt:disk") is None
        assert self.go(cfg, store, clock).status is NotifyStatus.DELIVERED
        assert len(a.sent) == 2

    def test_disabled_in_config(self, monkeypatch: pytest.MonkeyPatch, store: StateStore) -> None:
        a = StubSink()
        stubs(monkeypatch, a=a)
        clock, cfg = Clock(), guarded(dedupe={"enabled": False})
        self.go(cfg, store, clock)
        self.go(cfg, store, clock)
        assert len(a.sent) == 2
        assert store.dedupe_entry("jt:disk") is None

    def test_skipped_per_call(self, monkeypatch: pytest.MonkeyPatch, store: StateStore) -> None:
        a = StubSink()
        stubs(monkeypatch, a=a)
        clock, cfg = Clock(), guarded()
        self.go(cfg, store, clock)
        assert self.go(cfg, store, clock, dedupe=False).status is NotifyStatus.DELIVERED
        assert len(a.sent) == 2

    def test_unrouted_is_not_recorded(
        self, monkeypatch: pytest.MonkeyPatch, store: StateStore
    ) -> None:
        stubs(monkeypatch, a=StubSink())
        cfg = guarded([{"match": {"source": ["other"]}, "sinks": ["a"]}])
        assert self.go(cfg, store, Clock()).status is NotifyStatus.UNROUTED
        assert store.dedupe_entry("jt:disk") is None

    def test_suppressed_does_not_raise_when_strict(
        self, monkeypatch: pytest.MonkeyPatch, store: StateStore
    ) -> None:
        stubs(monkeypatch, a=StubSink())
        clock, cfg = Clock(), guarded()
        self.go(cfg, store, clock)
        assert self.go(cfg, store, clock, strict=True).status is NotifyStatus.SUPPRESSED

    def test_suppressed_is_logged_with_its_reason(
        self, monkeypatch: pytest.MonkeyPatch, store: StateStore, caplog: pytest.LogCaptureFixture
    ) -> None:
        stubs(monkeypatch, a=StubSink())
        clock, cfg = Clock(), guarded()
        self.go(cfg, store, clock)
        caplog.set_level(logging.DEBUG, logger="sb_notify")
        self.go(cfg, store, clock)
        (record,) = caplog.records
        assert record.levelno == logging.INFO
        assert "outcome=suppressed" in record.getMessage()
        assert "reason=duplicate" in record.getMessage()
        assert record.sb_notify["reason"] == "duplicate"

    def test_deliver_to_bypasses_dedupe_and_rate_limit(
        self, monkeypatch: pytest.MonkeyPatch, store: StateStore
    ) -> None:
        a = StubSink()
        stubs(monkeypatch, a=a)
        cfg = guarded(rate_limit={"per_source_per_minute": 1})
        event = Event(source="jt", title="t", dedupe_key="jt:disk")
        self.go(cfg, store, Clock())
        for _ in range(3):
            assert router.deliver_to("a", event, config=cfg).delivered
        assert len(a.sent) == 4


class TestRateLimit:
    def test_over_the_cap_is_suppressed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        a = StubSink()
        stubs(monkeypatch, a=a)
        store, clock = StateStore.memory(), Clock()
        cfg = guarded(rate_limit={"per_source_per_minute": 2})
        statuses = [send(cfg, state=store, now=clock).status for _ in range(3)]
        assert statuses[:2] == [NotifyStatus.DELIVERED] * 2
        result = send(cfg, state=store, now=clock)
        assert result == NotifyResult(NotifyStatus.SUPPRESSED, reason=SuppressReason.RATE_LIMITED)
        assert len(a.sent) == 2

    def test_next_minute_rolls_over(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stubs(monkeypatch, a=StubSink())
        store, clock = StateStore.memory(), Clock()
        cfg = guarded(rate_limit={"per_source_per_minute": 1})
        send(cfg, state=store, now=clock)
        clock.at += 59
        assert send(cfg, state=store, now=clock).status is NotifyStatus.SUPPRESSED
        clock.at += 1
        assert send(cfg, state=store, now=clock).status is NotifyStatus.DELIVERED

    def test_sources_are_isolated(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stubs(monkeypatch, a=StubSink())
        store, clock = StateStore.memory(), Clock()
        cfg = guarded(rate_limit={"per_source_per_minute": 1})
        send(cfg, state=store, now=clock)
        assert send(cfg, state=store, now=clock).status is NotifyStatus.SUPPRESSED
        assert send(cfg, state=store, now=clock, source="cr").status is NotifyStatus.DELIVERED

    def test_default_cap_is_20(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stubs(monkeypatch, a=StubSink())
        store, clock = StateStore.memory(), Clock()
        cfg = guarded()
        statuses = [send(cfg, state=store, now=clock).status for _ in range(21)]
        assert statuses.count(NotifyStatus.DELIVERED) == 20
        assert statuses[-1] is NotifyStatus.SUPPRESSED

    def test_disabled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stubs(monkeypatch, a=StubSink())
        store, clock = StateStore.memory(), Clock()
        cfg = guarded(rate_limit={"per_source_per_minute": 1, "enabled": False})
        for _ in range(3):
            assert send(cfg, state=store, now=clock).delivered

    def test_duplicates_do_not_use_up_the_cap(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stubs(monkeypatch, a=StubSink())
        store, clock = StateStore.memory(), Clock()
        cfg = guarded(rate_limit={"per_source_per_minute": 2})
        for _ in range(5):
            send(cfg, state=store, now=clock, dedupe_key="k")
        assert send(cfg, state=store, now=clock).status is NotifyStatus.DELIVERED


class TestDefaultStore:
    def test_uses_the_env_path_and_persists(
        self, monkeypatch: pytest.MonkeyPatch, _state: Path
    ) -> None:
        a = StubSink()
        stubs(monkeypatch, a=a)
        send(guarded(), dedupe_key="k")
        assert _state.is_file()
        router.clear_state_cache()
        assert send(guarded(), dedupe_key="k").status is NotifyStatus.SUPPRESSED
        assert len(a.sent) == 1

    def test_config_path_when_env_unset(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        stubs(monkeypatch, a=StubSink())
        monkeypatch.delenv(STATE_ENV)
        path = tmp_path / "cfg-state.db"
        send(guarded(state={"path": str(path)}), dedupe_key="k")
        assert path.is_file()


class TestFailOpen:
    def blocked(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        blocker = tmp_path / "not-a-dir"
        blocker.write_text("")
        monkeypatch.setenv(STATE_ENV, str(blocker / "state.db"))

    def test_unopenable_store_sends_and_warns_once(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        a = StubSink()
        stubs(monkeypatch, a=a)
        self.blocked(tmp_path, monkeypatch)
        caplog.set_level(logging.DEBUG, logger="sb_notify")
        for _ in range(2):
            assert send(guarded(), dedupe_key="k").status is NotifyStatus.DELIVERED
        assert len(a.sent) == 2
        warnings = [r for r in caplog.records if "state store" in r.getMessage()]
        assert len(warnings) == 1
        assert warnings[0].levelno == logging.WARNING
        assert "dedupe and rate limit skipped" in warnings[0].getMessage()
        assert "cannot create state dir" in warnings[0].getMessage()

    def test_broken_store_mid_use_sends(self, monkeypatch: pytest.MonkeyPatch) -> None:
        a = StubSink()
        stubs(monkeypatch, a=a)
        store = StateStore.memory()
        store.close()
        assert send(guarded(), state=store, dedupe_key="k").delivered
        assert len(a.sent) == 1

    def test_record_failure_still_reports_delivered(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        class NoRecord(StateStore):
            def record_delivery(self, key: str, now: float) -> None:
                raise StateError("state write failed (OperationalError)")

        stubs(monkeypatch, a=StubSink())
        store = NoRecord.memory()
        caplog.set_level(logging.DEBUG, logger="sb_notify")
        assert send(guarded(), state=store, dedupe_key="k").delivered
        assert "state store memory unavailable" in caplog.text


class CompactStub(StubSink):
    """Records whether the router asked for the compact layout."""

    def __init__(self) -> None:
        super().__init__()
        self.compact: list[bool] = []

    def send_event(  # type: ignore[override]
        self, destination: str, event: Event, *, compact: bool = False
    ) -> DeliveryResult:
        self.compact.append(compact)
        return super().send_event(destination, event)


class TestSinkFormat:
    """`format = "compact"` on a sink reaches its send (SB-1960)."""

    def _config(self, layout: str) -> Config:
        return parse_config(
            {
                "sinks": {"a": {"type": "stub-a", "destination_env": "SB_A", "format": layout}},
                "routes": [{"sinks": ["a"]}],
            }
        )

    def test_compact_sink_sends_compact(self, monkeypatch: pytest.MonkeyPatch) -> None:
        a = CompactStub()
        stubs(monkeypatch, a=a)
        assert send(self._config("compact")).status is NotifyStatus.DELIVERED
        assert a.compact == [True]

    def test_feed_sink_sends_feed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        a = StubSink()
        layouts: list[str | None] = []
        original = a.send_event

        def record(destination: str, event: Event, **kwargs: object) -> DeliveryResult:
            layouts.append(kwargs.get("layout"))  # type: ignore[arg-type]
            return original(destination, event)

        a.send_event = record  # type: ignore[method-assign]
        stubs(monkeypatch, a=a)
        assert send(self._config("feed")).status is NotifyStatus.DELIVERED
        assert layouts == ["feed"]

    def test_full_sink_calls_send_event_as_before(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The plain StubSink's send_event takes no `compact`: a full sink must
        # not pass it, so subclasses written before 0.3.0 keep working.
        a = StubSink()
        stubs(monkeypatch, a=a)
        assert send(self._config("full")).status is NotifyStatus.DELIVERED
        assert len(a.sent) == 1
