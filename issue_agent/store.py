from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
from datetime import datetime, timezone

from .core import AgentError, canonical


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Store:
    def __init__(self, path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS tasks(
                    id TEXT PRIMARY KEY, updated TEXT NOT NULL, data BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS spans(
                    seq INTEGER PRIMARY KEY, trace_id TEXT NOT NULL REFERENCES tasks(id),
                    at TEXT NOT NULL, step TEXT NOT NULL, duration_ms INTEGER NOT NULL,
                    status TEXT NOT NULL, data BLOB NOT NULL
                );
                CREATE INDEX IF NOT EXISTS spans_trace ON spans(trace_id, seq);
            """)

    @contextlib.contextmanager
    def connection(self):
        with contextlib.closing(sqlite3.connect(self.path, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db

    @contextlib.contextmanager
    def lock(self, task_id):
        if not re.fullmatch(r"[0-9a-f]{32}", task_id):
            raise AgentError("invalid task ID")
        directory = self.path.with_name(self.path.name + ".locks")
        directory.mkdir(exist_ok=True)
        with (directory / task_id).open("a+b") as lock:
            lock.seek(0)
            if os.name == "nt":
                import msvcrt
                acquire = lambda: msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                release = lambda: msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                acquire = lambda: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                release = lambda: fcntl.flock(lock, fcntl.LOCK_UN)
            try:
                acquire()
            except OSError as exc:
                raise AgentError("task is already running in another process") from exc
            try:
                yield
            finally:
                lock.seek(0)
                release()

    def save(self, task, step, data, duration_ms=0):
        at = now()
        with self.connection() as db:
            db.execute("""
                INSERT INTO tasks(id, updated, data) VALUES(?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET updated=excluded.updated, data=excluded.data
            """, (task["id"], at, canonical(task)))
            db.execute("""
                INSERT INTO spans(trace_id, at, step, duration_ms, status, data) VALUES(?, ?, ?, ?, ?, ?)
            """, (task["id"], at, step, duration_ms, task["status"], canonical(data)))

    def get(self, task_id):
        with self.connection() as db:
            row = db.execute("SELECT data FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise AgentError("task not found")
        return json.loads(row["data"])

    def list(self):
        with self.connection() as db:
            rows = db.execute("SELECT data FROM tasks ORDER BY updated DESC LIMIT 100").fetchall()
        return [json.loads(row["data"]) for row in rows]

    def trace(self, task_id):
        self.get(task_id)
        with self.connection() as db:
            rows = db.execute(
                "SELECT seq, trace_id, at, step, duration_ms, status, data FROM spans WHERE trace_id=? ORDER BY seq",
                (task_id,),
            ).fetchall()
        return [{**dict(row), "data": json.loads(row["data"])} for row in rows]
