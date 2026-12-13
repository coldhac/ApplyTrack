"""Choose transport without changing the agent or business rules."""

from .gmail import GmailConnector
from .outlook import Auth, OutlookConnector


def sync_mailbox(store, settings):
    if settings.mail_provider == "gmail":
        return GmailConnector(settings).sync(store)
    if settings.mail_provider == "outlook":
        return OutlookConnector(Auth(settings)).sync(store, settings.folders, settings.since)
    raise ValueError("MAIL_PROVIDER must be gmail or outlook.")
