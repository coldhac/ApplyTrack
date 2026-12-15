"""Read-only calendar snapshots of upcoming, confirmed recruiting appointments."""

from datetime import datetime, timezone
from hashlib import sha256

from .service import role_label

OPEN_TASKS = {
    "scheduling_needed": "Choose a time",
    "proposed": "Confirm a proposed time",
    "reschedule_requested": "Arrange a new time",
}


def agenda(applications, meetings, *, at=None):
    """Return chronological appointments and unresolved scheduling requests separately."""
    at = at or datetime.now(timezone.utc)
    active = {a["id"]: a for a in applications if a["stage"] not in {"declined", "offered"}}
    upcoming, pending = [], []
    for meeting in meetings:
        app = active.get(meeting["application_id"])
        if not app:
            continue
        if meeting["status"] in OPEN_TASKS:
            pending.append((app, meeting))
        if meeting["status"] != "confirmed":
            continue
        try:
            start = datetime.fromisoformat((meeting.get("time") or {}).get("utc", ""))
        except (ValueError, TypeError):
            continue
        if start.tzinfo is not None and start > at:
            upcoming.append((start.astimezone(timezone.utc), app, meeting))
    return sorted(upcoming, key=lambda item: item[0]), pending


def _escape(text):
    # Per RFC 5545, TEXT values escape delimiters and line breaks. No mail-controlled
    # value can begin a new property, and no attendees or booking commands are emitted.
    text = str(text).replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(c for c in text if c == "\n" or (ord(c) >= 32 and ord(c) != 127))
    return text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def _fold(text):
    """Fold after at most 75 UTF-8 octets, never splitting a character."""
    line = bytearray()
    for char in text:
        octets = char.encode("utf-8")
        if len(line) + len(octets) > 75:
            yield bytes(line)
            line = bytearray(b" ")
        line.extend(octets)
    yield bytes(line)


def calendar_bytes(applications, meetings, *, at=None):
    """Export an RFC 5545 snapshot. Include only known start times, without guessing a duration."""
    at = at or datetime.now(timezone.utc)
    upcoming, _ = agenda(applications, meetings, at=at)
    stamp = at.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//ApplyTrack//Interview Calendar//EN"]
    for start, app, meeting in upcoming:
        key = f"{app['id']}/{meeting['id']}".encode()
        title = f"{app['company']} - {meeting['label']} ({role_label(app)})"
        lines.extend(
            [
                "BEGIN:VEVENT",
                f"UID:{sha256(key).hexdigest()[:40]}@applytrack.local",
                f"DTSTAMP:{stamp}",
                start.strftime("DTSTART:%Y%m%dT%H%M%SZ"),
                f"SEQUENCE:{int(app['version'])}",
                "SUMMARY:" + _escape(title),
                "STATUS:CONFIRMED",
                "END:VEVENT",
            ]
        )
    lines.append("END:VCALENDAR")
    return b"".join(folded + b"\r\n" for line in lines for folded in _fold(line))
