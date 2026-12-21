"""Konfiguration med fail-closed skydd i produktion."""
from __future__ import annotations

import ipaddress
import os
import urllib.parse
from dataclasses import dataclass
from pathlib import Path


def _is_internal_ai_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    if host in ("localhost", "host.docker.internal", "local-ai-gateway", "foyen-local-ai"):
        return True
    if host.endswith((".internal", ".local", ".lan", ".foynet.internal")):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_private or ip.is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class Settings:
    env: str
    base_url: str
    database_url: str
    storage_dir: Path
    session_secret: str
    worker_token: str
    dev_auth: bool
    entra_tenant_id: str
    entra_client_id: str
    entra_client_secret: str
    entra_allowed_group_id: str
    use_x_accel_redirect: bool
    x_accel_prefix: str
    local_ai_base_url: str
    local_ai_token: str
    local_ai_model: str
    max_upload_bytes: int
    cookie_secure: bool
    seed_demo_on_startup: bool

    @property
    def is_postgres(self) -> bool:
        return self.database_url.startswith(("postgres://", "postgresql://"))

    @property
    def cookie_name(self) -> str:
        return "__Host-tp_session" if self.cookie_secure else "tp_session_dev"


def load_settings() -> Settings:
    env = os.environ.get("TP_ENV", "development").strip().lower()
    base_url = os.environ.get("TP_BASE_URL", "http://127.0.0.1:8040").rstrip("/")
    storage_dir = Path(os.environ.get("TP_STORAGE_DIR", "local-data/storage")).resolve()
    database_url = os.environ.get(
        "TP_DATABASE_URL",
        f"sqlite:///{(storage_dir.parent / 'portal.db').resolve()}",
    ).strip()
    session_secret = os.environ.get("TP_SESSION_SECRET", "dev-only-insecure-secret-change-me").strip()
    worker_token = os.environ.get("TP_WORKER_TOKEN", "dev-worker-token-change-me").strip()
    dev_auth = os.environ.get("TP_DEV_AUTH", "1" if env != "production" else "0").strip() in ("1", "true", "yes")
    entra_tenant_id = os.environ.get("TP_ENTRA_TENANT_ID", "").strip()
    entra_client_id = os.environ.get("TP_ENTRA_CLIENT_ID", "").strip()
    entra_client_secret = os.environ.get("TP_ENTRA_CLIENT_SECRET", "").strip()
    entra_allowed_group_id = os.environ.get("TP_ENTRA_ALLOWED_GROUP_ID", "").strip()
    use_x_accel = os.environ.get("TP_USE_X_ACCEL_REDIRECT", "1" if env == "production" else "0").strip() in ("1", "true", "yes")
    x_accel_prefix = os.environ.get("TP_X_ACCEL_PREFIX", "/internal-audio").rstrip("/")
    local_ai_base_url = os.environ.get("TP_LOCAL_AI_BASE_URL", "").rstrip("/")
    local_ai_token = os.environ.get("TP_LOCAL_AI_TOKEN", "").strip()
    local_ai_model = os.environ.get("TP_LOCAL_AI_MODEL", "foyen-local-ai").strip()
    max_upload_bytes = int(os.environ.get("TP_MAX_UPLOAD_BYTES", str(4 * 1024 * 1024 * 1024)))
    cookie_secure = base_url.startswith("https://") or env == "production"
    seed_demo = os.environ.get("TP_SEED_DEMO", "0").strip() in ("1", "true", "yes")

    if env == "production":
        if dev_auth:
            raise RuntimeError("TP_DEV_AUTH får aldrig vara aktiverat när TP_ENV=production.")
        if not database_url.startswith(("postgres://", "postgresql://")):
            raise RuntimeError("Produktion kräver PostgreSQL (TP_DATABASE_URL).")
        if len(session_secret) < 32 or "change-me" in session_secret:
            raise RuntimeError("TP_SESSION_SECRET måste vara minst 32 slumpmässiga tecken i produktion.")
        if len(worker_token) < 32 or "change-me" in worker_token:
            raise RuntimeError("TP_WORKER_TOKEN måste vara minst 32 slumpmässiga tecken i produktion.")
        if not (entra_tenant_id and entra_client_id and entra_client_secret):
            raise RuntimeError("Entra ID OIDC (TENANT_ID, CLIENT_ID, CLIENT_SECRET) krävs i produktion.")
        if not entra_allowed_group_id:
            raise RuntimeError("TP_ENTRA_ALLOWED_GROUP_ID krävs i produktion för att begränsa inloggning till behörig grupp.")
        if not base_url.startswith("https://"):
            raise RuntimeError("TP_BASE_URL måste använda https:// i produktion.")
        if local_ai_base_url and not _is_internal_ai_url(local_ai_base_url):
            raise RuntimeError("TP_LOCAL_AI_BASE_URL måste peka på en intern/privat värd i produktion (noll moln-egress).")

    storage_dir.mkdir(parents=True, exist_ok=True)
    return Settings(
        env=env,
        base_url=base_url,
        database_url=database_url,
        storage_dir=storage_dir,
        session_secret=session_secret,
        worker_token=worker_token,
        dev_auth=dev_auth,
        entra_tenant_id=entra_tenant_id,
        entra_client_id=entra_client_id,
        entra_client_secret=entra_client_secret,
        entra_allowed_group_id=entra_allowed_group_id,
        use_x_accel_redirect=use_x_accel,
        x_accel_prefix=x_accel_prefix,
        local_ai_base_url=local_ai_base_url,
        local_ai_token=local_ai_token,
        local_ai_model=local_ai_model,
        max_upload_bytes=max_upload_bytes,
        cookie_secure=cookie_secure,
        seed_demo_on_startup=seed_demo,
    )
