"""Business rules shared by model tools, walkthrough and human review."""

import json
import re
from datetime import datetime

from .schemas import DomainError, Proposal
from .storage import digest, dumps, now, uid

STAGE_SIGNALS = {
    "submitted": r"application|applied|submission|applying",
    "hr_call": r"\bHR\b|recruiter|phone screen|screening|introductory call",
    "interview": r"interview|technical round|onsite|on-site",
    "offered": r"pleased to offer|offer you|offer of employment|offer letter|job offer|employment offer",
    "declined": r"not (?:be )?(?:moving|move|proceed|progress)|other candidates|unsuccessful|regret|not selected|reject|another candidate|no longer under consideration|decided against",
}
ADVANCE = {
    "submitted": {"submitted", "hr_call", "interview", "offered", "declined"},
    "hr_call": {"hr_call", "interview", "offered", "declined"},
    "interview": {"interview", "offered", "declined"},
    "offered": {"offered"},
    "declined": {"declined"},
}
ACKNOWLEDGMENT = re.compile(
    r"\bapplication\s+(?:(?:has|have)\s+been\s+|was\s+|is\s+)?(?:received|submitted)\b"
    r"|\b(?:received|acknowledge)\s+(?:your|the)\s+application\b"
    r"|\bthank(?:s| you)\s+for\s+applying\b",
    re.I,
)


def role_label(app):
    return app.get("role") or "Role pending"


def contains(text, value):
    return bool(value and re.search(r"(?<!\w)" + re.escape(value.strip()) + r"(?!\w)", text, re.I))


