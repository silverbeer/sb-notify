"""flush(): claiming the outbox, digests per sink, retries, concurrency and pruning.

Events are held through notify() at a New York night-time clock, then
flushed at a morning one. Sinks are stubs or real sinks on a MockTransport.
"""

from __future__ import annotations

import importlib
import json
import logging
import re
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any, ClassVar, cast

import pytest
from conftest import DESTINATIONS, OK_BODIES, Recorder
from test_quiet_hours import MORNING, NIGHT, QUIET, StubSink, config, outbox, send

from sb_notify import (
    Config,
    Event,
    FlushResult,
    Level,
    NotifyStatus,
    SinkFlush,
    StateError,
    StateStore,
    flush,
    registry,
    router,
)
from sb_notify.config import parse_config
from sb_notify.flush import DIGEST_KIND, DIGEST_SOURCE, digest_event
from sb_notify.formatting import ELLIPSIS, LEVEL_MARKERS, utf16_len
from sb_notify.sinks.base import DeliveryError, Sink
from sb_notify.sinks.discord import DiscordSink
from sb_notify.sinks.email import EmailSink
from sb_notify.sinks.slack import SlackSink
from sb_notify.sinks.telegram import TelegramSink
from sb_notify.state import STALE_CLAIM_SECONDS, STATE_ENV, HeldEvent

flush_module = importlib.import_module("sb_notify.flush")

FINAL = DeliveryError("stub send failed: HTTP 404")
RETRYABLE = DeliveryError("stub send failed: HTTP 503", retryable=True)
WINDOW = "22:00\u201307:00 America/New_York"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    router.clear_config_cache()
    monkeypatch.setenv("SB_A", "dest-secret-a")
    monkeypatch.setenv("SB_B", "dest-secret-b")
    monkeypatch.setitem(registry._sinks, "stub-a", StubSink())
    monkeypatch.setitem(registry._sinks, "stub-b", StubSink())
    yield
    router.clear_config_cache()


@pytest.fixture
def a() -> StubSink:
    return cast(StubSink, registry._sinks["stub-a"])


@pytest.fixture
def b() -> StubSink:
    return cast(StubSink, registry._sinks["stub-b"])


@pytest.fixture
def store(tmp_path: Path) -> StateStore:
    return StateStore(tmp_path / "flush.db")


class Sleeps(list[float]):
    def __call__(self, seconds: float) -> None:
        self.append(seconds)


def run(cfg: Config, store: StateStore, at: float = MORNING, **kwargs: Any) -> FlushResult:
    return flush(config=cfg, state=store, now=lambda: at, sleep=Sleeps(), **kwargs)


def digests(sink: StubSink) -> list[Event]:
    return [event for _, event in sink.sent if event.kind == DIGEST_KIND]


def hold_night(cfg: Config, store: StateStore) -> None:
    """A night of events: two sources, all levels, one repeated dedupe key."""
    send(cfg, store, NIGHT, title="Disk 91%", kind="jt.disk", dedupe_key="jt:disk")
    send(cfg, store, NIGHT + 60, source="cr", level="info", title="Nightly run", kind=None)
    send(cfg, store, NIGHT + 120, level="critical", title="Backup failed", kind="jt.backup")
    send(cfg, store, NIGHT + 180, source="cr", level="error", title="Deploy failed",
         kind="cr.deploy")  # fmt: skip
    send(cfg, store, NIGHT + 240, title="Disk 92%", kind="jt.disk", dedupe_key="jt:disk")


