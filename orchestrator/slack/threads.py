"""The bot's own SQLite store: which Slack thread follows which run, and requests waiting for a choice."""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS threads (
    channel TEXT NOT NULL,
    thread_ts TEXT NOT NULL,
    key TEXT NOT NULL,
    config_path TEXT NOT NULL,
    run_id TEXT NOT NULL,
    status_ts TEXT,
    created_by TEXT NOT NULL,
    created TEXT NOT NULL,
    PRIMARY KEY (channel, thread_ts)
);
CREATE INDEX IF NOT EXISTS threads_run ON threads (run_id);
CREATE INDEX IF NOT EXISTS threads_key ON threads (key);
CREATE TABLE IF NOT EXISTS pending (
    channel TEXT NOT NULL,
    thread_ts TEXT NOT NULL,
    key TEXT NOT NULL,
    choices TEXT NOT NULL,
    dry_run INTEGER NOT NULL,
    created_by TEXT NOT NULL,
    created TEXT NOT NULL,
    PRIMARY KEY (channel, thread_ts)
);
"""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass
class Thread:
    channel: str
    thread_ts: str
    key: str
    config_path: str
    run_id: str
    status_ts: str | None
    created_by: str
    created: str


@dataclass
class Pending:
    channel: str
    thread_ts: str
    key: str
    choices: list[str]
    """Config paths the request could mean."""
    dry_run: bool
    created_by: str


class ThreadStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA busy_timeout=5000")
        self._db.executescript(_SCHEMA)
        self._lock = threading.Lock()

    def close(self) -> None:
        self._db.close()

    def add(self, channel: str, thread_ts: str, key: str, config_path: Path, run_id: str, by: str) -> None:
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO threads VALUES (?, ?, ?, ?, ?, NULL, ?, ?)",
                (channel, thread_ts, key, str(config_path), run_id, by, _now()),
            )

    def set_status_ts(self, channel: str, thread_ts: str, status_ts: str) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE threads SET status_ts = ? WHERE channel = ? AND thread_ts = ?",
                (status_ts, channel, thread_ts),
            )

    def _rows(self, where: str, args: tuple[str, ...]) -> list[Thread]:
        with self._lock:
            rows = self._db.execute(
                f"SELECT * FROM threads WHERE {where} ORDER BY created DESC, thread_ts DESC", args
            ).fetchall()
        return [Thread(*row) for row in rows]

    def get(self, channel: str, thread_ts: str) -> Thread | None:
        rows = self._rows("channel = ? AND thread_ts = ?", (channel, thread_ts))
        return rows[0] if rows else None

    def for_run(self, run_id: str) -> Thread | None:
        rows = self._rows("run_id = ?", (run_id,))
        return rows[0] if rows else None

    def latest_for_key(self, key: str) -> Thread | None:
        rows = self._rows("key = ?", (key,))
        return rows[0] if rows else None

    def add_pending(
        self, channel: str, thread_ts: str, key: str, choices: list[Path], dry_run: bool, by: str
    ) -> None:
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO pending VALUES (?, ?, ?, ?, ?, ?, ?)",
                (channel, thread_ts, key, json.dumps([str(c) for c in choices]), int(dry_run), by, _now()),
            )

    def pending(self, channel: str, thread_ts: str) -> Pending | None:
        with self._lock:
            row = self._db.execute(
                "SELECT channel, thread_ts, key, choices, dry_run, created_by FROM pending "
                "WHERE channel = ? AND thread_ts = ?",
                (channel, thread_ts),
            ).fetchone()
        if row is None:
            return None
        return Pending(row[0], row[1], row[2], json.loads(row[3]), bool(row[4]), row[5])

    def drop_pending(self, channel: str, thread_ts: str) -> None:
        with self._lock:
            self._db.execute("DELETE FROM pending WHERE channel = ? AND thread_ts = ?", (channel, thread_ts))
