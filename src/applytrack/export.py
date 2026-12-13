from datetime import datetime
from io import BytesIO
from zoneinfo import ZoneInfo

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .service import role_label


def application_rows(store, display_timezone="America/New_York"):
    rows = []
    meetings = store.objects("meetings")
    for app in store.objects("applications"):
        related = [m for m in meetings if m["application_id"] == app["id"]]
        future = sorted(
            [
                m
                for m in related
                if m["status"] == "confirmed"
                and m.get("time")
                and datetime.fromisoformat(m["time"]["utc"]).timestamp() >= datetime.now().timestamp()
            ],
            key=lambda m: m["time"]["utc"],
        )
        upcoming = future[0] if future else None
        local = (
            (
                datetime.fromisoformat(upcoming["time"]["utc"])
                .astimezone(ZoneInfo(display_timezone))
                .strftime("%Y-%m-%d %H:%M %Z")
            )
            if upcoming
            else ""
        )
        pending = [
            m for m in related if m["status"] in {"scheduling_needed", "proposed", "reschedule_requested"}
        ]
        rows.append(
            {
                "Application ID": app["id"],
                "Company": app["company"],
                "Role": role_label(app),
                "Req ID": app["requisition_id"],
                "Stage": app["stage"],
                "Identity": "Complete" if app["role"] else "Role pending",
                "Next confirmed meeting": local,
                "Display timezone": display_timezone,
                "Action needed": ", ".join(
                    (["Add role"] if not app["role"] else []) + [m["status"] for m in pending]
                ),
                "Last update": app["updated_at"],
                "Evidence link": app.get("evidence_link", ""),
            }
        )
    return rows


def workbook_bytes(store, display_timezone="America/New_York"):
    wb = Workbook()
    wb.remove(wb.active)
    apps = application_rows(store, display_timezone)
    meeting_rows = [
        {
            "Meeting ID": m["id"],
            "Application ID": m["application_id"],
            "Kind": m["kind"],
            "Round": m["label"],
            "Status": m["status"],
            "UTC": (m.get("time") or {}).get("utc", ""),
            "Source timezone": (m.get("time") or {}).get("timezone", ""),
            "Evidence": m["evidence"]["quote"],
        }
        for m in store.objects("meetings")
    ]
    review_rows = [
        {"Review ID": r["id"], "Status": r["status"], "Reason": r["reason"], "Email key": r["email_key"]}
        for r in store.objects("reviews")
    ]
    for title, rows, fallback in [
        ("Applications", apps, ["Company", "Role", "Stage"]),
        ("Meetings", meeting_rows, ["Meeting ID", "Status", "UTC"]),
        ("Review", review_rows, ["Review ID", "Status", "Reason"]),
    ]:
        ws = wb.create_sheet(title)
        headers = list(rows[0]) if rows else fallback
        ws.append(headers)
        for row in rows:
            ws.append([row.get(h, "") for h in headers])
        for row in ws:
            for cell in row:
                if isinstance(cell.value, str):
                    cell.data_type = "s"  # Never interpret mail-controlled strings as Excel formulas.
                cell.alignment = Alignment(vertical="top", wrap_text=True)
        for cell in ws[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="163A4A")
        for i, header in enumerate(headers, 1):
            ws.column_dimensions[get_column_letter(i)].width = (
                45 if header in {"Evidence", "Reason", "Role"} else 25
            )
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
    output = BytesIO()
    wb.save(output)
    # Round-trip actual saved cells, not merely the in-memory workbook.
    check = load_workbook(BytesIO(output.getvalue()), data_only=False)
    assert check["Applications"].max_row == len(apps) + 1
    if apps:
        for row, expected in zip(
            check["Applications"].iter_rows(min_row=2, values_only=True), apps, strict=True
        ):
            assert [v or "" for v in row] == [v or "" for v in expected.values()]
    return output.getvalue()
