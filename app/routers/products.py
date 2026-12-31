from __future__ import annotations

import csv
import io
from collections import OrderedDict
from typing import List, Optional

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..boq_math import total_quantity_consumed
from ..cache import cache_bust, cache_get, cache_set
from ..db import get_db
from ..deps import get_current_user, require_module
from ..upload_limits import read_limited
from ..pdf_service import PDFGenerationService

router = APIRouter(prefix="/products", tags=["products"])
_pdf_svc = PDFGenerationService()


class BoqLineIn(BaseModel):
    name: str = Field(min_length=1)
    section_size: float = Field(ge=0)
    units: str = Field(min_length=1)
    quantity: float = Field(gt=0)


class ProductCreate(BaseModel):
    name: str = Field(min_length=1)
    product_code: Optional[str] = None
    description: Optional[str] = None
    category: Optional[str] = None
    default_unit_price: float = Field(ge=0, default=0)
    boq_lines: List[BoqLineIn] = []


class ProductPatch(BaseModel):
    name: Optional[str] = None
    product_code: Optional[str] = None
    description: Optional[str] = None
    category: Optional[str] = None
    default_unit_price: Optional[float] = Field(default=None, ge=0)


class SpecificationCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)


class ProductSpecsUpdate(BaseModel):
    specification_ids: List[int] = Field(default_factory=list)


class BoqLineAdd(BaseModel):
    name: str = Field(min_length=1)
    section_size: float = Field(ge=0)
    units: str = Field(min_length=1)
    quantity: float = Field(gt=0)


class BoqLinePatch(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1)
    section_size: Optional[float] = Field(default=None, ge=0)
    units: Optional[str] = Field(default=None, min_length=1)
    quantity: Optional[float] = Field(default=None, gt=0)


def _insert_boq_lines(db: Session, product_id: int, lines) -> None:
    """Insert a product's BOQ lines and link them, in one statement.

    Each line used to cost two round trips (insert the line, then insert the
    relation), so a 12-line bill of quantities spent ~24 round trips — several
    seconds against the Supabase pooler. The CTE inserts every line and links
    the returned ids in a single query.

    Accepts either the request models or the plain dicts the bulk importer
    builds, so both paths share one definition of the insert.
    """
    if not lines:
        return

    def field(line, name):
        return line[name] if isinstance(line, dict) else getattr(line, name)

    lines = [
        {
            "name": str(field(l, "name")).strip(),
            "section_size": float(field(l, "section_size")),
            "units": str(field(l, "units")).strip(),
            "quantity": float(field(l, "quantity")),
        }
        for l in lines
    ]

    db.execute(
        text(
            """
            WITH ins AS (
                INSERT INTO bill_of_quantities
                    (name, section_size, units, quantity, total_quantity_consumed)
                SELECT name, ss, units, qty, tq
                FROM unnest(CAST(:names AS text[]), CAST(:sss AS double precision[]),
                            CAST(:units AS text[]), CAST(:qtys AS double precision[]),
                            CAST(:tqs AS double precision[])) AS t(name, ss, units, qty, tq)
                RETURNING id
            )
            INSERT INTO product_bill_of_quantity_relations (product_id, bill_of_quantity_id)
            SELECT :pid, id FROM ins
            """
        ),
        {
            "pid": product_id,
            "names": [l["name"] for l in lines],
            "sss": [l["section_size"] for l in lines],
            "units": [l["units"] for l in lines],
            "qtys": [l["quantity"] for l in lines],
            "tqs": [
                float(total_quantity_consumed(l["section_size"], l["quantity"])) for l in lines
            ],
        },
    )


def _load_boq(db: Session, product_id: int) -> list[dict]:
    rows = db.execute(
        text(
            """
            SELECT b.id, b.name, b.section_size, b.units, b.quantity, b.total_quantity_consumed
            FROM bill_of_quantities b
            JOIN product_bill_of_quantity_relations r ON r.bill_of_quantity_id = b.id
            WHERE r.product_id = :pid
            ORDER BY b.name
            """
        ),
        {"pid": product_id},
    ).mappings().all()
    return [dict(x) for x in rows]


