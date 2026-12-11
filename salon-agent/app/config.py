"""Plattform-Einstellungen aus Umgebungsvariablen (.env wird automatisch gelesen)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def load_dotenv(path: str | Path = ".env") -> None:
    """Minimaler .env-Leser: KEY=VALUE pro Zeile; vorhandene Umgebungsvariablen gewinnen."""
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key.strip(), value)


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on", "da"}


@dataclass
class Settings:
    app_secret_key: str = ""
    base_url: str = "http://localhost:8000"
    secure_cookies: bool = False
    admin_email: str = ""
    admin_password: str = ""
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-sonnet-5-5"
    google_credentials_file: str = "./google-service-account.json"
    google_client_id: str = ""
    google_client_secret: str = ""
    meta_app_id: str = ""
    demo_mode: bool = False
    meta_app_secret: str = ""
    meta_config_id: str = ""  # Facebook Login for Business: Konfigurations-ID
    meta_verify_token: str = ""
    meta_graph_version: str = "v21.0"
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    database_path: str = "./salon.db"

    @classmethod
    def from_env(cls, read_dotenv: bool = True) -> "Settings":
        if read_dotenv:
            load_dotenv()
        e = os.environ.get
        return cls(
            app_secret_key=e("APP_SECRET_KEY", ""),
            base_url=(e("BASE_URL") or e("RENDER_EXTERNAL_URL") or "http://localhost:8000").rstrip("/"),
            secure_cookies=_bool(e("SECURE_COOKIES"), False),
            admin_email=e("ADMIN_EMAIL", ""),
            admin_password=e("ADMIN_PASSWORD", ""),
            anthropic_api_key=e("ANTHROPIC_API_KEY", ""),
            anthropic_model=e("ANTHROPIC_MODEL", "") or "claude-sonnet-5-5",
            google_credentials_file=e("GOOGLE_CREDENTIALS_FILE", "./google-service-account.json"),
            google_client_id=e("GOOGLE_CLIENT_ID", ""),
            google_client_secret=e("GOOGLE_CLIENT_SECRET", ""),
            meta_app_id=e("META_APP_ID", ""),
            demo_mode=_bool(e("DEMO_MODE"), False),
            meta_app_secret=e("META_APP_SECRET", ""),
            meta_config_id=e("META_CONFIG_ID", ""),
            meta_verify_token=e("META_VERIFY_TOKEN", ""),
            meta_graph_version=e("META_GRAPH_VERSION", "v21.0"),
            twilio_account_sid=e("TWILIO_ACCOUNT_SID", ""),
            twilio_auth_token=e("TWILIO_AUTH_TOKEN", ""),
            smtp_host=e("SMTP_HOST", ""),
            smtp_port=int(e("SMTP_PORT", "587") or 587),
            smtp_user=e("SMTP_USER", ""),
            smtp_password=e("SMTP_PASSWORD", ""),
            smtp_from=e("SMTP_FROM", ""),
            database_path=e("DATABASE_URL") or e("DATABASE_PATH", "./salon.db"),
        )

    def validate(self) -> None:
        if len(self.app_secret_key) < 32:
            raise RuntimeError(
                "APP_SECRET_KEY fehlt oder ist zu kurz (mind. 32 Zeichen). "
                "Erzeugen: python -c \"import secrets;print(secrets.token_urlsafe(48))\""
            )
