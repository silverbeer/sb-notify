"""Routed alerts: `notify()` sends an event wherever the config routes it.

    from sb_notify import notify
    notify(source="jt", kind="jt.disk", level="warn", title="Disk 91.5% used")

Each routed sink is tried independently, with retries for retryable failures;
when every one fails, the config's fallback sink gets one try. By default
nothing is raised: a broken alert path must not crash the job it reports on,
so the outcome comes back as a `NotifyResult` and goes to one log line on the
`sb_notify` logger. `strict=True` raises instead.

Before sending, a routed event passes two checks against the state store
(`sb_notify.state`): a repeat of a `dedupe_key` delivered within the dedupe
window, or a source over its per-minute cap, is SUPPRESSED and nothing is
sent. A key is recorded only once the event reached at least one sink, so a
failed send never suppresses its retry. Both checks fail open: if the store
can't be opened or written, the event is sent and one warning is logged.

Inside the config's quiet hours, an event that passed those checks is HELD:
written to the store's outbox, one row per routed sink, and sent later as a
digest by `sb_notify.flush`. A held event's dedupe key is recorded at once, so
its repeats overnight are suppressed and counted rather than queued. If the
outbox can't be written, the event is sent anyway with a warning: a lost
alert is worse than a woken human. Any notify() call made outside the window
first flushes whatever the outbox holds; a failing flush never affects the
call. `ignore_quiet_hours=True` sends at once.

A route with `quiet_hours = false` opts out: a sink reached only through
such routes is sent at once while the others are held. The result is then
DELIVERED or FAILED by the sinks sent now, with `held_until` set and an
outcome marked `held` for each held sink. A sink also reached through a
route that keeps quiet hours is held.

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
from typing import Any, TypeVar

from sb_notify.config import (
    Config,
    ConfigError,
    DestinationError,
    RoutedSink,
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
from sb_notify.state import StateError, StateStore, state_path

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
    StateError,
    UnsupportedPlatformError,
)


class NotifyStatus(StrEnum):
    """Overall outcome of one notify() call."""

    DELIVERED = "delivered"
    FAILED = "failed"
    UNROUTED = "unrouted"
    SUPPRESSED = "suppressed"
    # Quiet hours: queued in the outbox, sent by the next flush.
    HELD = "held"


class SuppressReason(StrEnum):
    """Why a SUPPRESSED result sent nothing."""

    DUPLICATE = "duplicate"
    RATE_LIMITED = "rate_limited"


@dataclass(frozen=True)
class SinkOutcome:
    """What happened at one sink. `error` is safe text, set when a send failed.

    `held` marks a sink kept in the outbox for quiet hours while other sinks
    of the same event were sent now: not delivered, not attempted, no error.
    """

    sink: str
    type: str
    delivered: bool
    attempts: int
    error: str | None = None
    used_fallback: bool = False
    held: bool = False


@dataclass(frozen=True)
class NotifyResult:
    status: NotifyStatus
    outcomes: tuple[SinkOutcome, ...] = ()
    # Why nothing was attempted (bad config, bad event). Safe text.
    error: str | None = None
    # Set when status is SUPPRESSED.
    reason: SuppressReason | None = None
    # Set when any sink was held (status HELD, or DELIVERED/FAILED with some
    # sinks sent now): when the window ends, e.g. `07:00 America/New_York`.
    held_until: str | None = None

    @property
    def delivered(self) -> bool:
        return self.status is NotifyStatus.DELIVERED


class NotifyError(RuntimeError):
    """Raised by `notify(strict=True)` when nothing was delivered. Safe to log."""

    def __init__(self, result: NotifyResult) -> None:
        reasons = [result.error] if result.error else []
        reasons += [
            f"{o.sink}: {o.error}" for o in result.outcomes if not o.delivered and not o.held
        ]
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


_stores: dict[Path, StateStore] = {}
_stores_lock = threading.Lock()
# State paths already warned about, so a broken store logs once per process.
_state_warned: set[str] = set()
# Non-persistent stores already warned about under quiet hours.
_quiet_warned: set[str] = set()


def clear_state_cache() -> None:
    """Close cached state stores and forget fail-open warnings."""
    with _stores_lock:
        for store in _stores.values():
            store.close()
        _stores.clear()
        _state_warned.clear()
        _quiet_warned.clear()


def _store_for(config: Config) -> StateStore:
    path = state_path(config.state_path)
    with _stores_lock:
        store = _stores.get(path)
        if store is None:
            # A failed open is not cached: the next call tries again.
            store = _stores[path] = StateStore(path)
        return store


def notify(
    event: Event | None = None,
    *,
    config: Config | str | os.PathLike[str] | None = None,
    strict: bool = False,
    on_result: Callable[[NotifyResult], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    dedupe: bool = True,
    state: StateStore | None = None,
    now: Callable[[], float] | None = None,
    ignore_quiet_hours: bool = False,
    **event_fields: Any,
) -> NotifyResult:
    """Route `event` (or an Event built from `event_fields`) to its sinks.

    `config` is a loaded Config or a path; by default the file named by
    `$SB_NOTIFY_CONFIG` or `~/.config/sb-notify/config.toml`, read once per
    path and cached. `on_result` sees every result; an exception in it is
    logged and dropped. `sleep` is how retries wait (replaceable in tests).

    `dedupe=False` skips the dedupe check for this call (rate limits still
    apply). `state` is the store for dedupe and rate limits; by default the
    file at `$SB_NOTIFY_STATE`, the config's `[state] path` or
    `~/.local/state/sb-notify/state.db`, opened once per path. `now` is the
    wall clock in epoch seconds, `time.time` by default (replaceable in tests).

    Inside the config's `[quiet_hours]` the event is HELD for the next flush,
    except at sinks whose routes all have `quiet_hours = false`;
    `ignore_quiet_hours=True` sends it now instead. Never the default.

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
            targets = loaded.routed_sinks(built)
            routed = tuple(target.name for target in targets)
            result = _route(
                loaded,
                built,
                targets,
                sleep,
                _State(loaded, state),
                now or time.time,
                dedupe=dedupe,
                ignore_quiet_hours=ignore_quiet_hours,
            )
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
    errors as `notify()`, but no fallback, dedupe, rate limit or quiet hours:
    the point is to test this sink, now.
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


