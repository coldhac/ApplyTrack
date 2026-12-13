import json

import streamlit as st

from .agent import ModelClient, ModelError, run_agent
from .config import Settings
from .export import application_rows, workbook_bytes
from .fixtures import walkthrough
from .gmail import GmailError
from .mailbox import sync_mailbox
from .outlook import OutlookError
from .service import Service, role_label
from .storage import Store, now
from .tools import ToolRunner


def main():
    st.set_page_config(page_title="ApplyTrack", page_icon="✉️", layout="wide")
    st.markdown(
        """<style>
    .stApp {background:#f5f7f8;} [data-testid="stMetric"] {background:white;border:1px solid #dbe5e8;
    border-radius:12px;padding:18px;} h1 {letter-spacing:-1.5px;color:#123847;}
    [data-testid="stSidebar"] {background:#e8f0f2;} .stButton button {border-radius:8px;}
    </style>""",
        unsafe_allow_html=True,
    )
    cfg = Settings.load()
    with st.sidebar:
        st.markdown("### ✉ ApplyTrack")
        mode = st.radio(
            "Workspace",
            ["Sample walkthrough", "My mailbox"],
            help="Sample data is kept in a separate database.",
        )
        if mode == "Sample walkthrough":
            cfg.db = str(cfg.runtime / "walkthrough.db")
        st.caption(f"Local database: {cfg.db}")
        if mode == "Sample walkthrough":
            st.info("Synthetic emails + authored tool calls. This walkthrough does not use a language model.")
        else:
            st.caption(f"Read-only {cfg.mail_provider.title()} · local tracker")
            st.caption(
                "Folders: " + (cfg.gmail_folder if cfg.mail_provider == "gmail" else ", ".join(cfg.folders))
            )
            st.caption("Sync since: " + (cfg.gmail_since if cfg.mail_provider == "gmail" else cfg.since))
            st.caption("Email content is sent to your configured model endpoint only when you run the agent.")
        page = st.radio(
            "View",
            ["Applications", "Needs review", "Email inbox", "Run trace", "Setup"],
            label_visibility="collapsed",
        )
    store = Store(cfg.db)
    st.title("Your next opportunity, in view.")
    st.caption("ApplyTrack / Email-backed application tracking")
    a, b, c = st.columns([2, 1, 1])
    with a:
        if mode == "Sample walkthrough":
            if st.button("Load sample walkthrough", type="primary"):
                walkthrough(store)
                st.rerun()
        else:
            if st.button(f"Sync {cfg.mail_provider.title()}", type="primary"):
                try:
                    with st.spinner("Reading selected mail folders…"):
                        report = sync_mailbox(store, cfg)
                    st.success(f"Saved {report['added']} new email versions. Run the agent to process them.")
                    if not report.get("complete", True):
                        st.info("More mail remains. Sync again to continue the next batch before processing.")
                except (OutlookError, GmailError, ValueError) as exc:
                    st.error(str(exc))
    with b:
        if st.button("Run live agent", disabled=not bool(cfg.model)):
            try:
                client = ModelClient(cfg)
                with st.status("Processing up to 20 pending emails…", expanded=True) as status:
                    for row in store.emails(["pending", "retryable_error", "processing"])[:20]:
                        out = run_agent(store, row["key"], cfg, client=client)
                        st.write(row["data"]["subject"], "→", out["status"])
                    status.update(label="Batch finished", state="complete")
            except ModelError as exc:
                st.error(str(exc))
    with c:
        st.download_button(
            "Export Excel",
            workbook_bytes(store, cfg.timezone),
            "applytrack.xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    apps = store.objects("applications")
    reviews = [r for r in store.objects("reviews") if r["status"] == "open"]
    metrics = st.columns(4)
    for column, title, value in zip(
        metrics,
        ["Applications", "In conversation", "Offers", "Needs review"],
        [
            len(apps),
            sum(a["stage"] in {"hr_call", "interview"} for a in apps),
            sum(a["stage"] == "offered" for a in apps),
            len(reviews),
        ],
        strict=True,
    ):
        column.metric(title, value)
    st.divider()
    if page == "Applications":
        st.subheader("Application tracker")
        role_missing = [app for app in apps if not app["role"]]
        if role_missing:
            st.info(
                f"{len(role_missing)} submitted application(s) need a job title. Select a record below to complete it, or let a later email in the same thread supply the role."
            )
        with st.expander("Add an application without a confirmation email"):
            mailboxes = sorted(
                {r["mailbox"] for r in store.emails()} | {r["mailbox"] for r in store.objects("cursors")}
            )
            if not mailboxes:
                st.caption(
                    "Sync your mailbox or load the sample first to establish the account for this record."
                )
            else:
                with st.form("manual_application"):
                    mailbox = st.selectbox("Mailbox", mailboxes)
                    company = st.text_input("Company", key="manual_company")
                    role = st.text_input("Role", key="manual_role")
                    req = st.text_input("Requisition ID", key="manual_req")
                    submitted = st.form_submit_button("Record submitted application")
                if submitted:
                    from .schemas import Email
                    from .storage import uid

                    if not company.strip() or not role.strip():
                        st.error("Company and role are required.")
                    else:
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
                                "reason": "User-entered application; no employer confirmation email.",
                            },
                        )
        stages = st.multiselect(
            "Filter by stage", ["submitted", "hr_call", "interview", "offered", "declined"]
        )
        rows = [r for r in application_rows(store, cfg.timezone) if not stages or r["Stage"] in stages]
        if not rows:
            st.info("Load the sample walkthrough, or sync and process your recruiting emails to get started.")
        else:
            st.dataframe(
                rows,
                hide_index=True,
                width="stretch",
                column_config={
                    "Application ID": None,
                    "Evidence link": st.column_config.LinkColumn("Source email"),
                },
            )
            selected = st.selectbox(
                "Inspect an application",
                apps,
                format_func=lambda a: f"{a['company']} · {role_label(a)} · {a['requisition_id']}",
            )
            if selected:
                if not selected["role"]:
                    with st.form("complete-role-" + selected["id"]):
                        st.markdown("**Complete application identity**")
                        completed_role = st.text_input("Job title")
                        completed_req = st.text_input(
                            "Requisition ID (optional)", value=selected["requisition_id"]
                        )
                        explanation = st.text_input(
                            "How you know this is the right role",
                            value="I confirmed the role from my application records.",
                        )
                        save_role = st.form_submit_button("Save role")
                    if save_role:
                        if not completed_role.strip():
                            st.error("Enter the actual role; otherwise keep it pending.")
                        else:
                            source_key = selected["source_email"]
                            source = store.get_email(source_key)["data"]
                            quote = (source["subject"] + "\n" + source["body"])[:6000]
                            apply_review(
                                store,
                                Service(store, source_key, human=True),
                                {
                                    "application_id": selected["id"],
                                    "expected_version": selected["version"],
                                    "company": selected["company"],
                                    "role": completed_role,
                                    "requisition_id": completed_req,
                                    "stage": selected["stage"],
                                    "identity_evidence": [{"message_id": source_key, "quote": quote}],
                                    "status_evidence": {"message_id": source_key, "quote": quote},
                                    "reason": explanation,
                                },
                            )
                left, right = st.columns([1, 1])
                with left:
                    st.markdown("**Meetings**")
                    for m in store.objects("meetings"):
                        if m["application_id"] == selected["id"]:
                            with st.container(border=True):
                                st.write(m["label"], "—", m["status"])
                                st.write((m.get("time") or {}).get("local", "Time not confirmed"))
                                st.caption(m["evidence"]["quote"])
                with right:
                    st.markdown("**Evidence timeline**")
                    for e in store.objects("events"):
                        if e["application_id"] == selected["id"]:
                            with st.expander(f"{e['after']['stage']} · {e['source']} · {e['at'][:16]}"):
                                st.write(e["reason"])
                                if e.get("identity_enriched"):
                                    st.caption("Role completed: " + role_label(e["after"]))
                                st.text(e["status_evidence"]["quote"])
                                st.caption("Event " + e["id"])
    elif page == "Needs review":
        st.subheader("A little context from you")
        if not reviews:
            st.success("No open reviews.")
        for review in reviews:
            email = store.get_email(review["email_key"])["data"]
            with st.expander(email["subject"] + " — " + review["reason"], expanded=True):
                st.text(email["body"])
                st.caption("Missing: " + ", ".join(review["missing_fields"]))
                render_review(store, review, apps)
    elif page == "Email inbox":
        st.subheader("Imported emails")
        for row in store.emails():
            with st.expander(f"{row['status']} · {row['data']['subject']}"):
                st.caption(row["data"]["sender"] + " · " + row["received_at"])
                st.text(row["data"]["body"])
                if row["error"]:
                    st.warning(row["error"])
                if row["status"] in {"failed", "retryable_error"} and st.button(
                    "Queue retry", key="retry" + row["key"]
                ):
                    store.status(row["key"], "pending")
                    st.rerun()
    elif page == "Run trace":
        st.subheader("What actually happened")
        runs = list(reversed(store.objects("runs")))
        if runs:
            email_rows = {r["key"]: r for r in store.emails()}
            run = st.selectbox(
                "Run",
                runs,
                format_func=lambda r: (
                    f"{email_rows[r['email_key']]['data']['subject']} · {r['status']} · {r['id']}"
                ),
            )
            st.caption("Mode: " + run["mode"] + " · Model: " + run["model"])
            with st.expander("Source email"):
                st.text(email_rows[run["email_key"]]["data"]["body"])
            if run.get("result"):
                st.json(run["result"], expanded=False)
            for n, entry in enumerate(store.traces(run["id"]), 1):
                with st.expander(
                    f"{n}. {entry['action']['name']} → {entry['observation'].get('code', 'format error')}",
                    expanded=True,
                ):
                    left, right = st.columns(2)
                    left.json(entry["action"])
                    right.json(entry["observation"])
            st.json({k: v for k, v in run.items() if k != "result"})
        else:
            st.info("Run the walkthrough or a live agent to inspect tool requests and returned evidence.")
    else:
        st.subheader("Connect when you're ready")
        st.markdown("""1. Configure the model and credentials in your local `.env`.
2. For **personal Gmail**, enable Google 2-Step Verification and create an app password.
3. Set `MAIL_PROVIDER=gmail`, `GMAIL_ADDRESS`, and `GMAIL_APP_PASSWORD`. No Azure or Google Cloud application is needed.
4. Run `applytrack gmail-check` and `applytrack model-check` in a terminal.
5. Select **My mailbox**, click **Sync Gmail**, then **Run live agent**.

Use a dedicated test account. Read-only behavior is enforced by the connector; the app password itself is not a read-only credential.
The app syncs when requested; closing it stops processing. Real email content goes to the configured model only during agent processing.

Outlook remains available with `MAIL_PROVIDER=outlook`, an Entra application and `applytrack outlook-login`.
""")
        st.write("Model configured:", bool(cfg.model), "· Mail provider:", cfg.mail_provider)
        st.write(
            "Gmail address configured:",
            bool(cfg.gmail_address),
            "· Gmail app password configured:",
            bool(cfg.gmail_app_password),
        )
        st.caption("See README.md for setup and sample commands.")


