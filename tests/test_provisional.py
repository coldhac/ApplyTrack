from io import BytesIO
from pathlib import Path

import pytest
from conftest import mail, proposal
from openpyxl import load_workbook
from streamlit.testing.v1 import AppTest

from applytrack.export import application_rows, workbook_bytes
from applytrack.schemas import Proposal
from applytrack.service import Service
from applytrack.storage import Store

ACK = "Thanks for applying to Aster. Your application has been received."


def pending(store, *, identifier="pending", thread="t", req=""):
    body = ACK + (f" Application number: {req}." if req else "")
    key, runner = mail(store, body, identifier=identifier, thread=thread)
    args = proposal(key, body, role="", requisition_id=req)
    out = runner.execute("propose_update", args)
    assert out["ok"], out
    return key, out["data"]["application"]


def test_acknowledgment_saved_without_role_or_req(store):
    key, app = pending(store)
    assert app["stage"] == "submitted" and app["role"] == ""
    assert app["identity_status"] == "role_missing"
    assert app["requisition_id"] == ""
    assert store.get_email(key)["status"] == "applied"
    assert not store.objects("reviews")


def test_duplicate_ack_same_thread_updates_one_pending_record(store):
    _, app = pending(store)
    key, runner = mail(store, ACK, identifier="again", day=2)
    args = proposal(key, ACK, role="", requisition_id="")
    assert runner.execute("propose_update", args)["code"] == "possible_duplicate"
    args.update(application_id=app["id"], expected_version=1)
    assert runner.execute("propose_update", args)["ok"]
    assert runner.execute("propose_update", args)["code"] == "already_applied"
    assert len(store.objects("applications")) == 1
    assert len(store.objects("events")) == 2


def test_separate_unknown_threads_remain_separate(store):
    _, first = pending(store, identifier="a", thread="one")
    _, second = pending(store, identifier="b", thread="two")
    assert first["id"] != second["id"]
    assert len(store.objects("applications")) == 2


@pytest.mark.parametrize(
    "body,stage",
    [
        ("Aster has job openings. Please send an application.", "submitted"),
        ("Aster: your application has not been received.", "submitted"),
        ("Aster: your interview is scheduled.", "interview"),
        ("Aster is pleased to offer you a position.", "offered"),
    ],
)
def test_non_acknowledgments_cannot_create_role_missing_record(store, body, stage):
    key, runner = mail(store, body)
    out = runner.execute("propose_update", proposal(key, body, role="", requisition_id="", stage=stage))
    assert not out["ok"]
    assert not store.objects("applications")


def test_same_thread_role_enrichment_preserves_id_history_and_req_optional(store):
    _, app = pending(store)
    body = "Aster: Your Backend Engineer application has been received."
    key, runner = mail(store, body, identifier="specific", day=2)
    candidates = runner.execute("find_applications", {"company": "Aster", "role": "Backend Engineer"})
    assert candidates["data"][0]["id"] == app["id"]
    args = proposal(key, body, application_id=app["id"], expected_version=1, requisition_id="")
    out = runner.execute("propose_update", args)
    assert out["ok"], out
    after = store.application(app["id"])
    assert after["role"] == "Backend Engineer" and after["identity_status"] == "complete"
    assert after["requisition_id"] == "" and after["version"] == 2
    assert len(store.objects("applications")) == 1
    events = store.objects("events")
    assert events[0]["after"]["role"] == "" and events[-1]["identity_enriched"]


def test_unrelated_thread_cannot_guess_provisional_identity(store):
    _, app = pending(store, thread="first")
    body = "Aster received your application for Backend Engineer, R-11."
    key, runner = mail(store, body, identifier="other", thread="unrelated", day=2)
    out = runner.execute("propose_update", proposal(key, body, application_id=app["id"], expected_version=1))
    assert out["code"] == "ambiguous_provisional"
    assert store.application(app["id"]) == app