class TestDigest:
    def test_one_digest_per_sink_grouped_and_ordered(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        cfg = config()
        hold_night(cfg, store)
        result = run(cfg, store)
        assert result.ok
        assert result.sinks == (
            SinkFlush("a", "stub-a", events=4, sent=4, attempts=1),
            SinkFlush("b", "stub-b", events=4, sent=4, attempts=1),
        )
        m = LEVEL_MARKERS
        expected = Event(
            source=DIGEST_SOURCE,
            kind=DIGEST_KIND,
            level=Level.CRITICAL,
            title=f"Overnight digest: 4 events ({WINDOW})",
            body=(
                f"jt\n{m[Level.CRITICAL]} Backup failed (jt.backup)\n"
                f"{m[Level.WARN]} Disk 91% (jt.disk) \u00d72\n"
                f"\ncr\n{m[Level.ERROR]} Deploy failed (cr.deploy)\n"
                f"{m[Level.INFO]} Nightly run"
            ),
        )
        assert a.sent == [("dest-secret-a", expected)]
        assert b.sent == [("dest-secret-b", expected)]
        assert outbox(store) == []

    def test_one_event_is_singular_and_keeps_its_level(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        cfg = config()
        send(cfg, store, NIGHT, level="info", title="Only one")
        run(cfg, store)
        (digest,) = digests(a)
        assert digest.title == f"Overnight digest: 1 event ({WINDOW})"
        assert digest.level is Level.INFO

    def test_repeats_across_windows_add_up(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        cfg = config(dedupe={"window": "15m"})
        send(cfg, store, NIGHT, dedupe_key="k", title="first")
        send(cfg, store, NIGHT + 60, dedupe_key="k", title="first")  # suppressed: x2
        send(cfg, store, NIGHT + 900, dedupe_key="k", title="later", level="error")  # x3
        send(cfg, store, NIGHT + 960, dedupe_key="k")  # suppressed: x4
        run(cfg, store)
        (digest,) = digests(a)
        assert digest.title.startswith("Overnight digest: 2 events")
        assert digest.body == f"jt\n{LEVEL_MARKERS[Level.ERROR]} later (jt.disk) \u00d74"

    def test_titles_are_one_line_and_never_carry_an_ellipsis(self) -> None:
        rows = [
            HeldEvent(1, "a", Event(source="s", title=f"multi\nline {ELLIPSIS} x" * 40), 0.0, 0)
        ]
        digest = digest_event(rows, None, lambda e: e.title)
        assert digest.body is not None
        line = digest.body.splitlines()[1]
        assert ELLIPSIS not in digest.body
        assert "\n" not in line
        assert line.endswith("...")
        assert digest.title == "Held events digest: 1 event"

    def test_truncated_within_the_sink_limit_with_more_tail(
        self, store: StateStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class SmallSlack(SlackSink):
            message_limit: ClassVar[int] = 400

        recorder = Recorder(lambda _r: OK_BODIES["slack"])
        monkeypatch.setitem(registry._sinks, "slack", SmallSlack(transport=recorder.transport))
        monkeypatch.setenv("SB_SLACK", DESTINATIONS["slack"])
        cfg = parse_config(
            {
                "sinks": {"s": {"type": "slack", "destination_env": "SB_SLACK"}},
                "routes": [{"sinks": ["s"]}],
                "quiet_hours": QUIET,
                "rate_limit": {"enabled": False},
            }
        )
        for n in range(30):
            send(cfg, store, NIGHT + n, title=f"Event number {n:02d} <x>")
        assert run(cfg, store).ok
        text = json.loads(recorder.last.content)["text"]
        assert utf16_len(text) <= 400
        assert ELLIPSIS not in text
        more = re.search(r"\+(\d+) more", text)
        assert more is not None
        shown = text.count("Event number")
        assert shown > 0
        assert shown + int(more.group(1)) == 30
        assert "&lt;x&gt;" in text
        assert outbox(store) == []

    def test_nothing_fits_still_sends_the_header(self) -> None:
        rows = [HeldEvent(1, "a", Event(source="s", title="t"), 0.0, 0)]
        digest = digest_event(rows, None, lambda e: ELLIPSIS)
        assert digest.body == "+1 more"

    @pytest.mark.parametrize("platform", ["slack", "discord", "telegram", "email"])
    def test_each_sink_formats_and_escapes_its_digest(
        self,
        platform: str,
        store: StateStore,
        monkeypatch: pytest.MonkeyPatch,
        telegram_token: str,
        resend_env: str,
    ) -> None:
        sink_class: type[Sink] = {
            "slack": SlackSink,
            "discord": DiscordSink,
            "telegram": TelegramSink,
            "email": EmailSink,
        }[platform]
        recorder = Recorder(lambda _r: OK_BODIES[platform])
        sink = sink_class(transport=recorder.transport)
        monkeypatch.setitem(registry._sinks, platform, sink)
        monkeypatch.setenv("SB_DEST", DESTINATIONS[platform])
        cfg = parse_config(
            {
                "sinks": {"x": {"type": platform, "destination_env": "SB_DEST"}},
                "routes": [{"sinks": ["x"]}],
                "quiet_hours": QUIET,
            }
        )
        held = Event(source="jt", title="Bad <b> @everyone_x", level="error", kind="jt.disk")
        notify_at_night = send(cfg, store, NIGHT, title=held.title, level="error")
        assert notify_at_night.status is NotifyStatus.HELD
        expected = digest_event([HeldEvent(1, "x", held, NIGHT, 0)], cfg.quiet_hours,
                                sink.format_event)  # fmt: skip
        assert run(cfg, store).ok
        payload = json.loads(recorder.last.content)
        posted = payload["content" if platform == "discord" else "text"]
        assert posted == sink.format_event(expected)
        marker = {
            "slack": "Bad &lt;b&gt;",
            "discord": "@\u200beveryone",
            "telegram": "New\\_York",
            "email": "[ERROR] sb-notify: Overnight digest",
        }[platform]
        assert marker in posted


class TestFailures:
    def test_failed_sink_keeps_its_rows_and_releases_the_claim(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        cfg = config()
        hold_night(cfg, store)
        a.failures = [FINAL]
        result = run(cfg, store)
        assert not result.ok
        assert result.sinks[0] == SinkFlush(
            "a", "stub-a", events=4, sent=0, attempts=1, error="stub send failed: HTTP 404"
        )
        assert result.sinks[1].delivered
        rows = outbox(store)
        assert {row[0] for row in rows} == {"a"}
        assert all(row[7] is None for row in rows)  # unclaimed again
        retried = run(cfg, store, MORNING + 60)
        assert retried.ok
        assert len(digests(a)) == 2  # the failed try, then the retry
        assert len(digests(b)) == 1
        assert outbox(store) == []

    def test_retryable_failure_is_retried(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        cfg = config()
        send(cfg, store, NIGHT)
        a.failures = [RETRYABLE]
        sleeps = Sleeps()
        result = flush(config=cfg, state=store, now=lambda: MORNING, sleep=sleeps)
        assert result.ok
        assert result.sinks[0].attempts == 2
        assert sleeps == [0.5]

    def test_failures_are_logged_as_warnings(
        self, a: StubSink, b: StubSink, store: StateStore, caplog: pytest.LogCaptureFixture
    ) -> None:
        cfg = config()
        send(cfg, store, NIGHT)
        a.failures = [FINAL]
        caplog.set_level(logging.DEBUG, logger="sb_notify")
        run(cfg, store)
        lines = {r.getMessage(): r.levelno for r in caplog.records}
        assert lines == {
            "flush sink=a type=stub-a events=1 sent=0 attempts=1"
            " error='stub send failed: HTTP 404'": logging.WARNING,
            "flush sink=b type=stub-b events=1 sent=1 attempts=1": logging.INFO,
        }

    def test_sink_removed_from_config_keeps_rows(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        send(config(), store, NIGHT)
        only_a = parse_config(
            {
                "sinks": {"a": {"type": "stub-a", "destination_env": "SB_A"}},
                "routes": [{"sinks": ["a"]}],
                "quiet_hours": QUIET,
            }
        )
        result = run(only_a, store)
        assert result.sinks[1] == SinkFlush(
            "b", "-", events=1, sent=0, attempts=0, error="sink b is no longer in the config"
        )
        assert [row[0] for row in outbox(store)] == ["b"]

    def test_unexpected_error_releases_the_rows(
        self, a: StubSink, b: StubSink, store: StateStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg = config()
        send(cfg, store, NIGHT)
        monkeypatch.delitem(registry._sinks, "stub-a")
        result = run(cfg, store)
        assert result.sinks[0].error == "Unsupported platform: stub-a"
        assert result.sinks[1].delivered
        rows = outbox(store)
        assert [(row[0], row[7]) for row in rows] == [("a", None)]

    def test_release_failure_is_contained(
        self, a: StubSink, b: StubSink, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        class Broken(StateStore):
            def delete_sent(self, token: str, ids: Any) -> None:
                raise StateError("state write failed (OperationalError)")

            def release(self, token: str, ids: Any) -> None:
                raise StateError("state write failed (OperationalError)")

        broken = Broken(tmp_path / "broken.db")
        cfg = config()
        send(cfg, broken, NIGHT)
        caplog.set_level(logging.WARNING, logger="sb_notify")
        result = run(cfg, broken)
        assert not result.ok
        assert "flush release failed" in caplog.text
        assert all(row[7] is not None for row in outbox(broken))  # stale later

    def test_unopenable_store_is_an_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        blocker = tmp_path / "file"
        blocker.write_text("")
        monkeypatch.setenv(STATE_ENV, str(blocker / "state.db"))
        result = flush(config=config(), now=lambda: MORNING)
        assert not result.ok
        assert result.error is not None
        assert "cannot create state dir" in result.error

    def test_malformed_row_fails_without_claiming(self, store: StateStore) -> None:
        with store.transaction() as conn:
            conn.execute(
                "INSERT INTO outbox (sink, event, held_at, source, level)"
                " VALUES ('a', '[1]', 0, 's', 'info')"
            )
        result = run(config(), store)
        assert result.error == "malformed outbox row (ValueError)"
        assert outbox(store)[0][7] is None


class TestClaims:
    def test_inside_the_window_nothing_is_sent(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        cfg = config()
        send(cfg, store, NIGHT)
        result = run(cfg, store, NIGHT + 3600)
        assert result == FlushResult(held_until="07:00 America/New_York")
        assert result.ok
        assert not a.sent
        assert len(outbox(store)) == 2

    def test_empty_outbox(self, store: StateStore) -> None:
        assert run(config(), store) == FlushResult()

    def test_a_live_claim_is_left_alone_and_a_stale_one_is_taken(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        cfg = config()
        send(cfg, store, NIGHT)
        store.claim(MORNING)  # a flusher that then died
        assert run(cfg, store, MORNING + 60).sinks == ()
        assert not a.sent
        result = run(cfg, store, MORNING + STALE_CLAIM_SECONDS)
        assert result.ok
        assert len(digests(a)) == 1

    def test_a_reclaimed_row_is_not_deleted_by_its_old_owner(self, store: StateStore) -> None:
        store.hold(Event(source="s", title="t"), ["a"], NIGHT)
        old, (row,) = store.claim(MORNING)
        new, _ = store.claim(MORNING + STALE_CLAIM_SECONDS)
        store.delete_sent(old, [row.id])
        store.release(old, [row.id])
        assert outbox(store)[0][7] == new

    def test_claims_are_disjoint_across_connections(self, tmp_path: Path) -> None:
        path = tmp_path / "shared.db"
        one, two = StateStore(path), StateStore(path)
        one.hold(Event(source="s", title="t"), ["a", "b"], NIGHT)
        _, first = one.claim(MORNING)
        _, second = two.claim(MORNING)
        assert len(first) == 2
        assert second == []
        one.close()
        two.close()

    def test_concurrent_flushers_never_double_send(
        self, a: StubSink, b: StubSink, tmp_path: Path
    ) -> None:
        path = tmp_path / "shared.db"
        cfg = config(rate_limit={"enabled": False})
        holder = StateStore(path)
        for n in range(20):
            send(cfg, holder, NIGHT + n, title=f"e{n}")
        stores = [StateStore(path) for _ in range(4)]
        barrier = threading.Barrier(len(stores))
        results: list[FlushResult] = []

        def flusher(own: StateStore) -> None:
            barrier.wait()
            results.append(run(cfg, own))

        threads = [threading.Thread(target=flusher, args=(s,)) for s in stores]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert all(r.ok for r in results)
        assert len(digests(a)) == len(digests(b)) == 1
        assert sum(s.events for r in results for s in r.sinks) == 40
        assert holder.outbox_size() == 0
        for own in (holder, *stores):
            own.close()


class TestOneByOne:
    def test_digest_false_sends_each_event_in_order(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        cfg = config({**QUIET, "digest": False})
        for n in range(3):
            send(cfg, store, NIGHT + n, title=f"e{n}")
        result = run(cfg, store)
        assert result.ok
        assert result.sinks[0] == SinkFlush("a", "stub-a", events=3, sent=3, attempts=3)
        assert [event.title for _, event in a.sent] == ["e0", "e1", "e2"]
        assert digests(a) == []
        assert outbox(store) == []

    def test_a_failure_stops_that_sink_and_keeps_the_rest(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        cfg = config({**QUIET, "digest": False})
        for n in range(3):
            send(cfg, store, NIGHT + n, title=f"e{n}")
        # e0 delivers, e1 fails, e2 is never tried.
        original = a.send_event

        def second_fails(destination: str, event: Event) -> Any:
            if event.title == "e1":
                a.sent.append((destination, event))
                raise FINAL
            return original(destination, event)

        a.send_event = second_fails  # type: ignore[method-assign]
        result = run(cfg, store)
        assert result.sinks[0] == SinkFlush(
            "a", "stub-a", events=3, sent=1, attempts=2, error="stub send failed: HTTP 404"
        )
        assert [event.title for _, event in a.sent] == ["e0", "e1"]
        assert [(row[0], row[7]) for row in outbox(store)] == [("a", None), ("a", None)]


class TestAutoFlush:
    def test_first_notify_after_the_window_flushes_first(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        cfg = config()
        send(cfg, store, NIGHT, title="overnight")
        result = send(cfg, store, MORNING, title="morning")
        assert result.status is NotifyStatus.DELIVERED
        assert [event.kind for _, event in a.sent] == [DIGEST_KIND, "jt.disk"]
        assert a.sent[1][1].title == "morning"
        assert outbox(store) == []

    def test_unrouted_notify_still_flushes(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        cfg = parse_config(
            {
                "sinks": {"a": {"type": "stub-a", "destination_env": "SB_A"}},
                "routes": [{"match": {"source": ["jt"]}, "sinks": ["a"]}],
                "quiet_hours": QUIET,
            }
        )
        send(cfg, store, NIGHT)
        assert send(cfg, store, MORNING, source="other").status is NotifyStatus.UNROUTED
        assert len(digests(a)) == 1

    def test_failed_auto_flush_does_not_affect_the_call(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        cfg = config()
        send(cfg, store, NIGHT)
        a.failures = [FINAL]  # the digest fails; the new event then delivers
        result = send(cfg, store, MORNING)
        assert result.status is NotifyStatus.DELIVERED
        assert result.outcomes[0].delivered
        assert [row[0] for row in outbox(store)] == ["a"]

    def test_raising_auto_flush_is_contained(
        self,
        a: StubSink,
        b: StubSink,
        store: StateStore,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        cfg = config()
        send(cfg, store, NIGHT)

        def boom(**_kwargs: Any) -> FlushResult:
            raise RuntimeError("secret-ish detail")

        monkeypatch.setattr(flush_module, "flush", boom)
        caplog.set_level(logging.WARNING, logger="sb_notify")
        assert send(cfg, store, MORNING).status is NotifyStatus.DELIVERED
        assert "sb_notify auto-flush failed (unexpected RuntimeError)" in caplog.text
        assert "secret-ish" not in caplog.text

    def test_not_run_when_the_outbox_is_empty(
        self, a: StubSink, b: StubSink, store: StateStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[Any] = []
        monkeypatch.setattr(flush_module, "flush", lambda **kw: calls.append(kw))
        send(config(), store, MORNING)
        assert calls == []

    def test_not_run_inside_the_window_even_when_ignoring_it(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        cfg = config()
        send(cfg, store, NIGHT)
        send(cfg, store, NIGHT + 60, ignore_quiet_hours=True)
        assert digests(a) == []
        assert len(outbox(store)) == 2

    def test_not_run_without_quiet_hours(self, a: StubSink, store: StateStore) -> None:
        store.hold(Event(source="s", title="t"), ["a"], NIGHT)
        cfg = parse_config(
            {
                "sinks": {"a": {"type": "stub-a", "destination_env": "SB_A"}},
                "routes": [{"sinks": ["a"]}],
            }
        )
        send(cfg, store, MORNING)
        assert digests(a) == []
        assert store.outbox_size() == 1

    def test_flush_without_quiet_hours_still_sends(self, a: StubSink, store: StateStore) -> None:
        store.hold(Event(source="s", title="t"), ["a"], NIGHT)
        cfg = parse_config(
            {
                "sinks": {"a": {"type": "stub-a", "destination_env": "SB_A"}},
                "routes": [{"sinks": ["a"]}],
            }
        )
        assert run(cfg, store, NIGHT).ok
        assert digests(a)[0].title == "Held events digest: 1 event"


class TestPrune:
    def seed(self, store: StateStore, ages: dict[str, float]) -> None:
        for key, age in ages.items():
            store.record_delivery(key, MORNING - age)

    def test_old_dedupe_keys_and_rate_windows_go(self, store: StateStore) -> None:
        day = 86400.0
        self.seed(store, {"old": 8 * day, "recent": 6 * day})
        store.rate_limited("old-source", 20, MORNING - 2 * 3600)
        store.rate_limited("live-source", 20, MORNING - 60)
        result = run(config(), store)
        assert result.pruned == (1, 1)
        assert store.dedupe_entry("old") is None
        assert store.dedupe_entry("recent") is not None
        with store.transaction() as conn:
            sources = [r[0] for r in conn.execute("SELECT source FROM rate_limit")]
        assert sources == ["live-source"]

    def test_long_route_windows_keep_keys_for_twice_as_long(self, store: StateStore) -> None:
        day = 86400.0
        self.seed(store, {"keep": 11 * day, "drop": 13 * day})
        cfg = parse_config(
            {
                "sinks": {"a": {"type": "stub-a", "destination_env": "SB_A"}},
                "routes": [{"sinks": ["a"], "dedupe_window": "6d"}],
                "quiet_hours": QUIET,
            }
        )
        assert run(cfg, store).pruned == (1, 0)
        assert store.dedupe_entry("keep") is not None

    def test_pruned_inside_the_window_too(self, store: StateStore) -> None:
        self.seed(store, {"old": 30 * 86400.0})
        assert run(config(), store, NIGHT).pruned == (1, 0)

    def test_prune_failure_does_not_fail_the_flush(
        self, a: StubSink, b: StubSink, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        class NoPrune(StateStore):
            def prune(self, dedupe_before: float, rate_before: float) -> tuple[int, int]:
                raise StateError("state write failed (OperationalError)")

        broken = NoPrune(tmp_path / "noprune.db")
        cfg = config()
        send(cfg, broken, NIGHT)
        caplog.set_level(logging.WARNING, logger="sb_notify")
        result = run(cfg, broken)
        assert result.ok
        assert result.pruned == (0, 0)
        assert "state prune failed" in caplog.text


class TestDefaults:
    def test_default_config_and_store(
        self,
        a: StubSink,
        b: StubSink,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        _state: Path,
    ) -> None:
        path = tmp_path / "config.toml"
        path.write_text(
            '[sinks.a]\ntype = "stub-a"\ndestination_env = "SB_A"\n'
            '[[routes]]\nsinks = ["a"]\n'
            '[quiet_hours]\nstart = "22:00"\nend = "07:00"\n'
        )
        monkeypatch.setenv("SB_NOTIFY_CONFIG", str(path))
        assert send(router._config(None), None, NIGHT).status is NotifyStatus.HELD
        result = flush(now=lambda: MORNING, sleep=Sleeps())
        assert result.ok
        assert len(digests(a)) == 1
        assert _state.is_file()


def test_roundtrip_codec() -> None:
    from sb_notify.state import decode_event, encode_event

    event = Event(
        source="s",
        title="t \u00e9 1-0",
        highlight="1-0",
        level="error",
        kind="a.b",
        body="b",
        dedupe_key="k",
        links=(("l", "https://x"),),
        tags={"k": "v"},
    )
    assert decode_event(encode_event(event)) == event
    with pytest.raises(ValueError, match="not a JSON object"):
        decode_event("[]")


def test_secret_destinations_never_reach_the_outbox(
    a: StubSink, b: StubSink, store: StateStore
) -> None:
    send(config(), store, NIGHT, title="t", body="b")
    with store.transaction() as conn:
        dump = "\n".join(conn.iterdump())
    assert "dest-secret" not in dump
