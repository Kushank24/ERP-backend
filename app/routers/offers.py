from __future__ import annotations

import io
import re
from datetime import date
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..cache import cache_bust, cache_get, cache_set
from ..db import get_db
from ..deps import get_current_user, require_module
from ..pdf_service import PDFGenerationService

router = APIRouter(prefix="/offers", tags=["offers"])

VALID_STATUSES = {"draft", "sent", "accepted", "partial", "rejected", "expired"}
_pdf_svc = PDFGenerationService()


class SpecValueIn(BaseModel):
    specification_id: int
    value: str


class OfferItemIn(BaseModel):
    product_id: Optional[int] = None
    description: str = Field(min_length=1)
    quantity: int = Field(default=1, ge=1)
    unit: str = Field(default="PC", max_length=10)
    unit_price: float = Field(default=0, ge=0)
    specifications: List[SpecValueIn] = Field(default_factory=list)


class OfferCreate(BaseModel):
    enquiry_id: Optional[int] = None
    company_id: Optional[int] = None
    offer_number: str = Field(min_length=1)
    offer_date: date = Field(default_factory=date.today)
    valid_until: Optional[date] = None
    currency: str = "INR"
    packing_charges_pct: float = 0
    freight_charges: float = 0
    gst_pct: float = 18
    kind_attn: Optional[str] = None
    terms_conditions: Optional[str] = None
    notes: Optional[str] = None
    items: List[OfferItemIn] = Field(default_factory=list)


class OfferUpdate(OfferCreate):
    pass


class StatusUpdate(BaseModel):
    status: str
    follow_up_comments: Optional[str] = None


class ProformaInvoiceBody(BaseModel):
    pi_number: str = Field(min_length=1, max_length=100)
    pi_date: date = Field(default_factory=date.today)
    po_number: Optional[str] = None
    po_date: Optional[date] = None
    dispatch_date: Optional[date] = None
    payment_terms: Optional[str] = None


def _indian_fy_label(d: date) -> str:
    start_year = d.year if d.month >= 4 else d.year - 1
    return f"{start_year}-{str(start_year + 1)[-2:]}"


def _suggest_pi_number(db: Session, ref_date: Optional[date] = None) -> str:
    fy = _indian_fy_label(ref_date or date.today())
    prefix = f"ES/{fy}/PI/"
    existing = db.execute(
        text("SELECT pi_number FROM offers WHERE pi_number LIKE :prefix"),
        {"prefix": f"{prefix}%"},
    ).scalars().all()
    max_seq = 0
    for val in existing:
        m = re.search(r"(\d+)\s*$", str(val or ""))
        if m:
            max_seq = max(max_seq, int(m.group(1)))
    return f"{prefix}{max_seq + 1:04d}"


def _calc_totals(items: list, packing_pct: float, freight: float, gst_pct: float) -> dict:
    subtotal = sum(i.quantity * i.unit_price for i in items)
    packing = subtotal * (packing_pct / 100)
    assessable = subtotal + packing + freight
    gst_amt = assessable * (gst_pct / 100)
    total = assessable + gst_amt
    return {"subtotal": subtotal, "total_amount": total}


def _get_status(db: Session, offer_id: int) -> str:
    row = db.execute(
        text("SELECT status FROM offers WHERE id = :id"), {"id": offer_id}
    ).first()
    if not row:
        raise HTTPException(status_code=404, detail="Offer not found")
    return row[0]