def test_known_req_links_provisional_across_threads(store):
    _, app = pending(store, thread="old", req="R-11")
    body = "Aster received your application for Backend Engineer, R-11."
    key, runner = mail(store, body, identifier="specific", thread="new", day=2)
    out = runner.execute("propose_update", proposal(key, body, application_id=app["id"], expected_version=1))
    assert out["ok"], out
    assert out["data"]["application"]["thread_ids"] == ["new", "old"]


def test_enrichment_cannot_merge_into_another_established_application(store, initial):
    _, app = pending(store, thread="unknown")
    body = "Aster received your application for Backend Engineer, R-11."
    key, runner = mail(store, body, identifier="later", thread="unknown", day=2)
    out = runner.execute("propose_update", proposal(key, body, application_id=app["id"], expected_version=1))
    assert out["code"] == "possible_duplicate"
    assert store.application(initial["id"]) == initial
    assert store.application(app["id"]) == app


def test_explicit_id_is_required_to_enrich_linked_provisional(store):
    _, app = pending(store)
    body = "Aster received your application for Backend Engineer, R-11."
    key, runner = mail(store, body, identifier="specific", day=2)
    assert runner.execute("propose_update", proposal(key, body))["code"] == "possible_duplicate"
    assert store.application(app["id"])["role"] == ""


def test_manual_role_completion_is_audited_without_blocking_future_updates(store):
    key, app = pending(store)
    service = Service(store, key, human=True)
    args = proposal(
        key,
        ACK,
        application_id=app["id"],
        expected_version=1,
        requisition_id="",
        reason="Confirmed Backend Engineer from my submitted application.",
    )
    service.apply(Proposal.model_validate(args))
    after = store.application(app["id"])
    assert not after["human_locked"]
    assert store.objects("events")[-1]["source"] == "human"
    body = "Aster: We regret your Backend Engineer application was not selected."
    new_key, runner = mail(store, body, identifier="rejection", day=2)
    out = runner.execute(
        "propose_update",
        proposal(
            new_key, body, application_id=app["id"], expected_version=2, requisition_id="", stage="declined"
        ),
    )
    assert out["ok"] and len(store.objects("applications")) == 1


def test_provisional_is_visible_in_excel_and_not_a_fabricated_title(store):
    _, app = pending(store)
    row = application_rows(store)[0]
    assert row["Role"] == "Role pending"
    assert "Add role" in row["Action needed"]
    wb = load_workbook(BytesIO(workbook_bytes(store)))
    assert wb["Applications"]["C2"].value == "Role pending"
    assert store.application(app["id"])["role"] == ""


def test_user_can_fill_pending_role_in_app(tmp_path, monkeypatch):
    db = tmp_path / "ui.db"
    store = Store(db)
    _, saved = pending(store)
    monkeypatch.setenv("APPLYTRACK_DB", str(db))
    app = AppTest.from_file(Path("app.py").resolve(), default_timeout=30).run()
    next(r for r in app.radio if r.label == "Workspace").set_value("My mailbox").run()
    assert not app.exception
    assert any("need a job title" in i.value for i in app.caption)
    next(t for t in app.text_input if t.label == "Job title").set_value("Backend Engineer")
    next(b for b in app.button if b.label == "Save role").click().run()
    assert not app.exception
    assert store.application(saved["id"])["role"] == "Backend Engineer"
    assert len(store.objects("applications")) == 1


def test_reprocessed_ignored_mail_resolves_old_review_without_deleting_history(store):
    key, runner = mail(store, "General careers newsletter")
    review = store.review(key, "Previous run could not classify this email", missing_fields=["role"])
    store.status(key, "pending")
    out = runner.execute(
        "ignore_message",
        {
            "reason": "This is a general newsletter, not an application update.",
            "evidence": {"message_id": key, "quote": "General careers newsletter"},
        },
    )
    assert out["ok"]
    saved = store.objects("reviews")[0]
    assert saved["id"] == review["id"] and saved["reason"] == review["reason"]
    assert saved["status"] == "resolved" and saved["resolution"] == "ignored"
