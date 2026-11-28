"""Send what quiet hours held: one digest per sink when the window ends.

    from sb_notify import flush
    flush()                      # what `sb-notify flush` runs

`notify()` inside `[quiet_hours]` writes each routed event to the state
store's outbox, one row per sink (`sb_notify.state`). A flush, run outside the
window, claims every row atomically, so two flushers (a scheduled
`sb-notify flush` and the first `notify()` after the window) never send a
row twice; groups them by sink; and sends each sink one digest:

    <worst marker> *Overnight digest: 5 events (22:00-07:00 America/New_York)*

    jt
    <error marker> Backup failed (jt.backup) x3
    <warn marker> Disk 91.5% used (jt.disk)

    cycle-runner
    <info marker> Nightly run done

    sb-notify . sb_notify.digest

(The window's dash is an en dash and "x3" a multiplication sign.)

Sources are ordered by their worst level, events within a source worst level
first; repeats of one dedupe key collapse into one line whose "xN" counts the
held copies plus the duplicates suppressed meanwhile. The digest is an Event,
so the sink formats and escapes it like any other; lines that would not fit
the sink's message limit are replaced by a "+M more" line. With
`digest = false` each held event is sent on its own instead.

A sink that delivers has its rows deleted. One that fails gets its rows back
(the claim is released), so a later flush retries them; rows claimed by a
flusher that died are reclaimable after `STALE_CLAIM_SECONDS`. Each flush
also prunes old dedupe keys and rate-limit windows, which nothing else
deletes.

Like `notify()`, `flush()` never raises: problems come back in the
`FlushResult` and go to the `sb_notify` logger, as safe text only.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from os import PathLike

from sb_notify.config import Config, QuietHoursConfig
from sb_notify.event import Event, Level
from sb_notify.formatting import ELLIPSIS, LEVEL_MARKERS
from sb_notify.registry import get_sink
from sb_notify.router import (
    MAX_RETRY_WAIT_SECONDS,
    _Budget,
    _config,
    _deliver,
    _safe,
    _store_for,
    logger,
)
from sb_notify.state import HeldEvent, StateStore

DIGEST_SOURCE = "sb-notify"
DIGEST_KIND = "sb_notify.digest"
# Dedupe keys are kept for twice the longest window, and never less than this.
DEDUPE_RETENTION_MIN_SECONDS = 7 * 86400.0
# Rate windows are 60 s; an hour-old one can never count again.
RATE_RETENTION_SECONDS = 3600.0
# A digest line's title is cut here, whatever the sink's limit.
LINE_TITLE_MAX = 200
TIMES = "\u00d7"  # multiplication sign: "x3", three copies


@dataclass(frozen=True)
class SinkFlush:
    """What one sink's share of the outbox came to. `error` is safe text."""

    sink: str
    type: str
    # Held rows for this sink, and how many of them were delivered.
    events: int
    sent: int
    attempts: int
    error: str | None = None

    @property
    def delivered(self) -> bool:
        return self.sent == self.events


@dataclass(frozen=True)
class FlushResult:
    sinks: tuple[SinkFlush, ...] = ()
    # Set when the flush ran inside the window, so nothing was sent.
    held_until: str | None = None
    # Why the flush could not run at all (bad config, state unavailable).
    error: str | None = None
    pruned: tuple[int, int] = field(default=(0, 0))

    @property
    def ok(self) -> bool:
        """Nothing went wrong: no error and every sink delivered."""
        return self.error is None and all(s.delivered for s in self.sinks)


