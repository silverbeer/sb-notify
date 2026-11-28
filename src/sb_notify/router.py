"""Routed alerts: `notify()` sends an event wherever the config routes it.

    from sb_notify import notify
    notify(source="jt", kind="jt.disk", level="warn", title="Disk 91.5% used")

Each routed sink is tried independently, with retries for retryable failures;
when every one fails, the config's fallback sink gets one try. By default
nothing is raised: a broken alert path must not crash the job it reports on,
so the outcome comes back as a `NotifyResult` and goes to one log line on the
`sb_notify` logger. `strict=True` raises instead.

Neither the log line nor the result ever holds a destination or an env value:
error text comes only from sb-notify's own safe exceptions, and anything else
is reduced to its type name.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from sb_notify.config import (
    Config,
    ConfigError,
    DestinationError,
    SinkConfig,
    config_path,
    load_config,
)
from sb_notify.event import Event
from sb_notify.registry import get_sink
from sb_notify.sinks.base import (
    DeliveryError,
    InvalidDestinationError,
    NotificationConfigError,
    UnsupportedPlatformError,
)

logger = logging.getLogger("sb_notify")

MAX_ATTEMPTS = 3
# Waits before the 2nd and 3rd attempt when the provider names none.
BACKOFF_SECONDS = (0.5, 1.0)
# All retry waits in one notify() call, so a CLI run stays bounded.
MAX_RETRY_WAIT_SECONDS = 30.0

# Exceptions whose text sb-notify writes itself and keeps free of secrets.
_SAFE_ERRORS = (
    DeliveryError,
    DestinationError,
    InvalidDestinationError,
    NotificationConfigError,
    UnsupportedPlatformError,
)


class NotifyStatus(StrEnum):
    """Overall outcome of one notify() call. Dedupe and quiet hours add more."""

    DELIVERED = "delivered"
    FAILED = "failed"
    UNROUTED = "unrouted"


@dataclass(frozen=True)
class SinkOutcome:
    """What happened at one sink. `error` is safe text, set when not delivered."""

    sink: str
    type: str
    delivered: bool
    attempts: int
    error: str | None = None
    used_fallback: bool = False


@dataclass(frozen=True)
class NotifyResult:
    status: NotifyStatus
    outcomes: tuple[SinkOutcome, ...] = ()
    # Why nothing was attempted (bad config, bad event). Safe text.
    error: str | None = None

    @property
    def delivered(self) -> bool:
        return self.status is NotifyStatus.DELIVERED


class NotifyError(RuntimeError):
    """Raised by `notify(strict=True)` when nothing was delivered. Safe to log."""

    def __init__(self, result: NotifyResult) -> None:
        reasons = [result.error] if result.error else []
        reasons += [f"{o.sink}: {o.error}" for o in result.outcomes if not o.delivered]
        super().__init__("notify failed: " + ("; ".join(reasons) or "no sink delivered"))
        self.result = result


_cache: dict[Path, Config] = {}
_cache_lock = threading.Lock()


def clear_config_cache() -> None:
    """Forget loaded configs, so the next notify() reads the file again."""
    with _cache_lock:
        _cache.clear()


def _config(config: Config | str | os.PathLike[str] | None) -> Config:
    if isinstance(config, Config):
        return config
    path = config_path(config)
    with _cache_lock:
        cached = _cache.get(path)
        if cached is None:
            # A failed load is not cached: fixing the file fixes the next call.
            cached = _cache[path] = load_config(path)
        return cached


def notify(
    event: Event | None = None,
    *,
    config: Config | str | os.PathLike[str] | None = None,
    strict: bool = False,
    on_result: Callable[[NotifyResult], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    **event_fields: Any,
) -> NotifyResult:
    """Route `event` (or an Event built from `event_fields`) to its sinks.

    `config` is a loaded Config or a path; by default the file named by
    `$SB_NOTIFY_CONFIG` or `~/.config/sb-notify/config.toml`, read once per
    path and cached. `on_result` sees every result; an exception in it is
    logged and dropped. `sleep` is how retries wait (replaceable in tests).

    Never raises unless `strict`: then a config problem raises ConfigError,
    a bad event its ValueError/TypeError, and a result with nothing delivered
    raises NotifyError.
    """
    started = time.monotonic()
    routed: tuple[str, ...] = ()
    fields = _log_fields(event, event_fields)
    raised: Exception | None = None
    try:
        built = _event(event, event_fields)
    except (TypeError, ValueError) as exc:
        raised = exc
        # Event validation names the bad field, never a destination.
        result = NotifyResult(NotifyStatus.FAILED, error=f"invalid event: {exc}")
    else:
        fields = _log_fields(built, {})
        try:
            loaded = _config(config)
            routed = loaded.resolve(built)
            result = _route(loaded, built, routed, sleep)
        except Exception as exc:
            raised = exc
            result = NotifyResult(NotifyStatus.FAILED, error=_safe(exc))

    # Logged and reported even when strict is about to raise.
    _log(result, fields, routed, started)
    if on_result is not None:
        try:
            on_result(result)
        except Exception as exc:
            logger.warning("sb_notify on_result hook raised %s", type(exc).__name__)
    if strict and raised is not None:
        raise raised
    if strict and result.status is NotifyStatus.FAILED:
        raise NotifyError(result)
    return result


def deliver_to(
    sink_name: str,
    event: Event,
    *,
    config: Config | str | os.PathLike[str] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> NotifyResult:
    """Send `event` to the one configured sink `sink_name`, ignoring routes.

    For checking a sink end to end (`sb-notify test`). Same retries and safe
    errors as `notify()`, but no fallback: the point is to test this sink.
    Raises ConfigError if the config cannot be loaded or has no such sink;
    a failed send comes back as a FAILED result.
    """
    started = time.monotonic()
    loaded = _config(config)
    if sink_name not in loaded.sinks:
        raise ConfigError(f"no sink named {sink_name!r} in the config")
    outcome = _deliver(loaded.sinks[sink_name], event, sleep, _Budget(MAX_RETRY_WAIT_SECONDS))
    status = NotifyStatus.DELIVERED if outcome.delivered else NotifyStatus.FAILED
    result = NotifyResult(status, (outcome,))
    _log(result, _log_fields(event, {}), (sink_name,), started)
    return result


def _event(event: Event | None, event_fields: dict[str, Any]) -> Event:
    if event is None:
        return Event(**event_fields)
    if event_fields:
        raise TypeError("pass an Event or event fields, not both")
    return event


def _route(
    config: Config, event: Event, routed: tuple[str, ...], sleep: Callable[[float], None]
) -> NotifyResult:
    if not routed:
        return NotifyResult(NotifyStatus.UNROUTED)
    budget = _Budget(MAX_RETRY_WAIT_SECONDS)
    outcomes = [_deliver(config.sinks[name], event, sleep, budget) for name in routed]
    fallback = config.fallback_sink
    if not any(o.delivered for o in outcomes) and fallback and fallback not in routed:
        outcomes.append(
            _deliver(config.sinks[fallback], event, sleep, budget, attempts=1, fallback=True)
        )
    delivered = any(o.delivered for o in outcomes)
    return NotifyResult(
        NotifyStatus.DELIVERED if delivered else NotifyStatus.FAILED, tuple(outcomes)
    )


class _Budget:
    """Retry wait left in this notify() call, in seconds."""

    def __init__(self, seconds: float) -> None:
        self.left = seconds


def _deliver(
    sink_config: SinkConfig,
    event: Event,
    sleep: Callable[[float], None],
    budget: _Budget,
    attempts: int = MAX_ATTEMPTS,
    fallback: bool = False,
) -> SinkOutcome:
    def outcome(tries: int, error: str | None = None) -> SinkOutcome:
        return SinkOutcome(
            sink=sink_config.name,
            type=sink_config.type,
            delivered=error is None,
            attempts=tries,
            error=error,
            used_fallback=fallback,
        )

    try:
        sink = get_sink(sink_config.type)
        destination = sink_config.destination()
        sink.validate_destination(destination)
    except Exception as exc:
        return outcome(0, _safe(exc))

    attempt = 0
    while True:
        attempt += 1
        try:
            sink.send_event(destination, event)
            return outcome(attempt)
        except Exception as exc:
            if not isinstance(exc, DeliveryError) or not exc.retryable or attempt >= attempts:
                return outcome(attempt, _safe(exc))
            wait = exc.retry_after
            if wait is None:
                wait = BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS)) - 1]
            if wait > budget.left:
                # Retrying sooner than the provider asked would only fail again.
                return outcome(attempt, f"{exc} (retry wait exceeds the retry budget)")
            budget.left -= wait
            sleep(wait)


def _safe(exc: BaseException) -> str:
    """Text for a result or log: our own messages, else only the type name."""
    if isinstance(exc, (*_SAFE_ERRORS, ConfigError)):
        return str(exc)
    return f"unexpected {type(exc).__name__}"


def _log_fields(event: Event | None, event_fields: dict[str, Any]) -> dict[str, str | None]:
    if event is not None:
        return {"source": event.source, "kind": event.kind, "level": str(event.level)}
    return {
        key: None if event_fields.get(key) is None else str(event_fields[key])
        for key in ("source", "kind", "level")
    }


def _log(
    result: NotifyResult, fields: dict[str, str | None], routed: tuple[str, ...], started: float
) -> None:
    latency_ms = round((time.monotonic() - started) * 1000)
    delivered = [o.sink for o in result.outcomes if o.delivered]
    record = {
        **fields,
        "outcome": str(result.status),
        "sinks": list(routed),
        "delivered": delivered,
        "fallback": next((o.sink for o in result.outcomes if o.used_fallback), None),
        "latency_ms": latency_ms,
        "error": result.error,
    }
    level = logging.WARNING if result.status is NotifyStatus.FAILED else logging.INFO
    logger.log(
        level,
        "notify outcome=%s source=%s kind=%s level=%s sinks=%s delivered=%s latency_ms=%d%s",
        result.status,
        fields["source"],
        fields["kind"] or "-",
        fields["level"],
        ",".join(routed) or "-",
        ",".join(delivered) or "-",
        latency_ms,
        _failures(result),
        extra={"sb_notify": record},
    )


def _failures(result: NotifyResult) -> str:
    parts = [f"{o.sink}: {o.error}" for o in result.outcomes if not o.delivered]
    if result.error:
        parts.insert(0, result.error)
    return f" errors={'; '.join(parts)!r}" if parts else ""
