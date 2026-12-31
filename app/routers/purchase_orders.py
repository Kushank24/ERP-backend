from __future__ import annotations

import json
import logging
from datetime import date
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..cache import cache_bust, cache_get, cache_set
from ..db import get_db
from ..deps import get_current_user, require_module
from ..pdf_service import PDFGenerationService
from ..rounding import compute_round_off, normalize_mode
from ..unit_conversion import convert_qty as _convert_qty

logger = logging.getLogger(__name__)

_pdf_svc = PDFGenerationService()


def _receipt_qty(
    qty: float,
    po_unit: str,
    inv_unit: str,
    material: str,
    warnings: Optional[List[dict]] = None,
) -> float:
    """
    Convert a received quantity into the material's stock unit.

    Unlike work-order completion — which refuses when the units cannot be
    reconciled — a goods receipt keeps the raw quantity. The goods have
    physically arrived; refusing to record them would leave the PO open and
    inventory understated, which is worse than recording a quantity whose unit
    needs review.

    The mismatch is both logged and appended to ``warnings``, which the
    endpoint returns as ``unit_warnings`` so the person doing the receipt sees
    it immediately rather than it sitting unread in a server log.
    """
    converted = _convert_qty(qty, po_unit, inv_unit)
    if converted is not None:
        return converted

    logger.warning(
        "Unit mismatch on goods receipt for %r: PO unit %r cannot convert to "
        "stock unit %r. Recorded %s as-is — review this material's units.",
        material, po_unit, inv_unit, qty,
    )
    if warnings is not None:
        warnings.append({
            "material": material,
            "po_unit": po_unit or "(blank)",
            "stock_unit": inv_unit or "(blank)",
            "quantity": qty,
            "message": (
                f"{material}: received in {po_unit or '(blank)'} but stock is "
                f"held in {inv_unit or '(blank)'}. These units measure "
                f"different things, so {qty:g} was added as-is without "
                f"conversion — the stock figure for this material needs review."
            ),
        })
    return qty

router = APIRouter(prefix="/purchase-orders", tags=["purchase-orders"])


class PoLineIn(BaseModel):
    material_name: str = Field(min_length=1)
    length_weight_nos: float = Field(gt=0)
    per_unit_cost: float = Field(ge=0)
    unit: Optional[str] = None
    comment: Optional[str] = None


class PoLineUpdate(PoLineIn):
    id: Optional[int] = None  # None = new line; set = existing line


class PurchaseOrderCreate(BaseModel):
    purchase_number: str = Field(min_length=1)
    supplier_name: str = Field(min_length=1)
    supplier_location: str = ""
    supplier_contact: str = ""
    supplier_gstin: Optional[str] = None
    order_delivery_date: Optional[date] = None
    gst_rate: float = Field(default=18, ge=0)
    delivery_details: dict = Field(default_factory=dict)
    remarks: Optional[str] = None
    lines: List[PoLineIn] = Field(min_length=1)


class PurchaseOrderUpdate(BaseModel):
    supplier_name: str = Field(min_length=1)
    supplier_location: str = ""
    supplier_contact: str = ""
    supplier_gstin: Optional[str] = None
    order_delivery_date: Optional[date] = None
    gst_rate: float = Field(default=18, ge=0)
    delivery_details: dict = Field(default_factory=dict)
    remarks: Optional[str] = None
    lines: List[PoLineUpdate] = Field(min_length=1)


def _supplier_id(
    db: Session,
    supplier_name: str,
    supplier_location: str = "",
    supplier_contact: str = "",
    supplier_gstin: Optional[str] = None,
) -> int:
    row = db.execute(
        text("SELECT id FROM suppliers WHERE name = :n"),
        {"n": supplier_name.strip()},
    ).first()
    if row:
        return row[0]
    ins = db.execute(
        text(
            """
            INSERT INTO suppliers (name, location, contact, gstin)
            VALUES (:name, :loc, :contact, :gstin)
            RETURNING id
            """
        ),
        {
            "name": supplier_name.strip(),
            "loc": supplier_location or "",
            "contact": supplier_contact or "",
            "gstin": supplier_gstin,
        },
    ).first()
    return ins[0]


