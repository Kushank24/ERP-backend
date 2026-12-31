from __future__ import annotations

import json
import logging
import mimetypes
import re
import urllib.error
import urllib.request
from datetime import date
from html import escape
from typing import List, Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, Query, UploadFile
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from .. import cloudinary_service
from ..cache import cache_bust, cache_get, cache_set
from ..db import get_db
from ..deps import get_current_user, require_module
from ..email_service import send_transactional_email
from ..rounding import compute_round_off, normalize_mode
from ..upload_limits import read_limited

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/sales-orders", tags=["sales-orders"])

DocumentKind = Literal["invoice", "eway_bill", "lr_copy"]
_DOCUMENT_COLUMN = {
    "invoice": "invoice_document",
    "eway_bill": "eway_bill_document",
    "lr_copy": "lr_copy_document",
}


class SalesLineIn(BaseModel):
    product_name: str = Field(min_length=1)
    product_code: Optional[str] = None
    quantity_sold: float = Field(gt=0)
    unit_price: float = Field(ge=0)
    notes: Optional[str] = None
    finished_good_id: Optional[int] = None


class SalesLineUpdate(SalesLineIn):
    id: Optional[int] = None  # None = new line; set = existing line


class SalesOrderCreate(BaseModel):
    invoice_number: str = Field(min_length=1)
    company_name: str = Field(min_length=1)
    company_location: str = ""
    company_contact: str = ""
    company_gstin: Optional[str] = None
    sales_date: date
    delivery_date: Optional[date] = None
    gst_rate: float = Field(default=18, ge=0)
    delivery_details: dict = Field(default_factory=dict)
    notes: Optional[str] = None
    lines: List[SalesLineIn] = Field(min_length=1)
    # Metadata returned by POST /sales-orders/upload-document — never a URL,
    # since an authenticated Cloudinary asset has no permanent one. Both
    # optional: each document can be attached after creation too.
    invoice_document: Optional[dict] = None
    eway_bill_document: Optional[dict] = None
    lr_copy_document: Optional[dict] = None


class SalesOrderUpdate(BaseModel):
    company_name: str = Field(min_length=1)
    company_location: str = ""
    company_contact: str = ""
    company_gstin: Optional[str] = None
    sales_date: date
    delivery_date: Optional[date] = None
    gst_rate: float = Field(default=18, ge=0)
    delivery_details: dict = Field(default_factory=dict)
    notes: Optional[str] = None
    lines: List[SalesLineUpdate] = Field(min_length=1)
    invoice_document: Optional[dict] = None
    eway_bill_document: Optional[dict] = None
    lr_copy_document: Optional[dict] = None


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

_DOCUMENT_LABELS = {
    "invoice_document": "Sales Invoice",
    "eway_bill_document": "E-Way Bill",
    "lr_copy_document": "LR Copy",
}


class SendEmailBody(BaseModel):
    to_email: str = Field(min_length=3)
    force: bool = False
    cc_emails: Optional[str] = None
    bcc_emails: Optional[str] = None

    @field_validator("to_email")
    @classmethod
    def _validate_email(cls, v: str) -> str:
        v = v.strip()
        if not _EMAIL_RE.match(v):
            raise ValueError("Enter a valid email address")
        return v

    @field_validator("cc_emails", "bcc_emails")
    @classmethod
    def _validate_multi_email(cls, v: Optional[str]) -> Optional[str]:
        if not v:
            return v
        for addr in v.split(","):
            addr = addr.strip()
            if addr and not _EMAIL_RE.match(addr):
                raise ValueError(f"Invalid email address: {addr}")
        return v


def _fmt_money(amount: float) -> str:
    return f"₹{amount:,.2f}"


def _summary_rows(so: dict, goods_subtotal: float) -> List[str]:
    """
    The cost breakdown that closes the items table in the customer email:
    subtotal, every extra cost by its own label (packing, freight, …), GST,
    any round-off, then the grand total.

    Before this existed the email showed the product lines and then an Order
    Total that silently included the extra costs and the GST, so a customer
    adding up the rows could not arrive at the figure they were being asked to
    pay. Every component is now named.

    Every figure is derived from the rows actually printed above, so the
    arithmetic in a customer's hands adds up — a total that does not equal the
    sum of the visible rows is the bug this whole breakdown exists to end.
    That also means the email agrees with the order's detail screen, which
    composes its Grand Total the same way.

    It does *not* simply print the stored total_amount, because for 16 of the
    51 orders carrying extra costs that column is stale: an earlier update_so
    recomputed it without additional_costs, so editing an order silently
    dropped its packing charge from the stored total. Those rows are short by
    exactly the extras plus their GST. The mismatch is logged on every send so
    the drift stays visible until the column is backfilled.
    """
    extras = [c for c in (so.get("additional_costs") or []) if float(c.get("amount") or 0) != 0]
    extra_total = sum(float(c.get("amount") or 0) for c in extras)
    gst_rate = float(so.get("gst_rate") or 0)
    gst_amount = (goods_subtotal + extra_total) * (gst_rate / 100.0)
    round_off = float(so.get("round_off") or 0)
    grand_total = goods_subtotal + extra_total + gst_amount + round_off

    stored = float(so["total_amount"])
    if abs(grand_total - stored) >= 0.01:
        logger.warning(
            "Sales order %s: emailing a grand total of %.2f (subtotal %.2f + extras "
            "%.2f + GST %.2f + round-off %.2f) but total_amount holds %.2f — stale "
            "stored total, difference %.2f",
            so.get("invoice_number"), grand_total, goods_subtotal, extra_total,
            gst_amount, round_off, stored, grand_total - stored,
        )

    def row(label: str, amount: str, *, strong: bool = False, border: bool = False) -> str:
        weight = "font-weight:600;" if strong else ""
        top = "border-top:1px solid #e2e2e2;" if border else ""
        return (
            f"<tr>"
            f"<td colspan='3' style='padding:4px 12px 4px 0;text-align:right;{weight}{top}'>{label}</td>"
            f"<td style='padding:4px 12px;text-align:right;{weight}{top}'>{amount}</td>"
            f"</tr>"
        )

    out = [row("Subtotal", _fmt_money(goods_subtotal), border=True)]
    for cost in extras:
        out.append(row(escape(str(cost.get("label") or "Other Charges")), _fmt_money(float(cost["amount"]))))
    if gst_rate:
        # ":g" so 17.5 prints as 17.5, not 17 or 17.50.
        out.append(row(f"GST ({gst_rate:g}%)", _fmt_money(gst_amount)))
    if round(round_off, 2) != 0:
        sign = "−" if round_off < 0 else "+"
        out.append(row("Round Off", f"{sign}{_fmt_money(abs(round_off))}"))
    out.append(row("Grand Total", _fmt_money(grand_total), strong=True, border=True))
    return out


