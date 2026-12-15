"""Streamlit workspace for reviewing recruiting mail, application history and schedules."""

from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import streamlit as st

from .agent import ModelClient, ModelError, run_agent
from .calendar_export import OPEN_TASKS, agenda, calendar_bytes
from .config import Settings
from .export import application_rows, workbook_bytes
from .fixtures import walkthrough
from .gmail import GmailError
from .mailbox import sync_mailbox
from .outlook import OutlookError
from .schemas import DomainError, Email
from .service import Service, role_label
from .storage import Store, now, uid
from .tools import ToolRunner

STAGES = ["submitted", "hr_call", "interview", "offered", "declined"]
MEETING_STATES = [*OPEN_TASKS, "confirmed", "cancelled", "completed"]
DEMO_CLOCK = datetime(2027, 2, 12, 12, tzinfo=timezone.utc)
VIEWS = ["Applications", "Schedule", "Needs review", "Email inbox", "Run trace", "Setup"]


def label(value):
    return {"hr_call": "HR call", "needs_review": "Needs review"}.get(
        value, str(value).replace("_", " ").capitalize()
    )


def app_name(app):
    return " · ".join(filter(None, [app["company"], role_label(app), app["requisition_id"]]))


def local_time(value, zone):
    if not value:
        return "Unknown"
    dt = datetime.fromisoformat(value) if isinstance(value, str) else value
    return dt.astimezone(zone).strftime("%b %d, %Y · %I:%M %p %Z")


def demo_store():
    # Each browser session owns a temporary directory. Reset never touches user data.
    if "demo_dir" not in st.session_state:
        st.session_state.demo_dir = TemporaryDirectory(prefix="applytrack-demo-")
    return Store(Path(st.session_state.demo_dir.name) / "agent-demo.db")


def reset_demo():
    directory = st.session_state.pop("demo_dir", None)
    if directory:
        directory.cleanup()
    st.session_state.pop("last_demo", None)
    st.session_state.pop("last_event", None)
    st.session_state["view"] = "Applications"


def show_watch(store, cfg, zone):
    from .scheduler import watch_status

    state = watch_status(store, cfg) or {}
    st.caption("Scheduled sync · " + label(state.get("state") or "idle"))
    if state.get("last_cycle_at"):
        st.caption("Last cycle " + local_time(state["last_cycle_at"], zone))
        st.caption(
            f"{state.get('added', 0)} imported · {state.get('processed', 0)} processed · "
            f"{state.get('failed', 0)} failed"
        )
    if state.get("next_run_at"):
        st.caption("Next cycle " + local_time(state["next_run_at"], zone))
    if state.get("error"):
        st.warning(state["error"])


