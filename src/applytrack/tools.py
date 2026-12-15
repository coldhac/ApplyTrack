import re
import time

from pydantic import ValidationError

from . import time_rules
from .schemas import (
    DomainError,
    FindApplications,
    IgnoreMessage,
    NormalizeDatetime,
    Proposal,
    ReadApplication,
    ReadThread,
    RequestReview,
    result,
)
from .storage import digest

SPECS = {
    "find_applications": (
        FindApplications,
        "Find candidate applications in this mailbox. Company alone is not identity proof.",
    ),
    "read_application": (
        ReadApplication,
        "Read current version, meetings and recent events before updating.",
    ),
    "read_thread": (
        ReadThread,
        "Read the current email's local thread, no later messages. Use to resolve missing identity or references.",
    ),
    "normalize_datetime": (
        NormalizeDatetime,
        "Normalize exactly quoted date/time from the current email. Requires explicit zone; returns proof ID or ambiguity.",
    ),
    "propose_update": (
        Proposal,
        "Save an evidence-backed update. A clear application acknowledgment can use role='' and stage='submitted' to create a provisional record. Fill its role later using its ID/version and linked evidence. Python validates, saves and verifies. Terminal on success.",
    ),
    "request_review": (
        RequestReview,
        "Stop safely and save a human review item when evidence is insufficient or conflicting.",
    ),
    "ignore_message": (
        IgnoreMessage,
        "Stop and mark irrelevant mail or an unchanged acknowledgment already recorded in the same thread ignored, with evidence.",
    ),
}


OFFER_CORRECTION = re.compile(
    r"\b(?:(?:not|never) (?:an? )?(?:job |employment )?offer(?: of employment)?"
    r"|(?:rescind|withdraw)(?:ing|n)? (?:the |our |your )?(?:job )?offer"
    r"|offer (?:has been |is |was )?(?:rescinded|withdrawn))\b", re.I
)


def definitions():
    return [
        {
            "type": "function",
            "function": {"name": name, "description": description, "parameters": schema.model_json_schema()},
        }
        for name, (schema, description) in SPECS.items()
    ]


class ToolRunner:
    def __init__(self, service):
        self.service = service

    def execute(self, name, arguments):
        started = time.monotonic()
        try:
            if name not in SPECS:
                raise DomainError("unknown_tool", "Choose one of the listed tools.")
            args = SPECS[name][0].model_validate(arguments)
            s = self.service
            mail = s.current["data"]
            if name in {"propose_update", "ignore_message"} and not s.human and OFFER_CORRECTION.search(
                mail["subject"] + "\n" + mail["body"]
            ):
                reason = "Possible offer correction or withdrawal. Verify the sender's intent."
                out = result("needs_review", s.store.review(s.key, reason))
            elif name == "find_applications":
                out = result("candidates", s.find(**args.model_dump()))
            elif name == "read_application":
                out = result("application", s.read_application(args.application_id))
            elif name == "read_thread":
                out = result("thread", s.read_thread())
            elif name == "normalize_datetime":
                ev = s.evidence(args.evidence, current=True)
                try:
                    data = time_rules.normalize(args.evidence.quote, s.current["data"]["sent_at"])
                except (ValueError, OverflowError) as exc:
                    raise DomainError("invalid_time", "The quoted date or time is not valid.") from exc
                proof = {**data, "message_id": args.evidence.message_id, "evidence": ev}
                proof_id = digest(proof)[:24]
                s.time_proofs[proof_id] = proof
                out = result("normalized", {"normalized_time_id": proof_id, **proof})
            elif name == "propose_update":
                data = s.apply(args)
                out = result(data["code"], data)
            elif name == "request_review":
                if any(a not in s.seen_apps for a in args.candidate_ids):
                    raise DomainError(
                        "unknown_candidate", "Review candidates must have been observed in this run."
                    )
                out = result(
                    "needs_review", s.store.review(s.key, **args.model_dump(), proposal=s.last_proposal)
                )
            else:
                s.evidence(args.evidence, current=True)
                s.store.status(s.key, "ignored", args.reason)
                out = result("ignored", {"reason": args.reason})
        except DomainError as exc:
            out = result(exc.code, {"message": str(exc)}, ok=False)
        except ValidationError as exc:
            out = result(
                "invalid_arguments",
                {"errors": exc.errors(include_input=False, include_context=False)},
                ok=False,
            )
        except (OSError, TimeoutError) as exc:
            # A write can commit before its response is lost. Verify persisted facts before retrying.
            events = [
                e
                for e in self.service.store.objects("events")
                if e["email_key"] == self.service.key and e["run_id"] == self.service.run_id
            ]
            if name == "propose_update" and events:
                event = events[-1]
                actual = self.service.store.application(event["application_id"])
                meeting = event.get("meeting")
                saved_meeting = next(
                    (
                        m
                        for m in self.service.store.objects("meetings")
                        if meeting and m["id"] == meeting["id"]
                    ),
                    None,
                )
                if actual == event["after"] and saved_meeting == meeting:
                    out = result(
                        "applied",
                        {
                            "application": actual,
                            "event_id": event["id"],
                            "verified": True,
                            "recovered_lost_response": True,
                        },
                    )
                else:
                    out = result("verification_failed", {"event_id": event["id"]}, ok=False)
            else:
                out = result("tool_unavailable", {"message": type(exc).__name__}, ok=False, retryable=True)
        self.service.store.trace(
            self.service.run_id, {"name": name, "arguments": arguments}, out, time.monotonic() - started
        )
        return out