def _build_so_email_html(so: dict, attached_labels: List[str]) -> tuple[str, str]:
    """
    Returns (subject, html) for the sales-order document email. `so` is the
    dict shape _serialize_so() returns; `attached_labels` are the document
    labels actually being attached (may be fewer than 3 if the sender chose
    to proceed with some missing).
    """
    company = escape(so.get("company_name") or "the customer")
    invoice_number = escape(str(so["invoice_number"]))

    # Consolidate lines with the same product name and unit price into one row.
    # Only append the product code when it is non-empty and differs from the
    # product name — prevents "Name (Name)" when the two fields are identical.
    consolidated: dict[tuple, dict] = {}
    for line in so["lines"]:
        name = escape(str(line["product_name"]))
        raw_code = str(line.get("product_code") or "").strip()
        code = escape(raw_code) if raw_code and raw_code != str(line["product_name"]).strip() else ""
        label = f"{name} ({code})" if code else name
        up = float(line["unit_price"])
        key = (label, up)
        if key in consolidated:
            consolidated[key]["qty"] += float(line["quantity_sold"])
        else:
            consolidated[key] = {"name": label, "unit_price": up, "qty": float(line["quantity_sold"])}

    rows = []
    goods_subtotal = 0.0
    for entry in consolidated.values():
        total_qty = entry["qty"]
        up = entry["unit_price"]
        line_total = up * total_qty
        goods_subtotal += line_total
        qty_display = int(total_qty) if total_qty == int(total_qty) else total_qty
        rows.append(
            f"<tr>"
            f"<td style='padding:4px 12px 4px 0'>{entry['name']}</td>"
            f"<td style='padding:4px 12px;text-align:right'>{qty_display}</td>"
            f"<td style='padding:4px 12px;text-align:right'>{_fmt_money(up)}</td>"
            f"<td style='padding:4px 12px;text-align:right'>{_fmt_money(line_total)}</td>"
            f"</tr>"
        )

    rows.extend(_summary_rows(so, goods_subtotal))

    items_table = (
        f"<table style='margin:12px 0;font-size:14px;width:100%;border-collapse:collapse'>"
        f"<tr style='font-weight:600;color:#555;border-bottom:1px solid #e2e2e2'>"
        f"<td style='padding:4px 12px 4px 0'>Item</td>"
        f"<td style='padding:4px 12px;text-align:right'>Qty</td>"
        f"<td style='padding:4px 12px;text-align:right'>Unit Price</td>"
        f"<td style='padding:4px 12px;text-align:right'>Total</td>"
        f"</tr>{''.join(rows)}</table>"
    )

    docs_html = "".join(f"<li>{escape(label)}</li>" for label in attached_labels)
    docs_sentence = (
        f"<p>Attached to this email {'is' if len(attached_labels) == 1 else 'are'} the "
        f"following document{'s' if len(attached_labels) != 1 else ''} for this order:</p>"
        f"<ul>{docs_html}</ul>"
        if attached_labels
        else "<p>No supporting documents were available to attach to this email.</p>"
    )

    subject = f"Sales Order {invoice_number} — Documents from E-SAFE Enterprises"

    html = f"""
    <div style="font-family:Arial,sans-serif;font-size:14px;line-height:1.6;color:#222">
      <p>Dear {company},</p>
      <p>
        Please find below the details of Sales Order <strong>{invoice_number}</strong>,
        along with the associated documents.
      </p>
      {items_table}
      {docs_sentence}
      <p>Please feel free to reach out with any questions regarding this order.</p>
      <p>
        Best regards,<br>
        <strong>E-SAFE Enterprises</strong><br>
        <span style="color:#666;font-size:13px">
          G-176, Boranada Industrial Park, Jodhpur-342012 (RAJ.)<br>
          Phone: +91 291 2944321 · Mobile: +91 94133 24321<br>
          Email: esafe@esafe.co.in · www.esafe.co.in
        </span>
      </p>
    </div>
    """.strip()

    return subject, html


def _fetch_document_bytes(document: dict) -> Optional[tuple[str, bytes, str]]:
    """
    Downloads a sales-order document's bytes via a freshly generated
    Cloudinary signed URL, for attaching to an outbound email.

    Returns (filename, bytes, mime_type), or None if the download fails —
    a single unreachable document should not block the whole email from
    going out with the others attached.
    """
    try:
        url = cloudinary_service.get_signed_url(document)
        with urllib.request.urlopen(url, timeout=30) as resp:
            raw = resp.read()
    except (RuntimeError, urllib.error.URLError, TimeoutError) as exc:
        logger.warning("Could not download document %r for emailing: %s", document.get("public_id"), exc)
        return None

    fmt = (document.get("format") or "").lower()
    filename = document.get("original_filename") or f"document.{fmt or 'pdf'}"
    mime_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    return filename, raw, mime_type


def _serialize_so(db: Session, so_id: int) -> dict:
    head = db.execute(
        text(
            """
            SELECT id, invoice_number, company_name, company_location, company_contact, company_gstin,
                   sales_date, delivery_date, actual_delivery_date, total_amount, status, gst_rate,
                   payment_status, dispatch_status, delivery_status,
                   delivery_details, notes, created_at, updated_at, payment_received, payment_amount,
                   COALESCE(round_off, 0) AS round_off, COALESCE(round_off_mode, 'none') AS round_off_mode,
                   COALESCE(additional_costs, '[]'::jsonb) AS additional_costs,
                   invoice_document, eway_bill_document, lr_copy_document
            FROM sales_orders WHERE id = :id
            """
        ),
        {"id": so_id},
    ).mappings().first()
    if not head:
        raise HTTPException(404, "Sales order not found")
    lines = db.execute(
        text(
            """
            SELECT id, finished_good_id, product_name, product_code, quantity_sold, unit_price, total_price, notes, dispatched_qty
            FROM sales_order_items WHERE sales_order_id = :id
            """
        ),
        {"id": so_id},
    ).mappings().all()
    d = dict(head)
    if isinstance(d.get("delivery_details"), str):
        d["delivery_details"] = json.loads(d["delivery_details"])
    if isinstance(d.get("additional_costs"), str):
        d["additional_costs"] = json.loads(d["additional_costs"])
    if d.get("additional_costs") is None:
        d["additional_costs"] = []
    for key in ("invoice_document", "eway_bill_document", "lr_copy_document"):
        if isinstance(d.get(key), str):
            d[key] = json.loads(d[key])
    d["lines"] = [dict(x) for x in lines]
    subtotal = sum(float(x["total_price"]) for x in d["lines"])
    d["subtotal"] = subtotal
    # GST applies to the extra costs as well, not just the goods — the same
    # base _base_total() and the detail screen use.
    extra = sum(float(c.get("amount") or 0) for c in (d["additional_costs"] or []))
    d["gst_amount"] = (subtotal + extra) * (float(d["gst_rate"]) / 100.0)
    d["round_off"] = float(d.get("round_off") or 0)
    return d


