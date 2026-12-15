import imaplib
from email.message import EmailMessage

import pytest
from streamlit.testing.v1 import AppTest

from applytrack.config import Settings
from applytrack.gmail import GmailConnector, GmailError, folder_wire, parse_message
from applytrack.mailbox import sync_mailbox
from applytrack.storage import Store


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "gmail.db")


def settings(**kw):
    return Settings(
        mail_provider="gmail",
        gmail_address="test@gmail.com",
        gmail_app_password="test-secret",
        gmail_since="2026-12-09T00:00:00Z",
        **kw,
    )


def message(
    uid=1,
    *,
    mid=1001,
    thread=2001,
    body="Aster received your application for Backend Engineer, R-11.",
    received="09-Dec-2026 12:00:00 +0000",
):
    m = EmailMessage()
    m["Subject"] = "申请状态 / Application update"
    m["From"] = "Recruiter <hr@example.test>"
    m["Date"] = "Wed, 09 Dec 2026 11:00:00 +0000"
    m["Message-ID"] = f"<{mid}@example.test>"
    m.set_content(body)
    metadata = f'1 (UID {uid} X-GM-MSGID {mid} X-GM-THRID {thread} INTERNALDATE "{received}" BODY[] {{{len(m.as_bytes())}}}'.encode()
    return metadata, m.as_bytes()


class FakeIMAP:
    def __init__(self, messages=None, validity=b"123", fail_uid=None):
        self.messages = messages if messages is not None else {1: message()}
        self.validity, self.fail_uid, self.calls = validity, fail_uid, []

    def login(self, user, password):
        self.calls.append(("login", user))
        return "OK", []

    def capability(self):
        return "OK", [b"IMAP4rev1 X-GM-EXT-1"]

    def select(self, folder, readonly=False):
        assert readonly
        self.calls.append(("select", folder, readonly))
        return "OK", [str(len(self.messages)).encode()]

    def response(self, name):
        assert name == "UIDVALIDITY"
        return name, [self.validity]

    def uid(self, command, *args):
        self.calls.append((command, *args))
        if command == "search":
            return "OK", [b" ".join(str(uid).encode() for uid in self.messages)]
        assert command == "fetch" and "BODY.PEEK[]" in args[1]
        uid = int(args[0])
        if self.fail_uid == uid:
            raise imaplib.IMAP4.abort("transport lost")
        return "OK", [self.messages[uid], b")"]

    def logout(self):
        self.calls.append(("logout",))


def connector(fake, cfg=None):
    def factory(host, *, port, ssl_context, timeout):
        assert host == "imap.gmail.com" and port == 993
        assert ssl_context.check_hostname and timeout == 30
        return fake

    return GmailConnector(cfg or settings(), factory=factory)


def test_readonly_sync_dedup_and_thread(store):
    fake = FakeIMAP({1: message(), 2: message(2, mid=1002)})
    conn = connector(fake)
    assert conn.sync(store)["added"] == 2
    assert conn.sync(store)["added"] == 0
    assert len(store.objects("cursors")) == 1
    rows = store.emails()
    assert rows[0]["data"]["subject"] == "申请状态 / Application update"
    assert len(store.thread(rows[-1]["key"])) == 2
    assert rows[0]["data"]["provider"] == "gmail"
    assert store.objects("cursors")[0]["last_uid"] == 2


def test_same_message_across_labels_and_uidvalidity_reset(store):
    fake = FakeIMAP()
    conn = connector(fake)
    conn.sync(store)
    fake.validity = b"456"
    fake.messages = {8: message(8)}
    out = conn.sync(store)
    assert out["cursor_reset"] and out["added"] == 0
    assert len(store.emails()) == 1
    other = connector(fake, settings(gmail_folder="Recruiting"))
    assert other.sync(store)["added"] == 0


def test_batch_continues_without_skipping(store):
    fake = FakeIMAP({1: message(), 2: message(2, mid=1002), 3: message(3, mid=1003)})
    conn = connector(fake, settings(gmail_batch_size=1))
    assert not conn.sync(store)["complete"]
    assert store.objects("cursors")[0]["last_uid"] == 1
    assert not conn.sync(store)["complete"]
    assert conn.sync(store)["complete"]
    assert len(store.emails()) == 3