def _serialize(db: Session, offer_id: int) -> dict:
    offer = db.execute(
        text("""
            SELECT o.*,
                   c.name AS company_name, c.gstin AS company_gstin,
                   c.address AS company_address,
                   c.contact_person AS company_contact_person,
                   COALESCE(o.kind_attn, c.contact_person) AS contact_person,
                   c.phone AS company_phone, c.email AS company_email,
                   e.enquiry_number,
                   e.reference_number AS enquiry_reference_number
            FROM offers o
            LEFT JOIN companies c ON c.id = o.company_id
            LEFT JOIN enquiries e ON e.id = o.enquiry_id
            WHERE o.id = :id
        """),
        {"id": offer_id},
    ).mappings().first()
    if not offer:
        raise HTTPException(status_code=404, detail="Offer not found")

    items = db.execute(
        text("""
            SELECT oi.*, cp.model_name AS product_name_resolved, cp.definition
            FROM offer_items oi
            LEFT JOIN catalog_products cp ON cp.id = oi.product_id
            WHERE oi.offer_id = :id
            ORDER BY oi.id
        """),
        {"id": offer_id},
    ).mappings().all()

    # Fetch ALL specs for ALL items in one query instead of one query per item
    item_ids = [item["id"] for item in items]
    specs_by_item: dict[int, list] = {iid: [] for iid in item_ids}
    if item_ids:
        all_specs = db.execute(
            text("""
                SELECT ois.offer_item_id, ois.specification_id, ois.value, s.name AS spec_name,
                       COALESCE(cps.display_order, 9999) AS display_order
                FROM offer_item_specifications ois
                JOIN specifications s ON s.id = ois.specification_id
                JOIN offer_items oi ON oi.id = ois.offer_item_id
                LEFT JOIN catalog_product_specifications cps
                       ON cps.catalog_product_id = oi.product_id
                      AND cps.specification_id = ois.specification_id
                WHERE ois.offer_item_id = ANY(:ids)
                ORDER BY ois.offer_item_id, COALESCE(cps.display_order, 9999), s.name
            """),
            {"ids": item_ids},
        ).mappings().all()
        for row in all_specs:
            specs_by_item[row["offer_item_id"]].append(dict(row))

    item_list = [
        {**dict(item), "specifications": specs_by_item[item["id"]]}
        for item in items
    ]

    return {**dict(offer), "items": item_list}


@router.get("/price-history")
def get_price_history(
    company_id: int,
    product_id: int,
    limit: int = 5,
    db: Session = Depends(get_db),
    _user: dict = Depends(get_current_user),
):
    """Return the last N unit prices quoted to a company for a specific product."""
    key = f"offers:price_history:{company_id}:{product_id}:{limit}"
    cached = cache_get(key)
    if cached is not None:
        return cached
    rows = db.execute(
        text("""
            SELECT o.offer_number, o.offer_date, o.status,
                   oi.unit_price, oi.quantity
            FROM offer_items oi
            JOIN offers o ON o.id = oi.offer_id
            WHERE o.company_id = :company_id AND oi.product_id = :product_id
            ORDER BY o.offer_date DESC, o.id DESC
            LIMIT :limit
        """),
        {"company_id": company_id, "product_id": product_id, "limit": limit},
    ).mappings().all()
    result = [dict(r) for r in rows]
    cache_set(key, result, ttl=180)
    return result


@router.get("/proforma-invoice/next-number")
def get_next_pi_number(
    pi_date: Optional[date] = None,
    db: Session = Depends(get_db),
    _user: dict = Depends(get_current_user),
):
    return {"pi_number": _suggest_pi_number(db, pi_date)}


@router.get("")
def list_offers(
    status: Optional[str] = None,
    company_id: Optional[int] = None,
    q: Optional[str] = None,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    limit: int = 50,
    offset: int = 0,
    db: Session = Depends(get_db),
    _user: dict = Depends(get_current_user),
):
    key = f"offers:list:{status}:{company_id}:{q}:{date_from}:{date_to}:{limit}:{offset}"
    cached = cache_get(key)
    if cached is not None:
        return cached
    where = []
    params: dict = {}
    if status:
        where.append("o.status = :status")
        params["status"] = status
    if company_id:
        where.append("o.company_id = :company_id")
        params["company_id"] = company_id
    if q:
        where.append("(c.name ILIKE :q OR o.offer_number ILIKE :q)")
        params["q"] = f"%{q}%"
    if date_from:
        where.append("o.created_at::date >= :date_from")
        params["date_from"] = date_from
    if date_to:
        where.append("o.created_at::date <= :date_to")
        params["date_to"] = date_to

    clause = ("WHERE " + " AND ".join(where)) if where else ""
    base = f"""
        FROM offers o
        LEFT JOIN companies c ON c.id = o.company_id
        LEFT JOIN enquiries e ON e.id = o.enquiry_id
        {clause}
    """
    total = db.execute(text(f"SELECT COUNT(*) {base}"), params).scalar()
    params["limit"] = limit
    params["offset"] = offset
    rows = db.execute(
        text(f"""
            SELECT o.*, c.name AS company_name, e.enquiry_number,
                   o.call_status, o.called_at, o.call_remarks {base}
            ORDER BY o.created_at DESC, o.id DESC
            LIMIT :limit OFFSET :offset
        """),
        params,
    ).mappings().all()
    result = {"data": [dict(r) for r in rows], "total": total}
    cache_set(key, result, ttl=180)
    return result


