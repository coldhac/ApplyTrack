import json
from datetime import datetime
from itertools import product
from pathlib import Path

import pytest

from applytrack.evaluate import CASES, FIELDS, score, seed, snapshot
from applytrack.service import Service
from applytrack.storage import digest, dumps
from applytrack.tools import ToolRunner

DATA = json.loads(CASES.read_text(encoding="utf-8"))
BY_ID = {case["id"]: case for case in DATA}


def test_dataset_consistency():
    assert len(DATA) == len(BY_ID) == len({c["body"] for c in DATA})
    assert {c["split"] for c in DATA} == {"dev", "heldout"}
    for case in DATA:
        gold = case["expected"]
        if gold["disposition"] != "applied":
            assert gold in [{"disposition": "needs_review"}, {"disposition": "ignored"}]
            continue
        assert set(gold) == {*FIELDS, "target", "disposition", "meeting"}
        if gold["target"] is not None:
            target = case["apps"][gold["target"]]
            assert target["company"] == gold["company"]
        meeting = gold["meeting"]
        if meeting:
            if meeting["target"] is not None:
                assert gold["target"] is not None
                assert target["meetings"][meeting["target"]]["kind"] == meeting["kind"]
            if meeting["utc"]:
                assert datetime.fromisoformat(meeting["utc"]).tzinfo


@pytest.mark.parametrize("name", ["heldout", "correction"])
def test_recorded_trials_match_labels_and_repeats(name):
    lines = Path(f"results/{name}.jsonl").read_text(encoding="utf-8").splitlines()
    rows = [json.loads(line) for line in lines]
    ids = {c["id"] for c in DATA if c["split"] == "heldout"} if name == "heldout" else {"H25"}
    modes = ["single", "agent"] if name == "heldout" else ["agent"]
    assert sorted((r["case"], r["mode"], r["repeat"]) for r in rows) == sorted(
        product(ids, modes, range(1, 4))
    )
    checksum = digest(DATA)
    for row in rows:
        case = BY_ID[row["case"]]
        assert row["dataset"] == checksum and row["group"] == case["group"]
        assert row["expected"] == case["expected"]
        expected = json.loads(json.dumps(row["expected"]))
        if expected.get("meeting") and expected["meeting"]["utc"]:
            expected["meeting"]["utc"] = datetime.fromisoformat(expected["meeting"]["utc"]).isoformat()
        assert row["exact"] == (row["actual"] == expected)


@pytest.mark.parametrize("fault", ["missing_slot", "wrong_slot", "wrong_app", "missing_event", "extra_app"])
def test_exact_requires_matching_storage_event_and_gold(store, fault):
    case = BY_ID["D05"]
    key = seed(store, case)
    before = snapshot(store)
    runner = ToolRunner(Service(store, key, "test"))
    proof = runner.execute(
        "normalize_datetime",
        {
            "evidence": {"message_id": key, "quote": "January 22, 2027 at 9:45 AM PST"},
        },
    )
    evidence = {"message_id": key, "quote": case["body"]}
    out = runner.execute(
        "propose_update",
        {
            "company": "Stonequay Games",
            "role": "Producer",
            "requisition_id": "ST-4",
            "application_id": "app-0",
            "expected_version": 1,
            "stage": "hr_call",
            "identity_evidence": [evidence],
            "status_evidence": evidence,
            "reason": "Confirmed phone screen",
            "meeting": {
                "kind": "hr_call",
                "status": "confirmed",
                "label": "Screen",
                "evidence": evidence,
                "normalized_time_id": proof["data"]["normalized_time_id"],
            },
        },
    )
    assert out["code"] == "applied", out
    gold = case["expected"]
    assert score(store, key, before, gold)[1]
    assert not score(store, key, before, dict(gold, stage="interview"))[1]
    assert not score(store, key, before, dict(gold, meeting=None))[1]
    with store.transaction() as c:
        if fault == "missing_slot":
            c.execute("DELETE FROM meetings")
        elif fault == "wrong_slot":
            c.execute("UPDATE meetings SET data=json_set(data,'$.time.utc','2027-01-22T18:45:00Z')")
        elif fault == "wrong_app":
            c.execute("UPDATE applications SET data=json_set(data,'$.stage','declined')")
        elif fault == "missing_event":
            c.execute("DELETE FROM events")
        else:
            c.execute(
                "INSERT INTO applications VALUES (?,?)",
                ("extra", dumps(dict(before[0]["app-0"], id="extra"))),
            )
    assert not score(store, key, before, gold)[1]


def test_review_status_requires_persisted_review_and_no_other_changes(store):
    key = seed(store, BY_ID["D05"])
    before = snapshot(store)
    expected = {"disposition": "needs_review"}
    store.status(key, "needs_review")
    assert not score(store, key, before, expected)[1]
    store.review(key, "Unclear")
    assert score(store, key, before, expected)[1]
    with store.transaction() as c:
        c.execute("DELETE FROM applications")
    assert not score(store, key, before, expected)[1]
