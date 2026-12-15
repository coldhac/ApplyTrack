import pytest
from conftest import mail, proposal

from applytrack.evaluate import seed
from applytrack.service import Service
from applytrack.tools import ToolRunner


@pytest.mark.parametrize(
    "correction",
    [
        "This is NOT an offer of employment.",
        "We are withdrawing our job offer.",
        "Your offer has been rescinded.",
    ],
)
@pytest.mark.parametrize("tool", ["ignore_message", "propose_update"])
def test_correction_cannot_be_hidden_by_selective_quote(store, initial, correction, tool):
    quote = "Aster is pleased to offer you the Backend Engineer position R-11."
    key, runner = mail(store, correction + " Previous message: " + quote, identifier="2", day=2)
    args = proposal(key, quote, application_id=initial["id"], expected_version=1, stage="offered")
    if tool == "ignore_message":
        args = {"evidence": args["status_evidence"], "reason": "Duplicate"}
    out = runner.execute(tool, args)
    assert out["code"] == store.get_email(key)["status"] == "needs_review"
    assert [r["email_key"] for r in store.objects("reviews")] == [key]
    assert store.application(initial["id"]) == initial
    assert len(store.objects("events")) == 1


@pytest.mark.parametrize(
    ("subject", "expected"),
    [
        ("Offer withdrawn", "needs_review"),
        ("Job offer", "applied"),
    ],
)
def test_offer_subject_and_body_are_both_checked(store, subject, expected):
    quote = "Aster is pleased to offer you the Backend Engineer position R-11."
    key = seed(store, {"apps": [], "prior": [], "subject": subject, "body": quote})
    runner = ToolRunner(Service(store, key, "offer"))
    assert runner.execute("propose_update", proposal(key, quote, stage="offered"))["code"] == expected
    assert len(store.objects("events")) == int(expected == "applied")