@router.post("", status_code=201, dependencies=[Depends(require_module("offers"))])
def create_offer(
    body: OfferCreate,
    db: Session = Depends(get_db),
    _user: dict = Depends(get_current_user),
):
    # Check offer_number uniqueness
    existing = db.execute(
        text("SELECT id FROM offers WHERE offer_number = :n"), {"n": body.offer_number}
    ).first()
    if existing:
        raise HTTPException(400, "Offer number already exists")

    totals = _calc_totals(body.items, body.packing_charges_pct, body.freight_charges, body.gst_pct)

    row = db.execute(
        text("""
            INSERT INTO offers
                (enquiry_id, company_id, offer_number, offer_date, valid_until,
                 currency, packing_charges_pct, freight_charges, gst_pct,
                 kind_attn, subtotal, total_amount, terms_conditions, notes)
            VALUES
                (:enquiry_id, :company_id, :offer_number, :offer_date, :valid_until,
                 :currency, :packing_charges_pct, :freight_charges, :gst_pct,
                 :kind_attn, :subtotal, :total_amount, :terms_conditions, :notes)
            RETURNING id
        """),
        {
            "enquiry_id": body.enquiry_id,
            "company_id": body.company_id,
            "offer_number": body.offer_number,
            "offer_date": body.offer_date,
            "valid_until": body.valid_until,
            "currency": body.currency,
            "packing_charges_pct": body.packing_charges_pct,
            "freight_charges": body.freight_charges,
            "gst_pct": body.gst_pct,
            "kind_attn": body.kind_attn or None,
            "subtotal": totals["subtotal"],
            "total_amount": totals["total_amount"],
            "terms_conditions": body.terms_conditions,
            "notes": body.notes,
        },
    ).mappings().first()
    offer_id = row["id"]

    _insert_items(db, offer_id, body.items)

    # If linked to an enquiry, mark it as offer_sent
    if body.enquiry_id:
        db.execute(
            text("UPDATE enquiries SET status = 'offer_sent' WHERE id = :id"),
            {"id": body.enquiry_id},
        )

    db.commit()
    cache_bust("offers")
    return _serialize(db, offer_id)


@router.get("/{offer_id}")
def get_offer(
    offer_id: int,
    db: Session = Depends(get_db),
    _user: dict = Depends(get_current_user),
):
    key = f"offers:item:{offer_id}"
    cached = cache_get(key)
    if cached is not None:
        return cached
    result = _serialize(db, offer_id)
    cache_set(key, result, ttl=180)
    return result


@router.put("/{offer_id}", dependencies=[Depends(require_module("offers"))])
def update_offer(
    offer_id: int,
    body: OfferUpdate,
    db: Session = Depends(get_db),
    _user: dict = Depends(get_current_user),
):
    totals = _calc_totals(body.items, body.packing_charges_pct, body.freight_charges, body.gst_pct)

    db.execute(
        text("""
            UPDATE offers
            SET enquiry_id = :enquiry_id, company_id = :company_id,
                offer_number = :offer_number, offer_date = :offer_date,
                valid_until = :valid_until, currency = :currency,
                packing_charges_pct = :packing_charges_pct, freight_charges = :freight_charges,
                gst_pct = :gst_pct, kind_attn = :kind_attn,
                subtotal = :subtotal, total_amount = :total_amount,
                terms_conditions = :terms_conditions, notes = :notes
            WHERE id = :id
        """),
        {
            "id": offer_id,
            "enquiry_id": body.enquiry_id,
            "company_id": body.company_id,
            "offer_number": body.offer_number,
            "offer_date": body.offer_date,
            "valid_until": body.valid_until,
            "currency": body.currency,
            "packing_charges_pct": body.packing_charges_pct,
            "freight_charges": body.freight_charges,
            "gst_pct": body.gst_pct,
            "kind_attn": body.kind_attn or None,
            "subtotal": totals["subtotal"],
            "total_amount": totals["total_amount"],
            "terms_conditions": body.terms_conditions,
            "notes": body.notes,
        },
    )

    db.execute(text("DELETE FROM offer_items WHERE offer_id = :id"), {"id": offer_id})
    _insert_items(db, offer_id, body.items)
    db.commit()
    cache_bust("offers")
    return _serialize(db, offer_id)