def flush(
    *,
    config: Config | str | PathLike[str] | None = None,
    state: StateStore | None = None,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], float] | None = None,
) -> FlushResult:
    """Send every held event, unless `now` is inside quiet hours.

    `config`, `state`, `sleep` and `now` default as for `notify()`. Retries
    follow `notify()`'s rules, with one retry budget for the whole flush.
    """
    at = (now or time.time)()
    try:
        loaded = _config(config)
        store = state if state is not None else _store_for(loaded)
        quiet = loaded.quiet_hours
        if quiet is not None and quiet.active(at):
            return FlushResult(held_until=quiet.until, pruned=_prune(loaded, store, at))
        token, rows = store.claim(at)
    except Exception as exc:
        logger.warning("sb_notify flush failed (%s)", _safe(exc))
        return FlushResult(error=_safe(exc))

    budget = _Budget(MAX_RETRY_WAIT_SECONDS)
    results = []
    for name, batch in _by_sink(rows).items():
        try:
            result = _flush_sink(loaded, store, token, name, batch, sleep, budget)
        except Exception as exc:
            # Anything unforeseen: give the rows back for the next flush.
            result = _failed(loaded, name, batch, _safe(exc))
            try:
                store.release(token, [row.id for row in batch])
            except Exception as release_exc:
                # They become reclaimable once the claim goes stale.
                logger.warning("sb_notify flush release failed (%s)", _safe(release_exc))
        _log(result)
        results.append(result)
    return FlushResult(sinks=tuple(results), pruned=_prune(loaded, store, at))


def _by_sink(rows: Sequence[HeldEvent]) -> dict[str, list[HeldEvent]]:
    batches: dict[str, list[HeldEvent]] = {}
    for row in rows:
        batches.setdefault(row.sink, []).append(row)
    return batches


def _failed(config: Config, name: str, batch: Sequence[HeldEvent], error: str) -> SinkFlush:
    sink_config = config.sinks.get(name)
    sink_type = sink_config.type if sink_config is not None else "-"
    return SinkFlush(name, sink_type, events=len(batch), sent=0, attempts=0, error=error)


def _flush_sink(
    config: Config,
    store: StateStore,
    token: str,
    name: str,
    batch: list[HeldEvent],
    sleep: Callable[[float], None],
    budget: _Budget,
) -> SinkFlush:
    sink_config = config.sinks.get(name)
    if sink_config is None:
        # Removed from the config since the event was held. Kept, and loud,
        # until the config names it again or someone clears the outbox.
        store.release(token, [row.id for row in batch])
        return _failed(config, name, batch, f"sink {name} is no longer in the config")
    quiet = config.quiet_hours
    if quiet is None or quiet.digest:
        digest = digest_event(batch, quiet, get_sink(sink_config.type).format_event)
        outcome = _deliver(sink_config, digest, sleep, budget)
        ids = [row.id for row in batch]
        if outcome.delivered:
            store.delete_sent(token, ids)
        else:
            store.release(token, ids)
        sent = len(batch) if outcome.delivered else 0
        return SinkFlush(name, sink_config.type, len(batch), sent, outcome.attempts, outcome.error)

    # digest = false: one by one, in the order they were held. The first
    # failure stops this sink; the rest wait for the next flush.
    sent = attempts = 0
    for index, row in enumerate(batch):
        outcome = _deliver(sink_config, row.event, sleep, budget)
        attempts += outcome.attempts
        if not outcome.delivered:
            store.release(token, [r.id for r in batch[index:]])
            return SinkFlush(name, sink_config.type, len(batch), sent, attempts, outcome.error)
        store.delete_sent(token, [row.id])
        sent += 1
    return SinkFlush(name, sink_config.type, len(batch), sent, attempts)


@dataclass
class _Line:
    """One digest line: a held event, or every held copy of one dedupe key."""

    source: str
    level: Level
    title: str
    kind: str | None
    count: int
    first: int  # position of its first row, for a stable order

    def render(self) -> str:
        text = f"{LEVEL_MARKERS[self.level]} {self.title}"
        if self.kind:
            text += f" ({self.kind})"
        if self.count > 1:
            text += f" {TIMES}{self.count}"
        return text


