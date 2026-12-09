from __future__ import annotations

import logging
import secrets
import time
import uuid
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..db import get_db
from ..deps import get_current_user, require_module
from ..config import settings
from ..upload_limits import read_limited
from .. import linkedin_service
from ..linkedin_service import LinkedInError

logger = logging.getLogger(__name__)

_UPLOAD_DIR = Path(__file__).resolve().parent.parent.parent / "uploaded_images"

router = APIRouter(prefix="/linkedin-marketing", tags=["linkedin-marketing"])

# OAuth callback is hit by the browser following a LinkedIn redirect — it
# carries no Authorization header, so it must stay reachable without a
# bearer token. Mounted separately in main.py, same as the email-campaigns
# image route.
public_router = APIRouter(prefix="/linkedin-marketing", tags=["linkedin-marketing"])

# ── DB bootstrap ─────────────────────────────────────────────────────────────
_SETUP_SQL = """
CREATE TABLE IF NOT EXISTS linkedin_posts (
    id                 SERIAL PRIMARY KEY,
    content            TEXT NOT NULL,
    image_path         TEXT,
    status             VARCHAR(20) DEFAULT 'draft',
    scheduled_for      TIMESTAMP,
    posted_at          TIMESTAMP,
    linkedin_post_urn  TEXT,
    error_message      TEXT,
    created_by         TEXT,
    created_at         TIMESTAMP DEFAULT now(),
    updated_at         TIMESTAMP DEFAULT now()
);
CREATE TABLE IF NOT EXISTS linkedin_connection (
    id                INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    access_token      TEXT NOT NULL,
    refresh_token     TEXT,
    expires_at        TIMESTAMP NOT NULL,
    organization_urn  TEXT NOT NULL,
    connected_by      TEXT,
    connected_at      TIMESTAMP DEFAULT now()
);
"""


def ensure_tables_once(db: Session) -> None:
    """Called once at startup, not on every request."""
    db.execute(text(_SETUP_SQL))
    db.commit()


# ── OAuth state (CSRF token -> requesting user, short-lived, in-memory) ──────
# A single-process in-memory store is enough here: the whole round trip (open
# the LinkedIn consent screen, approve, get redirected back) happens within
# minutes, on the one backend process serving this deployment.
_PENDING_STATES: dict[str, tuple[str, float]] = {}
_STATE_TTL_SECONDS = 600


def _prune_states() -> None:
    now = time.time()
    expired = [s for s, (_, exp) in _PENDING_STATES.items() if exp < now]
    for s in expired:
        _PENDING_STATES.pop(s, None)


# ── Models ───────────────────────────────────────────────────────────────────

class PostCreate(BaseModel):
    content: str = Field(min_length=1, max_length=3000)
    image_path: Optional[str] = None
    scheduled_for: Optional[str] = None  # ISO datetime; omitted = save as draft


# ── Endpoints ────────────────────────────────────────────────────────────────

@router.get("/status")
def connection_status(db: Session = Depends(get_db), user: dict = Depends(get_current_user)):
    _ = user
    conn = linkedin_service.get_connection(db)
    if not conn:
        return {"connected": False}
    return {
        "connected": True,
        "organization_urn": conn["organization_urn"],
        "connected_by": conn["connected_by"],
        "connected_at": conn["connected_at"],
        "expires_at": conn["expires_at"],
    }


@router.post("/disconnect", dependencies=[Depends(require_module("linkedin_marketing"))])
def disconnect(db: Session = Depends(get_db), user: dict = Depends(get_current_user)):
    _ = user
    db.execute(text("DELETE FROM linkedin_connection WHERE id = 1"))
    db.commit()
    return {"disconnected": True}