@router.patch("/{offer_id}/status", dependencies=[Depends(require_module("offers"))])
def update_status(
    offer_id: int,
    body: StatusUpdate,
    db: Session = Depends(get_db),
    _user: dict = Depends(get_current_user),
):
    if body.status not in VALID_STATUSES:
        raise HTTPException(400, f"Invalid status. Choose from: {VALID_STATUSES}")

    db.execute(
        text("""
            UPDATE offers
            SET status = :status, follow_up_comments = :comments
            WHERE id = :id
        """),
        {"id": offer_id, "status": body.status, "comments": body.follow_up_comments},
    )
    db.commit()
    cache_bust("offers")
    return _serialize(db, offer_id)


@router.patch("/{offer_id}/call-status", dependencies=[Depends(require_module("offers"))])
def update_call_status(
    offer_id: int,
    db: Session = Depends(get_db),
    _user: dict = Depends(get_current_user),
):
    row = db.execute(
        text("SELECT call_status FROM offers WHERE id = :id"), {"id": offer_id}
    ).first()
    if not row:
        raise HTTPException(status_code=404, detail="Offer not found")
    new_status = not row[0]
    db.execute(
        text(
            "UPDATE offers SET call_status = :cs, called_at = CASE WHEN :cs THEN now() ELSE NULL END "
            "WHERE id = :id"
        ),
        {"cs": new_status, "id": offer_id},
    )
    db.commit()
    cache_bust("offers")
    return {"call_status": new_status}


class CallRemarksBody(BaseModel):
    remarks: Optional[str] = None


@router.patch("/{offer_id}/call-remarks", dependencies=[Depends(require_module("offers"))])
def update_call_remarks(
    offer_id: int,
    body: CallRemarksBody,
    db: Session = Depends(get_db),
    _user: dict = Depends(get_current_user),
):
    row = db.execute(
        text("SELECT id FROM offers WHERE id = :id"), {"id": offer_id}
    ).first()
    if not row:
        raise HTTPException(status_code=404, detail="Offer not found")
    db.execute(
        text("UPDATE offers SET call_remarks = :r WHERE id = :id"),
        {"r": body.remarks or None, "id": offer_id},
    )
    db.commit()
    cache_bust("offers")
    return {"call_remarks": body.remarks}


@router.patch("/{offer_id}/items/{item_id}/accepted", dependencies=[Depends(require_module("offers"))])
def toggle_item_accepted(
    offer_id: int,
    item_id: int,
    db: Session = Depends(get_db),
    _user: dict = Depends(get_current_user),
):
    row = db.execute(
        text("SELECT accepted FROM offer_items WHERE id = :item_id AND offer_id = :offer_id"),
        {"item_id": item_id, "offer_id": offer_id},
    ).first()
    if not row:
        raise HTTPException(status_code=404, detail="Item not found")
    new_val = not row[0]
    db.execute(
        text("UPDATE offer_items SET accepted = :v WHERE id = :item_id"),
        {"v": new_val, "item_id": item_id},
    )
    db.commit()
    cache_bust("offers")
    return {"accepted": new_val}


@router.delete("/{offer_id}", status_code=204, dependencies=[Depends(require_module("offers"))])
def delete_offer(
    offer_id: int,
    db: Session = Depends(get_db),
    _user: dict = Depends(get_current_user),
):
    db.execute(text("DELETE FROM offers WHERE id = :id"), {"id": offer_id})
    db.commit()
    cache_bust("offers")


@router.get("/{offer_id}/pdf")
def download_offer_pdf(
    offer_id: int,
    variant: str = Query("normal", pattern="^(normal|tender)$"),
    db: Session = Depends(get_db),
    _user: dict = Depends(get_current_user),
):
    offer = _serialize(db, offer_id)
    pdf_bytes = _pdf_svc.generate_offer_pdf(offer, variant=variant)
    safe_num = offer["offer_number"].replace("/", "-")
    suffix = "-Tender" if variant == "tender" else ""
    return StreamingResponse(
        io.BytesIO(pdf_bytes.getvalue()),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="Offer-{safe_num}{suffix}.pdf"'},
    )


