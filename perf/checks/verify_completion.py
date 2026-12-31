"""End-to-end equivalence for the work-order completion path.

Runs the pinned pre-fix algorithm and the patched endpoint against identical
starting state and compares the resulting inventory and finished goods.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

assert "127.0.0.1:5543" in os.environ.get("DATABASE_URL", ""), \
    "refusing to run outside the local bench DB"
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import event, text  # noqa: E402

from app.db import SessionLocal, engine  # noqa: E402
from app.routers.work_orders import StatusBody, _load_wo, patch_status  # noqa: E402
from app.unit_conversion import convert_qty  # noqa: E402

Q = {"n": 0}


@event.listens_for(engine, "before_cursor_execute")
def _count(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
    Q["n"] += 1


# --------------------------------------------------------------------------
# Pinned copy of the pre-fix completion logic
# --------------------------------------------------------------------------
def original_complete(db, wo_id: int) -> None:
    wo = _load_wo(db, wo_id)
    needed: dict = {}
    unknown_materials: list = []
    unconvertible: dict = {}

    for p in wo["products"]:
        boq_lines = db.execute(
            text(
                """
                SELECT b.name, b.units AS boq_unit, b.total_quantity_consumed
                FROM bill_of_quantities b
                JOIN product_bill_of_quantity_relations r ON r.bill_of_quantity_id = b.id
                WHERE r.product_id = :pid
                """
            ),
            {"pid": p["product_id"]},
        ).mappings().all()

        for b in boq_lines:
            raw_deduction = float(b["total_quantity_consumed"]) * float(p["quantity"])
            boq_unit = (b["boq_unit"] or "").strip()
            existing_mat = db.execute(
                text(
                    "SELECT id, name, unit, length_weight_nos FROM materials "
                    "WHERE LOWER(TRIM(name)) = LOWER(TRIM(:mname)) LIMIT 1 FOR UPDATE"
                ),
                {"mname": b["name"]},
            ).mappings().first()
            if not existing_mat:
                unknown_materials.append(str(b["name"]))
                continue
            inv_unit = (existing_mat["unit"] or "").strip()
            converted = convert_qty(raw_deduction, boq_unit, inv_unit)
            if converted is None:
                unconvertible[str(existing_mat["name"])] = (
                    f"BOQ in {boq_unit or '(blank)'}, stock in {inv_unit or '(blank)'}"
                )
                continue
            entry = needed.setdefault(
                existing_mat["id"],
                {
                    "name": existing_mat["name"],
                    "unit": inv_unit,
                    "available": float(existing_mat["length_weight_nos"] or 0),
                    "required": 0.0,
                },
            )
            entry["required"] += converted

    if unknown_materials:
        names = ", ".join(sorted(set(unknown_materials)))
        raise HTTPException(400, f"unknown:{names}")
    if unconvertible:
        raise HTTPException(400, "unconvertible")
    short = [e for e in needed.values() if e["available"] + 1e-9 < e["required"]]
    if short:
        raise HTTPException(400, "short")

    for mid, e in needed.items():
        db.execute(
            text("UPDATE materials SET length_weight_nos = length_weight_nos - :deduct WHERE id = :mid"),
            {"deduct": e["required"], "mid": mid},
        )

    for p in wo["products"]:
        outstanding = float(p["remaining_qty"])
        if outstanding <= 1e-9:
            continue
        p_info = db.execute(
            text("SELECT name, product_code, category FROM products WHERE id = :pid"),
            {"pid": p["product_id"]},
        ).mappings().first()
        if p_info:
            db.execute(
                text(
                    """
                    INSERT INTO finished_goods (
                        product_name, product_code, product_category, quantity_in_stock,
                        work_order_id, work_order_number, party_name, completion_date
                    ) VALUES (:pname, :pcode, :pcat, :qty, :woid, :wonum, :party, CURRENT_DATE)
                    """
                ),
                {
                    "pname": p_info["name"], "pcode": p_info["product_code"],
                    "pcat": p_info["category"], "qty": outstanding, "woid": wo_id,
                    "wonum": wo["work_order_number"], "party": wo["party_name"],
                },
            )
    db.execute(
        text("UPDATE work_orders SET status = :s, updated_at = now() WHERE id = :id"),
        {"s": "completed", "id": wo_id},
    )


# --------------------------------------------------------------------------
def build_wo(db, tag: str, n: int, issued_frac: float = 0.0) -> int:
    wid = db.execute(
        text(
            """INSERT INTO work_orders (work_order_number, po_number, po_date, party_name, status)
               VALUES (:wn, 'PO-1', CURRENT_DATE, 'Party', 'in-progress') RETURNING id"""
        ),
        {"wn": f"WO-{tag}"},
    ).scalar()
    ids = [r[0] for r in db.execute(text("SELECT id FROM products ORDER BY id LIMIT :n"), {"n": n})]
    for i in ids:
        qty = 1 + (i % 5)
        db.execute(
            text("INSERT INTO work_order_products (work_order_id, product_id, quantity) VALUES (:w,:p,:q)"),
            {"w": wid, "p": i, "q": qty},
        )
        if issued_frac:
            # product_name is NOT NULL in the production schema.
            db.execute(
                text("""INSERT INTO work_order_product_issues
                          (work_order_id, product_id, product_name, quantity_issued)
                        VALUES (:w,:p,:pn,:q)"""),
                {"w": wid, "p": i, "pn": f"Product {i}", "q": qty * issued_frac},
            )
    return wid


def snapshot(db, wid: int) -> tuple:
    mats = db.execute(text("SELECT id, length_weight_nos FROM materials ORDER BY id")).all()
    fg = db.execute(
        text(
            """SELECT product_name, product_code, product_category, quantity_in_stock
               FROM finished_goods WHERE work_order_id = :w
               ORDER BY product_name, quantity_in_stock"""
        ),
        {"w": wid},
    ).all()
    status = db.execute(text("SELECT status FROM work_orders WHERE id=:w"), {"w": wid}).scalar()
    return ([(i, round(float(v), 6)) for i, v in mats],
            [(a, b, c, round(float(d), 6)) for a, b, c, d in fg],
            status)


def run_case(label: str, n: int, issued_frac: float) -> None:
    results = {}
    counts = {}
    for variant in ("original", "patched"):
        db = SessionLocal()
        db.execute(text("TRUNCATE finished_goods, work_order_product_issues, work_order_products, work_orders RESTART IDENTITY CASCADE"))
        db.execute(text("UPDATE materials SET length_weight_nos = 1000000"))
        db.commit()

        wid = build_wo(db, f"{label}-{variant}", n, issued_frac)
        db.commit()

        Q["n"] = 0
        if variant == "original":
            original_complete(db, wid)
        else:
            patch_status(wid, StatusBody(status="completed"), db, {"role": "admin"})
        counts[variant] = Q["n"]
        db.commit()
        results[variant] = snapshot(db, wid)
        db.close()

    same = results["original"] == results["patched"]
    mats_o, fg_o, st_o = results["original"]
    moved = sum(1 for (_, v) in mats_o if v != 1000000.0)
    print(f"{label:<22} n={n:<4} fg_rows={len(fg_o):<4} mats_changed={moved:<4} "
          f"q_orig={counts['original']:<5} q_new={counts['patched']:<4} match={'OK' if same else 'FAIL'}")
    if not same:
        for a, b in zip(results["original"], results["patched"]):
            if a != b:
                print("   orig:", str(a)[:300])
                print("   new :", str(b)[:300])
        raise SystemExit("MISMATCH")


def main() -> None:
    print(f"{'case':<22} {'':<6} {'':<8} {'':<9} {'queries':<12}")
    run_case("none issued", 10, 0.0)
    run_case("none issued", 40, 0.0)
    run_case("half issued", 40, 0.5)
    run_case("fully issued", 20, 1.0)
    run_case("single line", 1, 0.0)
    print("\ncompletion path equivalent on all cases")


if __name__ == "__main__":
    main()