@router.get("/oauth/authorize", dependencies=[Depends(require_module("linkedin_marketing"))])
def oauth_authorize(user: dict = Depends(get_current_user)):
    if not settings.linkedin_client_id or not settings.linkedin_client_secret:
        raise HTTPException(
            400,
            "LinkedIn is not configured. Set LINKEDIN_CLIENT_ID and "
            "LINKEDIN_CLIENT_SECRET in the backend environment first.",
        )
    if not settings.linkedin_organization_id:
        raise HTTPException(400, "LINKEDIN_ORGANIZATION_ID is not configured in the backend environment.")
    _prune_states()
    state = secrets.token_urlsafe(24)
    _PENDING_STATES[state] = (user["username"], time.time() + _STATE_TTL_SECONDS)
    return {"url": linkedin_service.build_authorize_url(state)}


@public_router.get("/oauth/callback")
def oauth_callback(code: Optional[str] = None, state: Optional[str] = None, error: Optional[str] = None):
    target_base = _frontend_base_url()

    if error:
        return RedirectResponse(f"{target_base}/linkedin-marketing?error={error}")

    _prune_states()
    pending = _PENDING_STATES.pop(state, None) if state else None
    if not pending:
        return RedirectResponse(f"{target_base}/linkedin-marketing?error=invalid_or_expired_state")
    username, _exp = pending

    db = _db_for_callback()
    try:
        token_data = linkedin_service.exchange_code_for_token(code or "")
        org_urn = f"urn:li:organization:{settings.linkedin_organization_id}"
        linkedin_service.save_connection(
            db,
            token_data["access_token"],
            token_data.get("refresh_token"),
            token_data.get("expires_in", 3600),
            org_urn,
            username,
        )
    except Exception as exc:  # noqa: BLE001 — surfaced to the user via redirect, not raised
        logger.exception("LinkedIn OAuth callback failed")
        return RedirectResponse(f"{target_base}/linkedin-marketing?error={str(exc)[:200]}")
    finally:
        db.close()

    return RedirectResponse(f"{target_base}/linkedin-marketing?connected=1")


def _frontend_base_url() -> str:
    # CORS_ORIGINS lists the allowed frontend origin(s); the first one is the
    # primary app URL the OAuth redirect should return the user to.
    origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()]
    return origins[0] if origins else "http://localhost:3000"


def _db_for_callback() -> Session:
    # The callback route takes no Session dependency because it must stay
    # reachable without auth, which get_db() does not require anyway — but
    # FastAPI's Depends wiring is simplest to bypass entirely here.
    from ..db import SessionLocal
    return SessionLocal()


# ── Image upload (compose-time preview; actual LinkedIn upload happens at
#    publish time, from the bytes saved here) ────────────────────────────────

_MAX_IMAGE_PX = 1200
_JPEG_QUALITY = 88


def _verify_and_compress(raw: bytes) -> bytes:
    from PIL import Image
    import io as _io
    try:
        img = Image.open(_io.BytesIO(raw))
        img.verify()
        img = Image.open(_io.BytesIO(raw)).convert("RGB")
    except Exception:
        raise HTTPException(400, "File is not a valid image.")
    w, h = img.size
    if w > _MAX_IMAGE_PX or h > _MAX_IMAGE_PX:
        ratio = _MAX_IMAGE_PX / max(w, h)
        img = img.resize((int(w * ratio), int(h * ratio)), Image.LANCZOS)
    buf = _io.BytesIO()
    img.save(buf, format="JPEG", quality=_JPEG_QUALITY, optimize=True)
    return buf.getvalue()


@router.post("/upload-image", status_code=201, dependencies=[Depends(require_module("linkedin_marketing"))])
async def upload_image(file: UploadFile = File(...), user: dict = Depends(get_current_user)):
    _ = user
    _UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    ext = Path(file.filename or "image.jpg").suffix.lower() or ".jpg"
    if ext not in {".jpg", ".jpeg", ".png", ".webp"}:
        raise HTTPException(400, f"Unsupported image type: {ext}")
    raw = await read_limited(file)
    compressed = _verify_and_compress(raw)
    filename = f"li_{uuid.uuid4().hex}.jpg"
    (_UPLOAD_DIR / filename).write_bytes(compressed)
    return {"path": filename, "url": f"/api/v1/linkedin-marketing/images/{filename}"}