def digest_event(
    rows: Sequence[HeldEvent],
    quiet: QuietHoursConfig | None,
    format_event: Callable[[Event], str],
) -> Event:
    """One Event summarising `rows`, fitted so `format_event` never cuts it.

    `format_event` is the target sink's: lines are dropped from the end, for a
    "+M more" line, until the formatted digest shows its body whole.
    """
    lines = _lines(rows)
    worst = max((line.level for line in lines), key=lambda level: level.severity)
    count = len(rows)
    noun = "event" if count == 1 else "events"
    if quiet is not None:
        title = f"Overnight digest: {count} {noun} ({quiet.window})"
    else:
        title = f"Held events digest: {count} {noun}"

    def build(kept: int) -> Event:
        return Event(
            source=DIGEST_SOURCE,
            kind=DIGEST_KIND,
            level=worst,
            title=title,
            body=_body(lines, kept),
        )

    # The body is ours and holds no ellipsis, so one in the output means
    # `compose` had to cut it. More lines only ever render longer.
    low, high = 0, len(lines)
    while low < high:
        mid = (low + high + 1) // 2
        if ELLIPSIS in format_event(build(mid)):
            high = mid - 1
        else:
            low = mid
    return build(low)


def _lines(rows: Sequence[HeldEvent]) -> list[_Line]:
    """One line per held event, repeats of a dedupe key merged; display order."""
    merged: dict[tuple[str, str], _Line] = {}
    for position, row in enumerate(rows):
        event = row.event
        key = (event.source, event.dedupe_key or f"#{row.id}")
        title = _plain(event.title, LINE_TITLE_MAX)
        line = merged.get(key)
        if line is None:
            merged[key] = _Line(
                _plain(event.source, LINE_TITLE_MAX),
                event.level,
                title,
                event.kind,
                1 + row.repeats,
                position,
            )
            continue
        # The latest copy names it; the worst copy ranks it.
        line.title, line.kind = title, event.kind
        line.count += 1 + row.repeats
        if event.level.severity > line.level.severity:
            line.level = event.level
    lines = list(merged.values())
    worst_by_source: dict[str, tuple[int, int]] = {}
    for line in lines:
        severity, first = worst_by_source.get(line.source, (-1, line.first))
        worst_by_source[line.source] = (max(severity, line.level.severity), min(first, line.first))
    return sorted(
        lines,
        key=lambda line: (
            -worst_by_source[line.source][0],
            worst_by_source[line.source][1],
            -line.level.severity,
            line.first,
        ),
    )


def _body(lines: Sequence[_Line], kept: int) -> str:
    sections: list[str] = []
    source = None
    for line in lines[:kept]:
        if line.source != source:
            source = line.source
            sections.append(("\n" if sections else "") + source)
        sections.append(line.render())
    if kept < len(lines):
        sections.append(("\n" if sections else "") + f"+{len(lines) - kept} more")
    return "\n".join(sections)


def _plain(text: str, limit: int) -> str:
    """One line, no ellipsis character (that marks a cut digest), at most `limit`."""
    flat = " ".join(text.split()).replace(ELLIPSIS, "...")
    return flat if len(flat) <= limit else flat[: limit - 3].rstrip() + "..."


def _prune(config: Config, store: StateStore, at: float) -> tuple[int, int]:
    """Drop dedupe keys and rate windows that can never matter again. Never raises."""
    keep = max(2 * config.max_dedupe_window(), DEDUPE_RETENTION_MIN_SECONDS)
    try:
        return store.prune(at - keep, at - RATE_RETENTION_SECONDS)
    except Exception as exc:
        logger.warning("sb_notify state prune failed (%s)", _safe(exc))
        return (0, 0)


def _log(result: SinkFlush) -> None:
    logger.log(
        logging.INFO if result.delivered else logging.WARNING,
        "flush sink=%s type=%s events=%d sent=%d attempts=%d%s",
        result.sink,
        result.type,
        result.events,
        result.sent,
        result.attempts,
        f" error={result.error!r}" if result.error else "",
        extra={
            "sb_notify": {
                "outcome": "flushed" if result.delivered else "flush_failed",
                "sink": result.sink,
                "events": result.events,
                "sent": result.sent,
                "error": result.error,
            }
        },
    )