def _round_off_inputs(db: Session, so_id: int) -> tuple[float, str]:
    """
    (base grand total, stored round-off mode) for a sales order. The base is
    lines + extra costs, plus GST on that sum — what the detail screen shows
    before any round-off.

    One query rather than three: this runs on every edit, and the database is
    remote, so each extra round trip is latency the user waits through.
    """
    row = db.execute(
        text(
            """
            SELECT gst_rate,
                   COALESCE(round_off_mode, 'none') AS round_off_mode,
                   COALESCE(additional_costs, '[]'::jsonb) AS additional_costs,
                   COALESCE(
                     (SELECT SUM(total_price) FROM sales_order_items WHERE sales_order_id = :id), 0
                   ) AS subtotal
            FROM sales_orders WHERE id = :id
            """
        ),
        {"id": so_id},
    ).mappings().first()
    if not row:
        raise HTTPException(404, "Sales order not found")
    items = row["additional_costs"]
    if isinstance(items, str):
        items = json.loads(items)
    extra = sum(float(i.get("amount") or 0) for i in (items or []))
    gst_base = float(row["subtotal"]) + extra
    base = gst_base + gst_base * (float(row["gst_rate"]) / 100.0)
    return base, normalize_mode(row["round_off_mode"])


def _reapply_round_off(db: Session, so_id: int, mode: Optional[str] = None) -> None:
    """
    Re-derive the stored round-off delta and total_amount from the order's
    current base total. Pass `mode` to also set the direction (the round-off
    endpoint); omit it to keep the stored one, which is what every other edit
    does — lines, extra costs and GST rate all move the base, and the delta
    has to follow.
    """
    base, stored_mode = _round_off_inputs(db, so_id)
    mode = normalize_mode(mode) if mode is not None else stored_mode
    delta = compute_round_off(base, mode)
    db.execute(
        text(
            "UPDATE sales_orders SET round_off_mode = :mode, round_off = :ro, "
            "total_amount = :total WHERE id = :id"
        ),
        {"mode": mode, "ro": delta, "total": round(base, 2) + delta, "id": so_id},
    )