@public_router.get("/images/{filename}")
def serve_image(filename: str):
    if ".." in filename or "/" in filename or "\\" in filename:
        raise HTTPException(400, "Invalid filename")
    path = _UPLOAD_DIR / filename
    if not path.exists():
        raise HTTPException(404, "Image not found")
    return FileResponse(str(path), headers={"X-Content-Type-Options": "nosniff"})


# ── Posts ────────────────────────────────────────────────────────────────────

@router.get("")
def list_posts(db: Session = Depends(get_db), user: dict = Depends(get_current_user)):
    _ = user
    rows = db.execute(text(
        "SELECT id, content, image_path, status, scheduled_for, posted_at, "
        "linkedin_post_urn, error_message, created_by, created_at "
        "FROM linkedin_posts ORDER BY id DESC LIMIT 100"
    )).mappings().all()
    return [dict(r) for r in rows]


@router.post("", status_code=201, dependencies=[Depends(require_module("linkedin_marketing"))])
def create_post(body: PostCreate, db: Session = Depends(get_db), user: dict = Depends(get_current_user)):
    status_value = "scheduled" if body.scheduled_for else "draft"
    row = db.execute(text(
        "INSERT INTO linkedin_posts (content, image_path, status, scheduled_for, created_by) "
        "VALUES (:content, :image_path, :status, :scheduled_for, :created_by) RETURNING id"
    ), {
        "content": body.content,
        "image_path": body.image_path,
        "status": status_value,
        "scheduled_for": body.scheduled_for,
        "created_by": user["username"],
    }).first()
    db.commit()
    return {"id": row[0], "status": status_value}


@router.delete("/{post_id}", status_code=204, dependencies=[Depends(require_module("linkedin_marketing"))])
def delete_post(post_id: int, db: Session = Depends(get_db), user: dict = Depends(get_current_user)):
    _ = user
    row = db.execute(text("SELECT status FROM linkedin_posts WHERE id = :id"), {"id": post_id}).first()
    if not row:
        raise HTTPException(404, "Post not found")
    if row[0] == "posted":
        raise HTTPException(409, "Cannot delete a post already published to LinkedIn.")
    db.execute(text("DELETE FROM linkedin_posts WHERE id = :id"), {"id": post_id})
    db.commit()


def _publish_row(db: Session, post_id: int) -> dict:
    """Shared by the manual 'Publish now' endpoint and the scheduled-publish job."""
    row = db.execute(text(
        "SELECT id, content, image_path, status FROM linkedin_posts WHERE id = :id"
    ), {"id": post_id}).mappings().first()
    if not row:
        raise HTTPException(404, "Post not found")
    if row["status"] == "posted":
        raise HTTPException(409, "Already published.")

    conn = linkedin_service.get_connection(db)
    if not conn:
        raise LinkedInError("LinkedIn is not connected.")

    access_token = linkedin_service.get_valid_access_token(db)
    image_urn = None
    if row["image_path"]:
        image_file = _UPLOAD_DIR / row["image_path"]
        if image_file.exists():
            image_urn = linkedin_service.upload_image(access_token, conn["organization_urn"], image_file.read_bytes())

    post_urn = linkedin_service.publish_post(access_token, conn["organization_urn"], row["content"], image_urn)

    db.execute(text(
        "UPDATE linkedin_posts SET status = 'posted', posted_at = now(), "
        "linkedin_post_urn = :urn, error_message = NULL, updated_at = now() WHERE id = :id"
    ), {"urn": post_urn, "id": post_id})
    db.commit()
    return {"id": post_id, "status": "posted", "linkedin_post_urn": post_urn}


@router.post("/{post_id}/publish", dependencies=[Depends(require_module("linkedin_marketing"))])
def publish_now(post_id: int, db: Session = Depends(get_db), user: dict = Depends(get_current_user)):
    _ = user
    try:
        return _publish_row(db, post_id)
    except LinkedInError as exc:
        db.execute(text(
            "UPDATE linkedin_posts SET status = 'failed', error_message = :err, updated_at = now() WHERE id = :id"
        ), {"err": str(exc), "id": post_id})
        db.commit()
        raise HTTPException(502, str(exc))