class Service:
    def __init__(self, store, email_key, run_id="", *, human=False):
        self.store, self.key, self.run_id, self.human = store, email_key, run_id, human
        self.current = store.get_email(email_key)
        self.available = {email_key: self.current["data"]}
        self.time_proofs = {}
        self.seen_apps = set()
        self.last_proposal = None

    def evidence(self, ev, *, current=False):
        if ev.message_id not in self.available or (current and ev.message_id != self.key):
            raise DomainError(
                "unobserved_evidence",
                "Evidence must come from an observed message; status/time from the current email.",
            )
        email = self.available[ev.message_id]
        text = email["subject"] + "\n" + email["body"]
        start = text.find(ev.quote)
        if start < 0:
            raise DomainError(
                "invalid_evidence", "Quoted text is not an exact substring of the source email."
            )
        return {**ev.model_dump(), "start": start, "end": start + len(ev.quote)}

    def find(self, company="", role="", requisition_id=""):
        candidates = []
        for app in self.store.objects("applications"):
            if app["mailbox"] != self.current["mailbox"]:
                continue
            if company and company.casefold() not in app["company"].casefold():
                continue
            if (
                requisition_id
                and app["requisition_id"]
                and app["requisition_id"].casefold() != requisition_id.casefold()
            ):
                continue
            # Use broad lexical candidate retrieval; identity is checked again before writes.
            if role and app["role"] and not set(role.lower().split()) & set(app["role"].lower().split()):
                continue
            candidates.append(app)
        self.seen_apps.update(a["id"] for a in candidates[:20])
        return candidates[:20]

    def read_application(self, app_id):
        app = self.store.application(app_id)
        if not app or app["mailbox"] != self.current["mailbox"]:
            raise DomainError("unknown_application", "Application does not exist in this mailbox.")
        self.seen_apps.add(app_id)
        return {
            "application": app,
            "meetings": [m for m in self.store.objects("meetings") if m["application_id"] == app_id],
            "events": [e for e in self.store.objects("events") if e["application_id"] == app_id][-10:],
        }

    def read_thread(self):
        rows = self.store.thread(self.key)[-12:]
        self.available.update({r["key"]: r["data"] for r in rows})
        return [{"message_id": r["key"], **r["data"]} for r in rows]

    def human_time(self, text, explanation):
        if not self.human or not explanation.strip():
            raise DomainError("human_confirmation_required", "A human clarification requires an explanation.")
        from .time_rules import normalize

        try:
            normalized = normalize(text, self.current["data"]["sent_at"])
        except (ValueError, OverflowError) as exc:
            raise DomainError("invalid_time", "The human-confirmed date/time is not valid.") from exc
        proof = {
            **normalized,
            "message_id": self.key,
            "source": "human_clarification",
            "explanation": explanation,
            "evidence": {"message_id": self.key, "quote": text, "source": "human"},
        }
        key = digest(proof)[:24]
        self.time_proofs[key] = proof
        return key

    def apply(self, p: Proposal):
        self.last_proposal = p.model_dump()
        identity = [self.evidence(e) for e in p.identity_evidence]
        status_ev = self.evidence(p.status_evidence, current=True)
        text = "\n".join(e["quote"] for e in identity)
        current_text = self.current["data"]["subject"] + "\n" + self.current["data"]["body"]
        for known in self.store.objects("applications"):
            if (
                not self.human
                and known["mailbox"] == self.current["mailbox"]
                and known["requisition_id"]
                and contains(current_text, known["requisition_id"])
                and known["requisition_id"].casefold() != p.requisition_id.casefold()
            ):
                raise DomainError(
                    "current_identity_conflict",
                    "Current email mentions another known requisition; review the target.",
                )
        if not p.company or p.role.casefold() in {
            "unknown",
            "unknown role",
            "tbd",
            "unspecified",
            "role pending",
            "待补充",
        }:
            raise DomainError(
                "invalid_identity", "Provide a company and use an empty role for unknown titles."
            )
        if not self.human and (not contains(text, p.company) or (p.role and not contains(text, p.role))):
            raise DomainError(
                "identity_not_supported", "Company and role must appear in the identity evidence."
            )
        if not self.human and p.requisition_id and not contains(text, p.requisition_id):
            raise DomainError("identity_not_supported", "Requisition ID must appear in the evidence.")
        if not self.human and not re.search(STAGE_SIGNALS[p.stage], p.status_evidence.quote, re.I):
            raise DomainError("unsupported_stage", "Evidence lacks a supported stage signal; request review.")
        if not p.role:
            if p.stage != "submitted" or p.meeting is not None:
                raise DomainError(
                    "role_required",
                    "A role-missing provisional record is only allowed for an application acknowledgment, without meetings.",
                )
            if not ACKNOWLEDGMENT.search(p.status_evidence.quote) or re.search(
                r"\b(?:not|never|haven't|hasn't|didn't)\s+(?:yet\s+)?(?:been\s+)?(?:received|submitted)\b",
                p.status_evidence.quote,
                re.I,
            ):
                raise DomainError(
                    "acknowledgment_required",
                    "Role-missing creation requires explicit receipt/submission acknowledgment, not a general recruiting message.",
                )
        if (
            not self.human
            and p.stage == "offered"
            and re.search(
                r"\b(?:hope to|might|may make|would consider|if approved|not (?:an |a |able to )?offer|no offer|unable|cannot offer|won't offer|not yet|no decision)\b",
                current_text,
                re.I,
            )
        ):
            raise DomainError("uncertain_offer", "Conditional or negated offer wording requires review.")
        if (
            not self.human
            and p.stage in {"interview", "hr_call"}
            and not p.meeting
            and re.search(
                r"\b(?:confirmed|rescheduled|cancelled|canceled|proposed|booked|moved|scheduled for)\b",
                current_text,
                re.I,
            )
        ):
            raise DomainError("meeting_required", "Include the scheduling change or request review.")
        meeting = None
        if p.meeting:
            m = p.meeting
            mev = self.evidence(m.evidence, current=True)
            if m.kind != p.stage and p.stage not in {"offered", "declined"}:
                raise DomainError("meeting_stage_mismatch", "Meeting type and stage disagree.")
            proof = self.time_proofs.get(m.normalized_time_id) if m.normalized_time_id else None
            if m.normalized_time_id and (not proof or proof["message_id"] != self.key):
                raise DomainError(
                    "invalid_time_proof", "Use a time proof obtained during this run from the current email."
                )
            if m.status == "confirmed":
                if not proof:
                    raise DomainError(
                        "missing_time_proof", "Confirmed appointments require a verified start time."
                    )
                if not self.human and proof["original_text"] not in m.evidence.quote:
                    raise DomainError(
                        "unlinked_time", "Quote the full confirmation including the normalized time."
                    )
                if not self.human and (
                    re.search(r"would|could|available|\?|tentative|not confirmed", m.evidence.quote, re.I)
                    or not re.search(
                        r"confirmed|scheduled|rescheduled|moving|moved|booked", m.evidence.quote, re.I
                    )
                ):
                    raise DomainError("unconfirmed_time", "A suggested time is not a confirmed appointment.")
            if m.status in {"cancelled", "reschedule_requested", "completed"} and not m.meeting_id:
                raise DomainError(
                    "meeting_required", "Select the existing meeting before changing its lifecycle."
                )
            if m.status != "confirmed" and proof:
                raise DomainError(
                    "unexpected_time_proof",
                    "Non-confirmed meetings retain raw proposed text, not a confirmed time.",
                )
            if m.status in {"cancelled", "reschedule_requested", "completed"}:
                signal = {
                    "cancelled": r"cancel",
                    "reschedule_requested": r"reschedul|new time|change.*time",
                    "completed": r"completed|thank you for (?:meeting|interviewing)|after our interview",
                }[m.status]
                if not self.human and not re.search(signal, m.evidence.quote, re.I):
                    raise DomainError(
                        "unsupported_meeting_change", "Lifecycle change needs explicit evidence."
                    )
            meeting = {
                "id": m.meeting_id or uid("meeting"),
                "kind": m.kind,
                "label": m.label,
                "status": m.status,
                "evidence": mev,
                "time": proof,
                "updated_at": now(),
            }
        # Current email is already a content-version key. One proposal is an atomic effect per version.
        idem = digest([self.key, "human" if self.human else "agent"])
        with self.store.transaction() as c:
            previous = c.execute("SELECT data FROM events WHERE idempotency_key=?", (idem,)).fetchone()
            if previous:
                return {"code": "already_applied", "event": json.loads(previous[0])}
            old = self.store.application(p.application_id, c) if p.application_id else None
            if p.application_id and not old:
                raise DomainError("unknown_application", "Read a valid application before updating.")
            all_apps = [json.loads(r[0]) for r in c.execute("SELECT data FROM applications")]

            def threads(app):
                known_threads = set(app.get("thread_ids", []))
                source = c.execute(
                    "SELECT thread_id FROM emails WHERE key=?", (app.get("source_email", ""),)
                ).fetchone()
                if source:
                    known_threads.add(source[0])
                return known_threads

            def linked(app):
                return self.current["thread_id"] in threads(app) or bool(
                    p.requisition_id
                    and app["requisition_id"]
                    and p.requisition_id.casefold() == app["requisition_id"].casefold()
                )

            company_apps = [
                a
                for a in all_apps
                if a["mailbox"] == self.current["mailbox"] and a["company"].casefold() == p.company.casefold()
            ]
            linked_provisional = [a for a in company_apps if not a["role"] and linked(a)]
            filling_role = bool(old and not old["role"] and p.role)
            if old:
                if old["mailbox"] != self.current["mailbox"]:
                    raise DomainError("wrong_mailbox", "Application is outside the active mailbox.")
                if p.expected_version != old["version"]:
                    raise DomainError("stale_version", "The application changed; read it again.")
                for field in ("company", "role", "requisition_id"):
                    if not old["role"] and field in {"role", "requisition_id"} and not old[field]:
                        continue  # Fill missing identity only; never replace an established field.
                    if old[field].casefold() != getattr(p, field).casefold():
                        raise DomainError(
                            "identity_conflict", "An update cannot change the application's identity."
                        )
                if not self.human:
                    if not old["role"] and (not linked(old) or len(linked_provisional) != 1):
                        raise DomainError(
                            "ambiguous_provisional",
                            "Company alone cannot link or fill this provisional record. Need a unique same-thread or exact requisition match, or human confirmation.",
                        )
                    if filling_role and not any(
                        e.message_id == self.key and contains(e.quote, p.role) for e in p.identity_evidence
                    ):
                        raise DomainError(
                            "current_role_evidence_required",
                            "Filling a role requires the title explicitly stated in the current email.",
                        )
                    if old.get("human_locked"):
                        raise DomainError(
                            "human_override",
                            "A human corrected this application; request review of new changes.",
                        )
                    if datetime.fromisoformat(self.current["data"]["sent_at"]) < datetime.fromisoformat(
                        old["effective_at"]
                    ):
                        raise DomainError(
                            "stale_event", "This message predates the current state; preserve it for review."
                        )
                    if p.stage not in ADVANCE[old["stage"]]:
                        raise DomainError(
                            "transition_conflict", "Regression or terminal-stage change requires review."
                        )
            if p.role:
                duplicates = [
                    a
                    for a in all_apps
                    if (not old or a["id"] != old["id"])
                    and a["mailbox"] == self.current["mailbox"]
                    and a["company"].casefold() == p.company.casefold()
                    and (
                        (
                            a["role"].casefold() == p.role.casefold()
                            and not (p.requisition_id and a["requisition_id"])
                        )
                        or (
                            p.requisition_id and a["requisition_id"].casefold() == p.requisition_id.casefold()
                        )
                    )
                ]
                if duplicates:
                    raise DomainError(
                        "possible_duplicate",
                        "An application already exists; inspect candidates instead of creating another.",
                    )
            if not old:
                relevant = linked_provisional if p.role else [a for a in company_apps if linked(a)]
                if relevant:
                    raise DomainError(
                        "possible_duplicate",
                        "A linked record already exists. Read it and update its ID/version, or request review if ambiguous.",
                    )
            app_id = old["id"] if old else uid("app")
            if meeting:
                peers = [
                    json.loads(row[0])
                    for row in c.execute("SELECT data FROM meetings WHERE application_id=?", (app_id,))
                ]
                active = [
                    row
                    for row in peers
                    if row["kind"] == meeting["kind"] and row["status"] not in {"cancelled", "completed"}
                ]
                if not self.human and re.search(
                    r"\breschedul|\bmov(?:ed|ing)\b|\bcancel", m.evidence.quote, re.I
                ):
                    if not m.meeting_id:
                        raise DomainError("meeting_required", "Changes must target an existing appointment.")
                    if len(active) > 1:
                        named = [row for row in active if contains(m.evidence.quote, row["label"])]
                        if len(named) != 1 or named[0]["id"] != m.meeting_id:
                            raise DomainError(
                                "ambiguous_meeting", "Multiple meetings and no unique round in the email."
                            )
                if p.meeting.meeting_id:
                    r = c.execute(
                        "SELECT data FROM meetings WHERE id=? AND application_id=?",
                        (p.meeting.meeting_id, app_id),
                    ).fetchone()
                    if not r:
                        raise DomainError("wrong_meeting", "Meeting does not belong to this application.")
                    old_meeting = json.loads(r[0])
                    if old_meeting["kind"] != meeting["kind"]:
                        raise DomainError("wrong_meeting", "Cannot change the meeting type.")
                    meeting["previous_time"] = old_meeting.get("time")
                else:
                    if any(
                        item["kind"] == meeting["kind"]
                        and (
                            item["label"].casefold() == meeting["label"].casefold()
                            or (
                                meeting["time"]
                                and (item.get("time") or {}).get("utc") == meeting["time"]["utc"]
                            )
                        )
                        for item in peers
                    ):
                        raise DomainError(
                            "possible_duplicate_meeting",
                            "Use an existing meeting ID or an explicitly different round label.",
                        )
                meeting["application_id"] = app_id
            app = {
                "id": app_id,
                "mailbox": self.current["mailbox"],
                "company": p.company,
                "role": p.role,
                "identity_status": "complete" if p.role else "role_missing",
                "thread_ids": sorted((threads(old) if old else set()) | {self.current["thread_id"]}),
                "requisition_id": p.requisition_id,
                "stage": p.stage,
                "version": old["version"] + 1 if old else 1,
                "effective_at": self.current["data"]["sent_at"],
                "updated_at": now(),
                "human_locked": self.human and bool(old) and not filling_role,
                "first_observed_stage": old["first_observed_stage"] if old else p.stage,
                "source_email": self.key,
                "evidence_link": self.current["data"].get("web_link", ""),
            }
            event = {
                "id": uid("event"),
                "application_id": app_id,
                "email_key": self.key,
                "before": old,
                "after": app,
                "meeting": meeting,
                "identity_evidence": identity,
                "status_evidence": status_ev,
                "reason": p.reason,
                "at": now(),
                "source": "human" if self.human else "agent",
                "run_id": self.run_id,
                "identity_enriched": filling_role,
                "human_identity_confirmation": {
                    "company": p.company,
                    "role": p.role,
                    "requisition_id": p.requisition_id,
                    "explanation": p.reason,
                }
                if self.human
                else None,
            }
            c.execute(
                "INSERT INTO applications VALUES(?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                (app_id, dumps(app)),
            )
            if meeting:
                c.execute(
                    "INSERT INTO meetings VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                    (meeting["id"], app_id, dumps(meeting)),
                )
            c.execute(
                "INSERT INTO events VALUES(?,?,?,?,?)", (event["id"], self.key, app_id, idem, dumps(event))
            )
            c.execute("UPDATE emails SET status='applied',error='',lease_until=NULL WHERE key=?", (self.key,))
            for row in c.execute("SELECT id,data FROM reviews WHERE email_key=?", (self.key,)).fetchall():
                review = {
                    **json.loads(row["data"]),
                    "status": "resolved",
                    "resolved_at": now(),
                    "event_id": event["id"],
                }
                c.execute(
                    "UPDATE reviews SET status='resolved',data=? WHERE id=?", (dumps(review), row["id"])
                )
        # Separate read after commit: do not infer success from the model or an SQL request alone.
        actual = self.store.application(app_id)
        saved_event = next((e for e in self.store.objects("events") if e["id"] == event["id"]), None)
        saved_meeting = next(
            (m for m in self.store.objects("meetings") if meeting and m["id"] == meeting["id"]), None
        )
        if actual != app or saved_event != event or (meeting and saved_meeting != meeting):
            raise DomainError(
                "verification_failed",
                "Committed data did not match read-back; inspect the event before retrying.",
            )
        return {
            "code": "applied",
            "application": actual,
            "meeting": saved_meeting,
            "event_id": event["id"],
            "verified": True,
        }
