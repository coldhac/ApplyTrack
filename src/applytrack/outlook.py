"""Read-only Microsoft Graph connector. No send, write-mail, or calendar endpoints."""

import json
import re
import time
from html.parser import HTMLParser
from urllib.parse import quote, urlencode, urlparse

import httpx
import msal

from .schemas import Email
from .storage import digest, dumps, now

GRAPH = "https://graph.microsoft.com/v1.0"
SCOPES = ["Mail.Read"]


class OutlookError(Exception):
    pass


class TextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.hidden = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden += 1
        if tag in {"br", "p", "div", "li", "tr"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def plain(body):
    if body.get("contentType", "text").lower() != "html":
        return body.get("content", "")
    parser = TextParser()
    parser.feed(body.get("content", ""))
    return re.sub(r"\n[ \t]*\n+", "\n\n", "".join(parser.parts)).strip()


class Auth:
    def __init__(self, settings):
        if not settings.client_id:
            raise OutlookError(
                "Set MS_CLIENT_ID after registering a Microsoft 365 public-client application."
            )
        if not re.fullmatch(r"[A-Za-z0-9.-]+", settings.tenant):
            raise OutlookError("Invalid Microsoft tenant ID")
        from msal_extensions import PersistedTokenCache, build_encrypted_persistence

        settings.runtime.mkdir(parents=True, exist_ok=True)
        self.account_path = settings.runtime / "outlook.account.json"
        try:
            persistence = build_encrypted_persistence(str(settings.runtime / "outlook.token.bin"))
        except Exception as exc:
            raise OutlookError(
                "Encrypted token storage unavailable on this OS; no plaintext fallback is enabled."
            ) from exc
        self.app = msal.PublicClientApplication(
            settings.client_id,
            authority=f"https://login.microsoftonline.com/{settings.tenant}",
            token_cache=PersistedTokenCache(persistence),
        )

    def token(self, interactive=False, force_refresh=False):
        if interactive:
            result = self.app.acquire_token_interactive(scopes=SCOPES, prompt="select_account", timeout=180)
            username = (result.get("id_token_claims") or {}).get("preferred_username", "")
            accounts = self.app.get_accounts(username=username) if username else self.app.get_accounts()
            if result.get("access_token") and len(accounts) == 1:
                self.account_path.write_text(
                    json.dumps({"home_account_id": accounts[0]["home_account_id"]}), encoding="utf-8"
                )
            elif result.get("access_token"):
                raise OutlookError(
                    "Could not identify the selected account uniquely. Clear the app's token cache and sign in again."
                )
        else:
            account = self.selected_account()
            result = (
                self.app.acquire_token_silent(SCOPES, account=account, force_refresh=force_refresh)
                if account
                else None
            )
        if not result or "access_token" not in result:
            raise OutlookError("Microsoft sign-in required. Run: applytrack outlook-login")
        return result["access_token"]

    def mailbox_id(self):
        account = self.selected_account()
        if not account:
            raise OutlookError("No selected account. Run: applytrack outlook-login")
        return "outlook:" + account["home_account_id"]

    def selected_account(self):
        if not self.account_path.exists():
            return None
        selected = json.loads(self.account_path.read_text(encoding="utf-8"))
        return next(
            (a for a in self.app.get_accounts() if a["home_account_id"] == selected["home_account_id"]), None
        )


class OutlookConnector:
    def __init__(self, auth, *, transport=None, sleep=time.sleep):
        self.auth, self.transport, self.sleep = auth, transport, sleep

    def get(self, url):
        parsed = urlparse(url)
        if (
            parsed.scheme != "https"
            or parsed.netloc != "graph.microsoft.com"
            or not parsed.path.startswith("/v1.0/")
        ):
            raise OutlookError("Refusing a pagination URL outside Microsoft Graph.")
        refreshed = False
        for attempt in range(3):
            token = self.auth.token(force_refresh=refreshed)
            with httpx.Client(timeout=30, transport=self.transport, follow_redirects=False) as client:
                try:
                    r = client.get(
                        url,
                        headers={
                            "Authorization": "Bearer " + token,
                            "Prefer": 'IdType="ImmutableId", outlook.body-content-type="text", odata.maxpagesize=50',
                        },
                    )
                except httpx.HTTPError as exc:
                    if attempt == 2:
                        raise OutlookError(
                            "Microsoft Graph network failure; sync cursor was preserved."
                        ) from exc
                    self.sleep(2**attempt)
                    continue
            if r.status_code == 401 and not refreshed:
                refreshed = True
                continue
            if r.status_code == 410:
                raise OutlookError("sync_state_expired")
            if r.status_code == 403:
                raise OutlookError("Tenant denied Mail.Read. Check consent and organization policy.")
            if r.status_code == 429 or r.status_code >= 500:
                try:
                    wait = float(r.headers.get("Retry-After", 2**attempt))
                except ValueError:
                    wait = 60
                if attempt == 2 or wait > 30:
                    raise OutlookError(f"Graph rate/service limit (HTTP {r.status_code}); retry later.")
                self.sleep(max(0, wait))
                continue
            if not r.is_success:
                try:
                    code = r.json().get("error", {}).get("code", "")
                except ValueError:
                    code = ""
                if code in {"SyncStateNotFound", "InvalidDeltaToken", "resyncRequired"}:
                    raise OutlookError("sync_state_expired")
                raise OutlookError(f"Microsoft Graph returned HTTP {r.status_code}.")
            return r.json()
        raise OutlookError("Microsoft authentication could not be refreshed.")

    def sync(self, store, folders, since, max_pages=100):
        mailbox = self.auth.mailbox_id()
        report = {"mailbox": mailbox, "added": 0, "seen": 0, "folders": [], "complete": True}
        for folder in folders:
            cursor_key = digest([mailbox, folder, since])
            cursor = store.cursor(cursor_key)
            initial = (
                GRAPH
                + f"/me/mailFolders/{quote(folder, safe='')}/messages/delta?"
                + urlencode(
                    {
                        "$select": "id,conversationId,internetMessageId,from,subject,body,receivedDateTime,sentDateTime,webLink",
                        "$filter": f"receivedDateTime ge {since}",
                    }
                )
            )
            url = cursor["url"] if cursor else initial
            restarted = False
            for _page in range(max_pages):
                try:
                    data = self.get(url)
                except OutlookError as exc:
                    if str(exc) == "sync_state_expired" and not restarted:
                        url, restarted = initial, True
                        data = self.get(url)
                    else:
                        raise
                continuation = data.get("@odata.nextLink") or data.get("@odata.deltaLink")
                if not continuation:
                    raise OutlookError("Graph omitted the next/delta link; cursor not advanced.")
                with store.transaction() as c:
                    for item in data.get("value", []):
                        if "@removed" in item:
                            continue  # Removing a message does not erase application history.
                        if not {"body", "subject", "receivedDateTime", "sentDateTime", "from"} <= item.keys():
                            item = self.get(GRAPH + "/me/messages/" + quote(item["id"], safe=""))
                        email = Email(
                            id=item["id"],
                            mailbox=mailbox,
                            provider="outlook",
                            thread_id=item.get("conversationId") or item["id"],
                            internet_message_id=item.get("internetMessageId", ""),
                            sender=item.get("from", {}).get("emailAddress", {}).get("address", ""),
                            subject=item.get("subject", ""),
                            body=plain(item["body"]),
                            received_at=item["receivedDateTime"],
                            sent_at=item["sentDateTime"],
                            web_link=item.get("webLink", ""),
                        )
                        _, added = store.insert_email(c, email)
                        report["added"] += int(added)
                        report["seen"] += 1
                    c.execute(
                        "INSERT INTO cursors VALUES(?,?) ON CONFLICT(key) DO UPDATE SET data=excluded.data",
                        (
                            cursor_key,
                            dumps(
                                {
                                    "key": cursor_key,
                                    "mailbox": mailbox,
                                    "folder": folder,
                                    "since": since,
                                    "url": continuation,
                                    "updated_at": now(),
                                }
                            ),
                        ),
                    )
                url = continuation
                if "@odata.deltaLink" in data:
                    break
            else:
                report["complete"] = False
            report["folders"].append(folder)
        return report
