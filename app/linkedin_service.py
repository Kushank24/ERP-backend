"""LinkedIn Company Page posting via the Community Management API.

OAuth: standard 3-legged member authorization code flow. The *member* who
authorizes (an admin of the company page) grants the app permission to post
as the organization — LinkedIn has no app-only posting mode.

Requires the app to have been granted the "Community Management API" product
by LinkedIn (manual review, not self-serve). See LINKEDIN_SETUP.md.
"""
from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from typing import Optional
from urllib.parse import urlencode

from sqlalchemy import text
from sqlalchemy.orm import Session

from .config import settings

logger = logging.getLogger(__name__)

AUTH_URL = "https://www.linkedin.com/oauth/v2/authorization"
TOKEN_URL = "https://www.linkedin.com/oauth/v2/accessToken"
API_BASE = "https://api.linkedin.com/rest"
# LinkedIn requires a specific API version header; pinned so posts don't break
# silently on a LinkedIn-side version bump.
API_VERSION = "202405"

# Minimal scope for posting as the organization. "r_organization_social" would
# add read-back of the org's own posts — not needed for compose-and-publish.
SCOPES = "w_organization_social"


class LinkedInError(RuntimeError):
    pass


def redirect_uri() -> str:
    if settings.linkedin_redirect_uri:
        return settings.linkedin_redirect_uri
    return f"{settings.base_url.rstrip('/')}/api/v1/linkedin-marketing/oauth/callback"


def build_authorize_url(state: str) -> str:
    params = {
        "response_type": "code",
        "client_id": settings.linkedin_client_id,
        "redirect_uri": redirect_uri(),
        "state": state,
        "scope": SCOPES,
    }
    return f"{AUTH_URL}?{urlencode(params)}"


def _post_form(url: str, data: dict) -> dict:
    body = urlencode(data).encode()
    req = urllib.request.Request(
        url, data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")
        raise LinkedInError(f"LinkedIn token endpoint returned HTTP {exc.code}: {detail}") from exc


def exchange_code_for_token(code: str) -> dict:
    """Returns {access_token, expires_in, refresh_token?, refresh_token_expires_in?}."""
    return _post_form(TOKEN_URL, {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri(),
        "client_id": settings.linkedin_client_id,
        "client_secret": settings.linkedin_client_secret,
    })


def refresh_access_token(refresh_token: str) -> dict:
    return _post_form(TOKEN_URL, {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": settings.linkedin_client_id,
        "client_secret": settings.linkedin_client_secret,
    })


def get_connection(db: Session) -> Optional[dict]:
    row = db.execute(text(
        "SELECT access_token, refresh_token, expires_at, organization_urn, "
        "connected_by, connected_at FROM linkedin_connection WHERE id = 1"
    )).mappings().first()
    return dict(row) if row else None


def save_connection(db: Session, access_token: str, refresh_token: Optional[str],
                     expires_in: int, organization_urn: str, connected_by: str) -> None:
    db.execute(text(
        "INSERT INTO linkedin_connection "
        "(id, access_token, refresh_token, expires_at, organization_urn, connected_by, connected_at) "
        "VALUES (1, :at, :rt, now() + make_interval(secs => :exp), :org, :by, now()) "
        "ON CONFLICT (id) DO UPDATE SET "
        "access_token = :at, refresh_token = COALESCE(:rt, linkedin_connection.refresh_token), "
        "expires_at = now() + make_interval(secs => :exp), organization_urn = :org, "
        "connected_by = :by, connected_at = now()"
    ), {"at": access_token, "rt": refresh_token, "exp": expires_in, "org": organization_urn, "by": connected_by})
    db.commit()


def get_valid_access_token(db: Session) -> str:
    """Returns a usable access token, refreshing it first if it has expired."""
    conn = get_connection(db)
    if not conn:
        raise LinkedInError("LinkedIn is not connected. Connect it from the LinkedIn Marketing page first.")
    row = db.execute(text("SELECT expires_at < now() + interval '5 minutes' AS expiring FROM linkedin_connection WHERE id = 1")).first()
    if row and row[0]:
        if not conn.get("refresh_token"):
            raise LinkedInError("LinkedIn access token has expired and no refresh token is stored. Reconnect LinkedIn.")
        data = refresh_access_token(conn["refresh_token"])
        save_connection(
            db, data["access_token"], data.get("refresh_token"), data.get("expires_in", 3600),
            conn["organization_urn"], conn["connected_by"],
        )
        return data["access_token"]
    return conn["access_token"]


def _auth_headers(access_token: str, content_type: Optional[str] = "application/json") -> dict:
    headers = {
        "Authorization": f"Bearer {access_token}",
        "LinkedIn-Version": API_VERSION,
        "X-Restli-Protocol-Version": "2.0.0",
    }
    if content_type:
        headers["Content-Type"] = content_type
    return headers


def _request(method: str, url: str, access_token: str, payload: Optional[dict] = None,
             raw_body: Optional[bytes] = None, content_type: Optional[str] = "application/json") -> tuple[int, dict, bytes]:
    body = raw_body
    if payload is not None:
        body = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=body, headers=_auth_headers(access_token, content_type), method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            return resp.status, dict(resp.getheaders()), raw
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        return exc.code, dict(exc.headers or {}), raw


def upload_image(access_token: str, organization_urn: str, image_bytes: bytes) -> str:
    """Registers + uploads an image to LinkedIn's media library. Returns its URN."""
    status, _headers, raw = _request(
        "POST", f"{API_BASE}/images?action=initializeUpload", access_token,
        payload={"initializeUploadRequest": {"owner": organization_urn}},
    )
    if status >= 300:
        raise LinkedInError(f"LinkedIn image init failed (HTTP {status}): {raw.decode(errors='replace')[:300]}")
    data = json.loads(raw.decode())["value"]
    upload_url = data["uploadUrl"]
    image_urn = data["image"]

    req = urllib.request.Request(upload_url, data=image_bytes, headers={
        "Authorization": f"Bearer {access_token}",
    }, method="PUT")
    try:
        with urllib.request.urlopen(req, timeout=30):
            pass
    except urllib.error.HTTPError as exc:
        raise LinkedInError(f"LinkedIn image binary upload failed (HTTP {exc.code}): {exc.read().decode(errors='replace')[:300]}") from exc

    return image_urn


def publish_post(access_token: str, organization_urn: str, commentary: str,
                  image_urn: Optional[str] = None) -> str:
    """Publishes a post to the organization's feed. Returns the post URN."""
    payload: dict = {
        "author": organization_urn,
        "commentary": commentary,
        "visibility": "PUBLIC",
        "distribution": {
            "feedDistribution": "MAIN_FEED",
            "targetEntities": [],
            "thirdPartyDistributionChannels": [],
        },
        "lifecycleState": "PUBLISHED",
        "isReshareDisabledByAuthor": False,
    }
    if image_urn:
        payload["content"] = {"media": {"id": image_urn}}

    status, headers, raw = _request("POST", f"{API_BASE}/posts", access_token, payload=payload)
    if status >= 300:
        raise LinkedInError(f"LinkedIn post failed (HTTP {status}): {raw.decode(errors='replace')[:300]}")
    lowered = {k.lower(): v for k, v in headers.items()}
    post_urn = lowered.get("x-restli-id") or lowered.get("x-linkedin-id")
    if not post_urn:
        raise LinkedInError("LinkedIn accepted the post but returned no post id (x-restli-id header missing).")
    return post_urn
