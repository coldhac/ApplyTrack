"""Record an isolated synthetic conversation, or replay its tool choices against a fresh store."""

import json
import tempfile
from pathlib import Path

from .agent import ModelError, run_agent
from .config import Settings
from .schemas import Action, Email
from .storage import Store

RECORDING = Path("data/synthetic/agent_demo.json")
MESSAGES = [
    (
        "backend",
        "Application received · Backend Engineer",
        "Cobalt Ridge received your application for Backend Engineer (CR-104).",
    ),
    (
        "data",
        "Application received · Data Engineer",
        "Cobalt Ridge received your application for Data Engineer (CR-205).",
    ),
    (
        "backend",
        "Re: Next steps",
        "Your technical interview is confirmed for February 16, 2027 at 10 AM EST. We look forward to meeting you.",
    ),
    (
        "backend",
        "Re: New interview time",
        "Your technical interview has been rescheduled for February 17, 2027 at 2 PM EST. This replaces the earlier slot.",
    ),
    (
        "unknown",
        "A quick conversation",
        "Cobalt Ridge would like to interview you about your application. Would next Tuesday afternoon work?",
    ),
]


def inputs():
    for i, (thread, subject, body) in enumerate(MESSAGES, 1):
        sent = f"2027-02-{i + 5:02d}T15:00:00+00:00"
        yield Email(
            id=f"demo-{i}",
            thread_id=thread,
            mailbox="demo",
            sender="team@cobalt.example",
            subject=subject,
            body=body,
            sent_at=sent,
            received_at=sent,
        )


def record(cfg, path):
    turns = []
    with tempfile.TemporaryDirectory() as d:
        store = Store(Path(d) / "sample.db")
        for mail in inputs():
            key, _ = store.ingest(mail)
            result = run_agent(store, key, cfg)
            actions = [
                t["action"] for t in store.traces(result["run_id"]) if t["action"]["name"] != "model_format"
            ]
            print(mail.id, result["status"], [a["name"] for a in actions], flush=True)
            if result["status"] in {"failed", "retryable_error"}:
                raise ModelError(result["reason"])
            turns.append(
                dict(
                    email=mail.model_dump(),
                    actions=actions,
                    status=result["status"],
                    ids={
                        table: [a["id"] for a in store.objects(table)]
                        for table in ("applications", "meetings")
                    },
                )
            )
    path.write_text(json.dumps({"model": cfg.model, "turns": turns}, indent=2), encoding="utf-8")


class RecordedCalls:
    mode = "recorded_demo"

    def __init__(self, actions, mapping):
        self.actions = iter(actions)
        self.mapping = mapping

    def next(self, messages, tools, timeout=None):
        call = next(self.actions, None)
        if not call:
            raise ModelError("Recorded actions exhausted. Reset the demo to replay from the beginning.")

        def resolve(value):
            if isinstance(value, str):
                return self.mapping.get(value, value)
            if isinstance(value, list):
                return [resolve(v) for v in value]
            if isinstance(value, dict):
                return {k: resolve(v) for k, v in value.items()}
            return value

        return Action.model_validate(resolve(call)), {"role": "assistant", "content": call["name"]}, {}, None


def advance_demo(store):
    demo = json.loads(RECORDING.read_text(encoding="utf-8"))
    turns = demo["turns"]
    i = len(store.emails(mailbox="demo"))
    if i >= len(turns):
        return {"subject": "Demo complete", "status": "complete", "remaining": 0}
    turn = turns[i]
    mapping = {}
    if i:
        for table, ids in turns[i - 1]["ids"].items():
            current = [r["id"] for r in store.objects(table)]
            mapping.update(zip(ids, current, strict=True))
    mail = Email.model_validate(turn["email"])
    key, _ = store.ingest(mail)
    result = run_agent(
        store, key, Settings(model=demo["model"]), client=RecordedCalls(turn["actions"], mapping)
    )
    return {**result, "subject": mail.subject, "remaining": len(turns) - i - 1}


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--record", required=True, type=Path)
    parser.add_argument("--env", default=".env")
    args = parser.parse_args()
    record(Settings.load(args.env), args.record)
