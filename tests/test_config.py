"""Routing config: loading, validation and route matching."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest

from sb_notify import Config, ConfigError, Event, Level, load_config
from sb_notify.config import (
    CONFIG_ENV,
    DEFAULT_PATH,
    DedupeConfig,
    DestinationError,
    Match,
    RateLimitConfig,
    Route,
    RoutedSink,
    SinkConfig,
    config_path,
    parse_config,
    parse_duration,
)

GOOD = """
[sinks.slack-alerts]
type = "slack"
destination_env = "SB_NOTIFY_SLACK_ALERTS_WEBHOOK"

[sinks.slack-reports]
type = "slack"
destination_env = "SB_NOTIFY_SLACK_REPORTS_WEBHOOK"

[sinks.slack-mt-invites]
type = "slack"
destination_env = "SB_NOTIFY_SLACK_MT_INVITES_WEBHOOK"

[sinks.tg-me]
type = "telegram"
destination_env = "SB_NOTIFY_TELEGRAM_ME"

[[routes]]
match = { kind = ["mt.invite_request"] }
sinks = ["slack-mt-invites"]

[[routes]]
match = { level = ["error", "critical", "warn"] }
sinks = ["slack-alerts"]

[[routes]]
match = { level = ["info"] }
sinks = ["slack-reports"]

[defaults]
fallback_sink = "tg-me"

[quiet_hours]
start = "22:00"
end = "07:00"

[dedupe]
window = "1h"

