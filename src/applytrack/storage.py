"""SQLite is the source of truth; each business mutation is atomic and auditable."""

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .schemas import Email


def now():
    return datetime.now(timezone.utc).isoformat()


def uid(prefix):
    return f"{prefix}_{uuid4().hex[:16]}"


def dumps(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def digest(value):
    return hashlib.sha256(dumps(value).encode()).hexdigest()


class ClosingConnection(sqlite3.Connection):
    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


class Store:
    def __init__(self, path):
        self.path = str(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as c:
            c.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS emails(
                key TEXT PRIMARY KEY, mailbox TEXT NOT NULL, thread_id TEXT NOT NULL,
                received_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                data TEXT NOT NULL, error TEXT NOT NULL DEFAULT '', lease_until TEXT);
            CREATE INDEX IF NOT EXISTS emails_thread ON emails(mailbox,thread_id);
            CREATE TABLE IF NOT EXISTS applications(id TEXT PRIMARY KEY, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS meetings(id TEXT PRIMARY KEY, application_id TEXT NOT NULL, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY, email_key TEXT, application_id TEXT NOT NULL,
                idempotency_key TEXT UNIQUE NOT NULL, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS reviews(id TEXT PRIMARY KEY, email_key TEXT UNIQUE NOT NULL,
                status TEXT NOT NULL DEFAULT 'open', data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, email_key TEXT NOT NULL, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS tool_calls(seq INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS cursors(key TEXT PRIMARY KEY, data TEXT NOT NULL);
            """)

    def connect(self):
        c = sqlite3.connect(self.path, timeout=15, factory=ClosingConnection)
        c.row_factory = sqlite3.Row
        return c

    @contextmanager
    def transaction(self):
        c = self.connect()
        try:
            c.execute("BEGIN IMMEDIATE")
            yield c
            c.commit()
        except Exception:
            c.rollback()
            raise
        finally:
            c.close()

    @staticmethod
    def insert_email(c, email: Email):
        data = email.model_dump()
        # Body/subject changes are new content versions; read flags and folder moves aren't.
        key = digest([email.provider, email.mailbox, email.id, email.subject, email.body])
        count = c.execute(
            "INSERT OR IGNORE INTO emails(key,mailbox,thread_id,received_at,data) VALUES(?,?,?,?,?)",
            (key, email.mailbox, email.thread_id, email.received_at, dumps(data)),
        ).rowcount
        return key, bool(count)

    def ingest(self, email):
        with self.transaction() as c:
            return self.insert_email(c, email)

    def get_email(self, key):
        with self.connect() as c:
            row = c.execute("SELECT * FROM emails WHERE key=?", (key,)).fetchone()
        if not row:
            raise KeyError(key)
        return {**dict(row), "data": json.loads(row["data"])}

    def emails(self, statuses=None, mailbox=None):
        with self.connect() as c:
            rows = c.execute("SELECT key FROM emails ORDER BY received_at,key").fetchall()
        items = [self.get_email(r["key"]) for r in rows]
        return [
            r
            for r in items
            if (not statuses or r["status"] in statuses) and (not mailbox or r["mailbox"] == mailbox)
        ]

    def thread(self, key):
        current = self.get_email(key)
        return [
            r
            for r in self.emails(mailbox=current["mailbox"])
            if r["thread_id"] == current["thread_id"]
            and datetime.fromisoformat(r["received_at"]) <= datetime.fromisoformat(current["received_at"])
        ]

    def status(self, key, status, error=""):
        with self.transaction() as c:
            c.execute("UPDATE emails SET status=?,error=?,lease_until=NULL WHERE key=?", (status, error, key))
            if status == "ignored":
                # A reviewed email may be reprocessed under improved rules. Keep its
                # history, but do not leave an open task after a terminal disposition.
                for row in c.execute(
                    "SELECT id,data FROM reviews WHERE email_key=? AND status='open'", (key,)
                ).fetchall():
                    review = {
                        **json.loads(row["data"]),
                        "status": "resolved",
                        "resolved_at": now(),
                        "resolution": "ignored",
                        "resolution_reason": error,
                    }
                    c.execute(
                        "UPDATE reviews SET status='resolved',data=? WHERE id=?", (dumps(review), row["id"])
                    )

    def objects(self, table):
        if table not in {"applications", "meetings", "events", "reviews", "runs", "cursors"}:
            raise ValueError("Unknown table")
        with self.connect() as c:
            return [json.loads(r[0]) for r in c.execute(f"SELECT data FROM {table}").fetchall()]

    def application(self, app_id, c=None):
        if c is None:
            with self.connect() as conn:
                return self.application(app_id, conn)
        row = c.execute("SELECT data FROM applications WHERE id=?", (app_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def review(self, key, reason, missing_fields=None, candidate_ids=None, proposal=None):
        with self.transaction() as c:
            old = c.execute("SELECT id FROM reviews WHERE email_key=?", (key,)).fetchone()
            review_id = old[0] if old else uid("review")
            data = {
                "id": review_id,
                "email_key": key,
                "reason": reason,
                "missing_fields": missing_fields or [],
                "candidate_ids": candidate_ids or [],
                "proposal": proposal,
                "status": "open",
                "created_at": now(),
            }
            c.execute(
                "INSERT INTO reviews(id,email_key,data) VALUES(?,?,?) "
                "ON CONFLICT(email_key) DO UPDATE SET data=excluded.data,status='open'",
                (review_id, key, dumps(data)),
            )
            c.execute(
                "UPDATE emails SET status='needs_review',error=?,lease_until=NULL WHERE key=?", (reason, key)
            )
        return data

    def new_run(self, key, mode, model, config=None):
        run = {
            "id": uid("run"),
            "email_key": key,
            "mode": mode,
            "model": model,
            "started_at": now(),
            "status": "running",
            "config": config or {},
            "usage": {},
        }
        self.save_run(run)
        return run

    def save_run(self, run):
        with self.transaction() as c:
            c.execute(
                "INSERT INTO runs VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                (run["id"], run["email_key"], dumps(run)),
            )

    def trace(self, run_id, action, observation, elapsed=0):
        with self.transaction() as c:
            c.execute(
                "INSERT INTO tool_calls(run_id,data) VALUES(?,?)",
                (
                    run_id,
                    dumps(
                        {
                            "at": now(),
                            "action": action,
                            "observation": observation,
                            "elapsed_seconds": elapsed,
                        }
                    ),
                ),
            )

    def traces(self, run_id):
        with self.connect() as c:
            return [
                json.loads(r[0])
                for r in c.execute(
                    "SELECT data FROM tool_calls WHERE run_id=? ORDER BY seq", (run_id,)
                ).fetchall()
            ]

    def cursor(self, key):
        with self.connect() as c:
            r = c.execute("SELECT data FROM cursors WHERE key=?", (key,)).fetchone()
        return json.loads(r[0]) if r else None