def main():
    st.set_page_config(page_title="ApplyTrack", layout="wide")
    st.markdown(
        """<style>
        .stMainBlockContainer{max-width:1380px;padding-top:4rem;padding-bottom:3rem}
        h1,h2,h3{letter-spacing:0!important} h1{font-size:2rem!important}
        [data-testid="stSidebar"] [data-testid="stRadio"] label{padding-block:.28rem}
        [data-testid="stMetricValue"]{font-size:1.7rem;font-weight:600}
        [data-testid="stBaseButton-primary"]{background:#096960;border-color:#096960;color:#fff}
        [data-testid="stBaseButton-primary"]:hover{background:#07544e;border-color:#07544e}
        [data-testid="stBaseButton-primary"]:disabled{background:#7e9693;border-color:#7e9693}
        [data-testid="stMetric"]{border-left:3px solid #4f988c;padding-left:1rem}
        [data-testid="stVerticalBlockBorderWrapper"],button{border-radius:7px}
        [data-testid="stCaptionContainer"]{overflow-wrap:anywhere}
        </style>""",
        unsafe_allow_html=True,
    )
    cfg = Settings.load()
    try:
        zone = ZoneInfo(cfg.timezone)
    except (ZoneInfoNotFoundError, ValueError):
        st.warning("Unknown display time zone. All dates below use UTC.")
        zone = ZoneInfo("UTC")
        cfg.timezone = "UTC"
    with st.sidebar:
        st.title("ApplyTrack")
        mode = st.radio("Workspace", ["Agent demo", "Sample walkthrough", "My mailbox"], key="mode")
        if mode == "Agent demo":
            store = demo_store()
            st.caption("Recorded model actions · Synthetic inbox")
            st.caption("Demo date · February 12, 2027")
        elif mode == "Sample walkthrough":
            store = Store(cfg.runtime / "walkthrough.db")
            st.caption("Scripted examples · No model calls")
        else:
            store = Store(cfg.db)
            st.caption(
                "Read-only "
                + cfg.mail_provider.title()
                + " · "
                + (cfg.gmail_folder if cfg.mail_provider == "gmail" else ", ".join(cfg.folders))
            )
            st.caption("Since " + (cfg.gmail_since if cfg.mail_provider == "gmail" else cfg.since))
            show_watch(store, cfg, zone)
        st.divider()
        view = st.radio("View", VIEWS, key="view")
        st.caption("Display time zone · " + cfg.timezone)
    at = DEMO_CLOCK if mode == "Agent demo" else datetime.now(timezone.utc)
    title, controls = st.columns([4, 6], vertical_alignment="center")
    title.title(view)
    with controls:
        if mode == "Agent demo":
            play, reset = st.columns([3, 2])
            last = st.session_state.get("last_demo")
            if play.button(
                "Process next email",
                type="primary",
                icon=":material/play_arrow:",
                disabled=bool(last and last.get("remaining") == 0),
                width="stretch",
            ):
                from .demo import advance_demo

                st.session_state.last_demo = advance_demo(store)
            reset.button("Reset demo", icon=":material/restart_alt:", on_click=reset_demo, width="stretch")
        elif mode == "Sample walkthrough":
            if st.button("Load sample walkthrough", type="primary", icon=":material/play_arrow:"):
                walkthrough(store)
        else:
            live_controls(store, cfg)

    apps = store.objects("applications")
    meetings = store.objects("meetings")
    reviews = [r for r in store.objects("reviews") if r["status"] == "open"]
    upcoming, pending = agenda(apps, meetings, at=at)
    if mode == "Agent demo":
        last = st.session_state.get("last_demo")
        if last:
            message = f"{label(last['status'])} · {last['subject']} · {last['remaining']} remaining"
            if last["status"] in {"needs_review", "failed", "retryable_error"}:
                st.warning(message)
            else:
                st.success(message)
        else:
            st.caption(
                "Recorded model actions · Two applications at one company, an interview and a change of plans."
            )
    if event := st.session_state.pop("last_event", None):
        st.success(event)
    for col, (name, value) in zip(
        st.columns(4),
        (
            ("Applications", len(apps)),
            ("Upcoming", len(upcoming)),
            ("Scheduling", len(pending)),
            ("Needs review", len(reviews)),
        ),
        strict=True,
    ):
        col.metric(name, value)
    st.divider()
    if view == "Applications":
        show_tracker(store, cfg, apps, meetings, zone, at, mode)
    elif view == "Schedule":
        show_schedule(apps, meetings, upcoming, pending, zone, at)
    elif view == "Needs review":
        show_reviews(store, reviews, apps, meetings, zone)
    elif view == "Email inbox":
        show_mail(store, zone, mode)
    elif view == "Run trace":
        show_trace(store, zone)
    else:
        show_setup(cfg)


def live_controls(store, cfg):
    sync, process = st.columns(2)
    if sync.button("Sync " + cfg.mail_provider.title(), icon=":material/sync:", width="stretch"):
        try:
            with st.spinner("Reading selected mail folders…"):
                report = sync_mailbox(store, cfg)
            st.success(f"{report['added']} new messages saved.")
            if not report.get("complete", True):
                st.info("More messages remain in this batch. Sync again to continue.")
        except (OutlookError, GmailError, ValueError) as exc:
            st.error(str(exc))
    if process.button(
        "Run live agent",
        type="primary",
        icon=":material/play_arrow:",
        width="stretch",
        help="Send up to 20 pending messages and relevant history to the configured model.",
    ):
        try:
            client = ModelClient(cfg)
            with st.status("Processing pending messages…", expanded=True) as status:
                rows = store.emails(["pending", "retryable_error", "processing"])[:20]
                for row in rows:
                    result = run_agent(store, row["key"], cfg, client=client)
                    st.text(row["data"]["subject"] + " · " + label(result["status"]))
                    if result["status"] == "retryable_error":
                        st.warning(result.get("reason", "Model unavailable. Retry later."))
                        break
                status.update(label="Batch finished" if rows else "No pending messages", state="complete")
        except ModelError as exc:
            st.error(str(exc))


