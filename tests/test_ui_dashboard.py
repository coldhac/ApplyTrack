from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from applytrack.config import Settings
from applytrack.schemas import Email
from applytrack.storage import Store


@pytest.fixture
def page(tmp_path, monkeypatch):
    cfg = Settings(db=str(tmp_path / "mail.db"))
    monkeypatch.setattr(Settings, "load", staticmethod(lambda: cfg))
    app = AppTest.from_file(str(Path(__file__).parents[1] / "app.py"), default_timeout=20).run()
    assert not app.exception
    return app


def click(page, name):
    next(b for b in page.button if b.label == name).click().run()
    assert not page.exception


def view(page, name):
    page.radio(key="view").set_value(name).run()
    assert not page.exception


def test_demo_replays_reschedule_and_stops_at_review(page):
    for _ in range(3):
        click(page, "Process next email")
    assert [m.value for m in page.metric] == ["2", "1", "0", "0"]
    view(page, "Run trace")
    assert "normalize_datetime" in list(page.table[0].value["Tool"])
    view(page, "Schedule")
    assert any("Feb 16" in h.value for h in page.subheader)
    click(page, "Process next email")
    assert any("Feb 17" in h.value for h in page.subheader)
    assert page.metric[1].value == "1"
    click(page, "Process next email")
    view(page, "Needs review")
    assert [m.value for m in page.metric] == ["2", "1", "0", "1"]
    assert page.selectbox[1].value is None
    click(page, "Reset demo")
    assert [m.value for m in page.metric] == ["0", "0", "0", "0"]


def test_sample_walkthrough_and_workspace_isolation(page):
    page.radio(key="mode").set_value("Sample walkthrough").run()
    click(page, "Load sample walkthrough")
    assert int(page.metric[0].value) > 0
    for name in ("Schedule", "Email inbox", "Run trace", "Setup", "Needs review"):
        view(page, name)
    assert page.warning
    page.selectbox[1].select_index(0).run()
    assert not page.exception
    assert next(i for i in page.text_input if i.label == "Company").value
    page.radio(key="mode").set_value("My mailbox").run()
    assert not page.exception
    assert page.metric[0].value == "0"
    page.radio(key="mode").set_value("Agent demo").run()
    click(page, "Reset demo")
    assert page.metric[0].value == "0"
    page.radio(key="mode").set_value("Sample walkthrough").run()
    assert int(page.metric[0].value) > 0


def test_review_rejects_bad_quote_then_writes_verified_result(page):
    store = Store(Settings.load().db)
    key, _ = store.ingest(
        Email(
            id="mail1",
            mailbox="test@example.org",
            thread_id="thread1",
            sender="Example Recruiting",
            subject="Your application",
            body="Example received your application for Engineer.",
            sent_at="2027-02-12T13:00:00Z",
            received_at="2027-02-12T13:00:00Z",
        )
    )
    store.review(key, "Please confirm the role.")
    page.radio(key="mode").set_value("My mailbox").run()
    view(page, "Needs review")
    page.selectbox[1].select_index(0).run()
    for field, value in [
        ("Company", "Example"),
        ("Role", "Engineer"),
        ("How did you verify this update?", "Read the acknowledgement."),
    ]:
        next(i for i in page.text_input if i.label == field).set_value(value)
    page.text_area[0].set_value("Unsupported status quote")
    click(page, "Save reviewed update")
    assert page.error
    assert not store.objects("applications")
    page.text_area[0].set_value("Example received your application for Engineer.")
    click(page, "Save reviewed update")
    assert store.objects("applications")[0]["role"] == "Engineer"
    assert store.objects("reviews")[0]["status"] == "resolved"
    assert page.metric[3].value == "0"
    view(page, "Run trace")
    assert "Verified" in page.table[0].value.iloc[0]["Observation"]
