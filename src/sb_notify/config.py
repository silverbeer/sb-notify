"""Routing config: which sinks exist and which events go to them.

TOML, read from an explicit path, else `$SB_NOTIFY_CONFIG`, else
`~/.config/sb-notify/config.toml`. Everything is checked when the file is
loaded, so a typo fails at startup rather than when an alert finally fires:

    [sinks.slack-alerts]
    type = "slack"
    destination_env = "SB_NOTIFY_SLACK_ALERTS_WEBHOOK"

    [[routes]]
    match = { level = ["warn", "error", "critical"] }
    sinks = ["slack-alerts"]

    [defaults]
    fallback_sink = "slack-alerts"

Destinations are secrets, so the config names only the environment variable
holding each one. The variable is read at send time (`SinkConfig.destination`),
never here, and its value is never part of an error message.
"""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

from sb_notify import registry
from sb_notify.event import KIND_PATTERN, Event, Level

CONFIG_ENV = "SB_NOTIFY_CONFIG"
DEFAULT_PATH = Path("~/.config/sb-notify/config.toml")

# Reserved for the dedupe, rate-limit and quiet-hours tickets: accepted, unread.
RESERVED_TABLES = frozenset({"quiet_hours", "dedupe", "rate_limit"})
_TOP_LEVEL = frozenset({"sinks", "routes", "defaults"}) | RESERVED_TABLES
_SINK_KEYS = frozenset({"type", "destination_env"})
_ROUTE_KEYS = frozenset({"match", "sinks", "continue"})
_MATCH_LISTS = ("kind", "level", "source")
_MATCH_KEYS = frozenset({*_MATCH_LISTS, "tags"})
_DEFAULTS_KEYS = frozenset({"fallback_sink"})


class ConfigError(ValueError):
    """The routing config is missing, unreadable or invalid. Safe to log."""


class DestinationError(RuntimeError):
    """A sink's destination env var is unset. Names the variable, never a value."""


@dataclass(frozen=True)
class SinkConfig:
    """One named sink: a platform plus the env var holding its destination."""

    name: str
    type: str
    destination_env: str

    def destination(self) -> str:
        """The destination, read from the environment now. Raises DestinationError."""
        value = os.environ.get(self.destination_env, "").strip()
        if not value:
            raise DestinationError(
                f"sink {self.name}: environment variable {self.destination_env} is not set"
            )
        return value


@dataclass(frozen=True)
class Match:
    """Which events a route takes. An unset field matches anything.

    `kind`, `level` and `source` match when the event's value is in the list;
    `tags` match when every pair is present on the event.
    """

    kind: tuple[str, ...] | None = None
    level: tuple[Level, ...] | None = None
    source: tuple[str, ...] | None = None
    tags: Mapping[str, str] = field(default_factory=dict, hash=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "tags", MappingProxyType(dict(self.tags)))

    def matches(self, event: Event) -> bool:
        if self.kind is not None and event.kind not in self.kind:
            return False
        if self.level is not None and event.level not in self.level:
            return False
        if self.source is not None and event.source not in self.source:
            return False
        return all(event.tags.get(key) == value for key, value in self.tags.items())


@dataclass(frozen=True)
class Route:
    """Send matching events to `sinks`. `continue_` is the TOML key `continue`."""

    match: Match
    sinks: tuple[str, ...]
    continue_: bool = False


@dataclass(frozen=True)
class Config:
    sinks: Mapping[str, SinkConfig] = field(default_factory=dict, hash=False)
    routes: tuple[Route, ...] = ()
    fallback_sink: str | None = None
    # Where it was loaded from, for messages; None when built from a mapping.
    path: Path | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "sinks", MappingProxyType(dict(self.sinks)))

    def resolve(self, event: Event) -> tuple[str, ...]:
        """Sink names for `event`, in route order, each once.

        The first matching route wins; one with `continue = true` lets
        matching go on, and the sinks of every matched route add up.
        """
        names: list[str] = []
        for route in self.routes:
            if not route.match.matches(event):
                continue
            names.extend(name for name in route.sinks if name not in names)
            if not route.continue_:
                break
        return tuple(names)


def config_path(path: str | os.PathLike[str] | None = None) -> Path:
    """The file `load_config(path)` reads: `path`, `$SB_NOTIFY_CONFIG` or the default."""
    chosen = path if path is not None else os.environ.get(CONFIG_ENV) or DEFAULT_PATH
    return Path(chosen).expanduser().absolute()


def load_config(path: str | os.PathLike[str] | None = None) -> Config:
    """Read and validate the routing config. Raises ConfigError."""
    resolved = config_path(path)
    try:
        with resolved.open("rb") as handle:
            data = tomllib.load(handle)
    except FileNotFoundError:
        raise ConfigError(f"{resolved}: config file not found") from None
    except OSError as exc:
        raise ConfigError(f"{resolved}: cannot read config ({type(exc).__name__})") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{resolved}: invalid TOML: {exc}") from None
    return parse_config(data, path=resolved)


