"""Quiet hours: config, window math (DST included) and notify() holding events.

Clocks are injected epoch seconds built from New York wall-clock times, so
nothing sleeps and nothing depends on the machine's time zone.
"""

from __future__ import annotations

import datetime as dt
import logging
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any, ClassVar, cast
from zoneinfo import ZoneInfo

import pytest

from sb_notify import (
    Config,
    ConfigError,
    Event,
    Level,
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
from sb_notify.config import QuietHoursConfig, parse_config
from sb_notify.sinks.base import DeliveryError, DeliveryResult, Sink
from sb_notify.state import STATE_ENV

NY = ZoneInfo("America/New_York")
QUIET = {"start": "22:00", "end": "07:00"}


def local(year: int, month: int, day: int, hour: int, minute: int = 0, *, fold: int = 0) -> float:
    """Epoch seconds for a New York wall-clock time."""
    return dt.datetime(year, month, day, hour, minute, tzinfo=NY, fold=fold).timestamp()


NIGHT = local(2026, 11, 28, 23, 0)
MORNING = local(2026, 11, 29, 7, 30)
FINAL = DeliveryError("stub send failed: HTTP 404")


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
    return StateStore(tmp_path / "quiet.db")


def config(quiet: dict[str, Any] | None = None, **tables: Any) -> Config:
    """Sinks `a` and `b`, one route to both, and `[quiet_hours]` (22:00-07:00)."""
    data: dict[str, Any] = {
        "sinks": {
            "a": {"type": "stub-a", "destination_env": "SB_A"},
            "b": {"type": "stub-b", "destination_env": "SB_B"},
        },
        "routes": [{"sinks": ["a", "b"]}],
        "quiet_hours": QUIET if quiet is None else quiet,
        **tables,
    }
    return parse_config(data)


def send(cfg: Config, store: StateStore | None, at: float, **fields: Any) -> NotifyResult:
    event: dict[str, Any] = {"source": "jt", "kind": "jt.disk", "level": "warn", "title": "t"}
    return notify(
        config=cfg,
        state=store,
        now=lambda: at,
        sleep=lambda _s: None,
        **{
            **event,
            **fields,
        },
    )


def outbox(store: StateStore) -> list[tuple[Any, ...]]:
    with store.transaction() as conn:
        return conn.execute(
            "SELECT sink, source, level, kind, dedupe_key, held_at, repeats, claimed_by"
            " FROM outbox ORDER BY id"
        ).fetchall()


class TestConfig:
    def test_defaults(self) -> None:
        quiet = config().quiet_hours
        assert quiet == QuietHoursConfig(start=dt.time(22), end=dt.time(7))
        assert quiet.timezone == "America/New_York"
        assert quiet.levels == frozenset(Level)
        assert quiet.digest and quiet.enabled
        assert quiet.until == "07:00 America/New_York"
        assert quiet.window == "22:00\u201307:00 America/New_York"

    def test_absent_table_means_none(self) -> None:
        assert parse_config({}).quiet_hours is None

    def test_every_key(self) -> None:
        quiet = config(
            {
                "start": "23:30",
                "end": "06:15",
                "timezone": "Europe/London",
                "levels": ["info", "warn"],
                "digest": False,
                "enabled": False,
            }
        ).quiet_hours
        assert quiet == QuietHoursConfig(
            start=dt.time(23, 30),
            end=dt.time(6, 15),
            timezone="Europe/London",
            levels=frozenset({Level.INFO, Level.WARN}),
            digest=False,
            enabled=False,
        )

    @pytest.mark.parametrize(
        ("quiet", "message"),
        [
            ({"end": "07:00"}, r"quiet_hours.start is required"),
            ({"start": "22:00"}, r"quiet_hours.end is required"),
            ({"start": "7:00", "end": "08:00"}, r"quiet_hours.start must be a 24-hour time"),
            ({"start": "24:00", "end": "08:00"}, r"24-hour time"),
            ({"start": "22:60", "end": "08:00"}, r"24-hour time"),
            ({"start": "22:00:00", "end": "08:00"}, r"24-hour time"),
            ({"start": 2200, "end": "08:00"}, r"24-hour time"),
            ({"start": "22:00", "end": "late"}, r"quiet_hours.end must be a 24-hour time"),
            ({"start": "22:00", "end": "22:00"}, r"must differ"),
            ({**QUIET, "timezone": "Mars/Olympus"}, r"not a known IANA time zone"),
            ({**QUIET, "timezone": "America"}, r"not a known IANA time zone"),
            ({**QUIET, "timezone": "../etc/passwd"}, r"not a known IANA time zone"),
            ({**QUIET, "timezone": ""}, r"must be an IANA time zone name"),
            ({**QUIET, "timezone": 5}, r"must be an IANA time zone name"),
            ({**QUIET, "levels": ["loud"]}, r"quiet_hours.levels 'loud' is not a level"),
            ({**QUIET, "levels": []}, r"non-empty list"),
            ({**QUIET, "digest": "yes"}, r"quiet_hours.digest must be true or false"),
            ({**QUIET, "enabled": 1}, r"quiet_hours.enabled must be true or false"),
            ({**QUIET, "begin": "x"}, r"unknown key in \[quiet_hours\]: begin"),
        ],
    )
    def test_rejects(self, quiet: dict[str, Any], message: str) -> None:
        with pytest.raises(ConfigError, match=message):
            config(quiet)

    def test_not_a_table(self) -> None:
        with pytest.raises(ConfigError, match=r"\[quiet_hours\] must be a table"):
            parse_config({"quiet_hours": "22:00"})


class TestWindow:
    @pytest.mark.parametrize(
        ("hour", "minute", "inside"),
        [
            (21, 59, False),
            (22, 0, True),
            (23, 59, True),
            (0, 0, True),
            (3, 0, True),
            (6, 59, True),
            (7, 0, False),
            (12, 0, False),
        ],
    )
    def test_crossing_midnight(self, hour: int, minute: int, inside: bool) -> None:
        quiet = config().quiet_hours
        assert quiet is not None
        day = 28 if hour >= 12 else 29
        assert quiet.contains(local(2026, 11, day, hour, minute)) is inside

    @pytest.mark.parametrize(
        ("hour", "minute", "inside"),
        [(11, 59, False), (12, 0, True), (12, 59, True), (13, 0, False), (23, 0, False)],
    )
    def test_same_day_window(self, hour: int, minute: int, inside: bool) -> None:
        quiet = config({"start": "12:00", "end": "13:00"}).quiet_hours
        assert quiet is not None
        assert quiet.contains(local(2026, 11, 28, hour, minute)) is inside

    def test_uses_the_configured_zone_not_utc(self) -> None:
        quiet = config({**QUIET, "timezone": "Asia/Tokyo"}).quiet_hours
        assert quiet is not None
        tokyo = ZoneInfo("Asia/Tokyo")
        assert quiet.contains(dt.datetime(2026, 11, 28, 23, tzinfo=tokyo).timestamp())
        assert not quiet.contains(dt.datetime(2026, 11, 28, 12, tzinfo=tokyo).timestamp())

    def test_spring_forward_night(self) -> None:
        """2026-03-08: 02:00 EST jumps to 03:00 EDT, so the night is 8 hours."""
        quiet = config().quiet_hours
        assert quiet is not None
        start, end = local(2026, 3, 7, 22), local(2026, 3, 8, 7)
        assert end - start == 8 * 3600
        assert quiet.contains(start)
        assert quiet.contains(local(2026, 3, 8, 1, 59))
        assert quiet.contains(local(2026, 3, 8, 3, 0))  # first instant after the gap
        assert quiet.contains(end - 1)
        assert not quiet.contains(end)
        # 11:30 UTC is 06:30 the night before the change but 07:30 after it.
        utc = dt.UTC
        assert quiet.contains(dt.datetime(2026, 3, 7, 11, 30, tzinfo=utc).timestamp())
        assert not quiet.contains(dt.datetime(2026, 3, 8, 11, 30, tzinfo=utc).timestamp())

    def test_fall_back_night(self) -> None:
        """2026-11-01: 02:00 EDT falls back to 01:00 EST, so the night is 10 hours."""
        quiet = config().quiet_hours
        assert quiet is not None
        start, end = local(2026, 10, 31, 22), local(2026, 11, 1, 7)
        assert end - start == 10 * 3600
        first, second = local(2026, 11, 1, 1, 30), local(2026, 11, 1, 1, 30, fold=1)
        assert second - first == 3600
        assert quiet.contains(first) and quiet.contains(second)
        assert quiet.contains(end - 1)
        assert not quiet.contains(end)
        utc = dt.UTC
        assert not quiet.contains(dt.datetime(2026, 10, 31, 11, 30, tzinfo=utc).timestamp())
        assert quiet.contains(dt.datetime(2026, 11, 1, 11, 30, tzinfo=utc).timestamp())

    def test_end_inside_the_spring_gap(self) -> None:
        quiet = config({"start": "22:00", "end": "02:30"}).quiet_hours
        assert quiet is not None
        assert quiet.contains(local(2026, 3, 8, 1, 59))
        assert not quiet.contains(local(2026, 3, 8, 3, 0))

    def test_holds_needs_enabled_and_level(self) -> None:
        quiet = config({**QUIET, "levels": ["info"]}).quiet_hours
        assert quiet is not None
        assert quiet.holds(Level.INFO, NIGHT)
        assert not quiet.holds(Level.CRITICAL, NIGHT)
        assert not quiet.holds(Level.INFO, MORNING)
        off = config({**QUIET, "enabled": False}).quiet_hours
        assert off is not None
        assert off.contains(NIGHT)
        assert not off.active(NIGHT)
        assert not off.holds(Level.INFO, NIGHT)


class TestHold:
    def test_held_writes_one_row_per_routed_sink(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        result = send(config(), store, NIGHT, dedupe_key="jt:disk")
        assert result == NotifyResult(NotifyStatus.HELD, held_until="07:00 America/New_York")
        assert not result.delivered
        assert not a.sent and not b.sent
        assert outbox(store) == [
            ("a", "jt", "warn", "jt.disk", "jt:disk", NIGHT, 0, None),
            ("b", "jt", "warn", "jt.disk", "jt:disk", NIGHT, 0, None),
        ]

    def test_held_row_keeps_the_whole_event(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        event = Event(
            source="jt",
            title="Disk",
            level="critical",
            kind="jt.disk",
            body="39 GB free",
            dedupe_key="k",
            links=(("Runbook", "https://example.com/r"),),
            tags={"host": "mini"},
        )
        notify(event, config=config(), state=store, now=lambda: NIGHT)
        _, rows = store.claim(MORNING)
        assert [row.event for row in rows] == [event, event]

    @pytest.mark.parametrize("level", ["info", "warn", "error", "critical"])
    def test_every_level_is_held_by_default(
        self, a: StubSink, b: StubSink, store: StateStore, level: str
    ) -> None:
        assert send(config(), store, NIGHT, level=level).status is NotifyStatus.HELD

    def test_levels_filter(self, a: StubSink, b: StubSink, store: StateStore) -> None:
        cfg = config({**QUIET, "levels": ["info", "warn"]})
        assert send(cfg, store, NIGHT, level="info").status is NotifyStatus.HELD
        assert send(cfg, store, NIGHT, level="critical").status is NotifyStatus.DELIVERED
        assert len(a.sent) == 1

    def test_outside_the_window_sends(self, a: StubSink, b: StubSink, store: StateStore) -> None:
        assert send(config(), store, MORNING).status is NotifyStatus.DELIVERED
        assert outbox(store) == []

    def test_disabled_sends(self, a: StubSink, b: StubSink, store: StateStore) -> None:
        cfg = config({**QUIET, "enabled": False})
        assert send(cfg, store, NIGHT).status is NotifyStatus.DELIVERED

    def test_unrouted_is_not_held(self, a: StubSink, store: StateStore) -> None:
        cfg = parse_config(
            {
                "sinks": {"a": {"type": "stub-a", "destination_env": "SB_A"}},
                "routes": [{"match": {"source": ["jt"]}, "sinks": ["a"]}],
                "quiet_hours": QUIET,
            }
        )
        assert send(cfg, store, NIGHT, source="other").status is NotifyStatus.UNROUTED
        assert outbox(store) == []

    def test_ignore_quiet_hours_sends_now(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        result = send(config(), store, NIGHT, ignore_quiet_hours=True)
        assert result.status is NotifyStatus.DELIVERED
        assert len(a.sent) == len(b.sent) == 1
        assert outbox(store) == []

    def test_deliver_to_bypasses_quiet_hours(
        self, a: StubSink, b: StubSink, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("time.time", lambda: NIGHT)
        result = router.deliver_to("a", Event(source="s", title="t"), config=config())
        assert result.delivered
        assert len(a.sent) == 1

    def test_held_is_not_an_error_when_strict(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        assert send(config(), store, NIGHT, strict=True).status is NotifyStatus.HELD

    def test_held_is_logged(
        self, a: StubSink, b: StubSink, store: StateStore, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG, logger="sb_notify")
        send(config(), store, NIGHT)
        (record,) = caplog.records
        assert record.levelno == logging.INFO
        assert "outcome=held" in record.getMessage()
        assert "sinks=a,b" in record.getMessage()


class TestDedupeWhileHeld:
    def test_repeats_are_suppressed_and_counted_not_queued(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        cfg = config()
        assert send(cfg, store, NIGHT, dedupe_key="k").status is NotifyStatus.HELD
        for minutes in (10, 20):
            result = send(cfg, store, NIGHT + minutes * 60, dedupe_key="k")
            assert result.reason is SuppressReason.DUPLICATE
        rows = outbox(store)
        assert len(rows) == 2  # one per sink, not one per repeat
        assert [row[6] for row in rows] == [2, 2]
        entry = store.dedupe_entry("k")
        assert entry is not None
        assert (entry.last_sent, entry.suppressed) == (NIGHT, 2)

    def test_a_new_window_queues_again_and_counts_only_the_newest(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        cfg = config(dedupe={"window": "1h"})
        send(cfg, store, NIGHT, dedupe_key="k")
        send(cfg, store, NIGHT + 3600, dedupe_key="k")  # window over: held again
        send(cfg, store, NIGHT + 3660, dedupe_key="k")  # repeat of the second
        assert [(row[0], row[6]) for row in outbox(store)] == [
            ("a", 0),
            ("b", 0),
            ("a", 1),
            ("b", 1),
        ]

    def test_no_dedupe_does_not_record_the_key(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        send(config(), store, NIGHT, dedupe_key="k", dedupe=False)
        assert store.dedupe_entry("k") is None
        assert send(config(), store, NIGHT, dedupe_key="k").status is NotifyStatus.HELD

    def test_dedupe_disabled_does_not_record_the_key(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        cfg = config(dedupe={"enabled": False})
        send(cfg, store, NIGHT, dedupe_key="k")
        assert store.dedupe_entry("k") is None

    def test_rate_limit_applies_before_holding(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        cfg = config(rate_limit={"per_source_per_minute": 1})
        assert send(cfg, store, NIGHT).status is NotifyStatus.HELD
        assert send(cfg, store, NIGHT).reason is SuppressReason.RATE_LIMITED
        assert len(outbox(store)) == 2


class TestStoreUnavailable:
    def test_unopenable_store_sends_anyway_and_warns(
        self,
        a: StubSink,
        b: StubSink,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        blocker = tmp_path / "not-a-dir"
        blocker.write_text("")
        monkeypatch.setenv(STATE_ENV, str(blocker / "state.db"))
        caplog.set_level(logging.DEBUG, logger="sb_notify")
        for _ in range(2):
            assert send(config(), None, NIGHT).status is NotifyStatus.DELIVERED
        assert len(a.sent) == len(b.sent) == 2
        honoured = [r for r in caplog.records if "could not be honoured" in r.getMessage()]
        assert len(honoured) == 2  # one per event that went out at night
        assert all(r.levelno == logging.WARNING for r in honoured)
        assert "source=jt kind=jt.disk level=warn" in honoured[0].getMessage()

    def test_hold_write_failure_sends_anyway(
        self, a: StubSink, b: StubSink, caplog: pytest.LogCaptureFixture
    ) -> None:
        class NoHold(StateStore):
            def hold(
                self, event: Event, sinks: Any, now: float, record_key: str | None = None
            ) -> int:
                raise StateError("state write failed (OperationalError)")

        caplog.set_level(logging.DEBUG, logger="sb_notify")
        result = send(config(), NoHold.memory(), NIGHT)
        assert result.status is NotifyStatus.DELIVERED
        assert "quiet hours could not be honoured" in caplog.text

    def test_hold_is_all_or_nothing(self, a: StubSink, b: StubSink, store: StateStore) -> None:
        event = Event(source="jt", title="t", dedupe_key="k")
        store.close()
        with pytest.raises(StateError):
            store.hold(event, ["a", "b"], NIGHT, record_key="k")
        fresh = StateStore(store.path)  # type: ignore[arg-type]
        assert outbox(fresh) == []
        assert fresh.dedupe_entry("k") is None

    def test_memory_store_holds_and_warns_once(
        self, a: StubSink, b: StubSink, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.WARNING, logger="sb_notify")
        memory = StateStore.memory()
        assert send(config(), memory, NIGHT).status is NotifyStatus.HELD
        assert send(config(), memory, NIGHT + 60).status is NotifyStatus.HELD
        warnings = [r for r in caplog.records if "not persistent" in r.getMessage()]
        assert len(warnings) == 1
        assert "lost when this process exits" in warnings[0].getMessage()

    def test_persistent_store_or_no_quiet_hours_does_not_warn(
        self, a: StubSink, b: StubSink, store: StateStore, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.WARNING, logger="sb_notify")
        send(config(), store, NIGHT)
        no_quiet = parse_config(
            {"sinks": {"a": {"type": "stub-a", "destination_env": "SB_A"}}, "routes": []}
        )
        send(no_quiet, StateStore.memory(), NIGHT, dedupe_key="k")
        send(config({**QUIET, "enabled": False}), StateStore.memory(), NIGHT, dedupe_key="k")
        assert caplog.records == []


class TestMigration:
    def test_v1_file_gains_the_outbox_and_keeps_its_data(self, tmp_path: Path) -> None:
        from sb_notify import state

        path = tmp_path / "v1.db"
        conn = sqlite3.connect(path)
        for statement in state.MIGRATIONS[0]:
            conn.execute(statement)
        conn.execute("INSERT INTO dedupe (key, last_sent, suppressed) VALUES ('k', 1.0, 4)")
        conn.execute("PRAGMA user_version = 1")
        conn.commit()
        conn.close()

        store = StateStore(path)
        assert store.version == 2
        entry = store.dedupe_entry("k")
        assert entry is not None
        assert entry.suppressed == 4
        store.hold(Event(source="jt", title="t"), ["a"], NIGHT)
        assert store.outbox_size() == 1
        store.close()


SCORE = {"source": "mt", "kind": "mt.tournament_score", "level": "info", "title": "2-1"}


def mixed(**tables: Any) -> Config:
    """`a` is a score feed with `quiet_hours = false`; `b` takes everything, held."""
    return config(
        routes=[
            {
                "match": {"kind": ["mt.tournament_score"]},
                "sinks": ["a"],
                "quiet_hours": False,
                "continue": True,
            },
            {"sinks": ["b"]},
        ],
        **tables,
    )


class TestPerRouteOptOut:
    def test_route_key_parses_and_defaults_to_true(self) -> None:
        routes = mixed().routes
        assert [route.quiet_hours for route in routes] == [False, True]

    @pytest.mark.parametrize("value", ["false", 0, None])
    def test_route_key_must_be_a_bool(self, value: object) -> None:
        with pytest.raises(ConfigError, match=r"routes\[1\]\.quiet_hours must be true or false"):
            config(routes=[{"sinks": ["a"], "quiet_hours": value}])

    def test_exempt_only_route_sends_during_the_window(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        cfg = config(routes=[{"sinks": ["a", "b"], "quiet_hours": False}])
        result = send(cfg, store, NIGHT, **SCORE)
        assert result.status is NotifyStatus.DELIVERED
        assert result.held_until is None
        assert not any(o.held for o in result.outcomes)
        assert len(a.sent) == len(b.sent) == 1
        assert outbox(store) == []

    def test_route_keeping_quiet_hours_holds(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        cfg = config(routes=[{"sinks": ["a", "b"], "quiet_hours": True}])
        result = send(cfg, store, NIGHT, **SCORE)
        assert result == NotifyResult(NotifyStatus.HELD, held_until="07:00 America/New_York")
        assert not a.sent and not b.sent

    def test_event_matching_both_sends_exempt_and_holds_the_rest(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        result = send(mixed(), store, NIGHT, dedupe_key="score:1", **SCORE)
        assert result.status is NotifyStatus.DELIVERED
        assert result.delivered
        assert result.held_until == "07:00 America/New_York"
        assert result.outcomes == (
            SinkOutcome(sink="a", type="stub-a", delivered=True, attempts=1),
            SinkOutcome(sink="b", type="stub-b", delivered=False, attempts=0, held=True),
        )
        assert len(a.sent) == 1 and not b.sent
        assert [row[0] for row in outbox(store)] == ["b"]
        # Recorded once, with the hold: the repeat is a duplicate everywhere.
        repeat = send(mixed(), store, NIGHT + 60, dedupe_key="score:1", **SCORE)
        assert repeat.reason is SuppressReason.DUPLICATE
        assert len(a.sent) == 1

    def test_non_matching_event_is_held_everywhere(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        assert send(mixed(), store, NIGHT).status is NotifyStatus.HELD
        assert [row[0] for row in outbox(store)] == ["b"]

    def test_same_sink_through_both_kinds_of_route_is_held(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        cfg = config(
            routes=[
                {"sinks": ["a"], "quiet_hours": False, "continue": True},
                {"sinks": ["a"]},
            ]
        )
        result = send(cfg, store, NIGHT, **SCORE)
        assert result == NotifyResult(NotifyStatus.HELD, held_until="07:00 America/New_York")
        assert not a.sent
        assert [row[0] for row in outbox(store)] == ["a"]

    def test_failed_exempt_sink_is_failed_with_held_until(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        a.failures = [FINAL]
        result = send(mixed(), store, NIGHT, dedupe_key="score:2", **SCORE)
        assert result.status is NotifyStatus.FAILED
        assert result.held_until == "07:00 America/New_York"
        assert [(o.sink, o.delivered, o.held, o.error) for o in result.outcomes] == [
            ("a", False, False, "stub send failed: HTTP 404"),
            ("b", False, True, None),
        ]
        # Held at b, so the key counts as reached.
        assert store.dedupe_entry("score:2") is not None

    def test_strict_names_only_the_failed_sink(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        a.failures = [FINAL]
        with pytest.raises(NotifyError) as exc:
            send(mixed(), store, NIGHT, strict=True, **SCORE)
        assert str(exc.value) == "notify failed: a: stub send failed: HTTP 404"
        assert send(mixed(), store, NIGHT, strict=True, **SCORE).delivered

    def test_fallback_is_never_triggered_by_held_sinks(
        self, a: StubSink, b: StubSink, store: StateStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        c = StubSink()
        monkeypatch.setitem(registry._sinks, "stub-c", c)
        monkeypatch.setenv("SB_C", "dest-secret-c")
        sinks = {
            "a": {"type": "stub-a", "destination_env": "SB_A"},
            "b": {"type": "stub-b", "destination_env": "SB_B"},
            "c": {"type": "stub-c", "destination_env": "SB_C"},
        }
        cfg = mixed(sinks=sinks, defaults={"fallback_sink": "c"})
        # All held: no send at all, fallback included.
        assert send(cfg, store, NIGHT).status is NotifyStatus.HELD
        # Exempt sink delivered, b held: fallback not needed.
        result = send(cfg, store, NIGHT, **SCORE)
        assert result.status is NotifyStatus.DELIVERED
        assert not c.sent
        # Exempt sink failed: fallback covers the sinks sent now, b stays held.
        a.failures = [FINAL]
        result = send(cfg, store, NIGHT, **SCORE)
        assert result.status is NotifyStatus.DELIVERED
        assert [(o.sink, o.delivered, o.held, o.used_fallback) for o in result.outcomes] == [
            ("a", False, False, False),
            ("b", False, True, False),
            ("c", True, False, True),
        ]
        assert len(c.sent) == 1
        assert [row[0] for row in outbox(store)] == ["b", "b", "b"]

    def test_outside_the_window_is_unchanged(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        result = send(mixed(), store, MORNING, **SCORE)
        assert result.status is NotifyStatus.DELIVERED
        assert result.held_until is None
        assert [(o.sink, o.delivered, o.held) for o in result.outcomes] == [
            ("a", True, False),
            ("b", True, False),
        ]
        assert outbox(store) == []

    def test_ignore_quiet_hours_is_unchanged(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        result = send(mixed(), store, NIGHT, ignore_quiet_hours=True, **SCORE)
        assert result.status is NotifyStatus.DELIVERED
        assert result.held_until is None
        assert len(a.sent) == len(b.sent) == 1
        assert outbox(store) == []

    def test_level_outside_quiet_levels_sends_everywhere(
        self, a: StubSink, b: StubSink, store: StateStore
    ) -> None:
        cfg = mixed(quiet_hours={**QUIET, "levels": ["warn"]})
        result = send(cfg, store, NIGHT, **SCORE)
        assert result.held_until is None
        assert len(a.sent) == len(b.sent) == 1

    def test_store_unavailable_sends_every_sink(self, a: StubSink, b: StubSink) -> None:
        class NoHold(StateStore):
            def hold(
                self, event: Event, sinks: Any, now: float, record_key: str | None = None
            ) -> int:
                raise StateError("state write failed (OperationalError)")

        result = send(mixed(), NoHold.memory(), NIGHT, **SCORE)
        assert result.status is NotifyStatus.DELIVERED
        assert result.held_until is None
        assert len(a.sent) == len(b.sent) == 1

    def test_mixed_outcome_is_one_log_line(
        self, a: StubSink, b: StubSink, store: StateStore, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG, logger="sb_notify")
        send(mixed(), store, NIGHT, **SCORE)
        (record,) = caplog.records
        message = record.getMessage()
        assert record.levelno == logging.INFO
        assert "outcome=delivered" in message
        assert "sinks=a,b delivered=a" in message
        assert " held=b" in message
        assert "errors=" not in message
        assert record.sb_notify["held"] == ["b"]