def show_tracker(store, cfg, apps, meetings, zone, at, mode):
    filters, download = st.columns([5, 2], vertical_alignment="bottom")
    stages = filters.multiselect("Filter by stage", STAGES, format_func=label, placeholder="All stages")
    download.download_button(
        "Export Excel",
        workbook_bytes(store, cfg.timezone, at=at),
        "applytrack.xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        icon=":material/download:",
        disabled=not apps,
        width="stretch",
        help="All applications, meetings and reviews",
    )
    visible = [a for a in apps if not stages or a["stage"] in stages]
    rows = [r for r in application_rows(store, cfg.timezone, at=at) if not stages or r["Stage"] in stages]
    if not rows:
        st.info("No applications match this filter." if apps else "No applications yet.")
    elif visible:
        fields = ["Company", "Role", "Req ID", "Stage", "Next confirmed meeting", "Action needed"]
        if mode == "My mailbox":
            fields.append("Evidence link")
        table = [{k: label(r[k]) if k == "Stage" else r[k] for k in fields} for r in rows]
        st.dataframe(
            table,
            hide_index=True,
            width="stretch",
            column_config={"Evidence link": st.column_config.LinkColumn("Email", display_text="Open")},
        )
        if any(not a["role"] for a in visible):
            st.caption("Some submitted applications need a job title. You can confirm the role below.")
        selected = st.selectbox("Inspect an application", visible, format_func=app_name)
        if not selected["role"]:
            complete_role(store, selected)
        left, right = st.columns([1, 1])
        with left:
            st.subheader("Meeting history")
            related = [m for m in meetings if m["application_id"] == selected["id"]]
            if not related:
                st.caption("No meetings recorded.")
            for m in related:
                st.text(m["label"] + " · " + label(m["status"]))
                if m.get("time") and m["status"] == "confirmed":
                    st.write(local_time(m["time"]["utc"], zone))
                if m.get("previous_time"):
                    st.caption("Previously " + local_time(m["previous_time"]["utc"], zone))
                st.text(m["evidence"]["quote"])
        with right:
            st.subheader("Evidence timeline")
            events = [e for e in store.objects("events") if e["application_id"] == selected["id"]]
            for i, e in enumerate(reversed(events)):
                heading = f"{label(e['after']['stage'])} · {label(e['source'])} · {local_time(e['after']['effective_at'], zone)}"
                with st.expander(heading, expanded=i == 0):
                    st.text(e["status_evidence"]["quote"])
                    st.caption(e["reason"])
                    if e.get("identity_enriched"):
                        st.text("Role confirmed · " + role_label(e["after"]))
    if mode != "Agent demo":
        add_application(store)


def add_application(store):
    with st.expander("Add an application without a confirmation email"):
        mailboxes = sorted(
            {r["mailbox"] for r in store.emails()}
            | {r["mailbox"] for r in store.objects("cursors") if r.get("mailbox")}
        )
        if not mailboxes:
            st.caption("Sync or import mail to select an account.")
            return
        with st.form("manual_application"):
            mailbox = st.selectbox("Mailbox", mailboxes)
            company = st.text_input("Company", key="manual_company").strip()
            role = st.text_input("Role", key="manual_role").strip()
            req = st.text_input("Requisition ID", key="manual_req").strip()
            submitted = st.form_submit_button("Record submitted application")
        if not submitted:
            return
        if not company or not role:
            st.error("Company and role are required.")
            return
        body = f"I submitted an application to {company} for {role}. Requisition: {req}."
        key, _ = store.ingest(
            Email(
                id=uid("manual"),
                mailbox=mailbox,
                provider="manual",
                thread_id=uid("manual-thread"),
                sender="User-entered record",
                subject="Manual application",
                body=body,
                sent_at=now(),
                received_at=now(),
            )
        )
        store.review(key, "Verify this manually entered application before saving.")
        apply_review(
            store,
            Service(store, key, human=True),
            {
                "company": company,
                "role": role,
                "requisition_id": req,
                "stage": "submitted",
                "identity_evidence": [{"message_id": key, "quote": body}],
                "status_evidence": {"message_id": key, "quote": body},
                "reason": "User entered the application from personal records.",
            },
        )