def _product_dict(db: Session, product_id: int) -> dict:
    r = db.execute(
        text(
            """
            SELECT id, name, product_code, description, category, default_unit_price, created_at, updated_at
            FROM products WHERE id = :id
            """
        ),
        {"id": product_id},
    ).mappings().first()
    if not r:
        raise HTTPException(404, "Product not found")
    d = dict(r)
    d["bill_of_quantities"] = _load_boq(db, product_id)
    return d


@router.get("/categories")
def list_categories(db: Session = Depends(get_db), user: dict = Depends(get_current_user)):
    _ = user
    key = "products:categories"
    cached = cache_get(key)
    if cached is not None:
        return cached
    rows = db.execute(
        text("SELECT DISTINCT category FROM products ORDER BY category NULLS LAST")
    ).scalars().all()
    result = [r or "" for r in rows]
    cache_set(key, result, ttl=600)
    return result


@router.get("")
def list_products(
    search: Optional[str] = Query(default=None),
    category: Optional[str] = Query(default=None),
    has_specs: bool = Query(default=False),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=100, ge=1, le=10000),
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    _ = user
    key = f"products:list:{search}:{category}:{has_specs}:{page}:{page_size}"
    cached = cache_get(key)
    if cached is not None:
        return cached
    conditions: list[str] = []
    params: dict = {}

    if search:
        conditions.append(
            "(p.name ILIKE :search OR p.product_code ILIKE :search OR p.category ILIKE :search)"
        )
        params["search"] = f"%{search.strip()}%"

    if category is not None:
        if category == "":
            conditions.append("(p.category IS NULL OR p.category = '')")
        else:
            conditions.append("p.category = :category")
            params["category"] = category

    if has_specs:
        conditions.append("EXISTS (SELECT 1 FROM product_specifications ps WHERE ps.product_id = p.id)")

    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""

    total: int = db.execute(
        text(f"SELECT COUNT(*) FROM products p {where}"), params
    ).scalar_one()

    params["limit"] = page_size
    params["offset"] = (page - 1) * page_size

    rows = db.execute(
        text(
            f"""
            SELECT p.id, p.name, p.product_code, p.description, p.category,
                   p.default_unit_price, p.created_at, p.updated_at,
                   COUNT(r.bill_of_quantity_id)::int AS boq_count
            FROM products p
            LEFT JOIN product_bill_of_quantity_relations r ON r.product_id = p.id
            {where}
            GROUP BY p.id, p.name, p.product_code, p.description, p.category,
                     p.default_unit_price, p.created_at, p.updated_at
            ORDER BY p.name
            LIMIT :limit OFFSET :offset
            """
        ),
        params,
    ).mappings().all()

    result = {
        "items": [dict(r) for r in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
    }
    cache_set(key, result, ttl=600)
    return result


@router.get("/by-item")
def products_using_item(
    item: str = Query(min_length=1),
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    """Reverse BOQ lookup: products whose bill of quantities contains this item name."""
    _ = user
    needle = item.strip()
    if not needle:
        raise HTTPException(400, "item is required")
    key = f"products:by-item:{needle.lower()}"
    cached = cache_get(key)
    if cached is not None:
        return cached

    rows = db.execute(
        text(
            """
            SELECT p.id, p.name, p.product_code, p.category, p.default_unit_price,
                   b.id AS boq_id, b.name AS item_name, b.section_size, b.units,
                   b.quantity, b.total_quantity_consumed
            FROM products p
            JOIN product_bill_of_quantity_relations r ON r.product_id = p.id
            JOIN bill_of_quantities b ON b.id = r.bill_of_quantity_id
            WHERE b.name ILIKE :q
            ORDER BY p.name, b.name, b.section_size
            """
        ),
        {"q": f"%{needle}%"},
    ).mappings().all()

    products: OrderedDict[int, dict] = OrderedDict()
    for row in rows:
        pid = row["id"]
        if pid not in products:
            products[pid] = {
                "id": pid,
                "name": row["name"],
                "product_code": row["product_code"],
                "category": row["category"],
                "default_unit_price": row["default_unit_price"],
                "matches": [],
            }
        products[pid]["matches"].append(
            {
                "id": row["boq_id"],
                "name": row["item_name"],
                "section_size": row["section_size"],
                "units": row["units"],
                "quantity": row["quantity"],
                "total_quantity_consumed": row["total_quantity_consumed"],
            }
        )

    result = {"item": needle, "products": list(products.values())}
    cache_set(key, result, ttl=120)
    return result


@router.get("/specifications/catalog")
def list_all_specifications(
    db: Session = Depends(get_db),
    _user: dict = Depends(get_current_user),
):
    key = "products:spec_catalog"
    cached = cache_get(key)
    if cached is not None:
        return cached
    rows = db.execute(
        text("""
            SELECT s.id, s.name, COUNT(ps.product_id)::int AS product_count
            FROM specifications s
            LEFT JOIN product_specifications ps ON ps.specification_id = s.id
            GROUP BY s.id, s.name
            ORDER BY s.name
        """)
    ).mappings().all()
    result = [dict(r) for r in rows]
    cache_set(key, result, ttl=600)
    return result


@router.post("/specifications/catalog", status_code=201, dependencies=[Depends(require_module("products_boq"))])
def create_specification(
    body: SpecificationCreate,
    db: Session = Depends(get_db),
    _user: dict = Depends(get_current_user),
):
    name = body.name.strip()
    row = db.execute(
        text("""
            INSERT INTO specifications (name) VALUES (:name)
            ON CONFLICT (name) DO NOTHING
            RETURNING id, name
        """),
        {"name": name},
    ).mappings().first()
    if not row:
        raise HTTPException(400, f'Specification "{name}" already exists')
    db.commit()
    cache_bust("products")
    return {**dict(row), "product_count": 0}


@router.get("/{product_id}/specifications")
def get_product_specifications(
    product_id: int,
    db: Session = Depends(get_db),
    _user: dict = Depends(get_current_user),
):
    key = f"products:spec:{product_id}"
    cached = cache_get(key)
    if cached is not None:
        return cached
    rows = db.execute(
        text("""
            SELECT ps.id, ps.specification_id, s.name AS spec_name, ps.display_order
            FROM product_specifications ps
            JOIN specifications s ON s.id = ps.specification_id
            WHERE ps.product_id = :pid
            ORDER BY ps.display_order ASC, s.name ASC
        """),
        {"pid": product_id},
    ).mappings().all()
    result = [dict(r) for r in rows]
    cache_set(key, result, ttl=600)
    return result


@router.put("/{product_id}/specifications", dependencies=[Depends(require_module("products_boq"))])
def set_product_specifications(
    product_id: int,
    body: ProductSpecsUpdate,
    db: Session = Depends(get_db),
    _user: dict = Depends(get_current_user),
):
    exists = db.execute(text("SELECT 1 FROM products WHERE id = :id"), {"id": product_id}).first()
    if not exists:
        raise HTTPException(404, "Product not found")

    db.execute(
        text("DELETE FROM product_specifications WHERE product_id = :pid"),
        {"pid": product_id},
    )
    spec_ids = list(dict.fromkeys(body.specification_ids))
    if spec_ids:
        # One insert for the whole list; display_order still follows the order
        # the ids arrived in.
        db.execute(
            text(
                """
                INSERT INTO product_specifications (product_id, specification_id, display_order)
                SELECT :pid, sid, ord - 1
                FROM unnest(CAST(:sids AS bigint[])) WITH ORDINALITY AS t(sid, ord)
                """
            ),
            {"pid": product_id, "sids": spec_ids},
        )
    db.commit()
    cache_bust("products")
    return get_product_specifications(product_id, db, _user)


@router.get("/costs")
def list_product_costs(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    q: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    """Return products with BOQ-computed material cost, paginated."""
    _ = user
    key = f"products:costs:{page}:{page_size}:{q}"
    cached = cache_get(key)
    if cached is not None:
        return cached
    limit = page_size
    offset = (page - 1) * page_size

    where = ""
    params: dict = {"limit": limit, "offset": offset}
    if q and q.strip():
        where = "WHERE (p.name ILIKE :q OR COALESCE(p.product_code,'') ILIKE :q OR COALESCE(p.category,'') ILIKE :q)"
        params["q"] = f"%{q.strip()}%"

    rows = db.execute(text(f"""
        WITH product_costs AS (
            SELECT
                p.id, p.name, p.product_code, p.category, p.default_unit_price,
                COALESCE(SUM(
                    CASE WHEN b.section_size > 0
                         THEN b.quantity * b.section_size * COALESCE(m.per_unit_cost, 0)
                         ELSE b.quantity * COALESCE(m.per_unit_cost, 0)
                    END
                ), 0) AS boq_cost,
                COUNT(b.id)::int AS boq_lines,
                BOOL_OR(b.id IS NOT NULL AND (m.id IS NULL OR m.per_unit_cost = 0)) AS has_missing_prices,
                jsonb_agg(
                    jsonb_build_object(
                        'name', b.name,
                        'section_size', b.section_size,
                        'units', b.units,
                        'quantity', b.quantity,
                        'unit_cost', COALESCE(m.per_unit_cost, 0),
                        'line_cost', CASE WHEN b.section_size > 0
                                          THEN b.quantity * b.section_size * COALESCE(m.per_unit_cost, 0)
                                          ELSE b.quantity * COALESCE(m.per_unit_cost, 0) END,
                        'has_cost', (m.id IS NOT NULL AND m.per_unit_cost > 0)
                    ) ORDER BY b.id
                ) FILTER (WHERE b.id IS NOT NULL) AS material_costs
            FROM products p
            LEFT JOIN product_bill_of_quantity_relations r ON r.product_id = p.id
            LEFT JOIN bill_of_quantities b ON b.id = r.bill_of_quantity_id
            LEFT JOIN materials m ON LOWER(m.name) = LOWER(b.name)
            {where}
            GROUP BY p.id, p.name, p.product_code, p.category, p.default_unit_price
            ORDER BY p.name
        )
        SELECT *, COUNT(*) OVER() AS total_count
        FROM product_costs
        LIMIT :limit OFFSET :offset
    """), params).mappings().all()

    total = 0
    result = []
    for r in rows:
        d = dict(r)
        total = int(d.pop("total_count") or 0)
        d["boq_cost"] = float(d["boq_cost"] or 0)
        d["has_missing_prices"] = bool(d["has_missing_prices"])
        d["material_costs"] = d["material_costs"] or []
        result.append(d)

    if not result:
        total = db.execute(
            text(f"SELECT COUNT(*) FROM products p {where}"), params
        ).scalar_one()

    costs_result = {"items": result, "total": int(total), "page": page, "page_size": page_size}
    cache_set(key, costs_result, ttl=600)
    return costs_result


@router.get("/{product_id}")
def get_product(product_id: int, db: Session = Depends(get_db), user: dict = Depends(get_current_user)):
    _ = user
    key = f"products:item:{product_id}"
    cached = cache_get(key)
    if cached is not None:
        return cached
    result = _product_dict(db, product_id)
    cache_set(key, result, ttl=600)
    return result


@router.post("", status_code=201, dependencies=[Depends(require_module("products_boq"))])
def create_product(
    body: ProductCreate,
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    _ = user
    pr = db.execute(
        text(
            """
            INSERT INTO products (name, product_code, description, category, default_unit_price)
            VALUES (:name, :code, :desc, :cat, :price)
            RETURNING id
            """
        ),
        {
            "name": body.name.strip(),
            "code": body.product_code,
            "desc": body.description,
            "cat": body.category,
            "price": body.default_unit_price,
        },
    ).first()
    pid = pr[0]

    seen: set[tuple[str, float]] = set()
    for line in body.boq_lines:
        key = (line.name.strip(), float(line.section_size))
        if key in seen:
            db.rollback()
            raise HTTPException(400, f"Duplicate BOQ line for {line.name} / {line.section_size}")
        seen.add(key)

    _insert_boq_lines(db, pid, body.boq_lines)

    db.commit()
    cache_bust("products")
    return _product_dict(db, pid)


@router.patch("/{product_id}", dependencies=[Depends(require_module("products_boq"))])
def patch_product(
    product_id: int,
    body: ProductPatch,
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    _ = user
    row = db.execute(text("SELECT id FROM products WHERE id = :id"), {"id": product_id}).first()
    if not row:
        raise HTTPException(404, "Product not found")
    fields = body.model_dump(exclude_unset=True)
    if fields:
        sets = []
        params: dict = {"id": product_id}
        for k, v in fields.items():
            sets.append(f"{k} = :{k}")
            params[k] = v
        sets.append("updated_at = now()")
        db.execute(text(f"UPDATE products SET {', '.join(sets)} WHERE id = :id"), params)
        db.commit()
    cache_bust("products")
    return _product_dict(db, product_id)


@router.get("/{product_id}/boq/download")
def download_boq(
    product_id: int,
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    """Download the BOQ for a product as an Excel file."""
    _ = user
    product = db.execute(
        text("SELECT id, name, product_code, category FROM products WHERE id = :id"),
        {"id": product_id},
    ).mappings().first()
    if not product:
        raise HTTPException(404, "Product not found")

    boq = _load_boq(db, product_id)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "BOQ"

    # ── Header block ──────────────────────────────────────────────────────────
    header_fill = PatternFill("solid", fgColor="1E3A5F")
    header_font = Font(bold=True, color="FFFFFF", size=11)
    label_font = Font(bold=True, size=10)

    ws.merge_cells("A1:F1")
    ws["A1"] = "Bill of Quantities"
    ws["A1"].font = Font(bold=True, color="1E3A5F", size=14)
    ws["A1"].alignment = Alignment(horizontal="left")

    ws["A2"] = "Product:"
    ws["A2"].font = label_font
    ws["B2"] = str(product["name"])

    ws["A3"] = "Code:"
    ws["A3"].font = label_font
    ws["B3"] = str(product["product_code"] or "—")

    ws["A4"] = "Category:"
    ws["A4"].font = label_font
    ws["B4"] = str(product["category"] or "—")

    ws.append([])  # blank row

    # ── Column headers ─────────────────────────────────────────────────────────
    col_headers = ["#", "Material Name", "Section Size", "Units", "Quantity", "Total Qty Consumed"]
    ws.append(col_headers)
    header_row = ws.max_row
    for cell in ws[header_row]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center")

    # ── Data rows ──────────────────────────────────────────────────────────────
    for i, line in enumerate(boq, start=1):
        ws.append([
            i,
            line.get("name", ""),
            float(line.get("section_size") or 0),
            line.get("units", ""),
            float(line.get("quantity") or 0),
            float(line.get("total_quantity_consumed") or 0),
        ])

    # ── Column widths ──────────────────────────────────────────────────────────
    for col, width in zip("ABCDEF", [5, 35, 14, 10, 12, 22]):
        ws.column_dimensions[col].width = width

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    safe_name = (product["name"] or "product").replace(" ", "_").replace("/", "-")
    filename = f"BOQ_{safe_name}.xlsx"

    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/{product_id}/boq/download-pdf")
def download_boq_pdf(
    product_id: int,
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    """Download the BOQ for a product as a PDF file."""
    _ = user
    product = db.execute(
        text("SELECT id, name, product_code, description, category, default_unit_price FROM products WHERE id = :id"),
        {"id": product_id},
    ).mappings().first()
    if not product:
        raise HTTPException(404, "Product not found")

    boq = _load_boq(db, product_id)
    buf = _pdf_svc.generate_boq_pdf(dict(product), boq)

    safe_name = (product["name"] or "product").replace(" ", "_").replace("/", "-")
    filename = f"BOQ_{safe_name}.pdf"

    return StreamingResponse(
        buf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/{product_id}/boq", status_code=201, dependencies=[Depends(require_module("products_boq"))])
def add_boq_line(
    product_id: int,
    body: BoqLineAdd,
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    _ = user
    row = db.execute(text("SELECT id FROM products WHERE id = :id"), {"id": product_id}).first()
    if not row:
        raise HTTPException(404, "Product not found")
    tq = total_quantity_consumed(body.section_size, body.quantity)
    boq = db.execute(
        text(
            """
            INSERT INTO bill_of_quantities (name, section_size, units, quantity, total_quantity_consumed)
            VALUES (:name, :ss, :units, :qty, :tq)
            RETURNING id
            """
        ),
        {
            "name": body.name.strip(),
            "ss": body.section_size,
            "units": body.units.strip(),
            "qty": body.quantity,
            "tq": tq,
        },
    ).first()
    bid = boq[0]
    db.execute(
        text(
            """
            INSERT INTO product_bill_of_quantity_relations (product_id, bill_of_quantity_id)
            VALUES (:pid, :bid)
            """
        ),
        {"pid": product_id, "bid": bid},
    )
    db.commit()
    cache_bust("products")
    return _product_dict(db, product_id)


@router.patch("/{product_id}/boq/{boq_id}", dependencies=[Depends(require_module("products_boq"))])
def patch_boq_line(
    product_id: int,
    boq_id: int,
    body: BoqLinePatch,
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    _ = user
    rel = db.execute(
        text(
            """
            SELECT 1 FROM product_bill_of_quantity_relations
            WHERE product_id = :pid AND bill_of_quantity_id = :bid
            """
        ),
        {"pid": product_id, "bid": boq_id},
    ).first()
    if not rel:
        raise HTTPException(404, "BOQ relation not found")
    fields = body.model_dump(exclude_unset=True)
    if fields:
        current = db.execute(
            text("SELECT section_size, quantity FROM bill_of_quantities WHERE id = :id"),
            {"id": boq_id},
        ).mappings().first()
        ss = fields.get("section_size", float(current["section_size"]))
        qty = fields.get("quantity", float(current["quantity"]))
        fields["total_quantity_consumed"] = total_quantity_consumed(ss, qty)
        sets = [f"{k} = :{k}" for k in fields]
        params: dict = {"id": boq_id, **fields}
        db.execute(text(f"UPDATE bill_of_quantities SET {', '.join(sets)} WHERE id = :id"), params)
        db.commit()
    cache_bust("products")
    return _product_dict(db, product_id)


@router.post("/bulk-upload", status_code=201, dependencies=[Depends(require_module("products_boq"))])
async def bulk_upload_products(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    _ = user
    content = await read_limited(file)
    filename = (file.filename or "").lower()

    rows: list[dict] = []
    if filename.endswith(".csv"):
        text_io = io.StringIO(content.decode("utf-8-sig"))
        rows = list(csv.DictReader(text_io))
    elif filename.endswith((".xlsx", ".xls")):
        try:
            import openpyxl
        except ImportError:
            raise HTTPException(400, "openpyxl not installed; please upload a CSV file instead")
        wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        ws = wb.active
        headers = [str(c.value or "").strip() for c in next(ws.iter_rows(min_row=1, max_row=1))]
        for row in ws.iter_rows(min_row=2, values_only=True):
            rows.append(dict(zip(headers, [str(v) if v is not None else "" for v in row])))
    else:
        raise HTTPException(400, "Unsupported file type; upload a .csv or .xlsx file")

    def _norm(d: dict) -> dict:
        return {k.strip().lower().replace(" ", "_"): (v.strip() if isinstance(v, str) else str(v or "")) for k, v in d.items()}

    rows = [_norm(r) for r in rows if any(v for v in r.values())]

    products_map: dict = OrderedDict()
    parse_errors: list[str] = []

    for i, row in enumerate(rows, start=2):
        prod_name = row.get("name") or row.get("product_name", "")
        if not prod_name:
            parse_errors.append(f"Row {i}: missing product name")
            continue
        if prod_name not in products_map:
            try:
                price = float(row.get("default_unit_price") or 0)
            except (ValueError, TypeError):
                price = 0.0
            products_map[prod_name] = {
                "name": prod_name,
                "product_code": row.get("product_code") or None,
                "category": row.get("category") or None,
                "default_unit_price": price,
                "boq_lines": [],
            }
        material = row.get("material_name") or row.get("material", "")
        if material:
            try:
                products_map[prod_name]["boq_lines"].append({
                    "name": material,
                    "section_size": float(row.get("section_size") or 0),
                    "units": row.get("units") or "Nos",
                    "quantity": float(row.get("quantity") or 1),
                })
            except (ValueError, TypeError) as exc:
                parse_errors.append(f"Row {i}: invalid numeric value — {exc}")

    created_names: list[str] = []
    skipped_names: list[str] = []

    # Which of the uploaded products already exist, in one query rather than a
    # per-product SELECT. Each product is still inserted and committed on its
    # own, so a failure part-way through leaves the earlier rows imported just
    # as it did before.
    already: set = set()
    if products_map:
        already = {
            r[0]
            for r in db.execute(
                text("SELECT name FROM products WHERE name = ANY(:names)"),
                {"names": [p["name"] for p in products_map.values()]},
            )
        }

    for prod_name, pdata in products_map.items():
        if pdata["name"] in already:
            skipped_names.append(prod_name)
            continue
        pr = db.execute(
            text(
                """
                INSERT INTO products (name, product_code, description, category, default_unit_price)
                VALUES (:name, :code, NULL, :cat, :price)
                RETURNING id
                """
            ),
            {"name": pdata["name"], "code": pdata["product_code"], "cat": pdata["category"], "price": pdata["default_unit_price"]},
        ).first()
        pid = pr[0]

        seen: set[tuple] = set()
        unique_lines = []
        for line in pdata["boq_lines"]:
            key = (line["name"], float(line["section_size"]))
            if key in seen:
                continue
            seen.add(key)
            unique_lines.append(line)

        _insert_boq_lines(db, pid, unique_lines)
        db.commit()
        created_names.append(prod_name)

    if created_names:
        cache_bust("products")

    return {
        "created": len(created_names),
        "skipped": len(skipped_names),
        "created_names": created_names,
        "skipped_names": skipped_names,
        "errors": parse_errors,
    }


@router.delete("/{product_id}/boq/{boq_id}", status_code=200, dependencies=[Depends(require_module("products_boq"))])
def remove_boq_line(
    product_id: int,
    boq_id: int,
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    _ = user
    rel = db.execute(
        text(
            """
            SELECT 1 FROM product_bill_of_quantity_relations
            WHERE product_id = :pid AND bill_of_quantity_id = :bid
            """
        ),
        {"pid": product_id, "bid": boq_id},
    ).first()
    if not rel:
        raise HTTPException(404, "BOQ relation not found")
    db.execute(
        text(
            """
            DELETE FROM product_bill_of_quantity_relations
            WHERE product_id = :pid AND bill_of_quantity_id = :bid
            """
        ),
        {"pid": product_id, "bid": boq_id},
    )
    db.execute(
        text("DELETE FROM bill_of_quantities WHERE id = :id"),
        {"id": boq_id},
    )
    db.commit()
    cache_bust("products")
    return _product_dict(db, product_id)
