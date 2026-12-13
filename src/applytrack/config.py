import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values


@dataclass
class Settings:
    db: str = "runtime/applytrack.db"
    timezone: str = "America/New_York"
    provider: str = "openai"
    model: str = ""
    base_url: str = "https://api.openai.com/v1"
    api_key: str = ""
    model_timeout: float = 45
    max_steps: int = 10
    timeout: float = 180
    client_id: str = ""
    tenant: str = "organizations"
    folders: tuple[str, ...] = ("inbox",)
    since: str = "2026-11-01T00:00:00Z"
    mail_provider: str = "gmail"
    gmail_address: str = ""
    gmail_app_password: str = ""
    gmail_folder: str = "INBOX"
    gmail_since: str = "2026-12-09T00:00:00Z"
    gmail_batch_size: int = 100

    @classmethod
    def load(cls, env_file=None):
        # Reload the file on each Streamlit rerun, preserving shell overrides.
        file_values = dotenv_values(Path(env_file) if env_file is not None else Path.cwd() / ".env")
        values = {key: value for key, value in file_values.items() if value is not None}
        values.update(os.environ)
        get = values.get
        provider = get("MODEL_PROVIDER", cls.provider)
        return cls(
            db=get("APPLYTRACK_DB", cls.db),
            timezone=get("APPLYTRACK_TIMEZONE", cls.timezone),
            provider=provider,
            model=get("MODEL_NAME", "deepseek-flash" if provider == "deepseek" else ""),
            base_url=get(
                "MODEL_BASE_URL", "https://api.deepseek.com" if provider == "deepseek" else cls.base_url
            ).rstrip("/"),
            api_key=get("MODEL_API_KEY", ""),
            model_timeout=float(get("MODEL_TIMEOUT", "45")),
            max_steps=max(1, min(30, int(get("AGENT_MAX_STEPS", "10")))),
            timeout=float(get("AGENT_TIMEOUT", "180")),
            client_id=get("MS_CLIENT_ID", ""),
            tenant=get("MS_TENANT_ID", "organizations"),
            folders=tuple(x.strip() for x in get("OUTLOOK_FOLDERS", "inbox").split(",") if x.strip()),
            since=get("OUTLOOK_SINCE", cls.since),
            mail_provider=get("MAIL_PROVIDER", cls.mail_provider).lower(),
            gmail_address=get("GMAIL_ADDRESS", "").strip().lower(),
            gmail_app_password="".join(get("GMAIL_APP_PASSWORD", "").split()),
            gmail_folder=get("GMAIL_FOLDER", "INBOX"),
            gmail_since=get("GMAIL_SINCE", cls.gmail_since),
            gmail_batch_size=max(1, min(500, int(get("GMAIL_BATCH_SIZE", "100")))),
        )

    @property
    def runtime(self) -> Path:
        return Path(self.db).parent
