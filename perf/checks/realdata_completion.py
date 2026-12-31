"""Completion-path equivalence over real work orders, on two identical copies.

Runs the pinned pre-fix completion on database `erp_a` and the patched endpoint
on `erp_b` — both cloned from a restored backup — and compares the resulting
inventory, finished goods and work-order status, including the errors raised.

Writes to the clones only. Never point this at production.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

BASE = os.environ.get("DATABASE_URL", "")
assert "127.0.0.1:5543" in BASE, "refusing to run outside the local bench DB"

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.routers.work_orders import StatusBody, _load_wo, patch_status  # noqa: E402
from app.unit_conversion import convert_qty  # noqa: E402


def session_for(dbname):
    url = BASE.rsplit("/", 1)[0] + "/" + dbname
    eng = create_engine(url, pool_pre_ping=True)
    return sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)(), eng


def original_complete(db, wo_id: int) -> None:
    """Pinned copy of the pre-fix completion logic."""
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
            raw = float(b["total_quantity_consumed"]) * float(p["quantity"])
            boq_unit = (b["boq_unit"] or "").strip()
            mat = db.execute(
                text("SELECT id, name, unit, length_weight_nos FROM materials "
                     "WHERE LOWER(TRIM(name)) = LOWER(TRIM(:mname)) LIMIT 1 FOR UPDATE"),
                {"mname": b["name"]},
            ).mappings().first()
            if not mat:
                unknown_materials.append(str(b["name"]))
                continue
            inv_unit = (mat["unit"] or "").strip()
            conv = convert_qty(raw, boq_unit, inv_unit)
            if conv is None:
                unconvertible[str(mat["name"])] = f"BOQ in {boq_unit or '(blank)'}, stock in {inv_unit or '(blank)'}"
                continue
            e = needed.setdefault(mat["id"], {
                "name": mat["name"], "unit": inv_unit,
                "available": float(mat["length_weight_nos"] or 0), "required": 0.0})
            e["required"] += conv

    if unknown_materials:
        raise HTTPException(400, "unknown:" + ", ".join(sorted(set(unknown_materials))))
    if unconvertible:
        raise HTTPException(400, "unconvertible:" + "; ".join(f"{k}: {v}" for k, v in sorted(unconvertible.items())))
    short = [e for e in needed.values() if e["available"] + 1e-9 < e["required"]]
    if short:
        raise HTTPException(400, "short:" + "; ".join(
            f"{e['name']}: {e['available']:.4g}/{e['required']:.4g}" for e in sorted(short, key=lambda x: x["name"])))

    for mid, e in needed.items():
        db.execute(text("UPDATE materials SET length_weight_nos = length_weight_nos - :d WHERE id = :m"),
                   {"d": e["required"], "m": mid})

    for p in wo["products"]:
        outstanding = float(p["remaining_qty"])
        if outstanding <= 1e-9:
            continue
        info = db.execute(text("SELECT name, product_code, category FROM products WHERE id = :pid"),
                          {"pid": p["product_id"]}).mappings().first()
        if info:
            db.execute(
                text("""INSERT INTO finished_goods (product_name, product_code, product_category,
                         quantity_in_stock, work_order_id, work_order_number, party_name, completion_date)
                        VALUES (:pn,:pc,:cat,:q,:wid,:wn,:party,CURRENT_DATE)"""),
                {"pn": info["name"], "pc": info["product_code"], "cat": info["category"],
                 "q": outstanding, "wid": wo_id, "wn": wo["work_order_number"], "party": wo["party_name"]})

    db.execute(text("UPDATE work_orders SET status = :s, updated_at = now() WHERE id = :id"),
               {"s": "completed", "id": wo_id})


def snapshot(db, wo_id):
    mats = db.execute(text("SELECT id, round(length_weight_nos::numeric, 6) FROM materials ORDER BY id")).all()
    fg = db.execute(
        text("""SELECT product_name, product_code, product_category, round(quantity_in_stock::numeric,6)
                FROM finished_goods WHERE work_order_id = :w
                ORDER BY product_name, product_code, quantity_in_stock"""), {"w": wo_id}).all()
    st = db.execute(text("SELECT status FROM work_orders WHERE id = :w"), {"w": wo_id}).scalar()
    return ([(i, str(v)) for i, v in mats], [(a, b, c, str(d)) for a, b, c, d in fg], st)


def main() -> None:
    dba, ea = session_for("erp_a")
    dbb, eb = session_for("erp_b")

    targets = [r[0] for r in dba.execute(text(
        """SELECT w.id FROM work_orders w
           JOIN work_order_products p ON p.work_order_id = w.id
           WHERE w.status <> 'completed'
           GROUP BY w.id ORDER BY count(p.*) DESC, w.id"""))]
    print(f"non-completed work orders with lines: {len(targets)}")

    same = diff = 0
    outcomes: dict = {}
    bad: list = []

    for wid in targets:
        res = {}
        for tag, db in (("orig", dba), ("new", dbb)):
            try:
                if tag == "orig":
                    original_complete(db, wid)
                else:
                    patch_status(wid, StatusBody(status="completed"), db, {"role": "admin"})
                db.commit()
                res[tag] = ("ok", None)
            except HTTPException as e:
                db.rollback()
                res[tag] = ("400", str(e.detail)[:90])
            except Exception as e:  # noqa: BLE001
                db.rollback()
                res[tag] = ("exc", f"{type(e).__name__}: {str(e)[:80]}")

        snap_a, snap_b = snapshot(dba, wid), snapshot(dbb, wid)
        kind = res["orig"][0]
        outcomes[kind] = outcomes.get(kind, 0) + 1

        if res["orig"][0] == res["new"][0] and snap_a == snap_b:
            same += 1
        else:
            diff += 1
            if len(bad) < 5:
                bad.append((wid, res["orig"], res["new"],
                            "rows differ" if snap_a != snap_b else "same rows"))

    print(f"identical outcome + rows: {same}/{len(targets)}")
    print(f"divergent:                {diff}")
    print(f"outcome mix (original):   {outcomes}")
    for b in bad:
        print("  DIFF", b)

    # final whole-table comparison
    fa = dba.execute(text("SELECT id, round(length_weight_nos::numeric,6) FROM materials ORDER BY id")).all()
    fb = dbb.execute(text("SELECT id, round(length_weight_nos::numeric,6) FROM materials ORDER BY id")).all()
    print(f"final materials tables identical: {fa == fb}")
    ca = dba.execute(text("SELECT count(*) FROM finished_goods")).scalar()
    cb = dbb.execute(text("SELECT count(*) FROM finished_goods")).scalar()
    print(f"finished_goods rows: A={ca} B={cb} identical={ca == cb}")

    dba.close(); dbb.close(); ea.dispose(); eb.dispose()
    if diff or fa != fb or ca != cb:
        raise SystemExit("MISMATCH")
    print("\ncompletion path identical on every real work order")


if __name__ == "__main__":
    main()
