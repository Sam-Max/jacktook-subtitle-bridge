"""SQLite-backed registry of bridge operations.

Records contain only operation metadata (operation name, timings, track index,
languages, error code, progress and the display filename). Media URLs and
tokens are never recorded.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from typing import Any

OPERATIONS = ("probe", "extract", "translate")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    operation TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at REAL NOT NULL,
    finished_at REAL,
    duration_ms REAL,
    error TEXT,
    context TEXT,
    progress REAL NOT NULL DEFAULT 0,
    stage TEXT
);
CREATE INDEX IF NOT EXISTS jobs_status_finished
    ON jobs (status, finished_at DESC);
CREATE TABLE IF NOT EXISTS counters (
    operation TEXT PRIMARY KEY,
    total INTEGER NOT NULL DEFAULT 0,
    succeeded INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0
);
"""


_MIGRATION_COLUMNS = (
    ("progress", "ALTER TABLE jobs ADD COLUMN progress REAL NOT NULL DEFAULT 0"),
    ("stage", "ALTER TABLE jobs ADD COLUMN stage TEXT"),
)


class JobTracker:
    """Persist bridge jobs and counters in SQLite."""

    def __init__(self, db_path: str, recent_limit: int = 100) -> None:
        self._db_path = db_path
        self._recent_limit = max(1, recent_limit)
        self._lock = threading.Lock()
        self._live: dict[str, dict[str, Any]] = {}
        directory = os.path.dirname(os.path.abspath(db_path))
        os.makedirs(directory, exist_ok=True)
        self._connection = sqlite3.connect(db_path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        with self._lock:
            self._connection.executescript(_SCHEMA)
            existing = {
                row["name"]
                for row in self._connection.execute("PRAGMA table_info(jobs)")
            }
            for column, statement in _MIGRATION_COLUMNS:
                if column not in existing:
                    self._connection.execute(statement)
            for operation in OPERATIONS:
                self._connection.execute(
                    "INSERT OR IGNORE INTO counters (operation) VALUES (?)",
                    (operation,),
                )
            interrupted_rows = self._connection.execute(
                "SELECT operation, COUNT(*) AS count FROM jobs "
                "WHERE status = 'running' GROUP BY operation"
            ).fetchall()
            self._connection.execute(
                "UPDATE jobs SET status = 'failed', "
                "error = COALESCE(error, 'interrupted'), "
                "finished_at = COALESCE(finished_at, started_at), "
                "duration_ms = COALESCE(duration_ms, 0) "
                "WHERE status = 'running'"
            )
            for row in interrupted_rows:
                self._connection.execute(
                    "INSERT OR IGNORE INTO counters (operation) VALUES (?)",
                    (row["operation"],),
                )
                self._connection.execute(
                    "UPDATE counters SET failed = failed + ? WHERE operation = ?",
                    (int(row["count"]), row["operation"]),
                )
            self._connection.commit()
        self._started_at = time.time()

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def set_recent_limit(self, limit: int) -> None:
        with self._lock:
            self._recent_limit = max(1, int(limit))

    def start(
        self,
        operation: str,
        context: dict[str, Any] | None = None,
        progress: float | None = None,
        stage: str | None = None,
    ) -> str:
        job_id = uuid.uuid4().hex[:12]
        started_at = time.time()
        encoded_context = (
            json.dumps(context, sort_keys=True, separators=(",", ":"))
            if context
            else None
        )
        with self._lock:
            self._connection.execute(
                "INSERT INTO jobs "
                "(id, operation, status, started_at, context, progress, stage) "
                "VALUES (?, ?, 'running', ?, ?, ?, ?)",
                (
                    job_id,
                    operation,
                    started_at,
                    encoded_context,
                    progress if progress is not None else 0.0,
                    stage,
                ),
            )
            self._live[job_id] = {
                "progress": progress if progress is not None else 0.0,
                "stage": stage,
            }
            self._connection.execute(
                "INSERT OR IGNORE INTO counters (operation, total) VALUES (?, 0)",
                (operation,),
            )
            self._connection.execute(
                "UPDATE counters SET total = total + 1 WHERE operation = ?",
                (operation,),
            )
            self._connection.commit()
        return job_id

    def update(
        self,
        job_id: str,
        progress: float | None = None,
        stage: str | None = None,
    ) -> None:
        """Report live progress/stage for an active job (throttled persistence)."""
        with self._lock:
            row = self._connection.execute(
                "SELECT progress, stage FROM jobs WHERE id = ? AND status = 'running'",
                (job_id,),
            ).fetchone()
            if row is None:
                return
            live = self._live.setdefault(
                job_id, {"progress": row["progress"], "stage": row["stage"]}
            )
            if progress is not None:
                try:
                    value = float(progress)
                except (TypeError, ValueError):
                    value = None
                if value is not None:
                    live["progress"] = round(max(0.0, min(100.0, value)), 1)
            if stage is not None:
                live["stage"] = str(stage)
            new_progress = live.get("progress")
            new_stage = live.get("stage")
            progress_changed = (
                new_progress is not None
                and abs(float(new_progress) - float(row["progress"] or 0.0)) >= 5.0
            )
            stage_changed = new_stage != row["stage"]
            if not progress_changed and not stage_changed:
                return
            self._connection.execute(
                "UPDATE jobs SET progress = ?, stage = ? WHERE id = ?",
                (new_progress, new_stage, job_id),
            )
            self._connection.commit()

    def finish(self, job_id: str, error: str | None = None) -> None:
        finished_at = time.time()
        with self._lock:
            row = self._connection.execute(
                "SELECT started_at, operation, progress, stage FROM jobs "
                "WHERE id = ? AND status = 'running'",
                (job_id,),
            ).fetchone()
            if row is None:
                return
            live = self._live.pop(job_id, {})
            progress = live.get("progress", row["progress"])
            stage = live.get("stage", row["stage"])
            duration_ms = round((finished_at - row["started_at"]) * 1000, 1)
            if error is None:
                self._connection.execute(
                    "UPDATE jobs SET status = 'completed', finished_at = ?, "
                    "duration_ms = ?, progress = ?, stage = NULL WHERE id = ?",
                    (finished_at, duration_ms, 100.0, job_id),
                )
                self._connection.execute(
                    "UPDATE counters SET succeeded = succeeded + 1 WHERE operation = ?",
                    (row["operation"],),
                )
            else:
                self._connection.execute(
                    "UPDATE jobs SET status = 'failed', finished_at = ?, "
                    "duration_ms = ?, error = ?, progress = ?, stage = ? WHERE id = ?",
                    (finished_at, duration_ms, error, progress, stage, job_id),
                )
                self._connection.execute(
                    "UPDATE counters SET failed = failed + 1 WHERE operation = ?",
                    (row["operation"],),
                )
            self._connection.execute(
                "DELETE FROM jobs WHERE status != 'running' AND id NOT IN ("
                "SELECT id FROM jobs WHERE status != 'running' "
                "ORDER BY finished_at DESC, rowid DESC LIMIT ?)",
                (self._recent_limit,),
            )
            self._connection.commit()

    def clear_history(self) -> int:
        """Delete finished/failed jobs and reset counters (keep running jobs)."""
        with self._lock:
            row = self._connection.execute(
                "SELECT COUNT(*) AS count FROM jobs WHERE status != 'running'"
            ).fetchone()
            cleared = int(row["count"]) if row is not None else 0
            self._connection.execute("DELETE FROM jobs WHERE status != 'running'")
            running = self._connection.execute(
                "SELECT operation, COUNT(*) AS count FROM jobs "
                "WHERE status = 'running' GROUP BY operation"
            ).fetchall()
            self._connection.execute(
                "UPDATE counters SET total = 0, succeeded = 0, failed = 0"
            )
            for item in running:
                self._connection.execute(
                    "INSERT OR IGNORE INTO counters (operation, total) VALUES (?, 0)",
                    (item["operation"],),
                )
                self._connection.execute(
                    "UPDATE counters SET total = ? WHERE operation = ?",
                    (int(item["count"]), item["operation"]),
                )
            self._connection.commit()
        return cleared

    def snapshot(self) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            active_rows = self._connection.execute(
                "SELECT * FROM jobs WHERE status = 'running' ORDER BY started_at ASC"
            ).fetchall()
            recent_rows = self._connection.execute(
                "SELECT * FROM jobs WHERE status != 'running' "
                "ORDER BY finished_at DESC, rowid DESC LIMIT ?",
                (self._recent_limit,),
            ).fetchall()
            counter_rows = self._connection.execute(
                "SELECT operation, total, succeeded, failed FROM counters"
            ).fetchall()
            uptime = now - self._started_at

        active = []
        for row in active_rows:
            item = self._row_to_dict(row)
            item["elapsed_ms"] = round((now - row["started_at"]) * 1000, 1)
            with self._lock:
                live = self._live.get(row["id"])
            if live:
                item["progress"] = live.get("progress", item["progress"])
                item["stage"] = live.get("stage", item["stage"])
            active.append(item)

        recent = [self._row_to_dict(row) for row in recent_rows]

        counters = {
            operation: {"total": 0, "succeeded": 0, "failed": 0}
            for operation in OPERATIONS
        }
        for row in counter_rows:
            counters[row["operation"]] = {
                "total": int(row["total"]),
                "succeeded": int(row["succeeded"]),
                "failed": int(row["failed"]),
            }

        return {
            "uptime_seconds": round(uptime, 1),
            "active": active,
            "recent": recent,
            "counters": counters,
        }

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        item: dict[str, Any] = {
            "id": row["id"],
            "operation": row["operation"],
            "status": row["status"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "duration_ms": row["duration_ms"],
            "error": row["error"],
            "progress": row["progress"],
            "stage": row["stage"],
        }
        if row["context"]:
            try:
                context = json.loads(row["context"])
            except ValueError:
                context = None
            if isinstance(context, dict):
                for key, value in context.items():
                    if key not in item:
                        item[key] = value
        return item
