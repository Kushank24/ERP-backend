from __future__ import annotations

from pathlib import Path
from typing import Optional

from pydantic_settings import BaseSettings, SettingsConfigDict

# Always load backend/.env even if uvicorn is started from another cwd.
_BACKEND_ROOT = Path(__file__).resolve().parent.parent
_ENV_PATH = _BACKEND_ROOT / ".env"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(_ENV_PATH),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str = "postgresql+psycopg://postgres:postgres@127.0.0.1:54322/postgres"
    jwt_secret: str = "change-me-in-production-use-openssl-rand"
    jwt_algorithm: str = "HS256"
    jwt_exp_hours: int = 24
    cors_origins: str = "http://localhost:3000"

    # ------------------------------------------------------------------ #
    # Supabase                                                             #
    # ------------------------------------------------------------------ #

    # Project URL — e.g. https://xxxxxxxxxxxxxxxxxxxx.supabase.co
    # Used to derive the JWKS endpoint for ES256 token verification.
    supabase_url: str = ""

    # Legacy HS256 JWT secret (Project Settings → API → JWT Settings →
    # "Legacy JWT Secret").  Still needed for the anon / service-role keys
    # and as a fallback verifier.
    supabase_jwt_secret: str = ""

    # Fallback role for an authenticated user whose ``app_users`` row carries
    # no usable role. Must stay least-privilege: a missing or malformed role
    # should never grant access. The authoritative role is ``app_users.role``.
    # Options: admin | manager | operator | offer_maker | purchase_manager |
    #          sales_manager | production_manager | inventory_clerk | viewer
    supabase_default_role: str = "viewer"

    # ------------------------------------------------------------------ #
    # SMTP (bulk email campaigns)                                          #
    # ------------------------------------------------------------------ #
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_delay_seconds: float = 2.0  # pause between emails; 2s ≈ 1800/hr

    # Public base URL used to build absolute image URLs embedded in emails.
    # Set this to the server's public address, e.g. https://erp.esafe.co.in
    base_url: str = "http://localhost:8000"

    # Resend API key (https://resend.com).
    resend_api_key: str = ""

    # Explicit email provider override.
    #   smtp   → always use SMTP (local dev)
    #   resend → always use Resend HTTP API (production)
    #   auto   → use Resend if RESEND_API_KEY is set, else SMTP (default)
    email_provider: str = "auto"

    # Verified sender address used as the From: header when sending via Resend.
    # Must match a domain verified in your Resend dashboard.
    # Defaults to smtp_user if not set.
    resend_from_email: str = ""

    # User-Agent sent to api.resend.com. Overridable without a deploy because
    # Cloudflare (which fronts the Resend API) answered 403 / error 1010 to the
    # previous value "esafe-erp/1.0" — it scores unusual agents as automated
    # clients. Kept configurable so this can be tuned from the host's env.
    resend_user_agent: str = (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    )

    # ------------------------------------------------------------------ #
    # Upstash Redis (response caching)                                     #
    # ------------------------------------------------------------------ #
    upstash_redis_rest_url: str = ""
    upstash_redis_rest_token: str = ""

    # ------------------------------------------------------------------ #
    # Supabase admin e-mails                                               #
    # ------------------------------------------------------------------ #
    # Comma-separated list of Supabase user e-mail addresses that always
    # receive admin access, regardless of their metadata role.
    # Example:  SUPABASE_ADMIN_EMAILS=alice@example.com,bob@example.com
    supabase_admin_emails: str = ""

    # ------------------------------------------------------------------ #
    # Cloudinary (sales order documents: invoice, e-way bill)              #
    # ------------------------------------------------------------------ #
    # From Cloudinary dashboard → Settings → API Keys.
    cloudinary_cloud_name: str = ""
    cloudinary_api_key: str = ""
    cloudinary_api_secret: str = ""

    # ------------------------------------------------------------------ #
    # LinkedIn (company page marketing posts)                             #
    # ------------------------------------------------------------------ #
    # From https://www.linkedin.com/developers/apps → your app → Auth tab.
    # Requires the "Community Management API" product, which LinkedIn must
    # approve before posting (not self-serve) — see LINKEDIN_SETUP.md.
    linkedin_client_id: str = ""
    linkedin_client_secret: str = ""
    # Must exactly match a redirect URL registered on the LinkedIn app.
    # Defaults to {base_url}/api/v1/linkedin-marketing/oauth/callback.
    linkedin_redirect_uri: str = ""
    # urn:li:organization:{id} — the numeric id is in your company page's
    # admin URL, e.g. linkedin.com/company/12345678/admin/ → 12345678.
    linkedin_organization_id: str = ""

    @property
    def supabase_admin_email_set(self) -> set[str]:
        """Lower-cased set of admin e-mails parsed from the env var."""
        return {
            e.strip().lower()
            for e in self.supabase_admin_emails.split(",")
            if e.strip()
        }

    @property
    def supabase_jwks_url(self) -> Optional[str]:
        """
        Returns the JWKS discovery URL for this Supabase project, or None if
        ``SUPABASE_URL`` is not configured.

        Supabase projects that have migrated to the new EC signing keys
        (ES256) publish their public key set at:
            {SUPABASE_URL}/auth/v1/.well-known/jwks.json
        """
        url = self.supabase_url.rstrip("/")
        if not url:
            return None
        return f"{url}/auth/v1/.well-known/jwks.json"


settings = Settings()
