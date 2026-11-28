"""The SQLite state store: creation, migrations, concurrency and persistence."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from sb_notify import state
from sb_notify.state import (
    DEFAULT_STATE_PATH,
    SCHEMA_VERSION,
    STATE_ENV,
    DedupeEntry,
    StateError,
    StateStore,
    state_path,
)

NOW = 1_000_000.0
MINUTE = 1_000_020.0  # 16_667 * 60: the start of a rate window


class TestPath:
    def test_env_beats_config(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(STATE_ENV, str(tmp_path / "env.db"))
        assert state_path(tmp_path / "cfg.db") == tmp_path / "env.db"

    def test_config_beats_default(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(STATE_ENV)
        assert state_path(tmp_path / "cfg.db") == tmp_path / "cfg.db"

    def test_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(STATE_ENV, "")
        assert state_path() == DEFAULT_STATE_PATH.expanduser().absolute()


class TestOpen:
    def test_creates_parent_dirs_and_schema(self, tmp_path: Path) -> None:
        path = tmp_path / "a" / "b" / "state.db"
        store = StateStore(path)
        assert path.is_file()
        assert store.path == path
        assert store.persistent
        assert store.version == SCHEMA_VERSION == 2
        conn = sqlite3.connect(path)
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"dedupe", "rate_limit", "outbox"} <= tables
        conn.close()
        store.close()

    def test_memory_store_is_not_persistent(self) -> None:
        store = StateStore.memory()
        assert store.path is None
        assert not store.persistent
        assert store.version == SCHEMA_VERSION
        store.record_delivery("k", NOW)
        assert store.suppress_duplicate("k", 60, NOW + 1)

    def test_reopening_does_not_migrate_again(self, tmp_path: Path) -> None:
        path = tmp_path / "state.db"
        StateStore(path).close()
        store = StateStore(path)
        assert store.version == SCHEMA_VERSION
        store.close()

    def test_unwritable_dir_is_a_state_error(self, tmp_path: Path) -> None:
        blocker = tmp_path / "file"
        blocker.write_text("")
        with pytest.raises(StateError, match="cannot create state dir"):
            StateStore(blocker / "state.db")

    def test_not_a_database_is_a_state_error(self, tmp_path: Path) -> None:
        path = tmp_path / "state.db"
        path.write_bytes(b"this is not sqlite" * 100)
        with pytest.raises(StateError, match="cannot open state store"):
            StateStore(path)

    def test_newer_schema_is_refused(self, tmp_path: Path) -> None:
        path = tmp_path / "state.db"
        conn = sqlite3.connect(path)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        conn.close()
        with pytest.raises(StateError, match="newer than this sb-notify"):
            StateStore(path)


class TestMigrations:
    def test_a_new_step_upgrades_an_old_file_and_keeps_data(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "state.db"
        old = StateStore(path)
        old.record_delivery("jt:disk", NOW)
        old.close()
        step = ("CREATE TABLE later (id INTEGER PRIMARY KEY, body TEXT)",)
        monkeypatch.setattr(state, "MIGRATIONS", (*state.MIGRATIONS, step))
        monkeypatch.setattr(state, "SCHEMA_VERSION", 3)
        new = StateStore(path)
        assert new.version == 3
        with new.transaction() as conn:
            conn.execute("INSERT INTO later (body) VALUES ('x')")
        assert new.dedupe_entry("jt:disk") is not None
        new.close()

    def test_a_failed_step_rolls_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "state.db"
        StateStore(path).close()
        step = ("CREATE TABLE ok_table (id INTEGER)", "NOT SQL")
        monkeypatch.setattr(state, "MIGRATIONS", (*state.MIGRATIONS, step))
        monkeypatch.setattr(state, "SCHEMA_VERSION", 3)
        with pytest.raises(StateError):
            StateStore(path)
        conn = sqlite3.connect(path)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
        assert "ok_table" not in names
        conn.close()


class TestTransaction:
    def test_commits(self) -> None:
        store = StateStore.memory()
        with store.transaction() as conn:
            conn.execute("INSERT INTO rate_limit VALUES ('s', 0, 5)")
        assert store.rate_limited("s", 5, 30.0)  # the committed 5, plus this one

    def test_rolls_back_and_reraises_other_errors(self) -> None:
        store = StateStore.memory()
        with pytest.raises(KeyError), store.transaction() as conn:
            conn.execute("INSERT INTO rate_limit VALUES ('s', 0, 5)")
            raise KeyError("x")
        with store.transaction() as conn:
            assert conn.execute("SELECT count(*) FROM rate_limit").fetchone()[0] == 0

    def test_sql_errors_become_state_errors(self) -> None:
        store = StateStore.memory()
        with pytest.raises(StateError, match="state write failed"), store.transaction() as conn:
            conn.execute("SELECT * FROM nosuch")

    def test_closed_store_is_a_state_error(self) -> None:
        store = StateStore.memory()
        store.close()
        with pytest.raises(StateError, match="busy or unwritable"):
            store.record_delivery("k", NOW)
        with pytest.raises(StateError, match="state read failed"):
            store.dedupe_entry("k")

    def test_locked_by_another_writer_is_a_state_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(state, "BUSY_TIMEOUT_MS", 10)
        path = tmp_path / "state.db"
        store = StateStore(path)
        other = sqlite3.connect(path, isolation_level=None)
        other.execute("BEGIN IMMEDIATE")
        try:
            with pytest.raises(StateError, match="busy or unwritable"):
                store.record_delivery("k", NOW)
        finally:
            other.execute("ROLLBACK")
            other.close()
            store.close()


class TestDedupe:
    def test_unknown_key_is_not_suppressed(self) -> None:
        store = StateStore.memory()
        assert not store.suppress_duplicate("k", 3600, NOW)
        assert store.dedupe_entry("k") is None

    def test_within_window_suppressed_and_counted(self) -> None:
        store = StateStore.memory()
        store.record_delivery("k", NOW)
        assert store.suppress_duplicate("k", 3600, NOW + 10)
        assert store.suppress_duplicate("k", 3600, NOW + 20)
        assert store.dedupe_entry("k") == DedupeEntry("k", NOW, 2, NOW + 20)

    def test_window_end_allows_it_and_redelivery_resets_the_count(self) -> None:
        store = StateStore.memory()
        store.record_delivery("k", NOW)
        assert store.suppress_duplicate("k", 3600, NOW + 1)
        assert not store.suppress_duplicate("k", 3600, NOW + 3600)
        store.record_delivery("k", NOW + 3600)
        assert store.dedupe_entry("k") == DedupeEntry("k", NOW + 3600, 0, None)

    def test_persists_across_instances(self, tmp_path: Path) -> None:
        path = tmp_path / "state.db"
        first = StateStore(path)
        first.record_delivery("k", NOW)
        first.close()
        second = StateStore(path)
        assert second.suppress_duplicate("k", 3600, NOW + 5)
        second.close()


class TestRateLimit:
    def test_cap_within_one_window(self) -> None:
        store = StateStore.memory()
        assert [store.rate_limited("jt", 3, MINUTE + i) for i in range(5)] == [
            False,
            False,
            False,
            True,
            True,
        ]

    def test_next_window_starts_over(self) -> None:
        store = StateStore.memory()
        for _ in range(4):
            store.rate_limited("jt", 3, MINUTE + 59)
        assert not store.rate_limited("jt", 3, MINUTE + 60)

    def test_sources_are_independent(self) -> None:
        store = StateStore.memory()
        assert not store.rate_limited("a", 1, MINUTE)
        assert store.rate_limited("a", 1, MINUTE)
        assert not store.rate_limited("b", 1, MINUTE)


class TestConcurrency:
    def test_two_connections_in_threads_lose_no_counts(self, tmp_path: Path) -> None:
        path = tmp_path / "state.db"
        stores = [StateStore(path), StateStore(path)]
        per_writer = 200

        def write(store: StateStore) -> None:
            for _ in range(per_writer):
                store.rate_limited("jt", 10_000, MINUTE)
                store.record_delivery("k", MINUTE)

        threads = [threading.Thread(target=write, args=(s,)) for s in stores]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        conn = sqlite3.connect(path)
        assert conn.execute("SELECT count FROM rate_limit").fetchone()[0] == 2 * per_writer
        conn.close()
        for store in stores:
            store.close()

    def test_one_store_shared_by_threads(self) -> None:
        store = StateStore.memory()
        threads = [
            threading.Thread(
                target=lambda: [store.rate_limited("jt", 10_000, MINUTE) for _ in range(100)]
            )
            for _ in range(4)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        with store.transaction() as conn:
            assert conn.execute("SELECT count FROM rate_limit").fetchone()[0] == 400
