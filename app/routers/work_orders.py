from __future__ import annotations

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
from ..unit_conversion import convert_qty

_pdf_svc = PDFGenerationService()

router = APIRouter(prefix="/work-orders", tags=["work-orders"])


class WoProductIn(BaseModel):
    product_id: int = Field(gt=0)
    quantity: float = Field(gt=0)


class WorkOrderCreate(BaseModel):
    work_order_number: str = Field(min_length=1)
    po_number: Optional[str] = None
    po_date: Optional[date] = None
    party_name: Optional[str] = None
    creation_date: Optional[date] = None
    delivery_date: Optional[date] = None
    status: str = Field(default="in-progress")
    remarks: Optional[str] = None
    products: List[WoProductIn] = []


class WorkOrderUpdate(BaseModel):
    work_order_number: str = Field(min_length=1)
    po_number: Optional[str] = None
    po_date: Optional[date] = None
    party_name: Optional[str] = None
    creation_date: Optional[date] = None
    delivery_date: Optional[date] = None
    remarks: Optional[str] = None
    products: List[WoProductIn] = []


def _load_wo(db: Session, wo_id: int) -> dict:
    head = db.execute(
        text(
            """
            SELECT id, work_order_number, po_number, po_date, party_name, creation_date, delivery_date, status,
                   remarks, created_at, updated_at
            FROM work_orders WHERE id = :id
            """
        ),
        {"id": wo_id},
    ).mappings().first()
    if not head:
        raise HTTPException(404, "Work order not found")
    prows = db.execute(
        text(
            """
            SELECT w.product_id, w.quantity, p.name AS product_name,
                   COALESCE(SUM(i.quantity_issued), 0) AS issued_qty
            FROM work_order_products w
            JOIN products p ON p.id = w.product_id
            LEFT JOIN work_order_product_issues i
                ON i.work_order_id = w.work_order_id AND i.product_id = w.product_id
            WHERE w.work_order_id = :id
            GROUP BY w.product_id, w.quantity, p.name
            """
        ),
        {"id": wo_id},
    ).mappings().all()
    d = dict(head)
    products = []
    for x in prows:
        row = dict(x)
        row["issued_qty"] = float(row["issued_qty"])
        row["remaining_qty"] = max(0.0, float(row["quantity"]) - row["issued_qty"])
        products.append(row)
    d["products"] = products
    return d


def _compute_materials(db: Session, products: list) -> list:
    if not products:
        return []
    # One query for every product line. Previously this ran a query per
    # product, which costs a full DB round trip each (~300 ms to the Supabase
    # pooler), so a 40-line work order spent ~12 s waiting on the network.
    boq_rows = db.execute(
        text(
            """
            SELECT r.product_id, b.name, b.section_size, b.units,
                   b.quantity AS qty_per_unit, b.total_quantity_consumed
            FROM bill_of_quantities b
            JOIN product_bill_of_quantity_relations r ON r.bill_of_quantity_id = b.id
            WHERE r.product_id = ANY(:pids)
            """
        ),
        {"pids": [p["product_id"] for p in products]},
    ).mappings().all()

    lines_by_product: dict = {}
    for b in boq_rows:
        lines_by_product.setdefault(b["product_id"], []).append(b)

    mats_dict: dict = {}
    for p in products:
        for b in lines_by_product.get(p["product_id"], ()):
            ss = float(b["section_size"] or 0)
            key = (b["name"], ss)
            total = float(b["total_quantity_consumed"]) * float(p["quantity"])
            if key in mats_dict:
                mats_dict[key]["total_required"] = round(mats_dict[key]["total_required"] + total, 4)
            else:
                mats_dict[key] = {
                    "name": b["name"],
                    "section_size": ss,
                    "unit": b["units"],
                    "quantity_per_unit": round(float(b["qty_per_unit"]), 4),
                    "total_required": round(total, 4),
                }
    return list(mats_dict.values())


