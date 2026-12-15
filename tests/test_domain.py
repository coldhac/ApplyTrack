import json
from io import BytesIO

import pytest
from conftest import mail, proposal
from openpyxl import load_workbook

from applytrack.export import workbook_bytes
from applytrack.fixtures import walkthrough
from applytrack.schemas import DomainError
from applytrack.service import Service
from applytrack.storage import dumps
from applytrack.time_rules import normalize


@pytest.mark.parametrize(
    "phrase,utc",
    [
        ("December 15, 2026 at 2 PM EST", "2026-12-15T19:00:00+00:00"),
        ("December 15, 2026 at 10 AM PST", "2026-12-15T18:00:00+00:00"),
        ("2026-12-15 at 14:00 UTC", "2026-12-15T14:00:00+00:00"),
        ("tomorrow at 2 PM EST", "2026-12-09T19:00:00+00:00"),
        ("July 15, 2026 at 2 PM America/New_York", "2026-07-15T18:00:00+00:00"),
    ],
)
def test_time(phrase, utc):
    assert normalize(phrase, "2026-12-08T14:00:00+00:00")["utc"] == utc


@pytest.mark.parametrize(
    "phrase",
    [
        "Tuesday afternoon",
        "December 15, 2026 at 2 PM",
        "December 15 at 2 PM EST",
        "December 15, 2026 at 2 PM CST",
        "next Friday at 2 PM EST",
        "November 1, 2026 at 1:30 AM America/New_York",
        "March 8, 2026 at 2:30 AM America/New_York",
        "December 15, 2026 at 2 PM or 3 PM EST",
        "December 15, 2026 or December 16, 2026 at 2 PM EST",
    ],
)
def test_ambiguous_time_refused(phrase):
    with pytest.raises(DomainError):
        normalize(phrase, "2026-12-08T14:00:00+00:00")


def test_idempotency_and_readback(store):
    body = "Aster received your application for Backend Engineer, R-11."
    key, runner = mail(store, body)
    p = proposal(key, body)
    first = runner.execute("propose_update", p)
    second = runner.execute("propose_update", p)
    assert first["data"]["verified"]
    assert second["code"] == "already_applied"
    assert len(store.objects("events")) == len(store.objects("applications")) == 1
    assert store.get_email(key)["status"] == "applied"


@pytest.mark.parametrize(
    "change,code",
    [
        ({"stage": "accepted"}, "invalid_arguments"),
        ({"company": "Invented"}, "identity_not_supported"),
        ({"requisition_id": "WRONG"}, "identity_not_supported"),
        ({"stage": "offered"}, "unsupported_stage"),
    ],
)
def test_invalid_proposals_do_not_mutate(store, change, code):
    body = "Aster received your application for Backend Engineer, R-11."
    key, runner = mail(store, body)
    out = runner.execute("propose_update", proposal(key, body, **change))
    assert out["code"] == code
    assert not store.objects("events")
    assert not store.objects("applications")


def test_unobserved_and_fabricated_evidence(store):
    body = "Aster received your application for Backend Engineer, R-11."
    key, runner = mail(store, body)
    p = proposal(key, body)
    p["status_evidence"]["quote"] = "This text is invented"
    assert runner.execute("propose_update", p)["code"] == "invalid_evidence"
    p["status_evidence"] = {"message_id": "unknown", "quote": body}
    assert runner.execute("propose_update", p)["code"] == "unobserved_evidence"


def test_version_and_regression(store, initial):
    body = "Aster Backend Engineer R-11: We'd like to invite you to an interview."
    key, runner = mail(store, body, identifier="2", day=2)
    p = proposal(key, body, application_id=initial["id"], expected_version=0, stage="interview")
    assert runner.execute("propose_update", p)["code"] == "stale_version"
    p["expected_version"] = 1
    assert runner.execute("propose_update", p)["ok"]
    old = "Aster received your application for Backend Engineer, R-11."
    key2, runner2 = mail(store, old, identifier="3", day=3)
    assert (
        runner2.execute(
            "propose_update", proposal(key2, old, application_id=initial["id"], expected_version=2)
        )["code"]
        == "transition_conflict"
    )


def test_old_message_cannot_overwrite(store, initial):
    app = {**initial, "effective_at": "2026-12-10T12:00:00+00:00"}
    with store.transaction() as c:
        c.execute("UPDATE applications SET data=? WHERE id=?", (dumps(app), app["id"]))
    body = "Aster Backend Engineer R-11: We regret that you were not selected."
    key, runner = mail(store, body, identifier="2", day=2)
    assert (
        runner.execute(
            "propose_update",
            proposal(key, body, application_id=app["id"], expected_version=1, stage="declined"),
        )["code"]
        == "stale_event"
    )
    assert store.application(app["id"])["stage"] == "submitted"