_T = TypeVar("_T")


class _State:
    """The state store for one notify() call, opened on first use, failing open.

    Any error opening or using the store makes `call` return None, which the
    checks read as "not suppressed"; it is logged once per path per process.
    """

    def __init__(self, config: Config, store: StateStore | None) -> None:
        self.config = config
        self.store = store
        self.broken = False

    def call(self, operation: Callable[[StateStore], _T]) -> _T | None:
        if self.broken:
            return None
        try:
            if self.store is None:
                self.store = _store_for(self.config)
            self._check_persistent(self.store)
            return operation(self.store)
        except Exception as exc:
            self.broken = True
            self._warn(exc)
            return None

    def _check_persistent(self, store: StateStore) -> None:
        """Warn once per process: held events in a memory store die with it."""
        quiet = self.config.quiet_hours
        if store.persistent or quiet is None or not quiet.enabled:
            return
        with _stores_lock:
            if "memory" in _quiet_warned:
                return
            _quiet_warned.add("memory")
        logger.warning(
            "sb_notify state store is not persistent: events held during quiet hours"
            " are lost when this process exits"
        )

    def _warn(self, exc: Exception) -> None:
        if self.store is not None:
            where = str(self.store.path or "memory")
        else:
            where = str(state_path(self.config.state_path))
        with _stores_lock:
            if where in _state_warned:
                return
            _state_warned.add(where)
        logger.warning(
            "sb_notify state store %s unavailable (%s): dedupe and rate limit skipped",
            where,
            _safe(exc),
        )