@router.post("/{offer_id}/proforma-invoice", dependencies=[Depends(require_module("offers"))])
def generate_proforma_invoice(
    offer_id: int,
    body: ProformaInvoiceBody,
    db: Session = Depends(get_db),
    _user: dict = Depends(get_current_user),
):
    offer = _serialize(db, offer_id)
    if offer.get("status") not in ("accepted", "partial"):
        raise HTTPException(
            400,
            "Performa Invoice can only be generated for accepted offers.",
        )

    items = offer.get("items") or []
    if offer.get("status") == "partial":
        items = [it for it in items if it.get("accepted") is not False]
    if not items:
        raise HTTPException(
            400,
            "No accepted items found on this offer to generate a Performa Invoice.",
        )

    pi_number = body.pi_number.strip()
    po_number = body.po_number.strip() if body.po_number and body.po_number.strip() else None
    payment_terms = (
        body.payment_terms.strip()
        if body.payment_terms and body.payment_terms.strip()
        else None
    )

    db.execute(
        text("""
            UPDATE offers
            SET pi_number        = :pi_number,
                pi_date          = :pi_date,
                pi_po_number     = :po_number,
                pi_po_date       = :po_date,
                pi_dispatch_date = :dispatch_date,
                pi_payment_terms = :payment_terms,
                pi_generated_at  = now()
            WHERE id = :id
        """),
        {
            "id": offer_id,
            "pi_number": pi_number,
            "pi_date": body.pi_date,
            "po_number": po_number,
            "po_date": body.po_date,
            "dispatch_date": body.dispatch_date,
            "payment_terms": payment_terms,
        },
    )
    db.commit()
    cache_bust("offers")

    pi_data = {
        "pi_number": pi_number,
        "pi_date": body.pi_date,
        "po_number": po_number,
        "po_date": body.po_date,
        "dispatch_date": body.dispatch_date,
        "payment_terms": payment_terms,
    }
    pdf_bytes = _pdf_svc.generate_proforma_invoice_pdf({**offer, "items": items}, pi_data)
    safe_pi = re.sub(r"[^A-Za-z0-9_.-]+", "-", pi_number).strip("-") or f"Offer-{offer_id}"
    return StreamingResponse(
        io.BytesIO(pdf_bytes.getvalue()),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="PI-{safe_pi}.pdf"'},
    )


# ── helpers ─────────────────────────────────────────────────────────────────

def _insert_items(db: Session, offer_id: int, items: list) -> None:
    if not items:
        return

    # Insert ALL items in one batched query using UNNEST — 1 round-trip instead of N
    # Use CAST(... AS type[]) instead of ::type[] to avoid SQLAlchemy text() parser
    # choking on the double-colon token.
    item_rows = db.execute(
        text("""
            INSERT INTO offer_items
                (offer_id, product_id, description, quantity, unit, unit_price, total_price)
            SELECT
                :offer_id,
                unnest(CAST(:product_ids AS int[])),
                unnest(CAST(:descriptions AS text[])),
                unnest(CAST(:quantities AS int[])),
                unnest(CAST(:units AS text[])),
                unnest(CAST(:unit_prices AS numeric[])),
                unnest(CAST(:total_prices AS numeric[]))
            RETURNING id
        """),
        {
            "offer_id": offer_id,
            "product_ids": [item.product_id for item in items],
            "descriptions": [item.description for item in items],
            "quantities": [item.quantity for item in items],
            "units": [item.unit or "PC" for item in items],
            "unit_prices": [item.unit_price for item in items],
            "total_prices": [item.quantity * item.unit_price for item in items],
        },
    ).all()

    # Collect all specs across all items, then insert in one batched query
    spec_item_ids: list[int] = []
    spec_spec_ids: list[int] = []
    spec_values: list[str] = []
    for item, row in zip(items, item_rows):
        for spec in (item.specifications or []):
            if spec.value.strip():
                spec_item_ids.append(row[0])
                spec_spec_ids.append(spec.specification_id)
                spec_values.append(spec.value.strip())

    if spec_item_ids:
        db.execute(
            text("""
                INSERT INTO offer_item_specifications (offer_item_id, specification_id, value)
                SELECT
                    unnest(CAST(:item_ids AS int[])),
                    unnest(CAST(:spec_ids AS int[])),
                    unnest(CAST(:vals AS text[]))
                ON CONFLICT (offer_item_id, specification_id) DO UPDATE SET value = EXCLUDED.value
            """),
            {"item_ids": spec_item_ids, "spec_ids": spec_spec_ids, "vals": spec_values},
        )
