"""Conservative date normalization: no default date, timezone, or duration."""

import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dateutil import parser, tz

from .schemas import DomainError

OFFSETS = {"UTC": 0, "GMT": 0, "EST": -5, "EDT": -4, "PST": -8, "PDT": -7}
MONTHS = r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"


def normalize(text: str, sent_at: str):
    if re.search(
        r"\b(?:CST|IST|BST|next\s+(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday))\b", text, re.I
    ):
        raise DomainError(
            "ambiguous_time", "Ambiguous zone or relative day; clarify the exact date and zone."
        )
    zone_match = re.search(
        r"\b(?:America|Europe|Asia|Australia|Pacific|Africa)/[A-Za-z_]+(?:/[A-Za-z_]+)?\b", text
    )
    if zone_match:
        zone = zone_match[0]
        try:
            zone_obj = ZoneInfo(zone)
        except ZoneInfoNotFoundError as exc:
            raise DomainError("invalid_timezone", "Unknown IANA timezone") from exc
    else:
        zone_match = re.search(r"\b(?:UTC|GMT|EST|EDT|PST|PDT)\b|(?<!\d)[+-]\d{2}:\d{2}\b", text)
        if not zone_match:
            raise DomainError("missing_timezone", "No explicit supported timezone in the quoted text.")
        zone = zone_match[0]
        if zone in OFFSETS:
            zone_obj = timezone(timedelta(hours=OFFSETS[zone]))
        else:
            hours, minutes = map(int, zone[1:].split(":"))
            if hours > 14 or minutes > 59:
                raise DomainError("invalid_timezone", "Invalid UTC offset")
            zone_obj = timezone(timedelta(minutes=(hours * 60 + minutes) * (-1 if zone[0] == "-" else 1)))
    dates = re.findall(
        rf"\b\d{{4}}-\d{{2}}-\d{{2}}\b|\b{MONTHS}\s+\d{{1,2}}(?:st|nd|rd|th)?[,]?\s+\d{{4}}\b", text, re.I
    )
    relative = re.search(r"\b(tomorrow|today)\b", text, re.I)
    if len(dates) > 1:
        raise DomainError("multiple_dates", "Quote only the new date; multiple dates need disambiguation.")
    if dates:
        day = parser.parse(dates[0]).date()
    elif relative:
        base = datetime.fromisoformat(sent_at).astimezone(zone_obj).date()
        day = base + timedelta(days=int(relative[0].lower() == "tomorrow"))
    else:
        raise DomainError(
            "missing_date", "Require an explicit date with year, or today/tomorrow with a zone."
        )
    clean = text.replace(zone, " ")
    times = re.findall(r"\b\d{1,2}(?::\d{2})?\s*[AP]M\b|\b\d{1,2}:\d{2}\b(?!\s*[AP]M)", clean, re.I)
    if len(times) != 1:
        raise DomainError("ambiguous_time", "Quote exactly one start time with a date and timezone.")
    clock = parser.parse(times[0]).time()
    naive = datetime.combine(day, clock)
    if not tz.datetime_exists(naive, zone_obj) or tz.datetime_ambiguous(naive, zone_obj):
        raise DomainError(
            "dst_ambiguity", "This local time is nonexistent or occurs twice; request an explicit offset."
        )
    local = naive.replace(tzinfo=zone_obj)
    return {
        "original_text": text,
        "timezone": zone,
        "local": local.isoformat(),
        "utc": local.astimezone(timezone.utc).isoformat(),
    }