def test_duplicate_creation_and_wrong_mailbox(store, initial):
    body = "Aster received your application for Backend Engineer, R-11."
    key, runner = mail(store, body, identifier="2", day=2)
    assert runner.execute("propose_update", proposal(key, body))["code"] == "possible_duplicate"
    key, runner = mail(store, body, identifier="3", day=3, mailbox="other")
    assert (
        runner.execute(
            "propose_update", proposal(key, body, application_id=initial["id"], expected_version=1)
        )["code"]
        == "wrong_mailbox"
    )


def test_thread_scope_does_not_expose_future_or_other_mailbox(store):
    old, _ = mail(store, "Prior message", day=1)
    current, runner = mail(store, "Current message", identifier="2", day=2)
    mail(store, "Future secret", identifier="3", day=3)
    mail(store, "Other mailbox", identifier="4", day=1, mailbox="other")
    keys = [r["message_id"] for r in runner.execute("read_thread", {})["data"]]
    assert keys == [old, current]


def test_same_role_different_requisitions_preserved(store, initial):
    body = "Aster received your application for Backend Engineer, R-12."
    key, runner = mail(store, body, identifier="second", thread="other")
    result = runner.execute("propose_update", proposal(key, body, requisition_id="R-12"))
    assert result["ok"], result
    assert {app["requisition_id"] for app in store.objects("applications")} == {"R-11", "R-12"}
    text = "Aster Backend Engineer R-12: We regret that you were not selected."
    key, runner = mail(store, text, identifier="third", thread="other", day=2)
    wrong = proposal(key, text, application_id=initial["id"], expected_version=1, stage="declined")
    assert runner.execute("propose_update", wrong)["code"] == "current_identity_conflict"
    assert store.application(initial["id"]) == initial
    assert len(store.objects("events")) == 2


def test_scheduled_interview_cannot_silently_lose_time(store, initial):
    body = "Aster Backend Engineer R-11: your interview is confirmed for December 15, 2026 at 2 PM EST."
    key, runner = mail(store, body, identifier="2", day=2)
    p = proposal(key, body, application_id=initial["id"], expected_version=1, stage="interview")
    assert runner.execute("propose_update", p)["code"] == "meeting_required"
    assert store.application(initial["id"]) == initial
    assert not store.objects("meetings")


def test_multi_round_reschedule_requires_explicit_target(store, initial):
    def schedule(day, label, phrase, *, target=None, date=15):
        time_text = f"December {date}, 2026 at 2 PM EST"
        body = f"Aster Backend Engineer R-11 interview {phrase} for {time_text}."
        key, runner = mail(store, body, identifier=str(day), day=day)
        p = proposal(
            key,
            body,
            application_id=initial["id"],
            expected_version=store.application(initial["id"])["version"],
            stage="interview",
        )
        proof = runner.execute("normalize_datetime", {"evidence": {"message_id": key, "quote": time_text}})
        p["meeting"] = {
            "kind": "interview",
            "label": label,
            "meeting_id": target,
            "status": "confirmed",
            "normalized_time_id": proof["data"]["normalized_time_id"],
            "evidence": p["status_evidence"],
        }
        return runner.execute("propose_update", p)

    first = schedule(2, "Round 1", "Round 1 confirmed")["data"]["meeting"]
    assert schedule(3, "Round 2", "Round 2 confirmed")["code"] == "possible_duplicate_meeting"
    second = schedule(4, "Round 2", "Round 2 confirmed", date=16)["data"]["meeting"]
    assert schedule(5, "Round 2", "Round 2 rescheduled", date=17)["code"] == "meeting_required"
    for day, phrase in [(6, "rescheduled"), (7, "Round 1 rescheduled")]:
        result = schedule(day, "Round 2", phrase, target=second["id"], date=17)
        assert result["code"] == "ambiguous_meeting"
    assert len(store.objects("events")) == 3
    assert second in store.objects("meetings")
    changed = schedule(8, "Round 2", "Round 2 rescheduled", target=second["id"], date=17)
    assert changed["data"]["meeting"]["previous_time"] == second["time"]
    assert changed["data"]["meeting"]["time"]["utc"] == "2026-12-17T19:00:00+00:00"
    assert first in store.objects("meetings")
    assert len(store.objects("meetings")) == 2


