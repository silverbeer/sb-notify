"""Durable state for routed alerts: dedupe keys, per-source rate counters and
the quiet-hours outbox.

One SQLite file shared by every process on the host (CLI runs, launchd jobs,
services). The path is `$SB_NOTIFY_STATE`, else the config's `[state] path`,
else `~/.local/state/sb-notify/state.db`.

Safe for concurrent processes: WAL mode, a busy timeout, and every write is
one short `BEGIN IMMEDIATE` transaction, so a read-then-update can't race
another writer. `StateStore.transaction()` is the same primitive the
quiet-hours outbox uses to claim rows, so two flushers never send one row twice.

The schema is versioned with SQLite's `user_version` pragma. `MIGRATIONS`
is append-only: entry N takes a database from version N to N+1, and a new
table is a new entry, never an edit to an old one.

Nothing here logs an event payload. The dedupe and rate tables hold only the
dedupe key, source and timestamps; the outbox holds the held events themselves
(as JSON, never a destination) until a flush sends them.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sb_notify.event import Action, Event, Level

STATE_ENV = "SB_NOTIFY_STATE"
DEFAULT_STATE_PATH = Path("~/.local/state/sb-notify/state.db")
# How long a writer waits on another process's lock before giving up.
BUSY_TIMEOUT_MS = 3000
RATE_WINDOW_SECONDS = 60
# A claim older than this belongs to a flusher that died; anyone may take it.
STALE_CLAIM_SECONDS = 600.0

# Append-only. Each entry is the statements for one version step.
MIGRATIONS: tuple[tuple[str, ...], ...] = (
    (
        # One row per dedupe key. `last_sent` starts the window; `suppressed`
        # counts repeats dropped since then (for a digest's "repeated N times").
        """
        CREATE TABLE dedupe (
            key TEXT PRIMARY KEY,
            last_sent REAL NOT NULL,
            suppressed INTEGER NOT NULL DEFAULT 0,
            last_suppressed REAL
        )
        """,
        # Fixed windows: `window_start` is the start of the current minute.
        """
        CREATE TABLE rate_limit (
            source TEXT PRIMARY KEY,
            window_start REAL NOT NULL,
            count INTEGER NOT NULL
        )
        """,
    ),
    (
        # v2, quiet hours: one row per held event per routed sink. `event` is
        # the Event as JSON (`encode_event`); source, level, kind and
        # dedupe_key are copies for querying. `repeats` counts duplicates of
        # `dedupe_key` suppressed while the row waited. A flusher owns a row
        # while `claimed_by` is its token and `claimed_at` is recent.
        """
        CREATE TABLE outbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sink TEXT NOT NULL,
            event TEXT NOT NULL,
            held_at REAL NOT NULL,
            source TEXT NOT NULL,
            level TEXT NOT NULL,
            kind TEXT,
            dedupe_key TEXT,
            repeats INTEGER NOT NULL DEFAULT 0,
            claimed_by TEXT,
            claimed_at REAL
        )
        """,
        "CREATE INDEX outbox_dedupe_key ON outbox (dedupe_key)",
    ),
)
SCHEMA_VERSION = len(MIGRATIONS)

# Start a new dedupe window for a key (delivered, or held for quiet hours).
_RECORD = (
    "INSERT INTO dedupe (key, last_sent, suppressed, last_suppressed)"
    " VALUES (?, ?, 0, NULL)"
    " ON CONFLICT (key) DO UPDATE SET last_sent = excluded.last_sent,"
    " suppressed = 0, last_suppressed = NULL"
)


class StateError(RuntimeError):
    """The state store can't be opened, read or written. Names no payload."""


@dataclass(frozen=True)
class DedupeEntry:
    key: str
    last_sent: float
    suppressed: int
    last_suppressed: float | None


@dataclass(frozen=True)
class HeldEvent:
    """One outbox row: an event held for one sink."""

    id: int
    sink: str
    event: Event
    held_at: float
    repeats: int


def encode_event(event: Event) -> str:
    """The event as JSON for the outbox. Every field, nothing else."""
    return json.dumps(
        {
            "source": event.source,
            "title": event.title,
            "level": event.level.value,
            "kind": event.kind,
            "body": event.body,
            "dedupe_key": event.dedupe_key,
            "links": [list(link) for link in event.links],
            "tags": dict(event.tags),
            "highlight": event.highlight,
            "message": event.message,
            "message_format": event.message_format.value,
            "actions": [
                {
                    "label": action.label,
                    "action_id": action.action_id,
                    "payload": action.payload,
                    "url": action.url,
                    "style": action.style.value,
                }
                for action in event.actions
            ],
        },
        ensure_ascii=False,
        sort_keys=True,
    )