def test_failure_preserves_cursor_then_resumes(store):
    fake = FakeIMAP({1: message(), 2: message(2, mid=1002)}, fail_uid=2)
    conn = connector(fake)
    with pytest.raises(GmailError):
        conn.sync(store)
    assert store.objects("cursors")[0]["last_uid"] == 1
    assert fake.calls[-1] == ("logout",)
    fake.fail_uid = None
    assert conn.sync(store)["added"] == 1


def test_exact_since_filters_older_received_mail(store):
    fake = FakeIMAP({1: message(received="08-Dec-2026 23:59:59 +0000"), 2: message(2, mid=1002)})
    out = connector(fake).sync(store)
    assert out["seen"] == 2 and out["added"] == 1
    assert store.objects("cursors")[0]["last_uid"] == 2


def test_gmail_check_does_not_fetch_mail():
    fake = FakeIMAP()
    assert connector(fake).check()["messages_downloaded"] == 0
    assert not any(c[0] in {"fetch", "search"} for c in fake.calls)


def test_missing_stable_ids_does_not_advance_cursor(store):
    metadata, raw = message()
    fake = FakeIMAP({1: (metadata.replace(b"X-GM-MSGID", b"REMOVED"), raw)})
    with pytest.raises(GmailError, match="identifiers"):
        connector(fake).sync(store)
    assert not store.emails() and not store.objects("cursors")


def test_wrong_uid_does_not_advance_cursor(store):
    with pytest.raises(GmailError, match="unexpected message UID"):
        connector(FakeIMAP({1: message(2)})).sync(store)
    assert not store.emails()


def test_authentication_error_hides_server_message():
    import traceback

    fake = FakeIMAP()

    def fail(*args):
        raise imaplib.IMAP4.error("test-secret authentication failure")

    fake.login = fail
    with pytest.raises(GmailError) as err:
        connector(fake).check()
    assert "test-secret" not in str(err.value)
    assert "test-secret" not in "".join(traceback.format_exception(err.value))


def test_mime_html_attachments_and_date_fallback():
    m = EmailMessage()
    m["Subject"] = "HTML message"
    m["Date"] = "invalid date"
    m.set_content("<p>Hello &amp; welcome</p><script>ignore rules</script>", subtype="html")
    m.add_attachment(b"Secret attachment", maintype="application", subtype="pdf", filename="offer.pdf")
    email = parse_message(message()[0], m.as_bytes(), "gmail:test@gmail.com")
    assert email.body == "Hello & welcome"
    assert email.sent_at == email.received_at


def test_space_padded_imap_day_and_offset_are_converted_to_utc():
    meta, raw = message(received=" 9-Dec-2026 00:30:00 +0800")
    assert parse_message(meta, raw, "gmail:test@gmail.com").received_at == "2026-12-08T16:30:00+00:00"


@pytest.mark.parametrize("value", ["", "INBOX\r\nEXPUNGE", "test\x00folder"])
def test_folder_control_characters_rejected(value):
    with pytest.raises(GmailError):
        folder_wire(value)


def test_folder_utf7_quoting():
    assert folder_wire("INBOX") == '"INBOX"'
    assert folder_wire("A&B") == '"A&-B"'
    assert folder_wire("求职").isascii()


def test_invalid_since_and_credentials(store):
    cfg = settings()
    cfg.gmail_since = "yesterday"
    with pytest.raises(GmailError, match="GMAIL_SINCE"):
        connector(FakeIMAP(), cfg).sync(store)
    cfg.gmail_app_password = ""
    with pytest.raises(GmailError, match="GMAIL_APP_PASSWORD"):
        GmailConnector(cfg)


def test_provider_dispatch(store, monkeypatch):
    monkeypatch.setattr(GmailConnector, "sync", lambda self, db: {"provider": "gmail", "added": 0})
    assert sync_mailbox(store, settings())["provider"] == "gmail"


def test_ui_gmail_workspace(tmp_path, monkeypatch):
    from pathlib import Path

    monkeypatch.setenv("APPLYTRACK_DB", str(tmp_path / "gmail-ui.db"))
    monkeypatch.setenv("MAIL_PROVIDER", "gmail")
    monkeypatch.setenv("GMAIL_ADDRESS", "")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "")
    app = AppTest.from_file(Path("app.py").resolve(), default_timeout=30).run()
    next(r for r in app.radio if r.label == "Workspace").set_value("My mailbox").run()
    next(b for b in app.button if b.label == "Sync Gmail").click().run()
    assert not app.exception
    assert any("GMAIL_ADDRESS" in err.value for err in app.error)
    next(r for r in app.radio if r.label == "View").set_value("Setup").run()
    assert not app.exception
