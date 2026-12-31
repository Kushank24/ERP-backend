"""Read-only equivalence over every real work order in a restored backup.

Runs the pinned pre-fix _compute_materials and the current one against each work
order and compares the results exactly. Issues no writes, so it is safe to point
at a restored production copy (still never at production itself).
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

assert "127.0.0.1:5543" in os.environ.get("DATABASE_URL", ""), \
    "refusing to run outside the local bench DB"

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from sqlalchemy import event, text  # noqa: E402

from app.db import SessionLocal, engine  # noqa: E402
from app.routers.work_orders import _compute_materials as patched  # noqa: E402

Q = {"n": 0}


@event.listens_for(engine, "before_cursor_execute")
def _c(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
    Q["n"] += 1


def original(db, products: list) -> list:
    mats_dict: dict = {}
    for p in products:
        boq_lines = db.execute(
            text(
                """
                SELECT b.name, b.section_size, b.units, b.quantity AS qty_per_unit, b.total_quantity_consumed
                FROM bill_of_quantities b
                JOIN product_bill_of_quantity_relations r ON r.bill_of_quantity_id = b.id
                WHERE r.product_id = :pid
                """
            ),
            {"pid": p["product_id"]},
        ).mappings().all()
        for b in boq_lines:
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


def norm(mats: list) -> dict:
    return {
        (m["name"], m["section_size"], m["unit"], m["quantity_per_unit"]): round(m["total_required"], 4)
        for m in mats
    }


def main() -> None:
    db = SessionLocal()
    wo_ids = [r[0] for r in db.execute(text("SELECT id FROM work_orders ORDER BY id"))]
    print(f"work orders in restored backup: {len(wo_ids)}")

    mismatches = []
    q_old = q_new = 0
    t_old = t_new = 0.0
    checked = biggest = 0
    biggest_wo = None

    for wid in wo_ids:
        products = [
            dict(r) for r in db.execute(
                text("SELECT product_id, quantity FROM work_order_products WHERE work_order_id = :w"),
                {"w": wid},
            ).mappings()
        ]
        if not products:
            continue
        checked += 1

        Q["n"] = 0
        t0 = time.perf_counter()
        a = original(db, products)
        t_old += time.perf_counter() - t0
        q_old += Q["n"]

        Q["n"] = 0
        t0 = time.perf_counter()
        b = patched(db, products)
        t_new += time.perf_counter() - t0
        q_new += Q["n"]

        if norm(a) != norm(b):
            mismatches.append(wid)
        if len(a) > biggest:
            biggest, biggest_wo = len(a), (wid, len(products))

    print(f"checked:            {checked} work orders with product lines")
    print(f"identical results:  {checked - len(mismatches)}/{checked}")
    print(f"mismatches:         {mismatches if mismatches else 'none'}")
    print(f"queries old -> new: {q_old} -> {q_new}  ({q_old - q_new} round trips removed)")
    print(f"local wall time:    {t_old*1000:.0f} ms -> {t_new*1000:.0f} ms")
    print(f"widest work order:  id={biggest_wo[0]} with {biggest_wo[1]} product lines "
          f"-> {biggest} distinct materials")
    print(f"at 293 ms/round trip the old path would spend "
          f"{q_old * 0.293:.0f} s total vs {q_new * 0.293:.0f} s")

    db.close()
    if mismatches:
        raise SystemExit(f"MISMATCH on {len(mismatches)} work orders")
    print("\nevery real work order produces identical materials")


if __name__ == "__main__":
    main()