def parse_config(data: Mapping[str, Any], path: Path | None = None) -> Config:
    """Validate an already-parsed TOML document. Raises ConfigError."""
    where = f"{path}: " if path is not None else ""
    try:
        return _parse(data, path)
    except ConfigError as exc:
        raise ConfigError(f"{where}{exc}") from None


def _parse(data: Mapping[str, Any], path: Path | None) -> Config:
    _no_unknown_keys(data, _TOP_LEVEL, "top-level table")
    sinks = _parse_sinks(_table(data.get("sinks", {}), "[sinks]"))
    raw_routes = data.get("routes", [])
    if not isinstance(raw_routes, list):
        raise ConfigError("routes must be an array of tables ([[routes]])")
    routes = tuple(_parse_route(raw, index, sinks) for index, raw in enumerate(raw_routes, 1))
    defaults = _table(data.get("defaults", {}), "[defaults]")
    _no_unknown_keys(defaults, _DEFAULTS_KEYS, "key in [defaults]")
    fallback = defaults.get("fallback_sink")
    if fallback is not None:
        if not isinstance(fallback, str):
            raise ConfigError("defaults.fallback_sink must be a string")
        if fallback not in sinks:
            raise ConfigError(f"defaults.fallback_sink names unknown sink {fallback!r}")
    return Config(sinks=sinks, routes=routes, fallback_sink=fallback, path=path)


def _parse_sinks(raw: Mapping[str, Any]) -> dict[str, SinkConfig]:
    known = registry.sink_ids()
    sinks: dict[str, SinkConfig] = {}
    for name, value in raw.items():
        table = _table(value, f"[sinks.{name}]")
        _no_unknown_keys(table, _SINK_KEYS, f"key in [sinks.{name}]")
        sink_type = table.get("type")
        if not isinstance(sink_type, str):
            raise ConfigError(f"sinks.{name}.type must be a string")
        if sink_type not in known:
            raise ConfigError(
                f"sinks.{name}.type {sink_type!r} is not a known sink type"
                f" (known: {', '.join(known)})"
            )
        env = table.get("destination_env")
        if not isinstance(env, str) or not env.strip():
            raise ConfigError(f"sinks.{name}.destination_env must be a non-empty string")
        sinks[name] = SinkConfig(name=name, type=sink_type, destination_env=env)
    return sinks


def _parse_route(raw: object, index: int, sinks: Mapping[str, SinkConfig]) -> Route:
    label = f"routes[{index}]"
    table = _table(raw, label)
    _no_unknown_keys(table, _ROUTE_KEYS, f"key in {label}")
    names = _strings(table.get("sinks"), f"{label}.sinks")
    for name in names:
        if name not in sinks:
            raise ConfigError(f"{label}.sinks names unknown sink {name!r}")
    proceed = table.get("continue", False)
    if not isinstance(proceed, bool):
        raise ConfigError(f"{label}.continue must be true or false")
    return Route(match=_parse_match(table.get("match", {}), label), sinks=names, continue_=proceed)


def _parse_match(raw: object, label: str) -> Match:
    table = _table(raw, f"{label}.match")
    _no_unknown_keys(table, _MATCH_KEYS, f"key in {label}.match")
    lists = {
        key: _strings(table[key], f"{label}.match.{key}") for key in _MATCH_LISTS if key in table
    }
    levels = None
    if "level" in lists:
        valid = ", ".join(level.value for level in Level)
        for value in lists["level"]:
            if value not in {level.value for level in Level}:
                raise ConfigError(
                    f"{label}.match.level {value!r} is not a level (one of: {valid})"
                )
        levels = tuple(Level(value) for value in lists["level"])
    # A malformed kind could never match any Event, so the route would be dead
    # without a word. Fail at load instead.
    for value in lists.get("kind", ()):
        if not re.fullmatch(KIND_PATTERN, value, flags=re.ASCII):
            raise ConfigError(
                f"{label}.match.kind {value!r} is not a dotted kind (e.g. 'mt.invite_request')"
            )
    tags = _table(table.get("tags", {}), f"{label}.match.tags")
    for key, value in tags.items():
        if not isinstance(value, str):
            raise ConfigError(f"{label}.match.tags.{key} must be a string")
    return Match(kind=lists.get("kind"), level=levels, source=lists.get("source"), tags=tags)


def _table(value: object, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ConfigError(f"{label} must be a table")
    return value


def _strings(value: object, label: str) -> tuple[str, ...]:
    """A non-empty list of strings. Empty would silently match or send nothing."""
    if not isinstance(value, list) or not value or not all(isinstance(v, str) for v in value):
        raise ConfigError(f"{label} must be a non-empty list of strings")
    return tuple(value)


def _no_unknown_keys(table: Mapping[str, Any], allowed: frozenset[str], what: str) -> None:
    unknown = sorted(set(table) - allowed)
    if unknown:
        raise ConfigError(f"unknown {what}: {', '.join(unknown)}")