def _serialize_po(db: Session, po_id: int) -> dict:
    head = db.execute(
        text(
            """
            SELECT p.id, p.purchase_number, p.purchase_date, p.total_amount, p.order_delivery_date,
                   p.status, p.gst_rate, p.actual_delivery_date, p.bill_numbers, p.delivery_details,
                   p.remarks, COALESCE(p.round_off, 0) AS round_off,
                   COALESCE(p.round_off_mode, 'none') AS round_off_mode,
                   COALESCE(p.additional_costs, '[]'::jsonb) AS additional_costs,
                   s.name AS supplier_name, s.location AS supplier_location, s.contact AS supplier_contact,
                   s.gstin AS supplier_gstin
            FROM purchase_orders p
            LEFT JOIN suppliers s ON s.id = p.supplier_id
            WHERE p.id = :id
            """
        ),
        {"id": po_id},
    ).mappings().first()
    if not head:
        raise HTTPException(404, "Purchase order not found")
    lines = db.execute(
        text(
            """
            SELECT id, material_name, length_weight_nos, per_unit_cost, unit, comment, delivered_qty
            FROM purchase_order_lines WHERE purchase_order_id = :id
            """
        ),
        {"id": po_id},
    ).mappings().all()
    d = dict(head)
    if isinstance(d.get("delivery_details"), str):
        d["delivery_details"] = json.loads(d["delivery_details"])
    if isinstance(d.get("additional_costs"), str):
        d["additional_costs"] = json.loads(d["additional_costs"])
    if d.get("additional_costs") is None:
        d["additional_costs"] = []
    d["lines"] = [dict(x) for x in lines]
    d["round_off"] = float(d.get("round_off") or 0)
    return d


def _round_off_inputs(db: Session, po_id: int) -> tuple[float, str]:
    """
    (base grand total, stored round-off mode) for a purchase order. The base is
    lines + extra costs, plus GST on that sum — the figure the detail screen and
    the PDF show before any round-off.

    This is also what `total_amount` holds, GST included, matching
    sales_orders.total_amount. 473 of the 637 purchase orders carrying a GST
    rate store a GST-inclusive total; the write paths here had drifted to
    storing the pre-GST line sum instead, which is why editing a GST rate used
    to leave every stored total untouched.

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
                     (SELECT SUM(length_weight_nos * per_unit_cost)
                      FROM purchase_order_lines WHERE purchase_order_id = :id), 0
                   ) AS lines_total
            FROM purchase_orders WHERE id = :id
            """
        ),
        {"id": po_id},
    ).mappings().first()
    if not row:
        raise HTTPException(404, "Purchase order not found")
    items = row["additional_costs"]
    if isinstance(items, str):
        items = json.loads(items)
    extra = sum(float(i.get("amount") or 0) for i in (items or []))
    gst_base = float(row["lines_total"]) + extra
    base = gst_base + gst_base * (float(row["gst_rate"]) / 100.0)
    return base, normalize_mode(row["round_off_mode"])


def _recompute_total(db: Session, po_id: int, mode: Optional[str] = None) -> None:
    """
    Recompute total_amount from the order's current lines, extra costs and GST
    rate, and re-derive the round-off delta against that base.

    Every write path funnels through here rather than computing a total of its
    own — the drift that made an edited GST rate invisible came from three
    separate call sites each deciding for themselves what a total was.

    Pass `mode` to also set the round-off direction (the round-off endpoint);
    omit it to keep the stored one, since lines, extra costs and the GST rate
    all move the base and the delta has to follow.
    """
    base, stored_mode = _round_off_inputs(db, po_id)
    mode = normalize_mode(mode) if mode is not None else stored_mode
    delta = compute_round_off(base, mode)
    db.execute(
        text(
            "UPDATE purchase_orders SET round_off_mode = :mode, round_off = :ro, "
            "total_amount = :total WHERE id = :id"
        ),
        {"mode": mode, "ro": delta, "total": round(base, 2) + delta, "id": po_id},
    )


