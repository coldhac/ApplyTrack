from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

Stage = Literal["submitted", "declined", "hr_call", "interview", "offered"]
MeetingStatus = Literal[
    "scheduling_needed", "proposed", "confirmed", "reschedule_requested", "cancelled", "completed"
]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Email(Strict):
    id: str
    mailbox: str
    provider: Literal["fixture", "outlook", "gmail", "manual"] = "fixture"
    thread_id: str
    sender: str
    subject: str
    body: str
    received_at: str
    sent_at: str
    web_link: str = ""
    internet_message_id: str = ""

    @field_validator("received_at", "sent_at")
    @classmethod
    def aware_time(cls, value):
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if not dt.tzinfo:
            raise ValueError("Email timestamps must include timezone")
        return dt.isoformat()


class Evidence(Strict):
    message_id: str = Field(description="Local email key returned by tools, not Outlook's ID")
    quote: str = Field(min_length=3, max_length=6000, description="Exact substring of subject or body")


class FindApplications(Strict):
    company: str = ""
    role: str = ""
    requisition_id: str = ""


class ReadApplication(Strict):
    application_id: str


class ReadThread(Strict):
    pass


class NormalizeDatetime(Strict):
    evidence: Evidence


class MeetingChange(Strict):
    meeting_id: str | None = Field(default=None, description="Existing meeting ID for changes; null for new")
    kind: Literal["hr_call", "interview"]
    label: str = Field(min_length=1, max_length=120, description="e.g. HR screen, Technical round 1")
    status: MeetingStatus
    evidence: Evidence
    normalized_time_id: str | None = Field(
        default=None, description="Proof ID returned by normalize_datetime"
    )


class Proposal(Strict):
    application_id: str | None = None
    expected_version: int | None = None
    company: str = Field(min_length=1, max_length=150)
    role: str = Field(
        default="",
        max_length=200,
        description="Exact job title, or empty string for a submitted acknowledgment whose role is unknown. Never invent a placeholder title.",
    )
    requisition_id: str = Field(default="", max_length=100)
    stage: Stage
    identity_evidence: list[Evidence] = Field(min_length=1, max_length=5)
    status_evidence: Evidence
    meeting: MeetingChange | None = None
    reason: str = Field(min_length=1, max_length=1000, description="Brief evidence-based explanation")

    @field_validator("role", "company", "requisition_id")
    @classmethod
    def trim_identity(cls, value):
        return value.strip()


class RequestReview(Strict):
    reason: str = Field(min_length=1, max_length=1500)
    missing_fields: list[str] = Field(default_factory=list, max_length=10)
    candidate_ids: list[str] = Field(default_factory=list, max_length=10)


class IgnoreMessage(Strict):
    reason: str = Field(min_length=1, max_length=1000)
    evidence: Evidence


class Action(Strict):
    name: str
    arguments: dict
    call_id: str = ""


class DomainError(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def result(code: str, data=None, *, ok=True, retryable=False):
    return {"ok": ok, "code": code, "data": data, "retryable": retryable}