def render_review(store, review, apps):
    key = review["id"]
    email_key = review["email_key"]
    email = store.get_email(email_key)["data"]
    choices = [None] + [a for a in apps if a["mailbox"] == email["mailbox"]]
    selected = st.selectbox(
        "Application",
        choices,
        key="app" + key,
        format_func=lambda a: (
            "Create a new application"
            if a is None
            else f"{a['company']} / {role_label(a)} / {a['requisition_id']}"
        ),
    )
    with st.form("resolve" + key):
        company = st.text_input("Company (as written in the thread)")
        role = st.text_input("Role (as written in the thread)")
        req = st.text_input("Requisition ID (optional)")
        stages = ["submitted", "hr_call", "interview", "offered", "declined"]
        stage = st.selectbox(
            "Verified application stage", stages, index=stages.index(selected["stage"]) if selected else 0
        )
        identity_quote = st.text_area(
            "Exact identity quote from this email or its thread",
            help="Quote the available evidence. Your application selection and explanation supply any missing identity and are recorded as human confirmation.",
        )
        status_quote = st.text_area("Exact status quote from this email")
        note = st.text_input("Why this correction is supported")
        include_meeting = st.checkbox("Include a meeting update")
        existing_meetings = [None] + [
            m for m in store.objects("meetings") if selected and m["application_id"] == selected["id"]
        ]
        selected_meeting = st.selectbox(
            "Meeting", existing_meetings, format_func=lambda m: "New meeting" if m is None else m["label"]
        )
        meeting_kind = st.selectbox("Meeting type", ["interview", "hr_call"])
        meeting_label = st.text_input("Meeting round / label", "Round 1")
        meeting_status = st.selectbox(
            "Scheduling status",
            ["scheduling_needed", "proposed", "confirmed", "reschedule_requested", "cancelled", "completed"],
        )
        meeting_quote = st.text_area("Exact meeting evidence from this email")
        clarified_time = st.text_input(
            "Human-confirmed date/time/zone (optional)",
            help="e.g. December 15, 2026 at 2 PM EST. Only fill this if you obtained the missing information yourself; it is recorded as your clarification.",
        )
        submitted = st.form_submit_button("Save reviewed update")
    if submitted:
        service = Service(store, email_key, human=True)
        thread = service.read_thread()
        evidence_source = next(
            (
                e["message_id"]
                for e in thread
                if identity_quote and identity_quote in e["subject"] + "\n" + e["body"]
            ),
            email_key,
        )
        payload = {
            "application_id": selected["id"] if selected else None,
            "expected_version": selected["version"] if selected else None,
            "company": selected["company"] if selected else company,
            "role": selected["role"] or role if selected else role,
            "requisition_id": selected["requisition_id"] or req if selected else req,
            "stage": stage,
            "identity_evidence": [{"message_id": evidence_source, "quote": identity_quote}],
            "status_evidence": {"message_id": email_key, "quote": status_quote},
            "reason": note,
        }
        if include_meeting:
            payload["meeting"] = {
                "meeting_id": selected_meeting["id"] if selected_meeting else None,
                "kind": meeting_kind,
                "label": meeting_label,
                "status": meeting_status,
                "evidence": {"message_id": email_key, "quote": meeting_quote},
            }
        apply_review(store, service, payload, clarified_time=clarified_time, explanation=note)
    with st.expander("Advanced: review meeting details or edit the saved proposal"):
        proposal = review.get("proposal") or {}
        raw = st.text_area(
            "Proposal JSON", json.dumps(proposal, ensure_ascii=False, indent=2), height=220, key="json" + key
        )
        st.caption(
            "A confirmed meeting's evidence must include an exact date/time/zone. Its time proof is recalculated on save."
        )
        if st.button("Validate and save reviewed proposal", key="advanced" + key):
            service = Service(store, email_key, human=True)
            service.read_thread()
            try:
                payload = json.loads(raw)
                if payload.get("application_id"):
                    app = store.application(payload["application_id"])
                    payload["expected_version"] = app["version"] if app else None
                apply_review(store, service, payload)
            except ValueError:
                st.error("Enter valid JSON.")