@router.get("")
def list_pos(
    q: Optional[str] = Query(default=None),
    date_from: Optional[date] = Query(default=None),
    date_to: Optional[date] = Query(default=None),
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    _ = user
    key = f"po:list:{q}:{date_from}:{date_to}"
    cached = cache_get(key)
    if cached is not None:
        return cached
    conds = []
    params: dict = {}
    if q and q.strip():
        conds.append("(p.purchase_number ILIKE :q OR COALESCE(s.name,'') ILIKE :q)")
        params["q"] = f"%{q.strip()}%"
    if date_from:
        conds.append("p.created_at::date >= :date_from")
        params["date_from"] = date_from
    if date_to:
        conds.append("p.created_at::date <= :date_to")
        params["date_to"] = date_to
    where = ("WHERE " + " AND ".join(conds)) if conds else ""
    rows = db.execute(
        text(f"""
            SELECT p.id, p.purchase_number, p.total_amount, p.status, p.order_delivery_date, p.created_at,
                   s.name AS supplier_name
            FROM purchase_orders p
            LEFT JOIN suppliers s ON s.id = p.supplier_id
            {where}
            ORDER BY p.created_at DESC NULLS LAST
        """),
        params,
    ).mappings().all()
    result = [dict(r) for r in rows]
    cache_set(key, result, ttl=180)
    return result


@router.get("/{po_id}")
def get_po(po_id: int, db: Session = Depends(get_db), user: dict = Depends(get_current_user)):
    _ = user
    key = f"po:item:{po_id}"
    cached = cache_get(key)
    if cached is not None:
        return cached
    result = _serialize_po(db, po_id)
    cache_set(key, result, ttl=180)
    return result

@router.get("/suppliers/list")
def list_suppliers(db: Session = Depends(get_db), user: dict = Depends(get_current_user)):
    _ = user
    key = "po:suppliers"
    cached = cache_get(key)
    if cached is not None:
        return cached
    rows = db.execute(
        text("SELECT id, name AS supplier_name, location AS supplier_location, contact AS supplier_contact, gstin AS supplier_gstin FROM suppliers ORDER BY name")
    ).mappings().all()
    result = [dict(r) for r in rows]
    cache_set(key, result, ttl=600)
    return result


@router.post("", status_code=201, dependencies=[Depends(require_module("purchase_orders"))])
def create_po(
    body: PurchaseOrderCreate,
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    _ = user
    exists = db.execute(
        text("SELECT id FROM purchase_orders WHERE purchase_number = :n"),
        {"n": body.purchase_number.strip()},
    ).first()
    if exists:
        raise HTTPException(400, "Purchase number already exists")

    # GST-inclusive, matching what total_amount means everywhere it is read
    # (the list's Amount column, the dashboard) and what sales_orders stores.
    lines_total = sum(float(l.length_weight_nos) * float(l.per_unit_cost) for l in body.lines)
    total = lines_total + lines_total * (float(body.gst_rate) / 100.0)
    sid = _supplier_id(db, body.supplier_name, body.supplier_location, body.supplier_contact, body.supplier_gstin)

    row = db.execute(
        text(
            """
            INSERT INTO purchase_orders (
              purchase_number, supplier_id, purchase_reference, total_amount,
              order_delivery_date, status, gst_rate, delivery_details, remarks
            )
            VALUES (:num, :sid, '', :total, :deldate, 1, :gst, CAST(:details AS jsonb), :remarks)
            RETURNING id
            """
        ),
        {
            "num": body.purchase_number.strip(),
            "sid": sid,
            "total": total,
            "deldate": body.order_delivery_date,
            "gst": body.gst_rate,
            "details": json.dumps(body.delivery_details or {}),
            "remarks": body.remarks,
        },
    ).first()
    po_id = row[0]

    if body.lines:
        # One insert for the whole order rather than a round trip per line.
        db.execute(
            text(
                """
                INSERT INTO purchase_order_lines (
                  purchase_order_id, material_name, length_weight_nos, per_unit_cost, unit, comment
                )
                SELECT :pid, mn, lwn, cost, unit, comment
                FROM unnest(CAST(:mns AS text[]), CAST(:lwns AS double precision[]),
                            CAST(:costs AS double precision[]), CAST(:units AS text[]),
                            CAST(:comments AS text[])) AS t(mn, lwn, cost, unit, comment)
                """
            ),
            {
                "pid": po_id,
                "mns": [l.material_name.strip() for l in body.lines],
                "lwns": [float(l.length_weight_nos) for l in body.lines],
                "costs": [float(l.per_unit_cost) for l in body.lines],
                "units": [l.unit for l in body.lines],
                "comments": [l.comment for l in body.lines],
            },
        )

    db.commit()
    cache_bust("po")
    return _serialize_po(db, po_id)

@router.patch("/{po_id}", dependencies=[Depends(require_module("purchase_orders"))])
def update_po(
    po_id: int,
    body: PurchaseOrderUpdate,
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    _ = user
    existing = db.execute(
        text("SELECT id FROM purchase_orders WHERE id = :id"), {"id": po_id}
    ).first()
    if not existing:
        raise HTTPException(404, "Purchase order not found")

    # Reconcile lines
    current_lines = {
        r["id"]: dict(r)
        for r in db.execute(
            text("SELECT id, delivered_qty FROM purchase_order_lines WHERE purchase_order_id = :id"),
            {"id": po_id},
        ).mappings().all()
    }
    incoming_ids = {l.id for l in body.lines if l.id is not None}

    # Block removal of lines that have been partially/fully received
    for lid, line in current_lines.items():
        if lid not in incoming_ids and float(line["delivered_qty"] or 0) > 0:
            raise HTTPException(
                400,
                f"Cannot remove a line that has already been received (line id {lid}). "
                "Reduce its quantity to the delivered amount instead.",
            )

    # Update supplier
    sid = _supplier_id(db, body.supplier_name, body.supplier_location, body.supplier_contact, body.supplier_gstin)

    # Validate before writing anything, so the first offending line still
    # decides the 400 and a rejected edit leaves the lines untouched.
    to_update = []
    to_insert = []
    for line in body.lines:
        if line.id and line.id in current_lines:
            delivered = float(current_lines[line.id]["delivered_qty"] or 0)
            if line.length_weight_nos < delivered:
                raise HTTPException(
                    400,
                    f"Quantity for '{line.material_name}' cannot be less than already delivered ({delivered}).",
                )
            to_update.append(line)
        else:
            to_insert.append(line)

    # A malformed request can repeat a line id; keep the last one so the batched
    # UPDATE matches each row against exactly one source row.
    to_update = list({l.id: l for l in to_update}.values())

    # Delete removed lines (only safe ones — guarded above)
    removed = [lid for lid in current_lines if lid not in incoming_ids]
    if removed:
        db.execute(text("DELETE FROM purchase_order_lines WHERE id = ANY(:ids)"), {"ids": removed})

    # Update / insert lines. The total is not accumulated here — _recompute_total
    # reads it back from the table below, so there is one definition of it.
    # One round trip each used to mean a 30-line PO edit cost ~30 round trips.
    if to_update:
        db.execute(
            text(
                """
                UPDATE purchase_order_lines p
                SET material_name = u.mn, length_weight_nos = u.lwn,
                    per_unit_cost = u.cost, unit = u.unit, comment = u.comment
                FROM unnest(CAST(:lids AS bigint[]), CAST(:mns AS text[]),
                            CAST(:lwns AS double precision[]), CAST(:costs AS double precision[]),
                            CAST(:units AS text[]), CAST(:comments AS text[]))
                     AS u(lid, mn, lwn, cost, unit, comment)
                WHERE p.id = u.lid
                """
            ),
            {
                "lids": [l.id for l in to_update],
                "mns": [l.material_name for l in to_update],
                "lwns": [float(l.length_weight_nos) for l in to_update],
                "costs": [float(l.per_unit_cost) for l in to_update],
                "units": [l.unit for l in to_update],
                "comments": [l.comment for l in to_update],
            },
        )

    if to_insert:
        db.execute(
            text(
                """
                INSERT INTO purchase_order_lines
                    (purchase_order_id, material_name, length_weight_nos, per_unit_cost, unit, comment)
                SELECT :pid, mn, lwn, cost, unit, comment
                FROM unnest(CAST(:mns AS text[]), CAST(:lwns AS double precision[]),
                            CAST(:costs AS double precision[]), CAST(:units AS text[]),
                            CAST(:comments AS text[])) AS t(mn, lwn, cost, unit, comment)
                """
            ),
            {
                "pid": po_id,
                "mns": [l.material_name for l in to_insert],
                "lwns": [float(l.length_weight_nos) for l in to_insert],
                "costs": [float(l.per_unit_cost) for l in to_insert],
                "units": [l.unit for l in to_insert],
                "comments": [l.comment for l in to_insert],
            },
        )

    db.execute(
        text(
            "UPDATE purchase_orders "
            "SET supplier_id=:sid, order_delivery_date=:deldate, gst_rate=:gst, "
            "delivery_details=CAST(:details AS jsonb), remarks=:remarks, "
            "updated_at=now() WHERE id=:id"
        ),
        {
            "sid": sid, "deldate": body.order_delivery_date, "gst": body.gst_rate,
            "details": json.dumps(body.delivery_details or {}), "remarks": body.remarks,
            "id": po_id,
        },
    )
    # Derives total_amount from the lines and the GST rate just written — the
    # GST rate has to be in the table before the total is computed from it.
    _recompute_total(db, po_id)
    db.commit()
    cache_bust("po")
    return _serialize_po(db, po_id)


class PoStatusBody(BaseModel):
    status: int

@router.patch("/{po_id}/status", dependencies=[Depends(require_module("purchase_orders"))])
def patch_po_status(
    po_id: int,
    body: PoStatusBody,
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    _ = user
    current_status = db.execute(
        text("SELECT status FROM purchase_orders WHERE id = :id FOR UPDATE"), {"id": po_id}
    ).scalar()
    
    if current_status is None:
        raise HTTPException(404, "Purchase order not found")

    unit_warnings: List[dict] = []

    if current_status != 4 and body.status == 4:
        po_lines = db.execute(
            text("SELECT id, material_name, length_weight_nos, delivered_qty, unit, per_unit_cost FROM purchase_order_lines WHERE purchase_order_id = :id"),
            {"id": po_id}
        ).mappings().all()

        pending_lines = [
            l for l in po_lines
            if float(l["length_weight_nos"]) - float(l["delivered_qty"] or 0) > 0
        ]

        # The per-line material lookup and the two writes behind it each cost a
        # DB round trip (~300 ms to the Supabase pooler), so receiving a 30-line
        # PO took ~30 s. Materials are now resolved in one query and the receipt
        # is written back in three, with the per-line arithmetic unchanged.
        existing_by_name: dict = {}
        if pending_lines:
            names = sorted({l["material_name"].strip().lower() for l in pending_lines})
            for m in db.execute(
                text(
                    """
                    SELECT id, unit, LOWER(TRIM(name)) AS norm
                    FROM materials
                    WHERE id IN (
                        SELECT MIN(id) FROM materials
                        WHERE LOWER(TRIM(name)) = ANY(:names)
                        GROUP BY LOWER(TRIM(name))
                    )
                    """
                ),
                {"names": names},
            ).mappings():
                existing_by_name[m["norm"]] = m

        stock_add: dict = {}   # existing material id -> {qty, cost}
        created: dict = {}     # normalised name -> row to insert
        delivered: list = []   # (line id, qty) to mark fully delivered

        for line in pending_lines:
            mat_name = line["material_name"].strip()
            norm = mat_name.lower()
            total_qty = float(line["length_weight_nos"])
            pending_qty = total_qty - float(line["delivered_qty"] or 0)
            po_unit = (line["unit"] or "").strip()
            cost = float(line["per_unit_cost"])

            existing_mat = existing_by_name.get(norm)
            if existing_mat:
                inv_unit = (existing_mat["unit"] or "").strip()
                add_qty = _receipt_qty(pending_qty, po_unit, inv_unit, mat_name, unit_warnings)
                entry = stock_add.setdefault(int(existing_mat["id"]), {"qty": 0.0, "cost": cost})
                entry["qty"] += add_qty
                entry["cost"] = cost  # last line of the PO sets the cost, as before
            elif norm in created:
                # An earlier line of this same PO created the material. The old
                # per-line SELECT would have found that row, so convert against
                # the unit it was created with rather than inserting twice.
                new_row = created[norm]
                add_qty = _receipt_qty(pending_qty, po_unit, new_row["unit"], mat_name, unit_warnings)
                new_row["qty"] += add_qty
                new_row["cost"] = cost
            else:
                created[norm] = {
                    "name": mat_name,
                    "unit": po_unit or "",
                    "qty": pending_qty,
                    "cost": cost,
                }

            delivered.append((int(line["id"]), total_qty))

        if stock_add:
            db.execute(
                text(
                    """
                    UPDATE materials m
                    SET length_weight_nos = m.length_weight_nos + a.qty,
                        per_unit_cost = a.cost,
                        updated_at = now()
                    FROM unnest(CAST(:mids AS bigint[]), CAST(:qtys AS double precision[]),
                                CAST(:costs AS double precision[])) AS a(mid, qty, cost)
                    WHERE m.id = a.mid
                    """
                ),
                {
                    "mids": list(stock_add.keys()),
                    "qtys": [v["qty"] for v in stock_add.values()],
                    "costs": [v["cost"] for v in stock_add.values()],
                },
            )

        if created:
            rows = list(created.values())
            db.execute(
                text(
                    """
                    INSERT INTO materials (name, length_weight_nos, unit, per_unit_cost)
                    SELECT name, qty, unit, cost
                    FROM unnest(CAST(:names AS text[]), CAST(:qtys AS double precision[]),
                                CAST(:units AS text[]), CAST(:costs AS double precision[]))
                         AS t(name, qty, unit, cost)
                    """
                ),
                {
                    "names": [r["name"] for r in rows],
                    "qtys": [r["qty"] for r in rows],
                    "units": [r["unit"] for r in rows],
                    "costs": [r["cost"] for r in rows],
                },
            )

        if delivered:
            db.execute(
                text(
                    """
                    UPDATE purchase_order_lines p
                    SET delivered_qty = d.qty
                    FROM unnest(CAST(:ids AS bigint[]), CAST(:qtys AS double precision[]))
                         AS d(id, qty)
                    WHERE p.id = d.id
                    """
                ),
                {"ids": [i for i, _ in delivered], "qtys": [q for _, q in delivered]},
            )

    db.execute(
        text("UPDATE purchase_orders SET status = :s, updated_at = now() WHERE id = :id RETURNING id"),
        {"s": body.status, "id": po_id},
    )
    db.commit()
    cache_bust("po", "materials")
    result = _serialize_po(db, po_id)
    result["unit_warnings"] = unit_warnings
    return result


class PoReceiveItem(BaseModel):
    line_id: int
    receive_qty: float = Field(ge=0)

class PoReceiveBody(BaseModel):
    items: List[PoReceiveItem]
    bill_numbers_to_add: List[str] = Field(default_factory=list)

@router.post("/{po_id}/receive", dependencies=[Depends(require_module("purchase_orders"))])
def receive_po_items(
    po_id: int,
    body: PoReceiveBody,
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    _ = user
    po_row = db.execute(
        text("SELECT status, bill_numbers FROM purchase_orders WHERE id = :id FOR UPDATE"), {"id": po_id}
    ).mappings().first()

    if po_row is None:
        raise HTTPException(404, "Purchase order not found")

    current_status = po_row["status"]

    lines_map = {row["id"]: dict(row) for row in db.execute(
        text("SELECT id, material_name, length_weight_nos, delivered_qty, unit, per_unit_cost FROM purchase_order_lines WHERE purchase_order_id = :id"),
        {"id": po_id}
    ).mappings().all()}

    unit_warnings: List[dict] = []

    receiving = [
        i for i in body.items
        if i.receive_qty > 0 and lines_map.get(i.line_id) is not None
    ]

    # Same batching as the status->4 receipt above: materials are resolved in
    # one query and the receipt is written back in three, instead of three
    # round trips per received line.
    existing_by_name: dict = {}
    if receiving:
        names = sorted({lines_map[i.line_id]["material_name"].strip().lower() for i in receiving})
        for m in db.execute(
            text(
                """
                SELECT id, unit, LOWER(TRIM(name)) AS norm
                FROM materials
                WHERE id IN (
                    SELECT MIN(id) FROM materials
                    WHERE LOWER(TRIM(name)) = ANY(:names)
                    GROUP BY LOWER(TRIM(name))
                )
                """
            ),
            {"names": names},
        ).mappings():
            existing_by_name[m["norm"]] = m

    stock_add: dict = {}
    created: dict = {}
    # Keyed by line id: the same line may be received twice in one request, and
    # `UPDATE ... FROM unnest(...)` would otherwise match that row against two
    # source rows and apply an arbitrary one. The running total in lines_map is
    # the value the old per-item UPDATE would have left behind.
    delivered: dict = {}

    for item in receiving:
        line = lines_map[item.line_id]
        mat_name = line["material_name"].strip()
        norm = mat_name.lower()
        receive_qty = float(item.receive_qty)
        po_unit = (line["unit"] or "").strip()
        cost = float(line["per_unit_cost"])

        existing_mat = existing_by_name.get(norm)
        if existing_mat:
            inv_unit = (existing_mat["unit"] or "").strip()
            add_qty = _receipt_qty(receive_qty, po_unit, inv_unit, mat_name, unit_warnings)
            entry = stock_add.setdefault(int(existing_mat["id"]), {"qty": 0.0, "cost": cost})
            entry["qty"] += add_qty
            entry["cost"] = cost
        elif norm in created:
            # An earlier item of this receipt created the material; the old
            # per-item SELECT would have found it by now.
            new_row = created[norm]
            add_qty = _receipt_qty(receive_qty, po_unit, new_row["unit"], mat_name, unit_warnings)
            new_row["qty"] += add_qty
            new_row["cost"] = cost
        else:
            created[norm] = {"name": mat_name, "unit": po_unit or "", "qty": receive_qty, "cost": cost}

        new_del = float(line["delivered_qty"] or 0) + receive_qty
        delivered[int(item.line_id)] = new_del
        lines_map[item.line_id]["delivered_qty"] = new_del

    if stock_add:
        db.execute(
            text(
                """
                UPDATE materials m
                SET length_weight_nos = m.length_weight_nos + a.qty,
                    per_unit_cost = a.cost,
                    updated_at = now()
                FROM unnest(CAST(:mids AS bigint[]), CAST(:qtys AS double precision[]),
                            CAST(:costs AS double precision[])) AS a(mid, qty, cost)
                WHERE m.id = a.mid
                """
            ),
            {
                "mids": list(stock_add.keys()),
                "qtys": [v["qty"] for v in stock_add.values()],
                "costs": [v["cost"] for v in stock_add.values()],
            },
        )

    if created:
        rows = list(created.values())
        db.execute(
            text(
                """
                INSERT INTO materials (name, length_weight_nos, unit, per_unit_cost)
                SELECT name, qty, unit, cost
                FROM unnest(CAST(:names AS text[]), CAST(:qtys AS double precision[]),
                            CAST(:units AS text[]), CAST(:costs AS double precision[]))
                     AS t(name, qty, unit, cost)
                """
            ),
            {
                "names": [r["name"] for r in rows],
                "qtys": [r["qty"] for r in rows],
                "units": [r["unit"] for r in rows],
                "costs": [r["cost"] for r in rows],
            },
        )

    if delivered:
        db.execute(
            text(
                """
                UPDATE purchase_order_lines p
                SET delivered_qty = d.qty
                FROM unnest(CAST(:ids AS bigint[]), CAST(:qtys AS double precision[]))
                     AS d(id, qty)
                WHERE p.id = d.id
                """
            ),
            {"ids": list(delivered.keys()), "qtys": list(delivered.values())},
        )

    # Append new bill/challan numbers (deduplicated)
    new_bns = [b.strip() for b in body.bill_numbers_to_add if b.strip()]
    if new_bns:
        existing = [x.strip() for x in (po_row["bill_numbers"] or "").split(",") if x.strip()]
        for bn in new_bns:
            if bn not in existing:
                existing.append(bn)
        db.execute(
            text("UPDATE purchase_orders SET bill_numbers = :bn, updated_at = now() WHERE id = :id"),
            {"bn": ",".join(existing), "id": po_id}
        )

    # Auto-flip status: 3 = Partially Delivered, 4 = Delivered
    all_delivered = all(
        float(line["delivered_qty"] or 0) >= float(line["length_weight_nos"])
        for line in lines_map.values()
    )
    new_status = 4 if all_delivered else 3
    if current_status != 4 and current_status != new_status:
        db.execute(
            text("UPDATE purchase_orders SET status = :s, updated_at = now() WHERE id = :id"),
            {"s": new_status, "id": po_id}
        )

    db.commit()
    cache_bust("po", "materials")
    result = _serialize_po(db, po_id)
    result["unit_warnings"] = unit_warnings
    return result


class AdditionalCostItem(BaseModel):
    label: str = Field(min_length=1)
    amount: float = Field(ge=0)

class AdditionalCostsBody(BaseModel):
    items: List[AdditionalCostItem] = Field(default_factory=list)

@router.patch("/{po_id}/additional-costs", dependencies=[Depends(require_module("purchase_orders"))])
def update_additional_costs(po_id: int, body: AdditionalCostsBody, db: Session = Depends(get_db), user: dict = Depends(get_current_user)):
    _ = user
    if not db.execute(text("SELECT id FROM purchase_orders WHERE id = :id"), {"id": po_id}).first():
        raise HTTPException(404, "Purchase order not found")
    items_json = json.dumps([{"label": i.label, "amount": i.amount} for i in body.items])
    db.execute(
        text("UPDATE purchase_orders SET additional_costs = CAST(:ac AS jsonb), updated_at = now() WHERE id = :id"),
        {"ac": items_json, "id": po_id},
    )
    # total_amount is derived from the costs just written — GST applies to the
    # extra costs too, which the old inline computation here left out.
    _recompute_total(db, po_id)
    db.commit()
    cache_bust("po")
    return _serialize_po(db, po_id)


class RoundOffBody(BaseModel):
    # 'down' = floor to the whole rupee, 'up' = ceil, 'none' = remove it
    mode: Literal["none", "down", "up"]


@router.patch("/{po_id}/round-off", dependencies=[Depends(require_module("purchase_orders"))])
def update_round_off(po_id: int, body: RoundOffBody, db: Session = Depends(get_db), user: dict = Depends(get_current_user)):
    """
    Round the grand total down or up to the nearest whole rupee, or clear the
    round-off. Only the direction comes from the client — the delta itself is
    derived from the server's own base grand total.
    """
    _ = user
    # _recompute_total raises 404 itself if the order is gone, so this is a
    # single SELECT + single UPDATE — no separate existence check.
    _recompute_total(db, po_id, mode=body.mode)
    db.commit()
    cache_bust("po")
    return _serialize_po(db, po_id)


@router.delete("/{po_id}", status_code=204, dependencies=[Depends(require_module("purchase_orders"))])
def delete_po(
    po_id: int,
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    _ = user
    row = db.execute(
        text("SELECT status FROM purchase_orders WHERE id = :id"), {"id": po_id}
    ).first()
    if not row:
        raise HTTPException(404, "Purchase order not found")
    if row[0] == 4:
        raise HTTPException(400, "Delivered purchase orders cannot be deleted")
    db.execute(text("DELETE FROM purchase_order_lines WHERE purchase_order_id = :id"), {"id": po_id})
    db.execute(text("DELETE FROM purchase_orders WHERE id = :id"), {"id": po_id})
    db.commit()
    cache_bust("po")


@router.get("/{po_id}/pdf")
def download_po_pdf(
    po_id: int,
    variant: str = "normal",
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    _ = user
    po = _serialize_po(db, po_id)

    pdf_data = {
        "PurchaseDate": str(po.get("purchase_date") or ""),
        "PurchaseNumber": po["purchase_number"],
        "PurchaseOrderDeliveryDate": str(po.get("order_delivery_date") or ""),
        "ActualDeliveryDate": str(po["actual_delivery_date"]) if po.get("actual_delivery_date") else "",
        "BillNumbers": po.get("bill_numbers") or "",
        "Vendor Name": po.get("supplier_name") or "",
        "Vendor Address": po.get("supplier_location") or "",
        "Vendor Phone": po.get("supplier_contact") or "",
        "Vendor GSTIN Number": po.get("supplier_gstin") or "N/A",
        "Materials": [
            {
                "name": line["material_name"],
                "length_weight_nos": float(line["length_weight_nos"]),
                "per_unit_cost": float(line["per_unit_cost"]),
                "unit": line.get("unit") or "Nos",
                "comment": line.get("comment") or "",
            }
            for line in po["lines"]
        ],
        "PurchaseGST": float(po.get("gst_rate") or 18),
        "AdditionalCosts": po.get("additional_costs") or [],
        "RoundOff": float(po.get("round_off") or 0),
        "DeliveryDetails": po.get("delivery_details") or {},
        "Variant": variant,
    }

    buf = _pdf_svc.generate_purchase_order_pdf(pdf_data)

    import re
    def _safe(s: str) -> str:
        return re.sub(r"[^\w\-]", "_", s).strip("_")

    po_num = _safe(po["purchase_number"])
    supplier = _safe(po.get("supplier_name") or "Unknown")
    po_date = _safe(str(po.get("purchase_date") or ""))
    filename = f"{po_num}-{supplier}-{po_date}.pdf"

    return StreamingResponse(
        buf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
