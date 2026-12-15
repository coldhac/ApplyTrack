"""Fault injection against real IMAP parsing, queue transactions and polling logic."""

import json

import pytest
from test_gmail import FakeIMAP, connector, message, settings

from applytrack import scheduler
from applytrack.gmail import GmailError, gmail_scope
from applytrack.scheduler import WatchBusy, watch, watch_status
from applytrack.schemas import Action
from applytrack.storage import Store, dumps


@pytest.fixture
def setup(tmp_path, monkeypatch):
    store = Store(tmp_path / "tracker.db")
    cfg = settings()
    fake = FakeIMAP({1: message(), 2: message(2, mid=1002)})
    monkeypatch.setattr(scheduler, "GmailConnector", lambda cfg: connector(fake, cfg))
    monkeypatch.setattr(scheduler, "ModelClient", lambda cfg: object())
    processed = []

    def process(db, key, _cfg, *, client):
        processed.append(db.get_email(key)["data"]["id"])
        db.status(key, "applied")
        return {"status": "applied"}

    monkeypatch.setattr(scheduler, "run_agent", process)
    return store, cfg, fake, processed


def test_crash_between_import_and_processing_resumes_without_refetch(setup):
    store, cfg, fake, processed = setup
    assert watch_status(store, cfg)["state"] == "idle"
    report = watch(store, cfg, once=True, sync_only=True)
    assert report["added"] == 2 and not processed
    fake.calls.clear()
    restarted = Store(store.path)
    assert watch_status(restarted, cfg)["last_sync_at"] == report["last_sync_at"]
    report = watch(restarted, cfg, once=True)
    assert report["added"] == 0 and report["processed"] == 2
    assert not any(c[0] == "fetch" for c in fake.calls)
    assert watch(restarted, cfg, once=True)["processed"] == 0
    assert sorted(processed) == ["1001", "1002"]


def test_polling_through_real_agent_commits_one_verified_event(tmp_path, monkeypatch):
    cfg = settings()
    fake = FakeIMAP()
    monkeypatch.setattr(scheduler, "GmailConnector", lambda cfg: connector(fake, cfg))

    class ScriptedClient:
        def next(self, messages, tools, timeout):
            mail = json.loads(messages[1]["content"])
            proof = {"message_id": mail["message_id"], "quote": mail["body"].strip()}
            action = Action(
                name="propose_update",
                arguments={
                    "company": "Aster",
                    "role": "Backend Engineer",
                    "requisition_id": "R-11",
                    "stage": "submitted",
                    "identity_evidence": [proof],
                    "status_evidence": proof,
                    "reason": "The employer acknowledged receipt of the application.",
                },
            )
            return action, {"role": "assistant"}, {}, None

    monkeypatch.setattr(scheduler, "ModelClient", lambda cfg: ScriptedClient())
    store = Store(tmp_path / "verified.db")
    assert watch(store, cfg, once=True)["processed"] == 1
    fake.validity = b"124"
    restarted = Store(store.path)
    assert watch(restarted, cfg, once=True)["processed"] == 0
    assert len(restarted.emails(["applied"])) == 1
    assert len(restarted.objects("applications")) == len(restarted.objects("events")) == 1
    assert restarted.objects("applications")[0]["stage"] == "submitted"


def test_imap_disconnect_retries_only_failed_uid(setup):
    store, cfg, fake, processed = setup
    fake.fail_uid = 2
    sleeps = []

    def reconnect(seconds):
        sleeps.append(seconds)
        fake.fail_uid = None

    report = watch(store, cfg, once=True, sleep=reconnect)
    assert report["sync_attempts"] == 2 and report["added"] == 2 and sleeps == [1]
    assert [call[1] for call in fake.calls if call[0] == "fetch"] == ["1", "2", "2"]
    assert sorted(processed) == ["1001", "1002"]


def test_outage_backoff_and_ctrl_c_clean_stop(setup):
    store, cfg, fake, processed = setup
    fake.fail_uid = 2
    sleeps, reports = [], []

    def wait(seconds):
        sleeps.append(seconds)
        if seconds > 2:
            if len(reports) == 1:
                assert watch_status(store, cfg)["state"] == "backoff"
                assert store.objects("cursors")[0]["last_uid"] == 1
            if len(reports) == 2:
                fake.fail_uid = None
            if len(reports) == 3:
                raise KeyboardInterrupt

    watch(store, cfg, interval=10, emit=reports.append, sleep=wait)
    assert sleeps == [1, 2, 20, 1, 2, 40, 10]
    assert [r["consecutive_failures"] for r in reports] == [1, 2, 0]
    assert [r["added"] for r in reports] == [1, 0, 1]
    assert reports[2]["processed"] == len(processed) == 2
    saved = watch_status(store, cfg)
    assert saved["state"] == "stopped" and saved["next_run_at"] is None
    assert cfg.gmail_address not in json.dumps(saved) and cfg.gmail_app_password not in json.dumps(saved)