def apply_review(store, service, payload, clarified_time="", explanation=""):
    run = store.new_run(service.key, "human_review", "human")
    service.run_id = run["id"]
    runner = ToolRunner(service)
    meeting = payload.get("meeting")
    if meeting and meeting.get("status") == "confirmed":
        if clarified_time:
            from .schemas import DomainError

            try:
                proof_id = service.human_time(clarified_time, explanation)
                out = {"ok": True, "data": {"normalized_time_id": proof_id}}
                store.trace(
                    run["id"],
                    {"name": "human_time_clarification", "text": clarified_time, "explanation": explanation},
                    out,
                )
            except DomainError as exc:
                out = {"ok": False, "data": str(exc)}
        else:
            out = runner.execute("normalize_datetime", {"evidence": meeting["evidence"]})
        if not out["ok"]:
            st.error(out["data"])
            run.update(status="invalid_review", finished_at=now())
            store.save_run(run)
            return
        meeting["normalized_time_id"] = out["data"]["normalized_time_id"]
    out = runner.execute("propose_update", payload)
    run.update(status=out["code"], finished_at=now())
    store.save_run(run)
    if out["ok"]:
        st.success("Saved and verified. Future conflicts with this human correction will require review.")
        st.rerun()
    else:
        st.error(out["data"])
