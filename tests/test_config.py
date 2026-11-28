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
    DestinationError,
    Match,
    Route,
    SinkConfig,
    config_path,
    parse_config,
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

[dedupe]
window = "1h"

[rate_limit]
per_minute = 20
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
            ({"routes": {}}, "routes must be an array"),
            ({"routes": ["x"]}, r"routes\[1\] must be a table"),
            ({"routes": [{"sinks": ["nope"]}]}, "unknown sink 'nope'"),
            ({"routes": [{}]}, r"routes\[1\].sinks must be a non-empty list"),
            ({"routes": [{"sinks": []}]}, "sinks must be a non-empty list"),
            ({"routes": [{"sinks": "a"}]}, "sinks must be a non-empty list"),
            ({"routes": [{"sinks": ["a"], "continue": "yes"}]}, "continue must be true or false"),
            ({"routes": [{"sinks": ["a"], "contine": True}]}, "unknown key in routes"),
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

    @pytest.mark.parametrize("table", ["quiet_hours", "dedupe", "rate_limit"])
    def test_reserved_tables_are_accepted(self, table: str) -> None:
        parse_config({table: {"anything": 1}})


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
