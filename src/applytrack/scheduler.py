"""Foreground Gmail polling with a durable, folder-scoped queue."""

import json
import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .agent import ModelClient, run_agent
from .gmail import GmailConnector, GmailError, GmailTransientError, gmail_scope, init_gmail_queue
from .storage import dumps, now

MAX_ATTEMPTS = 3


def _empty():
    return dict(
        state="idle",
        last_sync_at=None,
        last_cycle_at=None,
        next_run_at=None,
        added=0,
        processed=0,
        failed=0,
        error="",
        consecutive_failures=0,
        sync_attempts=0,
        more_mail=False,
        sync_only=False,
    )


class WatchBusy(RuntimeError):
    pass


@contextmanager
def _watch_lock(path):
    # A separate SQLite file holds the OS lock. A killed watcher releases it
    # immediately, without locking the main application database between polls.
    with closing(sqlite3.connect(path, timeout=0)) as guard:
        try:
            guard.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            raise WatchBusy("A watcher is already running for this Gmail folder.") from None
        yield


def _lock_path(store, scope):
    return Path(f"{store.path}.{scope[:16]}.watch.db")


def watch_status(store, cfg):
    """Return sanitized status for this account, folder and sync start only."""
    if cfg.mail_provider != "gmail" or not cfg.gmail_address:
        return _empty()
    try:
        scope, _, _ = gmail_scope(cfg)
    except GmailError as exc:
        return {**_empty(), "error": str(exc)}
    with store.connect() as c:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gmail_watch'").fetchone():
            return _empty()
        row = c.execute("SELECT data FROM gmail_watch WHERE scope=?", (scope,)).fetchone()
    status = json.loads(row[0]) if row else _empty()
    if status["state"] in {"running", "waiting", "backoff"}:
        try:
            with _watch_lock(_lock_path(store, scope)):
                status.update(state="interrupted", next_run_at=None)
        except WatchBusy:
            pass
    return status


def _save(store, scope, status):
    with store.transaction() as c:
        c.execute(
            "INSERT INTO gmail_watch VALUES(?,?) ON CONFLICT(scope) DO UPDATE SET data=excluded.data",
            (scope, dumps(status)),
        )


def _ingested(store, scope):
    with store.connect() as c:
        return c.execute(
            "SELECT COALESCE(SUM(newly_stored),0) FROM gmail_queue WHERE scope=?", (scope,)
        ).fetchone()[0]


def _process(store, cfg, scope, mailbox, model, status, limit):
    # Filter before LIMIT so an active lease, unrelated inbox or a terminal row
    # cannot starve eligible work. The agent atomically rechecks the email lease.
    with store.connect() as c:
        queue = c.execute(
            """SELECT e.key, e.status, q.attempts FROM gmail_queue q
               JOIN emails e ON q.email_key=e.key
               WHERE q.scope=? AND e.mailbox=?
                 AND e.status IN ('pending','retryable_error','processing')
                 AND (e.lease_until IS NULL OR e.lease_until <= ?)
               ORDER BY e.received_at,e.key LIMIT ?""",
            (scope, mailbox, now(), limit),
        ).fetchall()
    for row in queue:
        outcome = run_agent(store, row["key"], cfg, client=model)
        if outcome.get("skipped"):
            continue
        status["processed"] += 1
        if outcome["status"] == "retryable_error":
            attempts = (0 if row["status"] == "pending" else row["attempts"]) + 1
            with store.transaction() as c:
                c.execute(
                    "UPDATE gmail_queue SET attempts=? WHERE scope=? AND email_key=?",
                    (attempts, scope, row["key"]),
                )
                if attempts >= MAX_ATTEMPTS:
                    c.execute(
                        """UPDATE emails SET status='failed', error=? WHERE key=? AND status='retryable_error'""",
                        (
                            "Model retry limit reached. Check the provider and queue a manual retry.",
                            row["key"],
                        ),
                    )
            status["failed"] += 1
            status["error"] = (
                "Model retry limit reached. See Email inbox for manual retry."
                if attempts >= MAX_ATTEMPTS
                else "Model unavailable. The message is queued for a later poll."
            )
            # Avoid sending an entire batch to a provider reporting an outage.
            break
        if outcome["status"] == "failed":
            status["failed"] += 1
            status["error"] = "Agent execution failed. Inspect the local run trace."


def watch(store, cfg, *, interval=300, limit=20, once=False, sync_only=False, emit=None, sleep=time.sleep):
    """Poll immediately and then at a fixed delay, with bounded transient retries."""
    if cfg.mail_provider != "gmail":
        raise ValueError("Scheduled sync requires MAIL_PROVIDER=gmail.")
    if not 5 <= interval <= 86400 or not 1 <= limit <= 500:
        raise ValueError("Use an interval of 5 to 86400 seconds and a processing limit of 1 to 500.")
    scope, mailbox, _ = gmail_scope(cfg)
    connector = GmailConnector(cfg)
    model = None if sync_only else ModelClient(cfg)
    init_gmail_queue(store)
    with store.transaction() as c:
        c.execute("CREATE TABLE IF NOT EXISTS gmail_watch(scope TEXT PRIMARY KEY, data TEXT NOT NULL)")
    with _watch_lock(_lock_path(store, scope)):
        status = watch_status(store, cfg)
        try:
            while True:
                status.update(
                    state="running",
                    last_cycle_at=now(),
                    next_run_at=None,
                    error="",
                    added=0,
                    processed=0,
                    failed=0,
                    sync_only=sync_only,
                    more_mail=False,
                    sync_attempts=0,
                    interval_seconds=interval,
                )
                _save(store, scope, status)
                before = _ingested(store, scope)
                try:
                    for attempt in range(MAX_ATTEMPTS):
                        status["sync_attempts"] = attempt + 1
                        try:
                            report = connector.sync(store)
                            status.update(last_sync_at=now(), more_mail=not report["complete"])
                            break
                        except GmailTransientError:
                            if attempt + 1 == MAX_ATTEMPTS:
                                raise
                            sleep(2**attempt)
                except GmailError as exc:
                    status["error"] = str(exc)
                status["added"] = _ingested(store, scope) - before
                if not status["error"] and not sync_only:
                    _process(store, cfg, scope, mailbox, model, status, limit)
                failures = status["consecutive_failures"] + 1 if status["error"] else 0
                status["consecutive_failures"] = failures
                delay = min(max(interval, 900), interval * 2 ** min(failures, 8))
                if once:
                    status.update(state="stopped", next_run_at=None)
                else:
                    status.update(
                        state="backoff" if failures else "waiting",
                        next_run_at=(datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat(),
                    )
                _save(store, scope, status)
                if emit is not None:
                    emit(status.copy())
                if once:
                    return status
                sleep(delay)
        except KeyboardInterrupt:
            status.update(state="stopped", next_run_at=None)
            _save(store, scope, status)
            return status
