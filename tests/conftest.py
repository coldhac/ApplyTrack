import pytest

from applytrack.schemas import Email
from applytrack.service import Service
from applytrack.storage import Store
from applytrack.tools import ToolRunner


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "test.db")


def mail(store, body, *, identifier="1", thread="t", day=1, mailbox="test"):
    email = Email(
        id=identifier,
        mailbox=mailbox,
        thread_id=thread,
        sender="recruiter@example.test",
        subject="Update",
        body=body,
        received_at=f"2026-12-{day:02}T12:00:00+00:00",
        sent_at=f"2026-12-{day:02}T11:00:00+00:00",
    )
    key, _ = store.ingest(email)
    service = Service(store, key, "test-run")
    return key, ToolRunner(service)


def proposal(key, quote, **overrides):
    return {
        "company": "Aster",
        "role": "Backend Engineer",
        "requisition_id": "R-11",
        "stage": "submitted",
        "identity_evidence": [{"message_id": key, "quote": quote}],
        "status_evidence": {"message_id": key, "quote": quote},
        "reason": "Explicit email evidence",
        **overrides,
    }


@pytest.fixture
def initial(store):
    body = "Aster received your application for Backend Engineer, R-11."
    key, runner = mail(store, body)
    p = proposal(key, body)
    out = runner.execute("propose_update", p)
    assert out["ok"], out
    return out["data"]["application"]
