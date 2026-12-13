import json
from pathlib import Path

from .schemas import Email
from .service import Service
from .storage import now
from .tools import ToolRunner


def import_mailbox(store, path):
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    emails = payload["emails"] if isinstance(payload, dict) else payload
    return [store.ingest(Email.model_validate(item))[0] for item in emails]


def walkthrough(store, path="data/synthetic/walkthrough.json"):
    """Execute authored tool calls. This is NOT an LLM and never labeled live inference."""
    cases = json.loads(Path(path).read_text(encoding="utf-8"))
    results = []
    for case in cases:
        key, _ = store.ingest(Email.model_validate(case["email"]))
        if store.get_email(key)["status"] in {"applied", "ignored", "needs_review"}:
            results.append({"email": case["email"]["id"], "skipped": True})
            continue
        run = store.new_run(key, "scripted_walkthrough", "NO MODEL — authored tool calls")
        runner = ToolRunner(Service(store, key, run["id"]))
        variables = {"current": key}

        def expand(value, variables=variables):
            if isinstance(value, str) and value.startswith("$"):
                return variables[value[1:]]
            if isinstance(value, list):
                return [expand(x) for x in value]
            if isinstance(value, dict):
                return {k: expand(v) for k, v in value.items()}
            return value

        for step in case["actions"]:
            out = runner.execute(step["name"], expand(step.get("arguments", {})))
            if "capture" in step:
                for variable, route in step["capture"].items():
                    value = out
                    for part in route:
                        value = value[part]
                    variables[variable] = value
        status = store.get_email(key)["status"]
        run.update(status=status, finished_at=now(), result=out)
        store.save_run(run)
        results.append({"email": case["email"]["id"], "status": status, "run_id": run["id"]})
    return results
