from datetime import UTC, datetime

from applytrack.calendar_export import agenda, calendar_bytes
from applytrack.export import application_rows

NOW = datetime(2027, 2, 12, tzinfo=UTC)
APP = {
    "id": "a",
    "role": "Engineer",
    "company": "Acme",
    "version": 2,
    "stage": "interview",
    "requisition_id": "123",
    "updated_at": NOW.isoformat(),
}


def meeting(key, status="confirmed", time="2027-02-16T10:00:00-05:00"):
    return {"id": key, "status": status, "application_id": "a", "time": {"utc": time}, "label": "Technical"}


def test_agenda_and_workbook_filter_the_same_meetings():
    meetings = [
        meeting(1),
        meeting(2, "proposed"),
        meeting(3, "scheduling_needed"),
        meeting(4, "cancelled"),
        meeting(5, "completed"),
        meeting(6, "reschedule_requested"),
        meeting(7, time="2027-02-01T10:00:00Z"),
        meeting(8, time="2027-02-16T10:00:00"),
        meeting(9, time="bad date"),
        meeting(10, time="2027-02-16T14:00:00Z"),
    ]
    upcoming, pending = agenda([APP], meetings, at=NOW)
    assert [m["id"] for _, _, m in upcoming] == [10, 1]
    assert [m["id"] for _, m in pending] == [2, 3, 6]
    for stage in ["declined", "offered"]:
        assert agenda([{**APP, "stage": stage}], meetings, at=NOW) == ([], [])

    class Snapshot:
        def objects(self, table):
            return {"applications": [APP], "meetings": meetings}[table]

    row = application_rows(Snapshot(), at=NOW)[0]
    assert row["Next confirmed meeting"] == "2027-02-16 09:00 EST"
    assert "Arrange a new time" in row["Action needed"]
    calendar = calendar_bytes([APP], meetings, at=NOW)
    assert calendar.count(b"BEGIN:VEVENT") == 2
    assert b"DTSTART:20270216T150000Z\r\n" in calendar
    assert b"DTEND:" not in calendar


def test_reschedule_keeps_uid_and_escapes_untrusted_text():
    company = "München" * 18 + "\\,;\r\nATTENDEE:malformed"
    initial = calendar_bytes([{**APP, "company": company}], [meeting(1)], at=NOW)
    updated = calendar_bytes([{**APP, "version": 3}], [meeting(1, time="2027-02-17T11:00:00Z")], at=NOW)
    assert initial.endswith(b"END:VCALENDAR\r\n")
    for line in initial.split(b"\r\n"):
        assert len(line) <= 75
        line.decode("utf-8")
    assert b"\r\nATTENDEE:" not in initial
    assert r"\\\,\;\nATTENDEE" in initial.decode().replace("\r\n ", "")
    assert next(line for line in initial.splitlines() if line.startswith(b"UID:")) in updated
    assert b"SEQUENCE:3" in updated
    assert b"DTSTART:20270217T110000Z" in updated
