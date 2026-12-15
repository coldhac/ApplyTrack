import argparse
import json
from pathlib import Path

from .agent import ModelClient, ModelError, check_model, run_agent
from .config import Settings
from .export import application_rows, workbook_bytes
from .fixtures import import_mailbox, walkthrough
from .gmail import GmailConnector, GmailError
from .mailbox import sync_mailbox
from .outlook import Auth, OutlookConnector
from .scheduler import WatchBusy, watch, watch_status
from .storage import Store


def main():
    parser = argparse.ArgumentParser(description="ApplyTrack — email application tracking")
    parser.add_argument("--db", help="Separate SQLite database, e.g. runtime/demo.db")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init")
    commands.add_parser("doctor")
    commands.add_parser("model-check", help="Two small billable synthetic model calls; no email access")
    demo = commands.add_parser("walkthrough", help="Authored synthetic tool calls; NO LLM inference")
    demo.add_argument("--file", default="data/synthetic/walkthrough.json")
    load = commands.add_parser("import")
    load.add_argument("file")
    process = commands.add_parser("process")
    process.add_argument("--limit", type=int, default=20)
    commands.add_parser("outlook-login")
    commands.add_parser("outlook-sync")
    commands.add_parser(
        "gmail-check", help="Verify Gmail TLS login and folder access without downloading mail"
    )
    commands.add_parser("gmail-sync", help="Read new Gmail messages via IMAP")
    commands.add_parser("sync", help="Sync the configured MAIL_PROVIDER")
    polling = commands.add_parser("watch", help="Poll Gmail in the foreground. Ctrl+C stops polling.")
    polling.add_argument("--interval", type=int, default=300, help="Seconds between polls (5 to 86400)")
    polling.add_argument("--limit", type=int, default=20, help="Maximum agent runs per poll (1 to 500)")
    polling.add_argument("--once", action="store_true", help="Run one poll, then exit")
    polling.add_argument(
        "--sync-only", action="store_true", help="Import without sending any mail to the model"
    )
    commands.add_parser("watch-status", help="Show the saved status of the configured Gmail watcher")
    commands.add_parser("list")
    export = commands.add_parser("export")
    export.add_argument("file")
    args = parser.parse_args()
    cfg = Settings.load()
    if args.db:
        cfg.db = args.db
    if args.command == "model-check":
        print(json.dumps(check_model(cfg), ensure_ascii=False, indent=2))
        return
    if args.command == "gmail-check":
        print(json.dumps(GmailConnector(cfg).check(), ensure_ascii=False, indent=2))
        return
    store = Store(cfg.db)
    if args.command == "watch":
        try:
            status = watch(
                store,
                cfg,
                interval=args.interval,
                limit=args.limit,
                once=args.once,
                sync_only=args.sync_only,
                emit=lambda report: print(json.dumps(report), flush=True),
            )
        except (WatchBusy, ValueError, GmailError, ModelError) as exc:
            parser.error(str(exc))
        if args.once and status["error"]:
            raise SystemExit(1)
        return
    if args.command == "doctor":
        out = {
            "database": cfg.db,
            "model_provider": cfg.provider,
            "model_name_configured": bool(cfg.model),
            "model_key_configured": bool(cfg.api_key),
            "outlook_client_configured": bool(cfg.client_id),
            "mail_provider": cfg.mail_provider,
            "gmail_address_configured": bool(cfg.gmail_address),
            "gmail_app_password_configured": bool(cfg.gmail_app_password),
            "gmail_folder": cfg.gmail_folder,
            "tenant": cfg.tenant,
            "folders": [cfg.gmail_folder] if cfg.mail_provider == "gmail" else cfg.folders,
            "sync_since": cfg.gmail_since if cfg.mail_provider == "gmail" else cfg.since,
            "note": "Configuration presence only; no credentials are printed or network calls made.",
        }
    elif args.command == "walkthrough":
        out = {"mode": "scripted_walkthrough_NOT_LLM", "results": walkthrough(store, args.file)}
    elif args.command == "import":
        out = {"email_keys": import_mailbox(store, args.file)}
    elif args.command == "process":
        client = ModelClient(cfg)
        out = [
            run_agent(store, row["key"], cfg, client=client)
            for row in store.emails(["pending", "retryable_error", "processing"])[: args.limit]
        ]
    elif args.command == "outlook-login":
        auth = Auth(cfg)
        auth.token(interactive=True)
        out = {"signed_in": True, "mailbox": auth.mailbox_id()}
    elif args.command == "outlook-sync":
        out = OutlookConnector(Auth(cfg)).sync(store, cfg.folders, cfg.since)
    elif args.command == "gmail-sync":
        out = GmailConnector(cfg).sync(store)
    elif args.command == "sync":
        out = sync_mailbox(store, cfg)
    elif args.command == "watch-status":
        out = watch_status(store, cfg)
    elif args.command == "list":
        out = application_rows(store, cfg.timezone)
    elif args.command == "export":
        target = Path(args.file)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(workbook_bytes(store, cfg.timezone))
        out = {"exported": str(target), "verified": True}
    else:
        out = {"database": cfg.db, "initialized": True}
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