def test_confirm_reschedule_cancel(store, initial):
    def update(n, text, status, meeting_id=None):
        key, runner = mail(store, text, identifier=str(n), day=n)
        p = proposal(key, text, application_id=initial["id"], expected_version=n - 1, stage="interview")
        p["meeting"] = {
            "kind": "interview",
            "label": "Round 1",
            "status": status,
            "meeting_id": meeting_id,
            "evidence": {"message_id": key, "quote": text},
        }
        if status == "confirmed":
            time_text = text.split(" for ")[-1].rstrip(".")
            out = runner.execute("normalize_datetime", {"evidence": {"message_id": key, "quote": time_text}})
            assert out["ok"], out
            p["meeting"]["normalized_time_id"] = out["data"]["normalized_time_id"]
        return runner.execute("propose_update", p)

    first = update(
        2, "Aster Backend Engineer R-11 interview confirmed for December 15, 2026 at 2 PM EST.", "confirmed"
    )
    assert first["ok"], first
    mid = first["data"]["meeting"]["id"]
    changed = update(
        3,
        "Aster Backend Engineer R-11 interview rescheduled for December 16, 2026 at 3 PM EST.",
        "confirmed",
        mid,
    )
    assert changed["data"]["meeting"]["time"]["utc"] == "2026-12-16T20:00:00+00:00"
    cancelled = update(4, "Aster Backend Engineer R-11 interview is cancelled.", "cancelled", mid)
    assert cancelled["ok"]
    assert len(store.objects("meetings")) == 1
    assert store.application(initial["id"])["stage"] == "interview"
    assert len(store.objects("events")) == 4


def test_proposed_time_is_not_confirmation(store, initial):
    body = "Aster Backend Engineer R-11: Would December 15, 2026 at 2 PM EST work for an interview?"
    key, runner = mail(store, body, identifier="2", day=2)
    proof = runner.execute(
        "normalize_datetime", {"evidence": {"message_id": key, "quote": "December 15, 2026 at 2 PM EST"}}
    )
    p = proposal(key, body, application_id=initial["id"], expected_version=1, stage="interview")
    p["meeting"] = {
        "kind": "interview",
        "label": "Round 1",
        "status": "confirmed",
        "evidence": {"message_id": key, "quote": body},
        "normalized_time_id": proof["data"]["normalized_time_id"],
    }
    assert runner.execute("propose_update", p)["code"] == "unconfirmed_time"
    assert not store.objects("meetings")


def test_review_resolution_is_idempotent(store):
    body = "Aster received your application for Backend Engineer, R-11."
    key, runner = mail(store, body)
    runner.execute("request_review", {"reason": "User asked to check this application"})
    service = Service(store, key, human=True)
    from applytrack.schemas import Proposal

    value = Proposal.model_validate(proposal(key, body))
    service.apply(value)
    service.apply(value)
    assert len(store.objects("events")) == 1
    assert store.objects("reviews")[0]["status"] == "resolved"
    assert store.objects("events")[0]["source"] == "human"


def test_commit_response_loss_recovered(store, monkeypatch):
    body = "Aster received your application for Backend Engineer, R-11."
    key, runner = mail(store, body)
    original = runner.service.apply

    def broken(p):
        original(p)
        raise TimeoutError("lost response")

    monkeypatch.setattr(runner.service, "apply", broken)
    out = runner.execute("propose_update", proposal(key, body))
    assert out["code"] == "applied"
    assert out["data"]["recovered_lost_response"]
    assert len(store.objects("events")) == 1


def test_walkthrough_and_export(store):
    results = walkthrough(store)
    assert [r["status"] for r in results] == ["applied"] * 6 + ["needs_review", "ignored"]
    assert len(store.objects("applications")) == 5
    before = [store.objects(t) for t in ["applications", "meetings", "events"]]
    walkthrough(store)
    assert before == [store.objects(t) for t in ["applications", "meetings", "events"]]
    data = workbook_bytes(store)
    wb = load_workbook(BytesIO(data))
    assert wb["Applications"].max_row == 6
    assert wb["Meetings"].max_row == 3
    assert all(r["mode"] == "scripted_walkthrough" for r in store.objects("runs"))


def test_excel_injection_is_literal(store, initial):
    app = {**initial, "company": '=HYPERLINK("https://evil.test")'}
    with store.transaction() as c:
        c.execute("UPDATE applications SET data=? WHERE id=?", (json.dumps(app), app["id"]))
    wb = load_workbook(BytesIO(workbook_bytes(store)))
    assert wb["Applications"]["B2"].data_type == "s"