def complete_role(store, app):
    with st.form("complete-role-" + app["id"]):
        role = st.text_input("Job title")
        req = st.text_input(
            "Requisition ID (optional)", value=app["requisition_id"], disabled=bool(app["requisition_id"])
        )
        note = st.text_input(
            "How you verified the role", value="I confirmed the role from my application records."
        )
        save = st.form_submit_button("Save role")
    if save:
        if not role.strip():
            st.error("Enter a job title or leave the application pending.")
            return
        key = app["source_email"]
        email = store.get_email(key)["data"]
        quote = (email["subject"] + "\n" + email["body"])[:6000]
        apply_review(
            store,
            Service(store, key, human=True),
            {
                "application_id": app["id"],
                "expected_version": app["version"],
                "company": app["company"],
                "role": role,
                "requisition_id": req,
                "stage": app["stage"],
                "identity_evidence": [{"message_id": key, "quote": quote}],
                "status_evidence": {"message_id": key, "quote": quote},
                "reason": note,
            },
        )


def show_schedule(apps, meetings, upcoming, pending, zone, at):
    title, export = st.columns([5, 2], vertical_alignment="center")
    title.subheader("Confirmed appointments")
    export.download_button(
        "Download calendar (.ics)",
        calendar_bytes(apps, meetings, at=at),
        "applytrack.ics",
        "text/calendar",
        disabled=not upcoming,
        width="stretch",
        icon=":material/calendar_month:",
        help="A snapshot of upcoming confirmed appointments with UTC start times.",
    )
    st.caption(f"Times shown in {zone.key}. Calendar imports are one-time snapshots.")
    if not upcoming:
        st.info("No upcoming appointments confirmed.")
    for start, app, meeting in upcoming:
        with st.container(border=True):
            a, b = st.columns([3, 4])
            a.subheader(start.astimezone(zone).strftime("%a, %b %d · %I:%M %p %Z"))
            a.caption(meeting["label"] + " · " + label(meeting["kind"]))
            b.text(app_name(app))
            b.caption("Confirmed · " + start.strftime("%Y-%m-%d %H:%M UTC"))
            if meeting.get("previous_time"):
                st.caption("Previous start · " + local_time(meeting["previous_time"]["utc"], zone))
            with st.expander("Appointment evidence"):
                st.text(meeting["evidence"]["quote"])
                if meeting["time"].get("source") == "human_clarification":
                    st.caption("Time confirmed by the reviewer.")
    st.subheader("Waiting for a time")
    if not pending:
        st.caption("No open scheduling requests.")
    for app, meeting in pending:
        with st.container(border=True):
            st.text(app_name(app) + " · " + meeting["label"])
            st.write(OPEN_TASKS[meeting["status"]])
            st.text(meeting["evidence"]["quote"])


def show_source(email, zone):
    st.caption(local_time(email["sent_at"], zone))
    st.text(email["sender"] + "\n" + email["subject"])
    st.text(email["body"])