def decode_event(text: str) -> Event:
    """The Event `encode_event` wrote. Raises ValueError on a malformed row."""
    data: Any = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("outbox event is not a JSON object")
    return Event(
        source=data["source"],
        title=data["title"],
        level=Level(data["level"]),
        kind=data.get("kind"),
        body=data.get("body"),
        dedupe_key=data.get("dedupe_key"),
        links=tuple((label, url) for label, url in data.get("links", [])),
        tags=data.get("tags", {}),
        highlight=data.get("highlight"),
        message=data.get("message"),
        message_format=data.get("message_format", "text"),
        actions=tuple(Action(**action) for action in data.get("actions", [])),
    )


def state_path(configured: str | os.PathLike[str] | None = None) -> Path:
    """The state file: `$SB_NOTIFY_STATE`, else `configured`, else the default."""
    chosen = os.environ.get(STATE_ENV) or configured or DEFAULT_STATE_PATH
    return Path(chosen).expanduser().absolute()


class StateStore:
    """A connection to the state database. Thread-safe; one per path is enough.

    `StateStore(path)` opens (creating parent dirs) and migrates a file;
    `StateStore.memory()` keeps everything in this process, for tests.
    """

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path: Path | None = Path(path)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise StateError(f"cannot create state dir ({type(exc).__name__})") from None
        self._open(str(self.path))

    @classmethod
    def memory(cls) -> StateStore:
        """A store with no file: gone when the process ends."""
        store = cls.__new__(cls)
        store.path = None
        store._open(":memory:")
        return store

    @property
    def persistent(self) -> bool:
        """False for a memory store. A file store is persistent only if its disk is."""
        return self.path is not None

    def _open(self, target: str) -> None:
        self._lock = threading.Lock()
        try:
            # isolation_level=None: no implicit transactions; we BEGIN explicitly.
            self._conn = sqlite3.connect(
                target,
                timeout=BUSY_TIMEOUT_MS / 1000,
                isolation_level=None,
                check_same_thread=False,
            )
            self._conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = NORMAL")
            self._migrate()
        except (sqlite3.Error, StateError) as exc:
            if hasattr(self, "_conn"):
                self._conn.close()
            if isinstance(exc, StateError):
                raise
            raise StateError(f"cannot open state store ({type(exc).__name__})") from None

    def _migrate(self) -> None:
        with self.transaction() as conn:
            # Read inside the write lock, so two processes never both migrate.
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if version > SCHEMA_VERSION:
                raise StateError(
                    f"state schema version {version} is newer than this sb-notify"
                    f" ({SCHEMA_VERSION})"
                )
            for step in MIGRATIONS[version:]:
                for statement in step:
                    conn.execute(statement)
            if version != SCHEMA_VERSION:
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    @property
    def version(self) -> int:
        with self._lock:
            return int(self._conn.execute("PRAGMA user_version").fetchone()[0])

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """One `BEGIN IMMEDIATE` write transaction: commit on exit, roll back on error.

        Keep it short: other processes wait (up to the busy timeout) meanwhile.
        sqlite3 errors surface as StateError.
        """
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
            except sqlite3.Error as exc:
                raise StateError(
                    f"state store busy or unwritable ({type(exc).__name__})"
                ) from None
            try:
                yield self._conn
                self._conn.execute("COMMIT")
            except BaseException as exc:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                if isinstance(exc, sqlite3.Error):
                    raise StateError(f"state write failed ({type(exc).__name__})") from None
                raise

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # Dedupe

    def suppress_duplicate(self, key: str, window: float, now: float) -> bool:
        """True, and count the repeat, if `key` was delivered less than `window` ago."""
        with self.transaction() as conn:
            row = conn.execute("SELECT last_sent FROM dedupe WHERE key = ?", (key,)).fetchone()
            if row is None or now - float(row[0]) >= window:
                return False
            conn.execute(
                "UPDATE dedupe SET suppressed = suppressed + 1, last_suppressed = ? WHERE key = ?",
                (now, key),
            )
            # A repeat of a held event: its digest line counts it. Only the
            # newest row per sink, as the digest adds up every row of a key.
            conn.execute(
                "UPDATE outbox SET repeats = repeats + 1 WHERE id IN"
                " (SELECT MAX(id) FROM outbox WHERE dedupe_key = ? GROUP BY sink)",
                (key,),
            )
            return True

    def record_delivery(self, key: str, now: float) -> None:
        """Start a new window for `key`; repeats counted in the old one are reset."""
        with self.transaction() as conn:
            conn.execute(_RECORD, (key, now))

    def dedupe_entry(self, key: str) -> DedupeEntry | None:
        with self._lock:
            try:
                row = self._conn.execute(
                    "SELECT key, last_sent, suppressed, last_suppressed FROM dedupe WHERE key = ?",
                    (key,),
                ).fetchone()
            except sqlite3.Error as exc:
                raise StateError(f"state read failed ({type(exc).__name__})") from None
        return None if row is None else DedupeEntry(*row)

    # Rate limit

    def rate_limited(self, source: str, cap: int, now: float) -> bool:
        """Count one send for `source` this minute; True if that exceeds `cap`.

        Fixed 60 s windows aligned to the epoch minute: cheap and atomic, at
        the cost of allowing up to 2x `cap` across a window boundary.
        """
        window_start = float(int(now // RATE_WINDOW_SECONDS) * RATE_WINDOW_SECONDS)
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO rate_limit (source, window_start, count) VALUES (?, ?, 1)"
                " ON CONFLICT (source) DO UPDATE SET"
                " count = CASE WHEN window_start = excluded.window_start"
                " THEN count + 1 ELSE 1 END,"
                " window_start = excluded.window_start",
                (source, window_start),
            )
            row = conn.execute(
                "SELECT count FROM rate_limit WHERE source = ?", (source,)
            ).fetchone()
            return int(row[0]) > cap

    # Quiet-hours outbox

    def hold(
        self, event: Event, sinks: Iterable[str], now: float, record_key: str | None = None
    ) -> int:
        """Queue `event` once per sink and record `record_key`; return the rows written.

        One transaction: either every row and the key are written, or nothing.
        The key is recorded as if delivered, so repeats while held are
        suppressed (and counted) instead of queued again.
        """
        encoded = encode_event(event)
        names = list(sinks)
        with self.transaction() as conn:
            conn.executemany(
                "INSERT INTO outbox (sink, event, held_at, source, level, kind, dedupe_key)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        sink,
                        encoded,
                        now,
                        event.source,
                        event.level.value,
                        event.kind,
                        event.dedupe_key,
                    )
                    for sink in names
                ],
            )
            if record_key is not None:
                conn.execute(_RECORD, (record_key, now))
        return len(names)

    def outbox_size(self) -> int:
        """Rows in the outbox, claimed or not. Cheap: the auto-flush check."""
        return int(self._read("SELECT COUNT(*) FROM outbox")[0][0])

    def claim(self, now: float) -> tuple[str, list[HeldEvent]]:
        """Take every unclaimed (or stale-claimed) row; return (token, rows).

        Atomic: concurrent claimers each get a disjoint set, so no row is sent
        twice unless its claimer stalls past STALE_CLAIM_SECONDS.
        """
        token = uuid.uuid4().hex
        with self.transaction() as conn:
            conn.execute(
                "UPDATE outbox SET claimed_by = ?, claimed_at = ?"
                " WHERE claimed_by IS NULL OR claimed_at <= ?",
                (token, now, now - STALE_CLAIM_SECONDS),
            )
            rows = conn.execute(
                "SELECT id, sink, event, held_at, repeats FROM outbox"
                " WHERE claimed_by = ? ORDER BY held_at, id",
                (token,),
            ).fetchall()
            try:
                held = [
                    HeldEvent(
                        id=int(row[0]),
                        sink=str(row[1]),
                        event=decode_event(row[2]),
                        held_at=float(row[3]),
                        repeats=int(row[4]),
                    )
                    for row in rows
                ]
            except (KeyError, TypeError, ValueError) as exc:
                # Rolls the claim back: the rows stay for a fixed sb-notify.
                raise StateError(f"malformed outbox row ({type(exc).__name__})") from None
        return token, held

    def release(self, token: str, ids: Iterable[int]) -> None:
        """Give rows back, so a later flush retries them."""
        self._by_claim("UPDATE outbox SET claimed_by = NULL, claimed_at = NULL", token, ids)

    def delete_sent(self, token: str, ids: Iterable[int]) -> None:
        """Drop rows that were delivered. Only rows this claim still owns."""
        self._by_claim("DELETE FROM outbox", token, ids)

    def _by_claim(self, statement: str, token: str, ids: Iterable[int]) -> None:
        with self.transaction() as conn:
            conn.executemany(
                f"{statement} WHERE id = ? AND claimed_by = ?",
                [(row_id, token) for row_id in ids],
            )

    def prune(self, dedupe_before: float, rate_before: float) -> tuple[int, int]:
        """Delete dedupe keys last sent before `dedupe_before` and rate windows
        started before `rate_before`. Returns (dedupe rows, rate rows) deleted."""
        with self.transaction() as conn:
            dedupe = conn.execute("DELETE FROM dedupe WHERE last_sent < ?", (dedupe_before,))
            rate = conn.execute("DELETE FROM rate_limit WHERE window_start < ?", (rate_before,))
            return dedupe.rowcount, rate.rowcount

    def _read(self, query: str, params: tuple[Any, ...] = ()) -> list[Any]:
        with self._lock:
            try:
                return self._conn.execute(query, params).fetchall()
            except sqlite3.Error as exc:
                raise StateError(f"state read failed ({type(exc).__name__})") from None