def test_nontransient_login_has_no_immediate_retries(setup):
    store, cfg, fake, processed = setup
    fake.login = lambda *args: ("NO", [])
    report = watch(
        store, cfg, once=True, sleep=lambda _: pytest.fail("Hard failures must not retry immediately")
    )
    assert report["sync_attempts"] == 1 and report["error"] and not processed


def test_provider_failure_capped_across_restarts_then_manual_retry(setup, monkeypatch):
    store, cfg, fake, _processed = setup
    fake.messages = {1: message()}
    attempts = []

    def unavailable(db, key, _cfg, *, client):
        attempts.append(key)
        db.status(key, "retryable_error")
        return {"status": "retryable_error"}

    monkeypatch.setattr(scheduler, "run_agent", unavailable)
    for _ in range(4):
        watch(Store(store.path), cfg, once=True)
    assert len(attempts) == 3
    assert store.get_email(attempts[0])["status"] == "failed"
    store.status(attempts[0], "pending")
    watch(store, cfg, once=True)
    assert store.get_email(attempts[0])["status"] == "retryable_error"


def test_single_watcher_and_unexpected_stop_detection(setup):
    store, cfg, _, _ = setup

    def unexpected_stop(_):
        assert watch_status(store, cfg)["state"] == "waiting"
        with pytest.raises(WatchBusy):
            watch(store, cfg, once=True)
        raise RuntimeError("unexpected worker stop")

    with pytest.raises(RuntimeError, match="worker stop"):
        watch(store, cfg, sleep=unexpected_stop)
    assert watch_status(store, cfg)["state"] == "interrupted"
    assert watch(Store(store.path), cfg, once=True)["state"] == "stopped"


def test_queue_is_scoped_to_configured_folder_and_account(setup):
    store, cfg, fake, processed = setup
    fake.messages = {1: message()}
    watch(store, cfg, once=True, sync_only=True)
    cfg.gmail_folder = "Recruiting"
    fake.messages = {2: message(2, mid=1002)}
    assert watch_status(store, cfg)["state"] == "idle"
    watch(store, cfg, once=True)
    assert processed == ["1002"]
    cfg.gmail_address = "another@gmail.com"
    fake.messages = {}
    assert watch(store, cfg, once=True)["processed"] == 0
    assert len(store.emails(["pending"])) == 1


def test_limit_skips_active_lease_and_recovers_expired_work(setup):
    store, cfg, _, processed = setup
    watch(store, cfg, once=True, sync_only=True)
    with store.transaction() as c:
        c.execute(
            "UPDATE emails SET status='processing', lease_until='2999-01-01T00:00:00+00:00' WHERE key=?",
            (store.emails()[0]["key"],),
        )
    assert watch(store, cfg, once=True, limit=1)["processed"] == 1
    with store.transaction() as c:
        c.execute("UPDATE emails SET lease_until='2000-01-01T00:00:00+00:00' WHERE status='processing'")
    assert watch(store, cfg, once=True, limit=1)["processed"] == 1
    assert sorted(processed) == ["1001", "1002"]


def test_legacy_cursor_rebuilds_scope_preserving_terminal_state(setup):
    store, cfg, _, processed = setup
    watch(store, cfg, once=True, limit=1)
    scope, _, _ = gmail_scope(cfg)
    old_cursor = store.cursor(scope)
    del old_cursor["queue_version"]
    with store.transaction() as c:
        c.execute("UPDATE cursors SET data=? WHERE key=?", (dumps(old_cursor), scope))
        c.execute("DELETE FROM gmail_queue")
    report = watch(store, cfg, once=True)
    assert report["added"] == 0 and report["processed"] == 1
    assert sorted(processed) == ["1001", "1002"]


def test_invalid_options_and_credentials_cannot_start_polling(setup):
    store, cfg, fake, _ = setup
    with pytest.raises(ValueError):
        watch(store, cfg, once=True, interval=0)
    with pytest.raises(ValueError):
        watch(store, cfg, once=True, limit=-1)
    cfg.gmail_address = ""
    with pytest.raises(GmailError):
        watch(store, cfg, once=True)
    assert not fake.calls
