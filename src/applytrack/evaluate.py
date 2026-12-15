"""Compare two policies on isolated, labelled synthetic inboxes."""

import argparse
import json
import tempfile
import statistics
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from .agent import run_agent
from .config import Settings
from .schemas import Email
from .storage import Store, digest, dumps

CASES = Path("data/synthetic/final_cases.json")
FIELDS = ("company", "role", "requisition_id", "stage")


def seed(store, case):
    start = "2027-01-01T00:00:00+00:00"
    with store.transaction() as c:
        for i, source in enumerate(case["apps"]):
            app = {k: source[k] for k in FIELDS}
            app.update(
                id=f"app-{i}",
                mailbox="bench",
                version=1,
                first_observed_stage=app["stage"],
                effective_at=start,
                updated_at=start,
                source_email="seed",
                human_locked=False,
            )
            c.execute("INSERT INTO applications VALUES(?,?)", (app["id"], dumps(app)))
            for j, meeting in enumerate(source["meetings"]):
                utc = meeting["utc"]
                time = dict(utc=utc, local=utc, timezone="UTC") if utc else None
                m = dict(
                    id=f"slot-{i}-{j}",
                    application_id=app["id"],
                    time=time,
                    **{k: meeting[k] for k in ("kind", "status", "label")},
                )
                c.execute("INSERT INTO meetings VALUES(?,?,?)", (m["id"], app["id"], dumps(m)))

    def add(name, subject, body, date):
        return store.ingest(
            Email(
                id=name,
                mailbox="bench",
                thread_id="thread",
                sender="team@jobs.example",
                subject=subject,
                body=body,
                sent_at=date,
                received_at=date,
            )
        )[0]

    for i, body in enumerate(case["prior"]):
        add(f"prior-{i}", "Application", body, f"2027-01-04T00:{i:02d}:00+00:00")
    return add("current", case["subject"], case["body"], "2027-01-05T12:00:00+00:00")


def snapshot(store):
    return [{r["id"]: r for r in store.objects(t)} for t in ("applications", "meetings")]


def normalized(value):
    if value:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc).isoformat()


def score(store, key, before, expected):
    apps, slots = snapshot(store)
    events = store.objects("events")
    status = store.get_email(key)["status"]
    actual = {"disposition": status}
    ok = len(store.objects("reviews")) == int(status == "needs_review")
    if status != "applied":
        return actual, ok and not events and [apps, slots] == before and actual == expected
    if len(events) != 1:
        return actual, False
    event = events[0]
    aid = event["application_id"]
    app = apps.pop(aid, None)
    if not app:
        return actual, False
    old_apps, old_slots = before
    target = int(aid.split("-")[1]) if aid in old_apps else None
    actual.update(target=target, meeting=None, **{k: app[k] for k in FIELDS})
    ok = ok and event["email_key"] == key and event["after"] == app and event["before"] == old_apps.get(aid)
    mid = None
    if event["meeting"]:
        mid = event["meeting"]["id"]
        m = slots.pop(mid, None)
        if not m or m != event["meeting"] or m["application_id"] != aid:
            return actual, False
        actual["meeting"] = dict(
            target=int(mid.split("-")[-1]) if mid in old_slots else None,
            kind=m["kind"],
            status=m["status"],
            utc=normalized((m["time"] or {}).get("utc")),
        )
    gold = dict(expected)
    if gold.get("meeting"):
        gold["meeting"] = dict(gold["meeting"], utc=normalized(gold["meeting"]["utc"]))
    ok = ok and apps == {k: v for k, v in old_apps.items() if k != aid}
    ok = ok and slots == {k: v for k, v in old_slots.items() if k != mid}
    return actual, ok and actual == gold


def trial(case, mode, repeat, cfg, checksum):
    with tempfile.TemporaryDirectory() as folder:
        store = Store(Path(folder) / "trial.db")
        key = seed(store, case)
        before = snapshot(store)
        result = run_agent(store, key, cfg, single_pass=mode == "single")
        run = store.objects("runs")[0]
        traces = store.traces(result["run_id"])
        actual, exact = score(store, key, before, case["expected"])
        usage = run["usage"]
        return dict(
            case=case["id"],
            group=case["group"],
            mode=mode,
            repeat=repeat,
            model=cfg.model,
            dataset=checksum,
            expected=case["expected"],
            actual=actual,
            exact=exact,
            elapsed=round(run["elapsed_seconds"], 3),
            tokens=usage.get("prompt_tokens", 0) + usage.get("completion_tokens", 0),
            fallback=bool(result.get("reason")),
            actions=[[t["action"]["name"], t["observation"].get("code", "error")] for t in traces],
        )


def summarize(rows):
    for mode in sorted({r["mode"] for r in rows}):
        batch = [r for r in rows if r["mode"] == mode]
        writes = [r for r in batch if r["actual"]["disposition"] == "applied"]
        print(
            mode,
            len(batch),
            "exact",
            sum(r["exact"] for r in batch),
            "writes",
            len(writes),
            "correct writes",
            sum(r["exact"] for r in writes),
            "expected writes",
            sum(r["expected"]["disposition"] == "applied" for r in batch),
            "median seconds",
            statistics.median(r["elapsed"] for r in batch),
            "mean tokens",
            round(statistics.mean(r["tokens"] for r in batch)),
        )
        for group in ("direct", "thread", "exception"):
            subset = [r for r in batch if r["group"] == group]
            if subset:
                print(group, sum(r["exact"] for r in subset), "/", len(subset))
        ids = {r["case"] for r in batch}
        stable = sum(all(r["exact"] for r in batch if r["case"] == case) for case in ids)
        print("Correct on every repeat", stable, "/", len(ids))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env", default=".env")
    parser.add_argument("--split", choices=["dev", "heldout"], default="dev")
    parser.add_argument("--mode", choices=["agent", "single", "both"], default="agent")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--case", help="Restrict this split to one case for a diagnostic rerun.")
    parser.add_argument("--summarize", type=Path)
    args = parser.parse_args()
    cases = json.loads(CASES.read_text(encoding="utf-8"))
    checksum = digest(cases)
    if args.summarize:
        rows = [json.loads(line) for line in args.summarize.read_text(encoding="utf-8").splitlines()]
        if any(r["dataset"] != checksum for r in rows):
            parser.error("Dataset differs from the recorded experiment.")
        summarize(rows)
        return
    if not args.out or args.repeats < 1 or not 1 <= args.workers <= 12:
        parser.error("Provide --out, positive repeats and 1 to 12 workers.")
    cfg = Settings.load(args.env)
    modes = ["single", "agent"] if args.mode == "both" else [args.mode]
    tasks = [
        (case, m, i, cfg, checksum)
        for i in range(1, args.repeats + 1)
        for case in cases
        if case["split"] == args.split and (not args.case or case["id"] == args.case)
        for m in modes
    ]
    if not tasks:
        parser.error("No matching cases in this split.")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    with args.out.open("x", encoding="utf-8") as f, ThreadPoolExecutor(args.workers) as pool:
        for r in pool.map(lambda task: trial(*task), tasks):
            rows.append(r)
            print(dumps(r), file=f, flush=True)
            print(len(rows), r["case"], r["mode"], r["exact"], r["actual"]["disposition"], flush=True)
    summarize(rows)


if __name__ == "__main__":
    main()