def show_reviews(store, reviews, apps, meetings, zone):
    if not reviews:
        st.info("No messages need review.")
        return
    sources = {r["email_key"]: store.get_email(r["email_key"])["data"] for r in reviews}
    review = st.selectbox("Review item", reviews, format_func=lambda r: sources[r["email_key"]]["subject"])
    key = review["email_key"]
    email = sources[key]
    st.warning(review["reason"])
    left, right = st.columns([5, 6], gap="large")
    service = Service(store, key, human=True)
    thread = service.read_thread()
    quote = (email["body"] or email["subject"])[:6000]
    with left:
        st.subheader("Source email")
        show_source(email, zone)
        for previous in thread:
            if previous["message_id"] != key:
                with st.expander("Earlier email · " + previous["subject"]):
                    show_source(previous, zone)
        with st.expander("Dismiss as irrelevant"):
            reason = st.text_input("Reason for dismissal", key="dismiss-" + key)
            if st.button("Mark as ignored", disabled=not reason.strip()):
                apply_review(
                    store,
                    service,
                    {"reason": reason, "evidence": {"message_id": key, "quote": quote}},
                    action="ignore_message",
                )

    candidates = [a for a in apps if a["mailbox"] == email["mailbox"]]
    candidates.sort(key=lambda a: a["id"] not in review["candidate_ids"])
    with right:
        st.subheader("Verify the match")
        for app in candidates:
            if app["id"] in review["candidate_ids"]:
                st.text(app_name(app) + " · " + label(app["stage"]))
        selected = st.selectbox(
            "Application",
            [*candidates, "new"],
            index=None,
            format_func=lambda a: "Create new application" if a == "new" else app_name(a),
            placeholder="Select a verified match or create a record",
            key="match-" + key,
        )
        if selected is None:
            return
        app = {} if selected == "new" else selected
        form_id = key + "-" + app.get("id", "new") + "-" + str(app.get("version", 0))
        proposal = review.get("proposal") or {}
        details = proposal.get("meeting") or {}
        include = st.toggle("Include a meeting update", value=bool(details), key="include-" + form_id)
        existing = {}
        if include:
            related = [m for m in meetings if m["application_id"] == app.get("id")]
            existing = st.selectbox(
                "Meeting",
                [{}, *related],
                format_func=lambda m: m["label"] + " · " + label(m["status"]) if m else "New meeting",
                key="meeting-" + form_id,
            )
            form_id += "-" + existing.get("id", "new")
        with st.form("review-" + form_id):
            company = st.text_input(
                "Company", app.get("company", proposal.get("company", "")), disabled=bool(app)
            )
            role = st.text_input(
                "Role", app.get("role") or proposal.get("role", ""), disabled=bool(app.get("role"))
            )
            locked_req = bool(app.get("role") or app.get("requisition_id"))
            req = st.text_input(
                "Requisition ID",
                app["requisition_id"] if locked_req else proposal.get("requisition_id", ""),
                disabled=locked_req,
            )
            stage = proposal.get("stage") or app.get("stage") or "submitted"
            stage = st.selectbox("Verified stage", STAGES, index=STAGES.index(stage), format_func=label)
            status_quote = st.text_area(
                "Exact status quote", (proposal.get("status_evidence") or {}).get("quote") or quote
            )
            identity = st.text_area("Exact identity quote from this thread", quote)
            meeting, clarified = None, ""
            if include:
                kinds = ["interview", "hr_call"]
                kind = existing.get("kind") or details.get("kind") or "interview"
                kind = st.selectbox(
                    "Meeting type", kinds, index=kinds.index(kind), format_func=label, disabled=bool(existing)
                )
                name = st.text_input(
                    "Meeting label", existing.get("label") or details.get("label") or "Round 1"
                )
                status = st.selectbox(
                    "Scheduling status",
                    MEETING_STATES,
                    format_func=label,
                    index=MEETING_STATES.index(details.get("status") or "scheduling_needed"),
                )
                evidence = st.text_area(
                    "Exact meeting quote", (details.get("evidence") or {}).get("quote") or quote
                )
                clarified = st.text_input(
                    "Independently confirmed time (optional)",
                    placeholder="February 17, 2027 at 2 PM EST",
                    help="Only use this for a confirmed time you verified separately. Include the date and time zone.",
                )
                meeting = {
                    "meeting_id": existing.get("id"),
                    "kind": kind,
                    "label": name,
                    "status": status,
                    "evidence": {"message_id": key, "quote": evidence},
                }
            note = st.text_input("How did you verify this update?")
            save = st.form_submit_button("Save reviewed update", type="primary")
        if save:
            if not note.strip():
                st.error("Describe the evidence for your decision.")
                return
            original = next(
                (m["message_id"] for m in thread if identity in m["subject"] + "\n" + m["body"]), key
            )
            apply_review(
                store,
                service,
                {
                    "application_id": app.get("id"),
                    "expected_version": app.get("version"),
                    "company": company,
                    "role": role,
                    "requisition_id": req,
                    "stage": stage,
                    "identity_evidence": [{"message_id": original, "quote": identity}],
                    "status_evidence": {"message_id": key, "quote": status_quote},
                    "reason": note,
                    "meeting": meeting,
                },
                clarified,
                note,
            )


def apply_review(store, service, payload, clarified_time="", explanation="", *, action="propose_update"):
    run = store.new_run(service.key, "human_review", "human")
    service.run_id = run["id"]
    runner = ToolRunner(service)
    meeting = payload.get("meeting")
    if meeting and meeting["status"] == "confirmed":
        if clarified_time.strip():
            try:
                proof = service.human_time(clarified_time, explanation)
                out = {"ok": True, "code": "normalized", "data": {"normalized_time_id": proof}}
            except DomainError as exc:
                out = {"ok": False, "code": exc.code, "data": {"message": str(exc)}}
            store.trace(
                run["id"],
                {"name": "human_time_clarification", "text": clarified_time, "explanation": explanation},
                out,
            )
        else:
            out = runner.execute("normalize_datetime", {"evidence": meeting["evidence"]})
        if not out["ok"]:
            st.error(observation_summary(out))
            run.update(status="invalid_review", finished_at=now())
            store.save_run(run)
            return
        meeting["normalized_time_id"] = out["data"]["normalized_time_id"]
    out = runner.execute(action, payload)
    run.update(status=out["code"], finished_at=now())
    store.save_run(run)
    if out["ok"]:
        st.session_state.last_event = observation_summary(out)
        st.rerun()
    st.error(observation_summary(out))