def _route(
    config: Config,
    event: Event,
    targets: tuple[RoutedSink, ...],
    sleep: Callable[[float], None],
    state: _State,
    now: Callable[[], float],
    *,
    dedupe: bool,
    ignore_quiet_hours: bool = False,
) -> NotifyResult:
    at = now()
    routed = tuple(target.name for target in targets)
    quiet = config.quiet_hours
    if quiet is not None and not quiet.active(at):
        _auto_flush(config, state, sleep, at)
    if not routed:
        return NotifyResult(NotifyStatus.UNROUTED)
    key = event.dedupe_key if dedupe and config.dedupe.enabled else None
    if key is not None:
        window = config.dedupe_window(event)
        if state.call(lambda store: store.suppress_duplicate(key, window, at)):
            return NotifyResult(NotifyStatus.SUPPRESSED, reason=SuppressReason.DUPLICATE)
    if config.rate_limit.enabled:
        cap = config.rate_limit.per_source_per_minute
        if state.call(lambda store: store.rate_limited(event.source, cap, at)):
            return NotifyResult(NotifyStatus.SUPPRESSED, reason=SuppressReason.RATE_LIMITED)
    held: tuple[str, ...] = ()
    held_until: str | None = None
    if quiet is not None and not ignore_quiet_hours and quiet.holds(event.level, at):
        # Exempt only if every route to the sink opted out (RoutedSink.exempt).
        held = tuple(target.name for target in targets if not target.exempt)
        held_until = quiet.until if held else None
    if held:
        # The key is recorded with the hold: a held sink counts as reached.
        if state.call(lambda store: store.hold(event, held, at, record_key=key)) is not None:
            if len(held) == len(routed):
                return NotifyResult(NotifyStatus.HELD, held_until=held_until)
        else:
            # No outbox: losing the alert is worse than waking someone.
            logger.warning(
                "sb_notify quiet hours could not be honoured (state store unavailable):"
                " sending source=%s kind=%s level=%s now",
                event.source,
                event.kind or "-",
                event.level,
            )
            held, held_until = (), None
    budget = _Budget(MAX_RETRY_WAIT_SECONDS)
    sent = [
        _deliver(config.sinks[name], event, sleep, budget) for name in routed if name not in held
    ]
    fallback = config.fallback_sink
    # Only the sinks sent now can trigger the fallback; held sinks never do.
    if not any(o.delivered for o in sent) and fallback and fallback not in routed:
        sent.append(
            _deliver(config.sinks[fallback], event, sleep, budget, attempts=1, fallback=True)
        )
    delivered = any(o.delivered for o in sent)
    if delivered and key is not None and not held:
        # Only now: a send that failed everywhere must not suppress its retry.
        state.call(lambda store: store.record_delivery(key, at))
    by_sink = {o.sink: o for o in sent if not o.used_fallback}
    outcomes = [by_sink.get(name) or _held(config.sinks[name]) for name in routed]
    outcomes += [o for o in sent if o.used_fallback]
    return NotifyResult(
        NotifyStatus.DELIVERED if delivered else NotifyStatus.FAILED,
        tuple(outcomes),
        held_until=held_until,
    )


def _held(sink_config: SinkConfig) -> SinkOutcome:
    return SinkOutcome(
        sink=sink_config.name, type=sink_config.type, delivered=False, attempts=0, held=True
    )


def _auto_flush(config: Config, state: _State, sleep: Callable[[float], None], at: float) -> None:
    """Flush held events before sending, if there are any. Never raises."""
    store = state.call(lambda s: s if s.outbox_size() else None)
    if store is None:
        return
    try:
        # Imported here: sb_notify.flush builds on this module.
        from sb_notify.flush import flush

        flush(config=config, state=store, sleep=sleep, now=lambda: at)
    except Exception as exc:
        logger.warning("sb_notify auto-flush failed (%s)", _safe(exc))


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
            if sink_config.format == "feed":
                sink.send_event(destination, event, layout="feed")
            elif sink_config.format == "compact":
                # `compact=` as 0.3.0 sent it: overrides written for it keep working.
                sink.send_event(destination, event, compact=True)
            else:
                # Positional only: subclasses that override send_event keep working.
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
    held = [o.sink for o in result.outcomes if o.held]
    record = {
        **fields,
        "outcome": str(result.status),
        "sinks": list(routed),
        "delivered": delivered,
        "held": held,
        "fallback": next((o.sink for o in result.outcomes if o.used_fallback), None),
        "latency_ms": latency_ms,
        "error": result.error,
        "reason": None if result.reason is None else str(result.reason),
    }
    level = logging.WARNING if result.status is NotifyStatus.FAILED else logging.INFO
    logger.log(
        level,
        "notify outcome=%s source=%s kind=%s level=%s sinks=%s delivered=%s latency_ms=%d%s%s%s",
        result.status,
        fields["source"],
        fields["kind"] or "-",
        fields["level"],
        ",".join(routed) or "-",
        ",".join(delivered) or "-",
        latency_ms,
        f" held={','.join(held)}" if held else "",
        f" reason={result.reason}" if result.reason is not None else "",
        _failures(result),
        extra={"sb_notify": record},
    )


def _failures(result: NotifyResult) -> str:
    parts = [f"{o.sink}: {o.error}" for o in result.outcomes if not o.delivered and not o.held]
    if result.error:
        parts.insert(0, result.error)
    return f" errors={'; '.join(parts)!r}" if parts else ""
