"""Durable state for routed alerts: dedupe keys and per-source rate counters.

One SQLite file shared by every process on the host (CLI runs, launchd jobs,
services). The path is `$SB_NOTIFY_STATE`, else the config's `[state] path`,
else `~/.local/state/sb-notify/state.db`.

Safe for concurrent processes: WAL mode, a busy timeout, and every write is
one short `BEGIN IMMEDIATE` transaction, so a read-then-update can't race
another writer. `StateStore.transaction()` is the same primitive for later
tables (the quiet-hours outbox claims rows inside one).

The schema is versioned with SQLite's `user_version` pragma. `MIGRATIONS`
is append-only: entry N takes a database from version N to N+1, and a new
table is a new entry, never an edit to an old one.

Nothing here logs or holds an event payload beyond the dedupe key, source
and timestamps.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

STATE_ENV = "SB_NOTIFY_STATE"
DEFAULT_STATE_PATH = Path("~/.local/state/sb-notify/state.db")
# How long a writer waits on another process's lock before giving up.
BUSY_TIMEOUT_MS = 3000
RATE_WINDOW_SECONDS = 60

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
)
SCHEMA_VERSION = len(MIGRATIONS)


class StateError(RuntimeError):
    """The state store can't be opened, read or written. Names no payload."""


@dataclass(frozen=True)
class DedupeEntry:
    key: str
    last_sent: float
    suppressed: int
    last_suppressed: float | None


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
            return True

    def record_delivery(self, key: str, now: float) -> None:
        """Start a new window for `key`; repeats counted in the old one are reset."""
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO dedupe (key, last_sent, suppressed, last_suppressed)"
                " VALUES (?, ?, 0, NULL)"
                " ON CONFLICT (key) DO UPDATE SET last_sent = excluded.last_sent,"
                " suppressed = 0, last_suppressed = NULL",
                (key, now),
            )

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