@router.post("/upload-document", dependencies=[Depends(require_module("sales_orders"))])
async def upload_document(
    doc_type: DocumentKind,
    file: UploadFile = File(...),
    user: dict = Depends(get_current_user),
):
    """
    Upload a sales-invoice, e-way-bill, or LR-copy file to Cloudinary and
    return its identity metadata (never a URL — see cloudinary_service
    module docstring).

    Deliberately not scoped to an existing sales_order_id: a document can be
    attached while the order is still being composed in the create form,
    before it has an id, matching the campaign-image upload pattern already
    used elsewhere in this app (upload first, get metadata back, include it
    in the create payload).

    Two performance measures, both explained fully in cloudinary_service:
      - Raster images (a phone photo of a paper LR copy, say) are resized and
        re-compressed before upload, at a resolution generous enough to stay
        legible. PDFs pass through untouched — see
        cloudinary_service.optimize_if_image for why PDFs are not
        recompressed at all.
      - The actual Cloudinary call is synchronous (the SDK has no async
        client) and is offloaded to a thread pool rather than awaited
        directly, so one in-flight upload does not stall every other request
        this server is handling concurrently.
    """
    _ = user
    raw = await read_limited(file)
    filename = file.filename or f"{doc_type}.pdf"
    # CPU-bound (resize + JPEG re-encode), not I/O-bound — still worth the
    # thread-pool hop so a large image doesn't block the event loop either.
    raw = await run_in_threadpool(cloudinary_service.optimize_if_image, raw, filename)
    try:
        document = await run_in_threadpool(
            cloudinary_service.upload_document,
            raw,
            filename=filename,
            folder="sales-order-documents",
        )
    except RuntimeError as exc:
        # Cloudinary not configured — a deployment/env issue, not the caller's fault.
        raise HTTPException(503, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(502, f"Upload to Cloudinary failed: {exc}") from exc
    return {"doc_type": doc_type, "document": document}


@router.get(
    "/{so_id}/documents/{doc_type}/url",
    dependencies=[Depends(require_module("sales_orders"))],
)
def get_document_url(so_id: int, doc_type: DocumentKind, db: Session = Depends(get_db)):
    """
    Generate a fresh signed URL for a previously-attached document.

    Called on demand, right before the frontend opens the link — the URL is
    time-limited (cloudinary_service.SIGNED_URL_TTL_SECONDS) and must never
    be cached or persisted on either side.
    """
    column = _DOCUMENT_COLUMN[doc_type]
    row = db.execute(
        text(f"SELECT {column} AS doc FROM sales_orders WHERE id = :id"),
        {"id": so_id},
    ).mappings().first()
    if row is None:
        raise HTTPException(404, "Sales order not found")
    document = row["doc"]
    if isinstance(document, str):
        document = json.loads(document)
    if not document:
        raise HTTPException(404, f"No {doc_type.replace('_', ' ')} attached to this order.")
    try:
        url = cloudinary_service.get_signed_url(document)
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc
    return {"url": url, "expires_in_seconds": cloudinary_service.SIGNED_URL_TTL_SECONDS}


def _do_send_email(
    so_id: int,
    to_email: str,
    cc_emails: Optional[str],
    bcc_emails: Optional[str],
    so: dict,
    attached_labels: List[str],
) -> None:
    """
    Background task: fetch document bytes, send the email, stamp the DB row.
    Runs after the HTTP response has already been returned to the caller.
    """
    from ..email_service import send_transactional_email
    from ..db import SessionLocal

    attachments = []
    for key, label in _DOCUMENT_LABELS.items():
        document = so.get(key)
        if not document:
            continue
        fetched = _fetch_document_bytes(document)
        if fetched is None:
            continue
        attachments.append(fetched)

    subject, html = _build_so_email_html(so, attached_labels)

    internal_bcc = "accounts@esafe.co.in"
    merged_bcc = f"{internal_bcc},{bcc_emails}" if bcc_emails and bcc_emails.strip() else internal_bcc

    try:
        send_transactional_email(
            to_email, subject, html,
            attachments=attachments,
            cc=cc_emails or None,
            bcc=merged_bcc,
        )
    except Exception as exc:
        logger.error("Background send-email failed for SO %s: %s", so_id, exc)
        return

    try:
        with SessionLocal() as db:
            db.execute(
                text("UPDATE sales_orders SET email_last_sent_at = NOW() WHERE id = :id"),
                {"id": so_id},
            )
            db.commit()
    except Exception as exc:
        logger.error("Failed to stamp email_last_sent_at for SO %s: %s", so_id, exc)


@router.post(
    "/{so_id}/send-email",
    dependencies=[Depends(require_module("sales_orders"))],
)
def send_email(
    so_id: int,
    body: SendEmailBody,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    """
    Validates the request and returns immediately; the actual Cloudinary
    download and Resend API call happen in a background task so the UI is
    never blocked waiting for external services.

    Two-step confirmation, driven by `force`:
      - force=False (the initial call): if any of the three documents is
        missing, nothing is queued — the response reports which are missing
        so the caller can ask "send anyway?" before retrying.
      - force=True: queues the send regardless of what's missing, attaching
        only the documents that are actually present.
    """
    _ = user
    so = _serialize_so(db, so_id)

    missing = [label for key, label in _DOCUMENT_LABELS.items() if not so.get(key)]
    if missing and not body.force:
        return {"status": "missing_documents", "missing": missing}

    # Determine which documents will be attached (labels only — bytes are
    # fetched inside the background task to keep this handler fast).
    attached_labels = [
        label for key, label in _DOCUMENT_LABELS.items() if so.get(key)
    ]

    background_tasks.add_task(
        _do_send_email,
        so_id,
        body.to_email.strip(),
        body.cc_emails,
        body.bcc_emails,
        so,
        attached_labels,
    )

    return {"status": "sent", "attached": attached_labels}


@router.get("")
def list_so(
    date_from: Optional[date] = Query(default=None),
    date_to: Optional[date] = Query(default=None),
    limit: Optional[int] = Query(
        default=None,
        ge=1,
        le=1000,
        description="Omit to return every matching order.",
    ),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    """List sales orders, newest first.

    Returns ``{"data": [...], "total": n}`` like the work-order list, where
    ``total`` counts every order matching the date range, not just the page.

    ``limit`` defaults to unbounded rather than to a page size. The sales-order
    screen filters and sorts the list in the browser, so a default page would
    silently narrow those filters to whatever the first page happened to hold —
    searching for an invoice would miss it. A caller that wants a page asks for
    one; when the screen moves its filters and sort to this endpoint, the
    default can become a page size.
    """
    _ = user
    key = f"so:list:{date_from}:{date_to}:{limit}:{offset}"
    cached = cache_get(key)
    if cached is not None:
        return cached
    conds = []
    params: dict = {}
    if date_from:
        conds.append("created_at::date >= :date_from")
        params["date_from"] = date_from
    if date_to:
        conds.append("created_at::date <= :date_to")
        params["date_to"] = date_to
    where = ("WHERE " + " AND ".join(conds)) if conds else ""

    total = db.execute(text(f"SELECT COUNT(*) FROM sales_orders {where}"), params).scalar()

    window = ""
    if limit is not None:
        window = "LIMIT :limit OFFSET :offset"
        params["limit"] = limit
        params["offset"] = offset
    elif offset:
        window = "OFFSET :offset"
        params["offset"] = offset

    rows = db.execute(
        text(f"""
            SELECT id, invoice_number, company_name, total_amount, status,
                   payment_status, dispatch_status, delivery_status,
                   sales_date, created_at, payment_received, payment_amount,
                   email_last_sent_at
            FROM sales_orders {where}
            ORDER BY created_at DESC NULLS LAST, id DESC
            {window}
        """),
        params,
    ).mappings().all()
    result = {"data": [dict(r) for r in rows], "total": total}
    cache_set(key, result, ttl=180)
    return result


@router.get("/companies/list")
def list_companies(db: Session = Depends(get_db), user: dict = Depends(get_current_user)):
    _ = user
    key = "so:companies_list"
    cached = cache_get(key)
    if cached is not None:
        return cached
    rows = db.execute(
        text(
            """
            SELECT DISTINCT ON (company_name) company_name, company_location, company_contact, company_gstin
            FROM sales_orders
            WHERE company_name IS NOT NULL AND company_name != ''
            ORDER BY company_name, created_at DESC
            """
        )
    ).mappings().all()
    result = [dict(r) for r in rows]
    cache_set(key, result, ttl=600)
    return result


@router.get("/{so_id}")
def get_so(so_id: int, db: Session = Depends(get_db), user: dict = Depends(get_current_user)):
    _ = user
    key = f"so:item:{so_id}"
    cached = cache_get(key)
    if cached is not None:
        return cached
    result = _serialize_so(db, so_id)
    cache_set(key, result, ttl=180)
    return result


@router.post("", status_code=201, dependencies=[Depends(require_module("sales_orders"))])
def create_so(
    body: SalesOrderCreate,
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    _ = user
    dup = db.execute(
        text("SELECT id FROM sales_orders WHERE invoice_number = :n"),
        {"n": body.invoice_number.strip()},
    ).first()
    if dup:
        raise HTTPException(400, "Invoice number already exists")

    line_totals: list[tuple[float, dict]] = []
    for line in body.lines:
        tp = float(line.quantity_sold) * float(line.unit_price)
        line_totals.append((tp, line.model_dump()))

    # finished_goods rows this order draws stock from, so the zero-stock
    # cleanup at the end can be scoped to them instead of running globally.
    touched_fg_ids: set[int] = set()

    subtotal = sum(t for t, _ in line_totals)
    gst_amt = subtotal * (body.gst_rate / 100.0)
    total = subtotal + gst_amt

    row = db.execute(
        text(
            """
            INSERT INTO sales_orders (
              invoice_number, company_name, company_location, company_contact, company_gstin,
              sales_date, delivery_date, total_amount, status, payment_status, dispatch_status, delivery_status,
              gst_rate, delivery_details, notes, invoice_document, eway_bill_document, lr_copy_document
            )
            VALUES (
              :inv, :cname, :cloc, :ccon, :gstin, :sdate, :ddate, :total, 1, 1, :dispatch, 'in_process',
              :grate, CAST(:details AS jsonb), :notes,
              CAST(:invoice_doc AS jsonb), CAST(:eway_doc AS jsonb), CAST(:lr_doc AS jsonb)
            )
            RETURNING id
            """
        ),
        {
            "inv": body.invoice_number.strip(),
            "cname": body.company_name.strip(),
            "cloc": body.company_location or "",
            "ccon": body.company_contact or "",
            "gstin": body.company_gstin,
            "sdate": body.sales_date,
            "ddate": body.delivery_date,
            "total": total,
            # Lines below are inserted with dispatched_qty = quantity_sold and
            # finished-goods stock is deducted immediately, so the goods have
            # already left inventory at creation: dispatch_status = 4 (full).
            # This mirrors the existing stock model rather than changing it.
            "dispatch": 4,
            "grate": body.gst_rate,
            "details": json.dumps(body.delivery_details or {}),
            "notes": body.notes,
            "invoice_doc": json.dumps(body.invoice_document) if body.invoice_document else None,
            "eway_doc": json.dumps(body.eway_bill_document) if body.eway_bill_document else None,
            "lr_doc": json.dumps(body.lr_copy_document) if body.lr_copy_document else None,
        },
    ).first()
    so_id = row[0]

    # Stock allocation used to run per line — a lookup, one or more updates and
    # an insert each, a DB round trip apiece (~300 ms to the Supabase pooler).
    # Every row this order can touch is now locked in a single statement,
    # allocated in memory, then written back in two.
    explicit_ids = [int(ld["finished_good_id"]) for _, ld in line_totals if ld.get("finished_good_id")]
    wanted_names = [ld["product_name"].strip() for _, ld in line_totals if not ld.get("finished_good_id")]

    fg_rows = db.execute(
        text(
            """
            SELECT id, product_name, quantity_in_stock, completion_date
            FROM finished_goods
            WHERE id = ANY(:ids)
               OR (product_name = ANY(:names) AND quantity_in_stock > 0)
            ORDER BY id
            FOR UPDATE
            """
        ),
        {"ids": explicit_ids, "names": wanted_names},
    ).mappings().all()

    fg_by_id = {int(r["id"]): r for r in fg_rows}
    # Live stock per row, drawn down as the lines are allocated. Re-reading per
    # line is what made this slow; the running total is the same number the old
    # per-line SELECT would have returned.
    stock = {int(r["id"]): float(r["quantity_in_stock"]) for r in fg_rows}

    # FIFO candidates per product name, oldest batch first. Ties break on id so
    # the allocation is reproducible (the old ORDER BY completion_date alone
    # left same-day batches in whatever order the planner returned).
    fifo_by_name: dict[str, list[int]] = {}
    for r in sorted(fg_rows, key=lambda r: (r["completion_date"], int(r["id"]))):
        if float(r["quantity_in_stock"]) > 0:
            fifo_by_name.setdefault(r["product_name"], []).append(int(r["id"]))

    deducted: dict[int, float] = {}
    item_rows: list[dict] = []

    for tp, ld in line_totals:
        qty_needed = float(ld["quantity_sold"])
        fgid = ld.get("finished_good_id")

        if fgid:
            fgid = int(fgid)
            fg = fg_by_id.get(fgid)
            if not fg:
                raise HTTPException(400, f"Finished good id {fgid} not found")
            if stock[fgid] < qty_needed:
                raise HTTPException(
                    400,
                    f"Insufficient stock for '{fg['product_name']}': available {stock[fgid]}, required {qty_needed}",
                )
            stock[fgid] -= qty_needed
            deducted[fgid] = deducted.get(fgid, 0.0) + qty_needed
            touched_fg_ids.add(fgid)
        else:
            pname = ld["product_name"].strip()
            candidates = fifo_by_name.get(pname, [])
            available = sum(stock[i] for i in candidates)
            if available < qty_needed:
                raise HTTPException(
                    400,
                    f"Insufficient stock for '{pname}': available {available}, required {qty_needed}",
                )
            rem = qty_needed
            for i in candidates:
                if rem <= 0:
                    break
                deduct = min(rem, stock[i])
                if deduct <= 0:
                    continue  # already drained by an earlier line of this order
                stock[i] -= deduct
                deducted[i] = deducted.get(i, 0.0) + deduct
                touched_fg_ids.add(i)
                rem -= deduct

        item_rows.append(
            {
                "fgid": fgid,
                "pn": ld["product_name"].strip(),
                "pc": ld.get("product_code"),
                "qty": qty_needed,
                "up": float(ld["unit_price"]),
                "tp": tp,
                "notes": ld.get("notes"),
            }
        )

    if deducted:
        db.execute(
            text(
                """
                UPDATE finished_goods f
                SET quantity_in_stock = f.quantity_in_stock - d.qty
                FROM unnest(CAST(:ids AS bigint[]), CAST(:qtys AS double precision[]))
                     AS d(id, qty)
                WHERE f.id = d.id
                """
            ),
            {"ids": list(deducted.keys()), "qtys": list(deducted.values())},
        )

    if item_rows:
        db.execute(
            text(
                """
                INSERT INTO sales_order_items (
                  sales_order_id, finished_good_id, product_name, product_code,
                  quantity_sold, unit_price, total_price, notes, dispatched_qty
                )
                SELECT :sid, fgid, pn, pc, qty, up, tp, notes, qty
                FROM unnest(
                    CAST(:fgids AS bigint[]), CAST(:pns AS text[]), CAST(:pcs AS text[]),
                    CAST(:qtys AS double precision[]), CAST(:ups AS double precision[]),
                    CAST(:tps AS double precision[]), CAST(:notes AS text[])
                ) AS t(fgid, pn, pc, qty, up, tp, notes)
                """
            ),
            {
                "sid": so_id,
                "fgids": [r["fgid"] for r in item_rows],
                "pns": [r["pn"] for r in item_rows],
                "pcs": [r["pc"] for r in item_rows],
                "qtys": [r["qty"] for r in item_rows],
                "ups": [r["up"] for r in item_rows],
                "tps": [r["tp"] for r in item_rows],
                "notes": [r["notes"] for r in item_rows],
            },
        )

    # Clear out finished-goods rows this order drained to zero.
    #
    # This used to run unscoped — `DELETE FROM finished_goods WHERE
    # quantity_in_stock <= 0` with no reference to the order — so creating one
    # sales order deleted every zero-stock finished-goods row in the database,
    # including rows belonging to unrelated orders and work orders. Now limited
    # to the rows this order actually drew from.
    if touched_fg_ids:
        fg_ids = sorted(touched_fg_ids)
        db.execute(
            text(
                "UPDATE sales_order_items SET finished_good_id = NULL "
                "WHERE finished_good_id = ANY(:ids) AND finished_good_id IN "
                "(SELECT id FROM finished_goods WHERE quantity_in_stock <= 0)"
            ),
            {"ids": fg_ids},
        )
        db.execute(
            text(
                "DELETE FROM finished_goods "
                "WHERE id = ANY(:ids) AND quantity_in_stock <= 0"
            ),
            {"ids": fg_ids},
        )

    db.commit()
    cache_bust("so", "fg")
    return _serialize_so(db, so_id)


@router.patch("/{so_id}", dependencies=[Depends(require_module("sales_orders"))])
def update_so(
    so_id: int,
    body: SalesOrderUpdate,
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    _ = user
    if not db.execute(text("SELECT id FROM sales_orders WHERE id = :id"), {"id": so_id}).first():
        raise HTTPException(404, "Sales order not found")

    current_lines = {
        r["id"]: dict(r)
        for r in db.execute(
            text("SELECT id, dispatched_qty FROM sales_order_items WHERE sales_order_id = :id"),
            {"id": so_id},
        ).mappings().all()
    }
    incoming_ids = {l.id for l in body.lines if l.id is not None}

    # Block removal of lines that have been partially/fully dispatched
    for lid, line in current_lines.items():
        if lid not in incoming_ids and float(line["dispatched_qty"] or 0) > 0:
            raise HTTPException(
                400,
                f"Cannot remove a line that has already been dispatched (line id {lid}).",
            )

    # Validate before writing, so the first offending line still decides the 400
    # and a rejected edit leaves the existing lines untouched.
    to_update = []
    to_insert = []
    for line in body.lines:
        if line.id and line.id in current_lines:
            dispatched = float(current_lines[line.id]["dispatched_qty"] or 0)
            if line.quantity_sold < dispatched:
                raise HTTPException(
                    400,
                    f"Quantity for '{line.product_name}' cannot be less than already dispatched ({dispatched}).",
                )
            to_update.append(line)
        else:
            to_insert.append(line)

    # A malformed request can repeat a line id; keep the last one so the batched
    # UPDATE matches each row against exactly one source row.
    to_update = list({l.id: l for l in to_update}.values())

    # Delete safe-to-remove lines
    removed = [lid for lid in current_lines if lid not in incoming_ids]
    if removed:
        db.execute(text("DELETE FROM sales_order_items WHERE id = ANY(:ids)"), {"ids": removed})

    # One round trip per line used to make editing a long order slow; each of
    # these writes the whole batch in a single statement.
    if to_update:
        db.execute(
            text(
                """
                UPDATE sales_order_items s
                SET product_name = u.pn, product_code = u.pc, quantity_sold = u.qty,
                    unit_price = u.up, total_price = u.tp, notes = u.notes
                FROM unnest(CAST(:lids AS bigint[]), CAST(:pns AS text[]), CAST(:pcs AS text[]),
                            CAST(:qtys AS double precision[]), CAST(:ups AS double precision[]),
                            CAST(:tps AS double precision[]), CAST(:notes AS text[]))
                     AS u(lid, pn, pc, qty, up, tp, notes)
                WHERE s.id = u.lid
                """
            ),
            {
                "lids": [l.id for l in to_update],
                "pns": [l.product_name for l in to_update],
                "pcs": [l.product_code for l in to_update],
                "qtys": [float(l.quantity_sold) for l in to_update],
                "ups": [float(l.unit_price) for l in to_update],
                "tps": [float(l.quantity_sold) * float(l.unit_price) for l in to_update],
                "notes": [l.notes for l in to_update],
            },
        )

    if to_insert:
        db.execute(
            text(
                """
                INSERT INTO sales_order_items
                    (sales_order_id, finished_good_id, product_name, product_code,
                     quantity_sold, unit_price, total_price, notes)
                SELECT :sid, fgid, pn, pc, qty, up, tp, notes
                FROM unnest(CAST(:fgids AS bigint[]), CAST(:pns AS text[]), CAST(:pcs AS text[]),
                            CAST(:qtys AS double precision[]), CAST(:ups AS double precision[]),
                            CAST(:tps AS double precision[]), CAST(:notes AS text[]))
                     AS t(fgid, pn, pc, qty, up, tp, notes)
                """
            ),
            {
                "sid": so_id,
                "fgids": [l.finished_good_id for l in to_insert],
                "pns": [l.product_name for l in to_insert],
                "pcs": [l.product_code for l in to_insert],
                "qtys": [float(l.quantity_sold) for l in to_insert],
                "ups": [float(l.unit_price) for l in to_insert],
                "tps": [float(l.quantity_sold) * float(l.unit_price) for l in to_insert],
                "notes": [l.notes for l in to_insert],
            },
        )

    db.execute(
        text(
            "UPDATE sales_orders SET company_name=:cname, company_location=:cloc, company_contact=:ccon, "
            "company_gstin=:gstin, sales_date=:sdate, delivery_date=:ddate, gst_rate=:grate, "
            "delivery_details=CAST(:details AS jsonb), notes=:notes, "
            "invoice_document=CAST(:invoice_doc AS jsonb), eway_bill_document=CAST(:eway_doc AS jsonb), "
            "lr_copy_document=CAST(:lr_doc AS jsonb), "
            "updated_at=now() "
            "WHERE id=:id"
        ),
        {
            "cname": body.company_name.strip(), "cloc": body.company_location, "ccon": body.company_contact,
            "gstin": body.company_gstin, "sdate": body.sales_date, "ddate": body.delivery_date,
            "grate": body.gst_rate, "details": json.dumps(body.delivery_details or {}),
            "notes": body.notes, "id": so_id,
            "invoice_doc": json.dumps(body.invoice_document) if body.invoice_document else None,
            "eway_doc": json.dumps(body.eway_bill_document) if body.eway_bill_document else None,
            "lr_doc": json.dumps(body.lr_copy_document) if body.lr_copy_document else None,
        },
    )
    # Recomputes total_amount from the new lines, the extra costs and the GST
    # rate, then re-applies the chosen round-off direction to the new base.
    _reapply_round_off(db, so_id)
    db.commit()
    cache_bust("so")
    return _serialize_so(db, so_id)


class PaymentUpdate(BaseModel):
    # 1 = Not Received, 2 = Partially Received, 3 = Received
    payment_status: int = Field(ge=1, le=3)
    payment_amount: Optional[float] = Field(default=None, ge=0)

@router.patch("/{so_id}/payment", dependencies=[Depends(require_module("sales_orders"))])
def update_payment(so_id: int, body: PaymentUpdate, db: Session = Depends(get_db), user: dict = Depends(get_current_user)):
    _ = user
    row = db.execute(text("SELECT id, total_amount FROM sales_orders WHERE id = :id"), {"id": so_id}).first()
    if not row:
        raise HTTPException(404, "Sales order not found")
    if body.payment_status == 2 and body.payment_amount is not None:
        if body.payment_amount > float(row.total_amount):
            raise HTTPException(400, f"Payment amount cannot exceed the order total of ₹{float(row.total_amount):.2f}.")
    # Clear amount when moving away from Partial
    amt = body.payment_amount if body.payment_status == 2 else None
    # Writes payment_status (authoritative) and keeps the legacy `status`
    # column mirrored so any reader not yet migrated keeps working. Dispatch
    # no longer touches `status`, so the two can no longer overwrite each
    # other. payment_received is derived here — it existed in the schema from
    # the start but no endpoint ever wrote it.
    db.execute(
        text(
            "UPDATE sales_orders SET payment_status = :st, status = :st, "
            "payment_received = :recv, payment_amount = :amt, updated_at = now() "
            "WHERE id = :id"
        ),
        {
            "st": body.payment_status,
            "recv": body.payment_status == 3,
            "amt": amt,
            "id": so_id,
        },
    )
    db.commit()
    cache_bust("so")
    return _serialize_so(db, so_id)


class DeliveryStatusUpdate(BaseModel):
    # 'in_process' = In Process, 'delivered' = Delivered
    delivery_status: Literal["in_process", "delivered"]


@router.patch("/{so_id}/delivery", dependencies=[Depends(require_module("sales_orders"))])
def update_delivery_status(
    so_id: int,
    body: DeliveryStatusUpdate,
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    _ = user
    row = db.execute(text("SELECT id FROM sales_orders WHERE id = :id"), {"id": so_id}).first()
    if not row:
        raise HTTPException(404, "Sales order not found")
    if body.delivery_status == "delivered":
        db.execute(
            text(
                "UPDATE sales_orders SET delivery_status = :st, "
                "actual_delivery_date = COALESCE(actual_delivery_date, CURRENT_DATE), "
                "updated_at = now() WHERE id = :id"
            ),
            {"st": body.delivery_status, "id": so_id},
        )
    else:
        db.execute(
            text(
                "UPDATE sales_orders SET delivery_status = :st, "
                "actual_delivery_date = NULL, "
                "updated_at = now() WHERE id = :id"
            ),
            {"st": body.delivery_status, "id": so_id},
        )
    db.commit()
    cache_bust("so")
    return _serialize_so(db, so_id)


class AdditionalCostItem(BaseModel):
    label: str = Field(min_length=1)
    amount: float = Field(ge=0)

class AdditionalCostsBody(BaseModel):
    items: List[AdditionalCostItem] = Field(default_factory=list)

@router.patch("/{so_id}/additional-costs", dependencies=[Depends(require_module("sales_orders"))])
def update_additional_costs(so_id: int, body: AdditionalCostsBody, db: Session = Depends(get_db), user: dict = Depends(get_current_user)):
    _ = user
    if not db.execute(text("SELECT id FROM sales_orders WHERE id = :id"), {"id": so_id}).first():
        raise HTTPException(404, "Sales order not found")
    items_json = json.dumps([{"label": i.label, "amount": i.amount} for i in body.items])
    db.execute(
        text("UPDATE sales_orders SET additional_costs = CAST(:ac AS jsonb), updated_at = now() WHERE id = :id"),
        {"ac": items_json, "id": so_id},
    )
    # total_amount is derived from the costs just written, with the chosen
    # round-off direction re-applied to the new base.
    _reapply_round_off(db, so_id)
    db.commit()
    cache_bust("so")
    return _serialize_so(db, so_id)


class RoundOffBody(BaseModel):
    # 'down' = floor to the whole rupee, 'up' = ceil, 'none' = remove it
    mode: Literal["none", "down", "up"]


@router.patch("/{so_id}/round-off", dependencies=[Depends(require_module("sales_orders"))])
def update_round_off(so_id: int, body: RoundOffBody, db: Session = Depends(get_db), user: dict = Depends(get_current_user)):
    """
    Round the grand total down or up to the nearest whole rupee, or clear the
    round-off. Only the direction comes from the client — the delta itself is
    derived from the server's own base total, so it can never disagree with
    the stored total_amount.
    """
    _ = user
    # _reapply_round_off raises 404 itself if the order is gone, so this is a
    # single SELECT + single UPDATE — no separate existence check.
    _reapply_round_off(db, so_id, mode=body.mode)
    db.commit()
    cache_bust("so")
    return _serialize_so(db, so_id)


class DispatchItem(BaseModel):
    line_id: int
    dispatch_qty: float

class DispatchCreate(BaseModel):
    items: List[DispatchItem]

@router.post("/{so_id}/dispatch", dependencies=[Depends(require_module("sales_orders"))])
def dispatch_so(so_id: int, body: DispatchCreate, db: Session = Depends(get_db), user: dict = Depends(get_current_user)):
    _ = user
    po_row = db.execute(
        text("SELECT id, dispatch_status FROM sales_orders WHERE id = :id FOR UPDATE"),
        {"id": so_id}
    ).mappings().first()
    if not po_row:
        raise HTTPException(404, "Sales order not found")

    lines = {
        r["id"]: r
        for r in db.execute(
            text("SELECT id, finished_good_id, product_name, quantity_sold, dispatched_qty FROM sales_order_items WHERE sales_order_id = :id"),
            {"id": so_id}
        ).mappings().all()
    }

    active = [i for i in body.items if i.dispatch_qty > 0]

    # Every finished-goods row this dispatch can touch, locked in one statement
    # instead of one lookup (and one update) per item. The checks below still
    # run in item order, so the same input still fails on the same item.
    explicit_ids = [
        int(lines[i.line_id]["finished_good_id"])
        for i in active
        if i.line_id in lines and lines[i.line_id]["finished_good_id"]
    ]
    wanted_names = [
        lines[i.line_id]["product_name"].strip()
        for i in active
        if i.line_id in lines and not lines[i.line_id]["finished_good_id"]
    ]

    fg_rows = db.execute(
        text(
            """
            SELECT id, product_name, quantity_in_stock, completion_date
            FROM finished_goods
            WHERE id = ANY(:ids)
               OR (product_name = ANY(:names) AND quantity_in_stock > 0)
            ORDER BY id
            FOR UPDATE
            """
        ),
        {"ids": explicit_ids, "names": wanted_names},
    ).mappings().all() if active else []

    fg_by_id = {int(r["id"]): r for r in fg_rows}
    stock = {int(r["id"]): float(r["quantity_in_stock"]) for r in fg_rows}
    fifo_by_name: dict[str, list[int]] = {}
    for r in sorted(fg_rows, key=lambda r: (r["completion_date"], int(r["id"]))):
        if float(r["quantity_in_stock"]) > 0:
            fifo_by_name.setdefault(r["product_name"], []).append(int(r["id"]))

    dispatched_add: dict[int, float] = {}
    deducted: dict[int, float] = {}

    for item in active:
        line = lines.get(item.line_id)
        if not line:
            raise HTTPException(400, f"Line {item.line_id} invalid")

        needed = line["quantity_sold"] - line["dispatched_qty"]
        if item.dispatch_qty > needed:
            raise HTTPException(400, f"Cannot dispatch {item.dispatch_qty} for {line['product_name']}, max {needed}")

        dispatched_add[item.line_id] = dispatched_add.get(item.line_id, 0.0) + float(item.dispatch_qty)

        # Deduct from Finished Goods. Every branch checks sufficiency first —
        # without it a dispatch drove quantity_in_stock negative silently.
        qty_needed = float(item.dispatch_qty)
        if line["finished_good_id"]:
            fgid = int(line["finished_good_id"])
            fg = fg_by_id.get(fgid)
            if not fg:
                raise HTTPException(
                    400,
                    f"Finished good for '{line['product_name']}' no longer exists in stock.",
                )
            if stock[fgid] < qty_needed:
                raise HTTPException(
                    400,
                    f"Insufficient stock for '{fg['product_name']}': "
                    f"available {stock[fgid]}, required {qty_needed}",
                )
            stock[fgid] -= qty_needed
            deducted[fgid] = deducted.get(fgid, 0.0) + qty_needed
        else:
            pname = line["product_name"].strip()
            # FIFO deduction
            candidates = fifo_by_name.get(pname, [])
            available = sum(stock[i] for i in candidates)
            if available < qty_needed:
                raise HTTPException(
                    400,
                    f"Insufficient stock for '{pname}': "
                    f"available {available}, required {qty_needed}",
                )

            rem = qty_needed
            for i in candidates:
                if rem <= 0:
                    break
                deduct = min(rem, stock[i])
                if deduct <= 0:
                    continue  # drained by an earlier item of this dispatch
                stock[i] -= deduct
                deducted[i] = deducted.get(i, 0.0) + deduct
                rem -= deduct

    if dispatched_add:
        db.execute(
            text(
                """
                UPDATE sales_order_items s
                SET dispatched_qty = s.dispatched_qty + a.qty
                FROM unnest(CAST(:lids AS bigint[]), CAST(:qtys AS double precision[]))
                     AS a(lid, qty)
                WHERE s.id = a.lid
                """
            ),
            {"lids": list(dispatched_add.keys()), "qtys": list(dispatched_add.values())},
        )

    if deducted:
        db.execute(
            text(
                """
                UPDATE finished_goods f
                SET quantity_in_stock = f.quantity_in_stock - d.qty
                FROM unnest(CAST(:ids AS bigint[]), CAST(:qtys AS double precision[]))
                     AS d(id, qty)
                WHERE f.id = d.id
                """
            ),
            {"ids": list(deducted.keys()), "qtys": list(deducted.values())},
        )

    # Update SO status
    lines_after = db.execute(
        text("SELECT quantity_sold, dispatched_qty FROM sales_order_items WHERE sales_order_id = :id"),
        {"id": so_id}
    ).mappings().all()
    
    all_done = all(r["dispatched_qty"] >= r["quantity_sold"] for r in lines_after)
    any_done = any(r["dispatched_qty"] > 0 for r in lines_after)

    # Writes dispatch_status only. This used to write `status`, which the
    # payment endpoint also owned — so recording a dispatch silently destroyed
    # the payment state (and vice-versa). The two are now separate columns.
    new_status = po_row["dispatch_status"]
    if all_done:
        new_status = 4  # Full Dispatch
    elif any_done:
        new_status = 3  # Partial Dispatch

    if new_status != po_row["dispatch_status"]:
        db.execute(
            text("UPDATE sales_orders SET dispatch_status = :st, updated_at = now() WHERE id = :id"),
            {"st": new_status, "id": so_id},
        )

    db.commit()
    cache_bust("so", "fg")
    return _serialize_so(db, so_id)


@router.delete("/{so_id}", status_code=204, dependencies=[Depends(require_module("sales_orders"))])
def delete_so(so_id: int, db: Session = Depends(get_db), user: dict = Depends(get_current_user)):
    _ = user
    if not db.execute(text("SELECT id FROM sales_orders WHERE id = :id"), {"id": so_id}).first():
        raise HTTPException(404, "Sales order not found")
    db.execute(text("DELETE FROM sales_order_items WHERE sales_order_id = :id"), {"id": so_id})
    db.execute(text("DELETE FROM sales_orders WHERE id = :id"), {"id": so_id})
    db.commit()
    cache_bust("so")