def _replace_wo_products(db: Session, wo_id: int, products: list) -> None:
    """Validate and insert a work order's product lines in two queries total.

    Previously this validated and inserted one product at a time, costing two
    DB round trips per line. Error messages and their ordering are unchanged:
    the first duplicate and the first unknown product still decide the 400.
    """
    seen: set[int] = set()
    for p in products:
        if p.product_id in seen:
            db.rollback()
            raise HTTPException(400, "Duplicate product in work order")
        seen.add(p.product_id)

    if not products:
        return

    pids = [p.product_id for p in products]
    found = {r[0] for r in db.execute(
        text("SELECT id FROM products WHERE id = ANY(:pids)"), {"pids": pids}
    )}
    for pid in pids:
        if pid not in found:
            db.rollback()
            raise HTTPException(400, f"Product {pid} not found")

    db.execute(
        text(
            """
            INSERT INTO work_order_products (work_order_id, product_id, quantity)
            SELECT :wid, pid, qty
            FROM unnest(CAST(:pids AS bigint[]), CAST(:qtys AS double precision[])) AS t(pid, qty)
            """
        ),
        {"wid": wo_id, "pids": pids, "qtys": [float(p.quantity) for p in products]},
    )


@router.get("")
def list_wos(
    q: Optional[str] = Query(default=None),
    status: Optional[str] = Query(default=None),
    date_from: Optional[date] = Query(default=None),
    date_to: Optional[date] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    _ = user
    key = f"wo:list:{q}:{status}:{date_from}:{date_to}:{limit}:{offset}"
    cached = cache_get(key)
    if cached is not None:
        return cached
    conditions = []
    params: dict = {}
    if q and q.strip():
        conditions.append(
            "(work_order_number ILIKE :q OR COALESCE(po_number,'') ILIKE :q OR COALESCE(party_name,'') ILIKE :q)"
        )
        params["q"] = f"%{q.strip()}%"
    if status and status.strip():
        conditions.append("status = :status")
        params["status"] = status.strip()
    if date_from:
        conditions.append("creation_date >= :date_from")
        params["date_from"] = date_from
    if date_to:
        conditions.append("creation_date <= :date_to")
        params["date_to"] = date_to
    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    base = f"FROM work_orders {where}"
    total = db.execute(text(f"SELECT COUNT(*) {base}"), params).scalar()
    params["limit"] = limit
    params["offset"] = offset
    rows = db.execute(
        text(f"""
            SELECT id, work_order_number, po_number, party_name, status, delivery_date, creation_date
            {base}
            ORDER BY creation_date DESC, id DESC
            LIMIT :limit OFFSET :offset
        """),
        params,
    ).mappings().all()
    result = {"data": [dict(r) for r in rows], "total": total}
    cache_set(key, result, ttl=180)
    return result


@router.get("/parties/list")
def list_parties(db: Session = Depends(get_db), user: dict = Depends(get_current_user)):
    _ = user
    key = "wo:parties"
    cached = cache_get(key)
    if cached is not None:
        return cached
    rows = db.execute(
        text("SELECT DISTINCT ON (party_name) party_name FROM work_orders WHERE party_name IS NOT NULL AND party_name != '' ORDER BY party_name, created_at DESC")
    ).mappings().all()
    result = [dict(r) for r in rows]
    cache_set(key, result, ttl=600)
    return result


@router.get("/check-fg-overlap")
def check_fg_overlap(
    product_ids: str = Query(..., description="Comma-separated product IDs"),
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    """Return which of the given product IDs already have stock in finished_goods."""
    _ = user
    try:
        ids = [int(x.strip()) for x in product_ids.split(",") if x.strip()]
    except ValueError:
        raise HTTPException(400, "product_ids must be comma-separated integers")
    if not ids:
        return []
    rows = db.execute(
        text(
            """
            SELECT fg.product_name, p.id AS product_id,
                   SUM(fg.quantity_in_stock) AS total_stock
            FROM finished_goods fg
            JOIN products p ON p.name = fg.product_name
            WHERE p.id = ANY(:ids) AND fg.quantity_in_stock > 0
            GROUP BY fg.product_name, p.id
            HAVING SUM(fg.quantity_in_stock) > 0
            """
        ),
        {"ids": ids},
    ).mappings().all()
    return [dict(r) for r in rows]


@router.get("/{wo_id}")
def get_wo(wo_id: int, db: Session = Depends(get_db), user: dict = Depends(get_current_user)):
    _ = user
    key = f"wo:item:{wo_id}"
    cached = cache_get(key)
    if cached is not None:
        return cached
    result = _load_wo(db, wo_id)
    cache_set(key, result, ttl=180)
    return result

@router.get("/{wo_id}/materials")
def get_wo_materials(wo_id: int, db: Session = Depends(get_db), user: dict = Depends(get_current_user)):
    _ = user
    key = f"wo:materials:{wo_id}"
    cached = cache_get(key)
    if cached is not None:
        return cached
    wo = _load_wo(db, wo_id)
    result = _compute_materials(db, wo["products"])
    cache_set(key, result, ttl=180)
    return result

@router.delete("/{wo_id}", status_code=204, dependencies=[Depends(require_module("work_orders"))])
def delete_wo(
    wo_id: int,
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    _ = user
    wo = db.execute(
        text("SELECT id FROM work_orders WHERE id = :id"), {"id": wo_id}
    ).first()
    if not wo:
        raise HTTPException(404, "Work order not found")
    # work_order_product_issues cascades; work_order_products does not
    db.execute(text("DELETE FROM work_order_products WHERE work_order_id = :id"), {"id": wo_id})
    db.execute(text("DELETE FROM work_orders WHERE id = :id"), {"id": wo_id})
    db.commit()
    cache_bust("wo")


@router.post("", status_code=201, dependencies=[Depends(require_module("work_orders"))])
def create_wo(
    body: WorkOrderCreate,
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    _ = user
    dup = db.execute(
        text("SELECT id FROM work_orders WHERE work_order_number = :n"),
        {"n": body.work_order_number.strip()},
    ).first()
    if dup:
        raise HTTPException(400, "Work order number already exists")

    cre = body.creation_date or date.today()
    row = db.execute(
        text(
            """
            INSERT INTO work_orders (
              work_order_number, po_number, po_date, party_name, creation_date, delivery_date, status, remarks
            )
            VALUES (:won, :pon, :pod, :party, :cd, :dd, :st, :remarks)
            RETURNING id
            """
        ),
        {
            "won": body.work_order_number.strip(),
            "pon": (body.po_number or "").strip() or None,
            "pod": body.po_date,
            "party": (body.party_name or "").strip() or None,
            "cd": cre,
            "dd": body.delivery_date,
            "st": body.status,
            "remarks": body.remarks,
        },
    ).first()
    wid = row[0]

    _replace_wo_products(db, wid, body.products)

    db.commit()
    cache_bust("wo")
    return _load_wo(db, wid)


@router.patch("/{wo_id}", dependencies=[Depends(require_module("work_orders"))])
def update_wo(
    wo_id: int,
    body: WorkOrderUpdate,
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    _ = user
    current = db.execute(
        text("SELECT id, status FROM work_orders WHERE id = :id"), {"wo_id": wo_id, "id": wo_id}
    ).mappings().first()
    if not current:
        raise HTTPException(404, "Work order not found")

    if current["status"] == "completed" and body.products:
        # Only block product changes on completed WOs; header/remarks are fine
        existing_products = db.execute(
            text("SELECT product_id, quantity FROM work_order_products WHERE work_order_id = :id"),
            {"id": wo_id},
        ).mappings().all()
        existing_set = {(r["product_id"], float(r["quantity"])) for r in existing_products}
        new_set = {(p.product_id, float(p.quantity)) for p in body.products}
        if existing_set != new_set:
            raise HTTPException(
                400,
                "Cannot change products on a completed work order — inventory has already been updated.",
            )

    db.execute(
        text(
            "UPDATE work_orders SET work_order_number=:won, po_number=:pon, po_date=:pod, "
            "party_name=:party, creation_date=:cd, delivery_date=:dd, remarks=:remarks, updated_at=now() "
            "WHERE id=:id"
        ),
        {
            "won": body.work_order_number.strip(),
            "pon": (body.po_number or "").strip() or None,
            "pod": body.po_date,
            "party": (body.party_name or "").strip() or None,
            "cd": body.creation_date,
            "dd": body.delivery_date,
            "remarks": body.remarks,
            "id": wo_id,
        },
    )

    if current["status"] != "completed":
        db.execute(text("DELETE FROM work_order_products WHERE work_order_id = :id"), {"id": wo_id})
        _replace_wo_products(db, wo_id, body.products)

    db.commit()
    cache_bust("wo")
    return _load_wo(db, wo_id)


class StatusBody(BaseModel):
    status: Literal["in-progress", "completed"]


@router.patch("/{wo_id}/status", dependencies=[Depends(require_module("work_orders"))])
def patch_status(
    wo_id: int,
    body: StatusBody,
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    _ = user
    current_status = db.execute(
        text("SELECT status FROM work_orders WHERE id = :id FOR UPDATE"), {"id": wo_id}
    ).scalar()
    
    if current_status is None:
        raise HTTPException(404, "Work order not found")

    # Completing consumes materials and produces finished goods, and there is
    # no reversal for either. Refuse to walk a completed order backwards rather
    # than leaving inventory silently wrong — the produced goods may already
    # have been sold, so the stock cannot simply be handed back.
    if current_status == "completed" and body.status != "completed":
        raise HTTPException(
            400,
            "This work order is already completed. Reopening it would leave "
            "material and finished-goods stock inconsistent, because the "
            "consumption and production it recorded cannot be reversed.",
        )

    if current_status != "completed" and body.status == "completed":
        wo = _load_wo(db, wo_id)

        # ------------------------------------------------------------------
        # 1. Work out total material consumption for the whole work order
        # ------------------------------------------------------------------
        # Aggregated across every product first, because one material can
        # appear in several products' BOQs. Validating the total up front means
        # we never apply a partial deduction and then fail half way through.
        needed: dict[int, dict] = {}
        unknown_materials: list[str] = []
        unconvertible: dict[str, str] = {}

        # Both lookups below used to run inside the per-product / per-BOQ-line
        # loops, costing a DB round trip each (~300 ms to the Supabase pooler).
        # A 40-product work order with 12 BOQ lines each issued ~520 queries,
        # so completing it took minutes. Both are now fetched in one query.
        pids = [p["product_id"] for p in wo["products"]]
        boq_by_product: dict = {}
        if pids:
            for b in db.execute(
                text(
                    """
                    SELECT r.product_id, b.name, b.units AS boq_unit, b.total_quantity_consumed
                    FROM bill_of_quantities b
                    JOIN product_bill_of_quantity_relations r ON r.bill_of_quantity_id = b.id
                    WHERE r.product_id = ANY(:pids)
                    """
                ),
                {"pids": pids},
            ).mappings():
                boq_by_product.setdefault(b["product_id"], []).append(b)

        # Lock every material this work order touches in one statement. Taking
        # the locks in a single id-ordered pass also avoids the deadlock risk of
        # grabbing them one at a time in BOQ order. Picking MIN(id) per name
        # makes the choice deterministic where inventory holds duplicate names
        # (the old per-row `LIMIT 1` with no ORDER BY picked an arbitrary one).
        mat_names = sorted({str(b["name"]) for lines in boq_by_product.values() for b in lines})
        mats_by_name: dict = {}
        if mat_names:
            for m in db.execute(
                text(
                    """
                    SELECT id, name, unit, length_weight_nos, LOWER(TRIM(name)) AS norm
                    FROM materials
                    WHERE id IN (
                        SELECT MIN(id) FROM materials
                        WHERE LOWER(TRIM(name)) = ANY(:names)
                        GROUP BY LOWER(TRIM(name))
                    )
                    ORDER BY id
                    FOR UPDATE
                    """
                ),
                {"names": [n.strip().lower() for n in mat_names]},
            ).mappings():
                mats_by_name[m["norm"]] = m

        for p in wo["products"]:
            for b in boq_by_product.get(p["product_id"], ()):
                raw_deduction = float(b["total_quantity_consumed"]) * float(p["quantity"])
                boq_unit = (b["boq_unit"] or "").strip()

                existing_mat = mats_by_name.get(str(b["name"]).strip().lower())

                if not existing_mat:
                    # Previously skipped silently, which under-consumed stock
                    # and hid a broken BOQ→material name link.
                    unknown_materials.append(str(b["name"]))
                    continue

                inv_unit = (existing_mat["unit"] or "").strip()
                converted = convert_qty(raw_deduction, boq_unit, inv_unit)

                if converted is None:
                    # The BOQ unit and the stock unit measure different things
                    # (Meter vs Kg), or one of them is a count that only
                    # matches itself (Nos vs Set). This used to fall through to
                    # `raw_deduction`, deducting a number in the wrong unit —
                    # which silently corrupts stock in a way no later report
                    # can detect. Collect and refuse instead.
                    unconvertible[str(existing_mat["name"])] = (
                        f"BOQ in {boq_unit or '(blank)'}, stock in {inv_unit or '(blank)'}"
                    )
                    continue

                deduction = converted

                entry = needed.setdefault(
                    existing_mat["id"],
                    {
                        "name": existing_mat["name"],
                        "unit": inv_unit,
                        "available": float(existing_mat["length_weight_nos"] or 0),
                        "required": 0.0,
                    },
                )
                entry["required"] += deduction

        if unknown_materials:
            names = ", ".join(sorted(set(unknown_materials)))
            raise HTTPException(
                400,
                "Cannot complete: these bill-of-quantities materials are not in "
                f"inventory, so their consumption cannot be recorded — {names}. "
                "Add them to inventory (or correct the BOQ material name) first.",
            )

        if unconvertible:
            detail = "; ".join(
                f"{name}: {mismatch}" for name, mismatch in sorted(unconvertible.items())
            )
            raise HTTPException(
                400,
                "Cannot complete: these bill-of-quantities lines cannot be "
                f"consumed from the material's stock unit — {detail}. "
                "Correct the BOQ unit or the material's unit so the two measure "
                "the same thing.",
            )

        short = [
            e for e in needed.values()
            if e["available"] + 1e-9 < e["required"]
        ]
        if short:
            detail = "; ".join(
                f"{e['name']}: available {e['available']:.4g} {e['unit']}, "
                f"required {e['required']:.4g} {e['unit']}"
                for e in sorted(short, key=lambda x: x["name"])
            )
            raise HTTPException(400, f"Insufficient material stock — {detail}")

        if needed:
            db.execute(
                text(
                    """
                    UPDATE materials m
                    SET length_weight_nos = m.length_weight_nos - d.deduct
                    FROM unnest(CAST(:mids AS bigint[]), CAST(:deducts AS double precision[]))
                         AS d(mid, deduct)
                    WHERE m.id = d.mid
                    """
                ),
                {
                    "mids": list(needed.keys()),
                    "deducts": [e["required"] for e in needed.values()],
                },
            )

        # ------------------------------------------------------------------
        # 2. Produce only what has not already been issued
        # ------------------------------------------------------------------
        # POST /issue-products already inserts finished-goods rows for the
        # quantity it issues. Producing the full ordered quantity again here
        # double-counted output: a fully-issued work order that was then
        # completed created its goods twice while consuming materials once.
        outstanding_by_pid = {
            p["product_id"]: float(p["remaining_qty"])
            for p in wo["products"]
            if float(p["remaining_qty"]) > 1e-9  # the rest are already issued in full
        }

        if outstanding_by_pid:
            # One lookup and one insert for every produced line, instead of two
            # round trips each.
            p_infos = db.execute(
                text(
                    "SELECT id, name, product_code, category FROM products "
                    "WHERE id = ANY(:pids)"
                ),
                {"pids": list(outstanding_by_pid)},
            ).mappings().all()

            if p_infos:
                db.execute(
                    text(
                        """
                        INSERT INTO finished_goods (
                            product_name, product_code, product_category, quantity_in_stock,
                            work_order_id, work_order_number, party_name, completion_date
                        )
                        SELECT pname, pcode, pcat, qty, :woid, :wonum, :party, CURRENT_DATE
                        FROM unnest(
                            CAST(:pnames AS text[]), CAST(:pcodes AS text[]),
                            CAST(:pcats AS text[]), CAST(:qtys AS double precision[])
                        ) AS t(pname, pcode, pcat, qty)
                        """
                    ),
                    {
                        "pnames": [i["name"] for i in p_infos],
                        "pcodes": [i["product_code"] for i in p_infos],
                        "pcats": [i["category"] for i in p_infos],
                        "qtys": [outstanding_by_pid[i["id"]] for i in p_infos],
                        "woid": wo_id,
                        "wonum": wo["work_order_number"],
                        "party": wo["party_name"],
                    },
                )

    db.execute(
        text("UPDATE work_orders SET status = :s, updated_at = now() WHERE id = :id"),
        {"s": body.status, "id": wo_id},
    )
    db.commit()
    cache_bust("wo", "materials", "fg")
    return _load_wo(db, wo_id)


class ProductIssueItem(BaseModel):
    product_id: int
    product_name: str = Field(min_length=1)
    quantity: float = Field(gt=0)
    notes: Optional[str] = None


class ProductIssueBody(BaseModel):
    items: List[ProductIssueItem] = Field(min_length=1)


@router.post("/{wo_id}/issue-products", status_code=201, dependencies=[Depends(require_module("work_orders"))])
def issue_products(
    wo_id: int,
    body: ProductIssueBody,
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    _ = user
    wo_row = db.execute(
        text("SELECT id, work_order_number, party_name FROM work_orders WHERE id = :id FOR UPDATE"),
        {"id": wo_id},
    ).mappings().first()
    if not wo_row:
        raise HTTPException(404, "Work order not found")

    # Current issued quantities per product
    wp_rows = {
        r["product_id"]: dict(r)
        for r in db.execute(
            text(
                """
                SELECT w.product_id, w.quantity,
                       COALESCE(SUM(i.quantity_issued), 0) AS issued_qty
                FROM work_order_products w
                LEFT JOIN work_order_product_issues i
                    ON i.work_order_id = w.work_order_id AND i.product_id = w.product_id
                WHERE w.work_order_id = :id
                GROUP BY w.product_id, w.quantity
                """
            ),
            {"id": wo_id},
        ).mappings().all()
    }

    # Validate every line before writing anything, so the first bad line still
    # decides the 400 and nothing is inserted on a rejected request.
    for item in body.items:
        if item.product_id not in wp_rows:
            raise HTTPException(400, f"Product id {item.product_id} is not part of this work order.")
        prod = wp_rows[item.product_id]
        remaining = float(prod["quantity"]) - float(prod["issued_qty"])
        if item.quantity > remaining + 1e-9:
            raise HTTPException(
                400,
                f"Cannot issue {item.quantity} of '{item.product_name}' — only {remaining:.4g} remaining.",
            )

    if body.items:
        # Three round trips per issued line became three in total.
        db.execute(
            text(
                """
                INSERT INTO work_order_product_issues
                    (work_order_id, product_id, product_name, quantity_issued, notes)
                SELECT :wid, pid, pname, qty, notes
                FROM unnest(
                    CAST(:pids AS bigint[]), CAST(:pnames AS text[]),
                    CAST(:qtys AS double precision[]), CAST(:notes AS text[])
                ) AS t(pid, pname, qty, notes)
                """
            ),
            {
                "wid": wo_id,
                "pids": [i.product_id for i in body.items],
                "pnames": [i.product_name for i in body.items],
                "qtys": [float(i.quantity) for i in body.items],
                "notes": [i.notes for i in body.items],
            },
        )

        p_infos = {
            r["id"]: r
            for r in db.execute(
                text("SELECT id, name, product_code, category FROM products WHERE id = ANY(:pids)"),
                {"pids": [i.product_id for i in body.items]},
            ).mappings()
        }

        produced = [(i, p_infos[i.product_id]) for i in body.items if i.product_id in p_infos]
        if produced:
            db.execute(
                text(
                    """
                    INSERT INTO finished_goods (
                        product_name, product_code, product_category, quantity_in_stock,
                        work_order_id, work_order_number, party_name, completion_date
                    )
                    SELECT pname, pcode, pcat, qty, :woid, :wonum, :party, CURRENT_DATE
                    FROM unnest(
                        CAST(:pnames AS text[]), CAST(:pcodes AS text[]),
                        CAST(:pcats AS text[]), CAST(:qtys AS double precision[])
                    ) AS t(pname, pcode, pcat, qty)
                    """
                ),
                {
                    "pnames": [p["name"] for _, p in produced],
                    "pcodes": [p["product_code"] for _, p in produced],
                    "pcats": [p["category"] for _, p in produced],
                    "qtys": [float(i.quantity) for i, _ in produced],
                    "woid": wo_id,
                    "wonum": wo_row["work_order_number"],
                    "party": wo_row["party_name"],
                },
            )

    db.commit()
    cache_bust("wo", "fg")
    return _load_wo(db, wo_id)


@router.get("/{wo_id}/pdf")
def download_wo_pdf(
    wo_id: int,
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    _ = user
    wo = _load_wo(db, wo_id)

    pdf_data = {
        "work_order_number": wo["work_order_number"],
        "po_number": wo.get("po_number") or "",
        "po_date": str(wo.get("po_date") or ""),
        "party_name": wo.get("party_name") or "",
        "delivery_date": str(wo.get("delivery_date") or ""),
        "products": [
            {
                "name": p["product_name"],
                "quantity": p["quantity"],
                "product_code": "",
            }
            for p in wo["products"]
        ],
        "materials": _compute_materials(db, wo["products"]),
    }

    import re
    def _safe(s: str) -> str:
        return re.sub(r"[^\w\-]", "_", s).strip("_")

    wo_num = _safe(wo["work_order_number"])
    party = _safe(wo.get("party_name") or "Unknown")
    wo_date = _safe(str(wo.get("creation_date") or ""))
    filename = f"{wo_num}-{party}-{wo_date}.pdf"

    buf = _pdf_svc.generate_work_order_pdf(pdf_data)
    return StreamingResponse(
        buf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
