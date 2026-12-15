"""Gmail IMAP over TLS. EXAMINE and BODY.PEEK never mark messages read.

UIDVALIDITY + UID track ingestion. Gmail message/thread IDs provide stable identity
across labels and a genuine thread key without guessing from subject lines.
"""

import base64
import imaplib
import re
import ssl
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime

from .outlook import plain
from .schemas import Email
from .storage import digest, dumps, now

MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


class GmailError(Exception):
    pass


class GmailTransientError(GmailError):
    """Connection failures may be retried from the last committed UID."""


def gmail_scope(cfg):
    """A queue is specific to one account, IMAP folder and lower time bound."""
    try:
        since = datetime.fromisoformat(cfg.gmail_since.replace("Z", "+00:00"))
        if since.tzinfo is None:
            raise ValueError("Timezone required")
        since = since.astimezone(timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise GmailError("GMAIL_SINCE must be an ISO date/time with a timezone.") from exc
    mailbox = "gmail:" + cfg.gmail_address
    return digest([mailbox, cfg.gmail_folder, since.isoformat()]), mailbox, since


def init_gmail_queue(store):
    with store.transaction() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS gmail_queue(
            scope TEXT NOT NULL, email_key TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
            newly_stored INTEGER NOT NULL, PRIMARY KEY(scope,email_key))""")


def folder_wire(value):
    """Quote an IMAP modified UTF-7 mailbox name, including non-ASCII labels."""
    if not value or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise GmailError("Invalid Gmail folder name.")
    output, pending = [], []

    def flush():
        if pending:
            encoded = (
                base64.b64encode("".join(pending).encode("utf-16-be")).decode().rstrip("=").replace("/", ",")
            )
            output.append("&" + encoded + "-")
            pending.clear()

    for char in value:
        if 32 <= ord(char) <= 126:
            flush()
            output.append("&-" if char == "&" else char)
        else:
            pending.append(char)
    flush()
    return '"' + "".join(output).replace("\\", "\\\\").replace('"', '\\"') + '"'


def internal_date(metadata):
    match = re.search(
        rb'INTERNALDATE " ?(\d{1,2})-([A-Za-z]{3})-(\d{4}) (\d{2}:\d{2}:\d{2}) ([+-]\d{4})"', metadata
    )
    if not match:
        raise GmailError("Gmail response omitted a valid received timestamp; sync position preserved.")
    day, month, year, clock, offset = [x.decode("ascii") for x in match.groups()]
    try:
        month_number = [m.lower() for m in MONTHS].index(month.lower()) + 1
        return datetime.fromisoformat(
            f"{year}-{month_number:02}-{int(day):02}T{clock}{offset[:3]}:{offset[3:]}"
        ).astimezone(timezone.utc)
    except ValueError as exc:
        raise GmailError("Invalid Gmail received timestamp; sync position preserved.") from exc


def parse_message(metadata, raw, mailbox):
    ids = {name: re.search(name.encode() + rb" (\d+)", metadata) for name in ("X-GM-MSGID", "X-GM-THRID")}
    if not all(ids.values()):
        raise GmailError("Gmail message/thread identifiers are missing; refusing unstable identity.")
    received = internal_date(metadata)
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        body = ""  # Attachment-only messages remain visible but contain no invented body.
    else:
        body = plain({"contentType": part.get_content_subtype(), "content": part.get_content()})
    try:
        sent = parsedate_to_datetime(str(msg.get("Date", "")))
        if sent.tzinfo is None:
            sent = received
    except (ValueError, TypeError, OverflowError):
        sent = received
    message_id = ids["X-GM-MSGID"][1].decode()
    thread_id = ids["X-GM-THRID"][1].decode()
    return Email(
        id=message_id,
        mailbox=mailbox,
        provider="gmail",
        thread_id=thread_id,
        sender=str(msg.get("From", "")),
        subject=str(msg.get("Subject", "")),
        body=body,
        received_at=received.isoformat(),
        sent_at=sent.astimezone(timezone.utc).isoformat(),
        internet_message_id=str(msg.get("Message-ID", "")),
        web_link=f"https://mail.google.com/mail/u/0/#all/{int(thread_id):x}",
    )


class GmailConnector:
    def __init__(self, settings, *, factory=None):
        self.cfg = settings
        self.factory = factory or imaplib.IMAP4_SSL
        if not re.fullmatch(r"[^\s@]+@(?:gmail\.com|googlemail\.com)", settings.gmail_address):
            raise GmailError("Set GMAIL_ADDRESS to your full personal Gmail address in .env.")
        if not settings.gmail_app_password:
            raise GmailError("Set GMAIL_APP_PASSWORD to a Google app password, not your account password.")

    @contextmanager
    def session(self):
        client = None
        try:
            client = self.factory(
                "imap.gmail.com", port=993, ssl_context=ssl.create_default_context(), timeout=30
            )
            status, _ = client.login(self.cfg.gmail_address, self.cfg.gmail_app_password)
            if status != "OK":
                raise GmailError("Gmail sign-in failed. Check your address and app password.")
            status, capabilities = client.capability()
            if status != "OK" or b"X-GM-EXT-1" not in b" ".join(capabilities or []).upper():
                raise GmailError("Server did not advertise Gmail IMAP extensions.")
            yield client
        except imaplib.IMAP4.abort:
            raise GmailTransientError("Gmail disconnected. The last saved sync position is safe.") from None
        except imaplib.IMAP4.error:
            raise GmailError(
                "Gmail IMAP request failed. Check your app password, account access and folder name; saved progress is retained."
            ) from None
        except ssl.SSLCertVerificationError:
            raise GmailError("Gmail TLS certificate verification failed.") from None
        except OSError:
            raise GmailTransientError(
                "Cannot reach Gmail over TLS on port 993. Check network access and retry."
            ) from None
        finally:
            if client is not None:
                try:
                    client.logout()
                except (imaplib.IMAP4.error, OSError):
                    pass

    def check(self):
        with self.session() as client:
            self.select(client)
        return {
            "ok": True,
            "provider": "gmail",
            "folder": self.cfg.gmail_folder,
            "verified": "TLS login and read-only folder access",
            "messages_downloaded": 0,
        }

    def select(self, client):
        status, _ = client.select(folder_wire(self.cfg.gmail_folder), readonly=True)
        if status != "OK":
            raise GmailError("Cannot open the selected Gmail folder. Use INBOX or an IMAP-visible label.")
        _, values = client.response("UIDVALIDITY")
        if not values or not values[0] or not values[0].isdigit():
            raise GmailError("Missing UIDVALIDITY; sync position cannot be trusted.")
        return values[0].decode()

    def sync(self, store):
        cursor_key, mailbox, since = gmail_scope(self.cfg)
        init_gmail_queue(store)
        report = {
            "provider": "gmail",
            "mailbox": mailbox,
            "folder": self.cfg.gmail_folder,
            "added": 0,
            "seen": 0,
            "complete": True,
            "cursor_reset": False,
        }
        with self.session() as client:
            validity = self.select(client)
            cursor = store.cursor(cursor_key)
            # A one-time rescan enrolls messages from pre-scheduler databases. Stable
            # message IDs keep previously processed mail terminal during the rescan.
            report["cursor_reset"] = bool(
                cursor and (cursor["uidvalidity"] != validity or not cursor.get("queue_version"))
            )
            last_uid = int(cursor["last_uid"]) if cursor and not report["cursor_reset"] else 0
            # IMAP SINCE ignores time and timezone; start one day early, then compare exact UTC.
            search_day = since - timedelta(days=int(since.toordinal() > 1))
            date_token = f"{search_day.day:02}-{MONTHS[search_day.month - 1]}-{search_day.year}"
            status, values = client.uid("search", None, "UID", f"{last_uid + 1}:*", "SINCE", date_token)
            if status != "OK":
                raise GmailTransientError("Gmail search failed. The sync position was preserved.")
            try:
                # UID n:* can return an old highest UID when n exceeds mailbox maximum.
                uids = sorted({int(v) for v in (values[0] or b"").split() if int(v) > last_uid})
            except (ValueError, IndexError, TypeError) as exc:
                raise GmailError("Invalid Gmail UID search response; sync position preserved.") from exc
            report["complete"] = len(uids) <= self.cfg.gmail_batch_size
            for message_uid in uids[: self.cfg.gmail_batch_size]:
                status, fetched = client.uid(
                    "fetch", str(message_uid), "(UID X-GM-MSGID X-GM-THRID INTERNALDATE BODY.PEEK[])"
                )
                pieces = [v for v in (fetched or []) if isinstance(v, tuple) and len(v) == 2]
                if status != "OK" or len(pieces) != 1:
                    raise GmailTransientError(
                        "Could not read a Gmail message. The sync position was preserved."
                    )
                metadata, raw = pieces[0]
                returned_uid = re.search(rb"\bUID (\d+)", metadata)
                if not returned_uid or int(returned_uid[1]) != message_uid:
                    raise GmailError("Gmail returned an unexpected message UID; sync stopped.")
                try:
                    email = parse_message(metadata, raw, mailbox)
                except (ValueError, TypeError, LookupError, UnicodeError) as exc:
                    raise GmailError(
                        "Could not decode a Gmail message; sync position retained for retry."
                    ) from exc
                with store.transaction() as c:
                    if datetime.fromisoformat(email.received_at) >= since:
                        key, added = store.insert_email(c, email)
                        c.execute(
                            "INSERT OR IGNORE INTO gmail_queue(scope,email_key,newly_stored) VALUES(?,?,?)",
                            (cursor_key, key, int(added)),
                        )
                        report["added"] += int(added)
                    record = {
                        "key": cursor_key,
                        "mailbox": mailbox,
                        "provider": "gmail",
                        "folder": self.cfg.gmail_folder,
                        "since": since.isoformat(),
                        "uidvalidity": validity,
                        "last_uid": message_uid,
                        "queue_version": 1,
                        "updated_at": now(),
                    }
                    c.execute(
                        "INSERT INTO cursors VALUES(?,?) ON CONFLICT(key) DO UPDATE SET data=excluded.data "
                        "WHERE json_extract(cursors.data,'$.uidvalidity') != ? "
                        "OR json_extract(cursors.data,'$.queue_version') IS NULL "
                        "OR json_extract(cursors.data,'$.last_uid') < ?",
                        (cursor_key, dumps(record), validity, message_uid),
                    )
                report["seen"] += 1
        return report
