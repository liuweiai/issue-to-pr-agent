from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import time
import uuid
from datetime import datetime, timezone

from .core import AgentError, PolicyError, canonical, digest

ACTIVE = {"intake", "submitted", "located", "patched"}
CANCELLABLE = ACTIVE | {"awaiting_input", "pending_approval"}
MAX_INTAKE_JOBS = 100


class QueueFull(AgentError):
    """Reject new work before creating a task or consuming a delivery ID."""


class TaskBusy(AgentError):
    """A running process owns the task lock."""


def issue_key(profile, number):
    return f"issue:{profile.github.casefold()}:{profile.base}:{number}"


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Store:
    def __init__(self, path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS tasks(
                    id TEXT PRIMARY KEY, updated TEXT NOT NULL, data BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS spans(
                    seq INTEGER PRIMARY KEY, trace_id TEXT NOT NULL REFERENCES tasks(id),
                    at TEXT NOT NULL, step TEXT NOT NULL, duration_ms INTEGER NOT NULL,
                    status TEXT NOT NULL, data BLOB NOT NULL
                );
                CREATE INDEX IF NOT EXISTS spans_trace ON spans(trace_id, seq);
                CREATE TABLE IF NOT EXISTS deliveries(
                    id TEXT PRIMARY KEY, task_id TEXT REFERENCES tasks(id)
                );
                CREATE TABLE IF NOT EXISTS jobs(
                    task_id TEXT PRIMARY KEY REFERENCES tasks(id), due REAL NOT NULL,
                    lease TEXT, expires REAL, deadline REAL, failures INTEGER NOT NULL DEFAULT 0,
                    error TEXT
                );
                CREATE TABLE IF NOT EXISTS cancellations(
                    task_id TEXT PRIMARY KEY REFERENCES tasks(id), actor TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS repairs(
                    scope TEXT NOT NULL, pr INTEGER NOT NULL, words BLOB NOT NULL, paths BLOB NOT NULL,
                    PRIMARY KEY(scope,pr)
                );
                CREATE TABLE IF NOT EXISTS watching(
                    task_id TEXT PRIMARY KEY REFERENCES tasks(id), checked REAL DEFAULT 0
                );
            """)
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='admissions'").fetchone():
                self._migrate_admissions(db)

    @staticmethod
    def _migrate_admissions(db):
        """Index pre-queue tasks without replaying them or modifying any approval."""
        db.execute("CREATE TABLE admissions(key TEXT PRIMARY KEY, task_id TEXT REFERENCES tasks(id))")
        for row in db.execute("SELECT data FROM tasks ORDER BY rowid DESC"):
            task = json.loads(row["data"])
            if task.get("target") != "github":
                continue
            tid = task["id"]
            profile = task["profile"]
            number = task["issue"].get("number")
            if not number and task.get("issue_url"):
                number = task["issue_url"].rstrip("/").split("/")[-1]
            if not str(number).isdecimal():
                continue
            key = (f"revision:{task['revision']['parent']}" if task.get("revision") else
                   f"issue:{profile['github'].casefold()}:{profile['base']}:{number}")
            db.execute("INSERT OR IGNORE INTO admissions VALUES(?,?)", (key, tid))
            if (task["status"] == "pr_created" and task.get("publication", {}).get("head_sha")
                    and not task.get("followup") and task.get("merge_outcome", {}).get("status") != "merged"
                    and task.get("ci", {}).get("state") not in {"closed", "merged"}):
                db.execute("INSERT OR IGNORE INTO watching(task_id) VALUES(?)", (tid,))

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
                raise TaskBusy("task is already running in another process") from exc
            try:
                yield
            finally:
                lock.seek(0)
                release()

    @staticmethod
    def _write(db, task, step, data, duration_ms=0, *, enqueue=False):
        at = now()
        db.execute("""
            INSERT INTO tasks(id, updated, data) VALUES(?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET updated=excluded.updated, data=excluded.data
        """, (task["id"], at, canonical(task)))
        db.execute("""
            INSERT INTO spans(trace_id, at, step, duration_ms, status, data) VALUES(?, ?, ?, ?, ?, ?)
        """, (task["id"], at, step, duration_ms, task["status"], canonical(data)))
        if enqueue:
            db.execute("INSERT OR REPLACE INTO jobs(task_id,due) VALUES(?,?)", (task["id"], time.time()))
        if task.get("target") == "github" and step == "publish":
            db.execute("INSERT OR IGNORE INTO watching(task_id) VALUES(?)", (task["id"],))
            if task.get("revision"):
                db.execute("DELETE FROM watching WHERE task_id=?", (task["revision"]["parent"],))
        if step == "ci" and data.get("state") in {"closed", "merged"} and task.get("followup"):
            row = db.execute("SELECT data FROM tasks WHERE id=?", (task["followup"],)).fetchone()
            child = json.loads(row["data"]) if row else None
            if child and child["status"] in CANCELLABLE:
                Store._request_cancel(db, child, "github:pr-" + data["state"])
        if ((step == "ci" and data.get("state") == "closed")
                or (step == "merge_observed" and data.get("status") in {"merged", "merge_parent_ambiguous"})):
            db.execute("DELETE FROM watching WHERE task_id=?", (task["id"],))
        if task["status"] in {"rejected", "cancelled", "needs_human", "reviewed", "pr_created",
                              "pending_approval", "awaiting_input"}:
            if task["status"] not in CANCELLABLE or not db.execute(
                    "SELECT 1 FROM cancellations WHERE task_id=?", (task["id"],)).fetchone():
                db.execute("DELETE FROM jobs WHERE task_id=?", (task["id"],))

    def save(self, task, step, data, duration_ms=0, *, enqueue=False):
        with self.connection() as db:
            if step in {"review", "answer"}:
                # Linearize the decision with cancellation, including across processes.
                db.execute("BEGIN IMMEDIATE")
                if db.execute("SELECT 1 FROM cancellations WHERE task_id=?", (task["id"],)).fetchone():
                    raise PolicyError("task cancellation was recorded before this decision")
            self._write(db, task, step, data, duration_ms, enqueue=enqueue)

    def _link_revision(self, db, task):
        """Keep following the published head until a new one is confirmed."""
        revision = task["revision"]
        row = db.execute("SELECT data FROM tasks WHERE id=?", (revision["parent"],)).fetchone()
        parent = json.loads(row["data"]) if row else None
        if (not parent or parent["status"] != "pr_created" or parent.get("revision") or parent.get("followup")
                or parent.get("ci") != revision["feedback"] or parent["review_digest"] != revision["digest"]
                or parent["issue"] != task["issue"] or parent["profile"] != task["profile"]
                or parent["base_sha"] != task["base_sha"]):
            raise PolicyError("revision parent or feedback changed")
        parent["followup"] = task["id"]
        self._write(db, parent, "revision", {"task_id": task["id"]})

    def admit(self, task, event, *, key=None, delivery=None, enqueue=False):
        """Insert the task, event binding and queue item together, or return the existing task."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if delivery:
                seen = db.execute("SELECT data FROM deliveries d LEFT JOIN tasks t ON d.task_id=t.id WHERE d.id=?",
                                  (delivery,)).fetchone()
                if seen:
                    if seen["data"] is None:
                        raise PolicyError("delivery already used by a close event")
                    return json.loads(seen["data"])
            existing = key and db.execute(
                "SELECT data FROM admissions a JOIN tasks t ON a.task_id=t.id WHERE a.key=?", (key,)
            ).fetchone()
            old = json.loads(existing["data"]) if existing else None
            if old:
                latest = old
                if old.get("followup"):
                    row = db.execute("SELECT data FROM tasks WHERE id=?", (old["followup"],)).fetchone()
                    if row is not None:
                        latest = json.loads(row["data"])
                # Closing the shared draft on either trace releases the Issue for a new submission.
                # Rejecting just the revision leaves the original PR open.
                ended = (old["status"] in {"cancelled", "rejected", "needs_human"} or any(
                    t.get("ci", {}).get("state") in {"closed", "merged"}
                    or t.get("merge_outcome", {}).get("status") == "merged" for t in (old, latest)))
                if key.startswith("revision:") or not ended:
                    if task.get("revision") and task["revision"]["feedback"] != old["revision"]["feedback"]:
                        raise PolicyError("the original follow-up is bound to different feedback")
                    if (task.get("reproduction", {}).get("spec") is not None and
                            old.get("reproduction", {}).get("spec") != task["reproduction"]["spec"]):
                        raise PolicyError("已有任务的复现样例不同，请先处理当前任务。")
                    task = old
                    if enqueue and old["status"] in ACTIVE:
                        db.execute("INSERT OR IGNORE INTO jobs(task_id,due) VALUES(?,?)", (old["id"], time.time()))
            if task is not old:
                if enqueue and db.execute("SELECT count(*) FROM jobs").fetchone()[0] >= MAX_INTAKE_JOBS:
                    raise QueueFull("task queue full · 请先处理队列中的任务，再重新提交。")
                self._write(db, task, "issue", event, enqueue=enqueue)
                if task.get("revision"):
                    self._link_revision(db, task)
                if key:
                    db.execute("INSERT OR REPLACE INTO admissions VALUES(?,?)", (key, task["id"]))
            if delivery:
                db.execute("INSERT INTO deliveries VALUES(?,?)", (delivery, task["id"]))
            return task

    def enqueue(self, task_id):
        with self.connection() as db:
            db.execute("""INSERT INTO jobs(task_id,due) VALUES(?,?) ON CONFLICT(task_id) DO UPDATE
                          SET due=excluded.due,error=NULL,failures=0 WHERE error IS NOT NULL""",
                       (task_id, time.time()))

    def job(self, task_id):
        with self.connection() as db:
            row = db.execute("SELECT * FROM jobs WHERE task_id=?", (task_id,)).fetchone()
            return dict(row) if row else None

    def paused(self):
        with self.connection() as db:
            return {row[0] for row in db.execute("SELECT task_id FROM jobs WHERE error IS NOT NULL")}

    def watch_batch(self, after=120):
        with self.connection() as db:
            at = time.time()
            rows = db.execute("""UPDATE watching SET checked=? WHERE task_id IN
                (SELECT task_id FROM watching WHERE checked<=? ORDER BY checked LIMIT 10) RETURNING task_id""",
                              (at, at-after)).fetchall()
            return [row[0] for row in rows]

    @staticmethod
    def _terms(title):
        return set(re.findall(r"[a-z][a-z_0-9]{3,}|[\u4e00-\u9fff]{2,}", title.casefold())) - {
            "with", "this", "when", "that", "from", "should", "does", "have", "return", "returns"}

    def remember(self, profile, task):
        words = sorted(self._terms(task["issue"]["title"]))
        with self.connection() as db:
            db.execute("INSERT OR REPLACE INTO repairs VALUES(?,?,?,?)",
                       (digest(profile.binding()), task["publication"]["number"], canonical(words),
                        canonical(sorted(task["candidate"]["changes"]))))

    def recall(self, profile, query):
        words = self._terms(query)
        with self.connection() as db:
            rows = db.execute("SELECT * FROM repairs WHERE scope=? ORDER BY rowid DESC LIMIT 200",
                              (digest(profile.binding()),)).fetchall()
        ranked = [(len(words.intersection(json.loads(row["words"]))), row) for row in rows]
        return [{"pr": row["pr"], "paths": json.loads(row["paths"])}
                for score, row in sorted(ranked, key=lambda x: -x[0]) if score][:2]

    def claim(self, limit, timeout, at):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT count(*) FROM jobs WHERE expires>?", (at,)).fetchone()[0] >= limit:
                return None
            row = db.execute("""SELECT * FROM jobs WHERE due<=? AND error IS NULL AND
                                (expires IS NULL OR expires<=?) ORDER BY due,rowid LIMIT 1""", (at, at)).fetchone()
            if row is None:
                return None
            lease = uuid.uuid4().hex
            return dict(db.execute("""UPDATE jobs SET lease=?,expires=?,deadline=coalesce(deadline,?)
                                      WHERE task_id=? RETURNING *""",
                                   (lease, at+60, at+timeout, row["task_id"])).fetchone())

    def renew(self, job):
        with self.connection() as db:
            db.execute("UPDATE jobs SET expires=? WHERE task_id=? AND lease=?",
                       (time.time()+60, job["task_id"], job["lease"]))

    def finish(self, job, *, retry_at=None, error=None):
        binding = (job["task_id"], job["lease"])
        with self.connection() as db:
            if retry_at is None and not error:
                db.execute("DELETE FROM jobs WHERE task_id=? AND lease=?", binding)
            else:
                if retry_at is not None:
                    retry_at = min(job["deadline"], retry_at)
                db.execute("""UPDATE jobs SET due=?,lease=NULL,expires=NULL,failures=failures+1,error=?
                              WHERE task_id=? AND lease=?""", (retry_at or time.time(), error, *binding))

    @staticmethod
    def _request_cancel(db, task, actor):
        if task["status"] not in CANCELLABLE or not actor:
            raise PolicyError("只能取消尚未批准的在途任务。")
        tid = task["id"]
        db.execute("INSERT OR IGNORE INTO cancellations VALUES(?,?)", (tid, actor))
        # If the worker/process holding the lock dies, its successor must still consume the request.
        db.execute("""INSERT INTO jobs(task_id,due) VALUES(?,?) ON CONFLICT(task_id) DO UPDATE
                   SET due=excluded.due,error=NULL""", (tid, time.time()))

    def request_cancel(self, task_id, actor):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT data FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not row:
                raise AgentError("task not found")
            self._request_cancel(db, json.loads(row["data"]), actor)

    def close_issue(self, profile, number, actor, delivery):
        """Bind a signed close event to the current generation exactly once."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM deliveries WHERE id=?", (delivery,)).fetchone():
                return []
            def lookup(key):
                row = db.execute("SELECT data FROM admissions a JOIN tasks t ON t.id=a.task_id WHERE a.key=?",
                                 (key,)).fetchone()
                return json.loads(row[0]) if row else None

            parent = lookup(issue_key(profile, number))
            db.execute("INSERT INTO deliveries VALUES(?,?)", (delivery, parent and parent["id"]))
            if not parent:
                return []
            cancelled = []
            for task in (parent, lookup("revision:" + parent["id"])):
                if task and task["status"] in CANCELLABLE and task["profile"] == profile.binding():
                    self._request_cancel(db, task, actor)
                    cancelled.append(task["id"])
            return cancelled

    def cancellation(self, task_id):
        with self.connection() as db:
            row = db.execute("SELECT actor FROM cancellations WHERE task_id=?", (task_id,)).fetchone()
            return row[0] if row else None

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
