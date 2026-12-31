"""Dispatch-path equivalence over real sales orders, on two identical copies.

Runs the pinned pre-fix dispatch on `erp_a` and the patched endpoint on `erp_b`,
both cloned from a restored backup, and compares finished-goods stock, dispatched
quantities and dispatch status. Writes to the clones only.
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

from app.routers.sales_orders import DispatchCreate, dispatch_so  # noqa: E402


def session_for(dbname):
    eng = create_engine(BASE.rsplit("/", 1)[0] + "/" + dbname, pool_pre_ping=True)
    return sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)(), eng


def original_dispatch(db, so_id, items):
    po_row = db.execute(text("SELECT id, dispatch_status FROM sales_orders WHERE id = :id FOR UPDATE"),
                        {"id": so_id}).mappings().first()
    if not po_row:
        raise HTTPException(404, "Sales order not found")
    lines = {r["id"]: r for r in db.execute(
        text("SELECT id, finished_good_id, product_name, quantity_sold, dispatched_qty "
             "FROM sales_order_items WHERE sales_order_id = :id"), {"id": so_id}).mappings().all()}

    for item in items:
        if item.dispatch_qty <= 0:
            continue
        line = lines.get(item.line_id)
        if not line:
            raise HTTPException(400, f"Line {item.line_id} invalid")
        needed = line["quantity_sold"] - line["dispatched_qty"]
        if item.dispatch_qty > needed:
            raise HTTPException(400, f"Cannot dispatch {item.dispatch_qty} for {line['product_name']}, max {needed}")
        db.execute(text("UPDATE sales_order_items SET dispatched_qty = dispatched_qty + :q WHERE id = :l"),
                   {"q": item.dispatch_qty, "l": item.line_id})
        qty_needed = float(item.dispatch_qty)
        if line["finished_good_id"]:
            fg = db.execute(text("SELECT id, product_name, quantity_in_stock FROM finished_goods "
                                 "WHERE id = :id FOR UPDATE"), {"id": line["finished_good_id"]}).mappings().first()
            if not fg:
                raise HTTPException(400, f"Finished good for '{line['product_name']}' no longer exists in stock.")
            if float(fg["quantity_in_stock"]) < qty_needed:
                raise HTTPException(400, f"Insufficient stock for '{fg['product_name']}': "
                                         f"available {float(fg['quantity_in_stock'])}, required {qty_needed}")
            db.execute(text("UPDATE finished_goods SET quantity_in_stock = quantity_in_stock - :q WHERE id = :i"),
                       {"q": qty_needed, "i": line["finished_good_id"]})
        else:
            pname = line["product_name"].strip()
            rows = db.execute(text("SELECT id, quantity_in_stock FROM finished_goods WHERE product_name = :p "
                                   "AND quantity_in_stock > 0 ORDER BY completion_date ASC, id ASC FOR UPDATE"),
                              {"p": pname}).mappings().all()
            available = sum(float(r["quantity_in_stock"]) for r in rows)
            if available < qty_needed:
                raise HTTPException(400, f"Insufficient stock for '{pname}': "
                                         f"available {available}, required {qty_needed}")
            rem = qty_needed
            for fg in rows:
                if rem <= 0:
                    break
                d = min(rem, float(fg["quantity_in_stock"]))
                db.execute(text("UPDATE finished_goods SET quantity_in_stock = quantity_in_stock - :d WHERE id = :i"),
                           {"d": d, "i": fg["id"]})
                rem -= d

    after = db.execute(text("SELECT quantity_sold, dispatched_qty FROM sales_order_items WHERE sales_order_id = :i"),
                       {"i": so_id}).mappings().all()
    all_done = all(r["dispatched_qty"] >= r["quantity_sold"] for r in after)
    any_done = any(r["dispatched_qty"] > 0 for r in after)
    new_status = po_row["dispatch_status"]
    if all_done:
        new_status = 4
    elif any_done:
        new_status = 3
    if new_status != po_row["dispatch_status"]:
        db.execute(text("UPDATE sales_orders SET dispatch_status = :s, updated_at = now() WHERE id = :i"),
                   {"s": new_status, "i": so_id})


def snapshot(db, so_id):
    fg = db.execute(text("SELECT id, round(quantity_in_stock::numeric,6) FROM finished_goods ORDER BY id")).all()
    it = db.execute(text("SELECT id, round(dispatched_qty::numeric,6) FROM sales_order_items "
                         "WHERE sales_order_id = :s ORDER BY id"), {"s": so_id}).all()
    st = db.execute(text("SELECT dispatch_status FROM sales_orders WHERE id = :s"), {"s": so_id}).scalar()
    return ([(i, str(v)) for i, v in fg], [(i, str(v)) for i, v in it], st)


def main() -> None:
    dba, ea = session_for("erp_a")
    dbb, eb = session_for("erp_b")

    targets = [r[0] for r in dba.execute(text(
        """SELECT DISTINCT i.sales_order_id FROM sales_order_items i
           WHERE COALESCE(i.dispatched_qty,0) < i.quantity_sold
           ORDER BY 1"""))]
    print(f"sales orders with undispatched lines: {len(targets)}")

    same = diff = 0
    outcomes: dict = {}
    bad: list = []

    for soid in targets:
        pend = dba.execute(text(
            """SELECT id, quantity_sold - COALESCE(dispatched_qty,0) AS rem
               FROM sales_order_items WHERE sales_order_id = :s
                 AND COALESCE(dispatched_qty,0) < quantity_sold ORDER BY id"""), {"s": soid}).all()
        items = [{"line_id": lid, "dispatch_qty": float(rem)} for lid, rem in pend]
        if not items:
            continue

        res = {}
        for tag, db in (("orig", dba), ("new", dbb)):
            try:
                if tag == "orig":
                    original_dispatch(db, soid, DispatchCreate(items=items).items)
                else:
                    dispatch_so(soid, DispatchCreate(items=items), db, {"role": "admin"})
                db.commit()
                res[tag] = ("ok", None)
            except HTTPException as e:
                db.rollback()
                res[tag] = ("400", str(e.detail)[:80])
            except Exception as e:  # noqa: BLE001
                db.rollback()
                res[tag] = ("exc", f"{type(e).__name__}: {str(e)[:70]}")

        sa, sb = snapshot(dba, soid), snapshot(dbb, soid)
        outcomes[res["orig"][0]] = outcomes.get(res["orig"][0], 0) + 1
        if res["orig"] == res["new"] and sa == sb:
            same += 1
        else:
            diff += 1
            if len(bad) < 5:
                bad.append((soid, res["orig"], res["new"], "rows differ" if sa != sb else "same rows"))

    print(f"identical outcome + rows: {same}/{same + diff}")
    print(f"divergent:                {diff}")
    print(f"outcome mix (original):   {outcomes}")
    for b in bad:
        print("  DIFF", b)

    fa = dba.execute(text("SELECT id, round(quantity_in_stock::numeric,6) FROM finished_goods ORDER BY id")).all()
    fb = dbb.execute(text("SELECT id, round(quantity_in_stock::numeric,6) FROM finished_goods ORDER BY id")).all()
    print(f"final finished_goods identical: {fa == fb}")

    dba.close(); dbb.close(); ea.dispose(); eb.dispose()
    if diff or fa != fb:
        raise SystemExit("MISMATCH")
    print("\ndispatch path identical on every real sales order")


if __name__ == "__main__":
    main()