[rate_limit]
per_source_per_minute = 20
"""


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(text)
    return path


def _sinks(**names: str) -> dict[str, Any]:
    return {name: {"type": kind, "destination_env": f"ENV_{name}"} for name, kind in names.items()}


class TestLoading:
    def test_loads_the_design_doc_example(self, tmp_path: Path) -> None:
        config = load_config(_write(tmp_path, GOOD))
        assert set(config.sinks) == {"slack-alerts", "slack-reports", "slack-mt-invites", "tg-me"}
        assert config.sinks["tg-me"] == SinkConfig(
            name="tg-me", type="telegram", destination_env="SB_NOTIFY_TELEGRAM_ME"
        )
        assert config.routes[0] == Route(Match(kind=("mt.invite_request",)), ("slack-mt-invites",))
        assert config.routes[1].match.level == (Level.ERROR, Level.CRITICAL, Level.WARN)
        assert config.fallback_sink == "tg-me"
        assert config.path == (tmp_path / "config.toml").absolute()

    def test_explicit_path_beats_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(CONFIG_ENV, str(tmp_path / "other.toml"))
        assert config_path(tmp_path / "x.toml") == (tmp_path / "x.toml").absolute()

    def test_env_beats_default(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        path = _write(tmp_path, GOOD)
        monkeypatch.setenv(CONFIG_ENV, str(path))
        assert load_config().path == path.absolute()

    def test_default_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(CONFIG_ENV, raising=False)
        assert config_path() == DEFAULT_PATH.expanduser().absolute()

    def test_empty_env_falls_back_to_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(CONFIG_ENV, "")
        assert config_path() == DEFAULT_PATH.expanduser().absolute()

    def test_missing_file(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="config file not found"):
            load_config(tmp_path / "nope.toml")

    def test_unreadable_file(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="cannot read config"):
            load_config(tmp_path)  # a directory

    def test_invalid_toml(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="invalid TOML"):
            load_config(_write(tmp_path, "[sinks\n"))

    def test_error_names_the_file(self, tmp_path: Path) -> None:
        path = _write(tmp_path, "[bogus]\n")
        with pytest.raises(ConfigError, match=str(path.absolute())):
            load_config(path)

    def test_empty_config_is_valid(self) -> None:
        assert parse_config({}) == Config()

    def test_is_a_value_error(self) -> None:
        assert issubclass(ConfigError, ValueError)


class TestModel:
    def test_frozen(self) -> None:
        config = parse_config({"sinks": _sinks(a="slack")})
        with pytest.raises(dataclasses.FrozenInstanceError):
            config.fallback_sink = "a"  # type: ignore[misc]
        with pytest.raises(TypeError):
            config.sinks["b"] = config.sinks["a"]  # type: ignore[index]

    def test_match_tags_are_read_only_copies(self) -> None:
        tags = {"env": "prod"}
        match = Match(tags=tags)
        tags["env"] = "dev"
        assert match.tags == {"env": "prod"}


class TestValidation:
    @pytest.mark.parametrize(
        ("data", "message"),
        [
            ({"bogus": {}}, "unknown top-level table: bogus"),
            ({"sinks": []}, r"\[sinks\] must be a table"),
            ({"sinks": {"a": "slack"}}, r"\[sinks.a\] must be a table"),
            ({"sinks": {"a": {"type": "sms", "destination_env": "X"}}}, "not a known sink type"),
            ({"sinks": {"a": {"destination_env": "X"}}}, "sinks.a.type must be a string"),
            ({"sinks": {"a": {"type": "slack"}}}, "destination_env must be a non-empty"),
            ({"sinks": {"a": {"type": "slack", "destination_env": " "}}}, "destination_env"),
            (
                {"sinks": {"a": {"type": "slack", "destination_env": "X", "url": "u"}}},
                r"unknown key in \[sinks.a\]: url",
            ),
            (
                {"sinks": {"a": {"type": "slack", "destination_env": "X", "format": "tiny"}}},
                "sinks.a.format must be one of full, compact, feed",
            ),
            ({"routes": {}}, "routes must be an array"),
            ({"routes": ["x"]}, r"routes\[1\] must be a table"),
            ({"routes": [{"sinks": ["nope"]}]}, "unknown sink 'nope'"),
            ({"routes": [{}]}, r"routes\[1\].sinks must be a non-empty list"),
            ({"routes": [{"sinks": []}]}, "sinks must be a non-empty list"),
            ({"routes": [{"sinks": "a"}]}, "sinks must be a non-empty list"),
            ({"routes": [{"sinks": ["a"], "continue": "yes"}]}, "continue must be true or false"),
            ({"routes": [{"sinks": ["a"], "contine": True}]}, "unknown key in routes"),
            (
                {"routes": [{"sinks": ["a"], "quiet_hours": "no"}]},
                r"routes\[1\]\.quiet_hours must be true or false",
            ),
            ({"routes": [{"sinks": ["a"], "match": "all"}]}, "match must be a table"),
            ({"routes": [{"sinks": ["a"], "match": {"lvl": ["info"]}}]}, "unknown key"),
            ({"routes": [{"sinks": ["a"], "match": {"level": ["fatal"]}}]}, "'fatal' is not a"),
            ({"routes": [{"sinks": ["a"], "match": {"level": "info"}}]}, "non-empty list"),
            ({"routes": [{"sinks": ["a"], "match": {"kind": []}}]}, "non-empty list"),
            (
                {"routes": [{"sinks": ["a"], "match": {"kind": ["mt invite"]}}]},
                "'mt invite' is not a dotted kind",
            ),
            ({"routes": [{"sinks": ["a"], "match": {"kind": ["mt."]}}]}, "is not a dotted kind"),
            ({"routes": [{"sinks": ["a"], "match": {"source": [1]}}]}, "non-empty list"),
            ({"routes": [{"sinks": ["a"], "match": {"tags": ["env"]}}]}, "tags must be a table"),
            ({"routes": [{"sinks": ["a"], "match": {"tags": {"n": 1}}}]}, "tags.n must be a"),
            ({"defaults": {"fallback_sink": "nope"}}, "unknown sink 'nope'"),
            ({"defaults": {"fallback_sink": 3}}, "fallback_sink must be a string"),
            ({"defaults": {"fallback": "a"}}, r"unknown key in \[defaults\]"),
            ({"defaults": "a"}, r"\[defaults\] must be a table"),
        ],
    )
    def test_rejects(self, data: dict[str, Any], message: str) -> None:
        data = {"sinks": _sinks(a="slack"), **data}
        with pytest.raises(ConfigError, match=message):
            parse_config(data)

    def test_later_route_error_is_numbered(self) -> None:
        data = {"sinks": _sinks(a="slack"), "routes": [{"sinks": ["a"]}, {"sinks": ["b"]}]}
        with pytest.raises(ConfigError, match=r"routes\[2\]"):
            parse_config(data)

    def test_unknown_quiet_hours_key_is_rejected(self) -> None:
        with pytest.raises(ConfigError, match=r"unknown key in \[quiet_hours\]: anything"):
            parse_config({"quiet_hours": {"start": "22:00", "end": "07:00", "anything": 1}})


def _config(*routes: dict[str, Any]) -> Config:
    return parse_config(
        {"sinks": _sinks(a="slack", b="slack", c="discord"), "routes": list(routes)}
    )


def _event(**fields: Any) -> Event:
    return Event(**{"source": "jt", "title": "t", **fields})


class TestMatching:
    def test_by_kind(self) -> None:
        config = _config({"match": {"kind": ["mt.invite_request"]}, "sinks": ["a"]})
        assert config.resolve(_event(kind="mt.invite_request")) == ("a",)
        assert config.resolve(_event(kind="jt.disk")) == ()
        assert config.resolve(_event()) == ()

    def test_by_level(self) -> None:
        config = _config({"match": {"level": ["warn", "error"]}, "sinks": ["a"]})
        assert config.resolve(_event(level="warn")) == ("a",)
        assert config.resolve(_event(level="info")) == ()

    def test_by_source(self) -> None:
        config = _config({"match": {"source": ["jt", "trd"]}, "sinks": ["a"]})
        assert config.resolve(_event(source="trd")) == ("a",)
        assert config.resolve(_event(source="mt")) == ()

    def test_tags_must_all_match(self) -> None:
        config = _config({"match": {"tags": {"env": "prod", "team": "ops"}}, "sinks": ["a"]})
        assert config.resolve(_event(tags={"env": "prod", "team": "ops", "x": "y"})) == ("a",)
        assert config.resolve(_event(tags={"env": "prod"})) == ()
        assert config.resolve(_event(tags={"env": "dev", "team": "ops"})) == ()

    def test_every_field_must_match(self) -> None:
        config = _config({"match": {"source": ["jt"], "level": ["error"]}, "sinks": ["a"]})
        assert config.resolve(_event(level="error")) == ("a",)
        assert config.resolve(_event(source="mt", level="error")) == ()

    def test_empty_match_matches_everything(self) -> None:
        assert _config({"sinks": ["a"]}).resolve(_event()) == ("a",)
        assert _config({"match": {}, "sinks": ["a"]}).resolve(_event(level="critical")) == ("a",)

    def test_first_match_wins(self) -> None:
        config = _config(
            {"match": {"level": ["error"]}, "sinks": ["a"]},
            {"sinks": ["b"]},
        )
        assert config.resolve(_event(level="error")) == ("a",)
        assert config.resolve(_event(level="info")) == ("b",)

    def test_continue_accumulates_without_duplicates(self) -> None:
        config = _config(
            {"match": {"source": ["jt"]}, "sinks": ["b", "a"], "continue": True},
            {"match": {"kind": ["never.matches"]}, "sinks": ["c"]},
            {"match": {"level": ["error"]}, "sinks": ["a", "c"]},
            {"sinks": ["c"]},
        )
        assert config.resolve(_event(level="error")) == ("b", "a", "c")
        # Without the error route matching, the catch-all still adds its sinks.
        assert config.resolve(_event()) == ("b", "a", "c")

    def test_no_routes(self) -> None:
        assert _config().resolve(_event()) == ()

    def test_routed_sinks_flag_quiet_hours_exempt_sinks(self) -> None:
        config = _config(
            {"sinks": ["a", "b"], "quiet_hours": False, "continue": True},
            {"match": {"level": ["error"]}, "sinks": ["b", "c"]},
        )
        # b is also reached through a route that keeps quiet hours: not exempt.
        assert config.routed_sinks(_event(level="error")) == (
            RoutedSink("a", exempt=True),
            RoutedSink("b", exempt=False),
            RoutedSink("c", exempt=False),
        )
        assert config.routed_sinks(_event()) == (
            RoutedSink("a", exempt=True),
            RoutedSink("b", exempt=True),
        )
        assert config.resolve(_event(level="error")) == ("a", "b", "c")
        assert config.routes[1].quiet_hours is True


class TestDestination:
    def test_read_at_send_time(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sink = SinkConfig(name="a", type="slack", destination_env="SB_TEST_DEST")
        monkeypatch.setenv("SB_TEST_DEST", "first")
        assert sink.destination() == "first"
        monkeypatch.setenv("SB_TEST_DEST", "second")
        assert sink.destination() == "second"

    @pytest.mark.parametrize("value", [None, "", "  "])
    def test_missing_names_the_variable(
        self, monkeypatch: pytest.MonkeyPatch, value: str | None
    ) -> None:
        sink = SinkConfig(name="a", type="slack", destination_env="SB_TEST_DEST")
        if value is None:
            monkeypatch.delenv("SB_TEST_DEST", raising=False)
        else:
            monkeypatch.setenv("SB_TEST_DEST", value)
        with pytest.raises(DestinationError, match="SB_TEST_DEST is not set"):
            sink.destination()

    def test_load_does_not_read_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ENV_a", raising=False)
        parse_config({"sinks": _sinks(a="slack")})


class TestDuration:
    @pytest.mark.parametrize(
        ("text", "seconds"),
        [("30s", 30), ("15m", 900), ("1h", 3600), ("1d", 86400), (" 6h ", 21600)],
    )
    def test_parses(self, text: str, seconds: float) -> None:
        assert parse_duration(text) == seconds

    @pytest.mark.parametrize("text", ["", "1", "h", "1w", "1.5h", "-1h", "1h30m", "1 hour"])
    def test_rejects_malformed(self, text: str) -> None:
        with pytest.raises(ValueError, match="is not a duration"):
            parse_duration(text)

    def test_rejects_zero(self) -> None:
        with pytest.raises(ValueError, match="longer than zero"):
            parse_duration("0m")


class TestDedupeAndRateLimit:
    def test_defaults(self) -> None:
        config = parse_config({})
        assert config.dedupe == DedupeConfig(enabled=True, window=3600.0)
        assert config.rate_limit == RateLimitConfig(enabled=True, per_source_per_minute=20)
        assert config.state_path is None

    def test_tables_parse(self, tmp_path: Path) -> None:
        text = (
            '[dedupe]\nwindow = "30m"\nenabled = false\n\n'
            "[rate_limit]\nper_source_per_minute = 5\nenabled = false\n\n"
            '[state]\npath = "/var/sb-notify/state.db"\n'
        )
        config = load_config(_write(tmp_path, text))
        assert config.dedupe == DedupeConfig(enabled=False, window=1800.0)
        assert config.rate_limit == RateLimitConfig(enabled=False, per_source_per_minute=5)
        assert config.state_path == Path("/var/sb-notify/state.db")

    def test_relative_state_path_is_next_to_the_config(self, tmp_path: Path) -> None:
        config = load_config(_write(tmp_path, '[state]\npath = "s/state.db"\n'))
        assert config.state_path == (tmp_path / "s" / "state.db").absolute()

    def test_home_in_state_path_is_expanded(self) -> None:
        config = parse_config({"state": {"path": "~/x.db"}})
        assert config.state_path == (Path.home() / "x.db")

    def test_route_override_and_first_match_wins(self) -> None:
        config = parse_config(
            {
                "sinks": _sinks(a="slack", b="slack"),
                "dedupe": {"window": "2h"},
                "routes": [
                    {"match": {"source": ["jt"]}, "sinks": ["a"], "continue": True},
                    {"match": {"source": ["jt"]}, "sinks": ["b"], "dedupe_window": "6h"},
                    {"sinks": ["a"], "dedupe_window": "1m"},
                ],
            }
        )
        assert config.routes[1].dedupe_window == 21600.0
        assert config.dedupe_window(_event()) == 21600.0
        assert config.dedupe_window(_event(source="other")) == 60.0
        assert parse_config({}).dedupe_window(_event()) == 3600.0

    def test_no_override_uses_the_global_window(self) -> None:
        config = parse_config(
            {"sinks": _sinks(a="slack"), "dedupe": {"window": "5m"}, "routes": [{"sinks": ["a"]}]}
        )
        assert config.dedupe_window(_event()) == 300.0

    @pytest.mark.parametrize(
        ("data", "message"),
        [
            ({"dedupe": {"window": 3600}}, r"dedupe.window must be a duration string"),
            ({"dedupe": {"window": "1w"}}, r"dedupe.window: '1w' is not a duration"),
            ({"dedupe": {"window": "0s"}}, r"dedupe.window: '0s' must be longer than zero"),
            ({"dedupe": {"enabled": "yes"}}, r"dedupe.enabled must be true or false"),
            ({"dedupe": {"windw": "1h"}}, r"unknown key in \[dedupe\]: windw"),
            ({"dedupe": "1h"}, r"\[dedupe\] must be a table"),
            ({"rate_limit": {"per_source_per_minute": 0}}, "must be a positive integer"),
            ({"rate_limit": {"per_source_per_minute": -3}}, "must be a positive integer"),
            ({"rate_limit": {"per_source_per_minute": True}}, "must be a positive integer"),
            ({"rate_limit": {"per_source_per_minute": "20"}}, "must be a positive integer"),
            ({"rate_limit": {"enabled": 1}}, r"rate_limit.enabled must be true or false"),
            ({"rate_limit": {"per_minute": 20}}, r"unknown key in \[rate_limit\]: per_minute"),
            ({"state": {"path": ""}}, r"state.path must be a non-empty string"),
            ({"state": {"path": 3}}, r"state.path must be a non-empty string"),
            ({"state": {"dir": "/x"}}, r"unknown key in \[state\]: dir"),
            (
                {"sinks": _sinks(a="slack"), "routes": [{"sinks": ["a"], "dedupe_window": "x"}]},
                r"routes\[1\].dedupe_window: 'x' is not a duration",
            ),
        ],
    )
    def test_errors(self, data: dict[str, Any], message: str) -> None:
        with pytest.raises(ConfigError, match=message):
            parse_config(data)


class TestSinkFormat:
    def test_full_by_default(self) -> None:
        config = parse_config({"sinks": _sinks(a="slack")})
        assert config.sinks["a"].format == "full"

    def test_compact(self) -> None:
        config = parse_config(
            {"sinks": {"a": {"type": "discord", "destination_env": "X", "format": "compact"}}}
        )
        assert config.sinks["a"].format == "compact"