def show_mail(store, zone, mode):
    rows = store.emails()[::-1]
    if not rows:
        st.info("No messages in this workspace.")
        return
    statuses = sorted({r["status"] for r in rows})
    filters = st.multiselect("Email status", statuses, format_func=label)
    options = [r for r in rows if not filters or r["status"] in filters]
    row = st.selectbox(
        "Message", options, format_func=lambda r: label(r["status"]) + " · " + r["data"]["subject"]
    )
    show_source(row["data"], zone)
    if row["error"]:
        st.text(row["error"])
    if mode == "My mailbox" and row["status"] in {"failed", "retryable_error"}:
        if st.button("Queue for retry", icon=":material/refresh:"):
            store.status(row["key"], "pending")
            st.rerun()


def observation_summary(out):
    code = out.get("code", "")
    data = out.get("data") or {}
    if code == "candidates":
        if not data:
            return "No matching applications"
        return " / ".join(role_label(a) + " (" + label(a["stage"]) + ")" for a in data)
    if code == "thread":
        return f"{len(data)} message(s) in this thread"
    if not isinstance(data, dict):
        return str(data)
    if code == "application":
        app = data["application"]
        return f"{role_label(app)} · {label(app['stage'])} · {len(data['meetings'])} meeting(s)"
    if code == "normalized":
        return str(data.get("utc", "Time verified by reviewer"))
    if code == "applied" and data.get("verified"):
        app = data["application"]
        summary = f"Verified · {role_label(app)} · {label(app['stage'])}"
        if data.get("meeting"):
            summary += " · " + label(data["meeting"]["status"])
        return summary
    if code == "already_applied":
        return "Already recorded. No new update."
    if code == "ignored":
        return "Ignored · " + data["reason"]
    if code == "invalid_arguments" and data.get("errors"):
        error = data["errors"][0]
        return " / ".join(map(str, error["loc"])) + " · " + error["msg"]
    return data.get("message") or data.get("reason") or label(code)


def show_trace(store, zone):
    runs = store.objects("runs")[::-1]
    if not runs:
        st.info("No runs recorded.")
        return
    mail = {r["key"]: r["data"] for r in store.emails()}
    run = st.selectbox(
        "Run",
        runs,
        key="trace-" + runs[0]["id"],
        format_func=lambda r: (
            label(r["status"])
            + " · "
            + mail[r["email_key"]]["subject"]
            + " · "
            + local_time(r["started_at"], zone)
        ),
    )
    steps = store.traces(run["id"])
    mode = "Recorded model actions" if run["mode"] == "recorded_demo" else label(run["mode"])
    st.caption(f"{mode} · {run['model']} · {len(steps)} tool calls · {label(run['status'])}")
    if steps:
        rows = [
            {
                "Step": i,
                "Tool": s["action"].get("name", "Model"),
                "Result": label(s["observation"].get("code", "unknown")),
                "Observation": observation_summary(s["observation"]),
            }
            for i, s in enumerate(steps, 1)
        ]
        st.table(rows)
        reason = steps[-1]["action"].get("arguments", {}).get("reason")
        if reason:
            st.text(reason)
    if reason := run.get("result", {}).get("reason"):
        st.warning(reason)
    with st.expander("Source email"):
        show_source(mail[run["email_key"]], zone)
    with st.expander("Tool arguments and raw results"):
        for i, step in enumerate(steps, 1):
            st.caption(f"{i} · {step['action'].get('name', 'Model')}")
            st.json(step, expanded=2)
        st.json(run, expanded=False)


def show_setup(cfg):
    st.subheader("Live connections")
    auth = (
        bool(cfg.gmail_address and cfg.gmail_app_password)
        if cfg.mail_provider == "gmail"
        else bool(cfg.client_id)
    )
    st.table(
        [
            {
                "Service": cfg.mail_provider.title(),
                "Configuration": "Read-only email",
                "Settings": "Present" if auth else "Missing mailbox credentials",
            },
            {
                "Service": cfg.provider,
                "Configuration": cfg.model or "No model selected",
                "Settings": "Present" if cfg.model and cfg.api_key else "Missing model or API key",
            },
        ]
    )
    st.caption("Configuration checks only. Connection tests are separate.")
    st.write(
        "Live processing sends email content and relevant application history to the configured model provider."
    )
    st.write(
        "The demo and sample workspaces use local examples. Neither connects to a mailbox or model service."
    )
