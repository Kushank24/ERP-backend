"""Equivalence for dispatch_so stock deduction: pinned original vs patched."""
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
from app.routers.sales_orders import DispatchCreate, dispatch_so  # noqa: E402

Q = {"n": 0}


@event.listens_for(engine, "before_cursor_execute")
def _c(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
    Q["n"] += 1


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
        db.execute(text("UPDATE sales_order_items SET dispatched_qty = dispatched_qty + :qty WHERE id = :lid"),
                   {"qty": item.dispatch_qty, "lid": item.line_id})
        qty_needed = float(item.dispatch_qty)
        if line["finished_good_id"]:
            fg = db.execute(text("SELECT id, product_name, quantity_in_stock FROM finished_goods WHERE id = :id FOR UPDATE"),
                            {"id": line["finished_good_id"]}).mappings().first()
            if not fg:
                raise HTTPException(400, f"Finished good for '{line['product_name']}' no longer exists in stock.")
            if float(fg["quantity_in_stock"]) < qty_needed:
                raise HTTPException(400, f"Insufficient stock for '{fg['product_name']}': available {float(fg['quantity_in_stock'])}, required {qty_needed}")
            db.execute(text("UPDATE finished_goods SET quantity_in_stock = quantity_in_stock - :qty WHERE id = :id"),
                       {"qty": qty_needed, "id": line["finished_good_id"]})
        else:
            pname = line["product_name"].strip()
            fg_rows = db.execute(text("SELECT id, quantity_in_stock FROM finished_goods WHERE product_name = :pname "
                                      "AND quantity_in_stock > 0 ORDER BY completion_date ASC, id ASC FOR UPDATE"),
                                 {"pname": pname}).mappings().all()
            available = sum(float(r["quantity_in_stock"]) for r in fg_rows)
            if available < qty_needed:
                raise HTTPException(400, f"Insufficient stock for '{pname}': available {available}, required {qty_needed}")
            rem = qty_needed
            for fg in fg_rows:
                if rem <= 0:
                    break
                deduct = min(rem, float(fg["quantity_in_stock"]))
                db.execute(text("UPDATE finished_goods SET quantity_in_stock = quantity_in_stock - :d WHERE id = :id"),
                           {"d": deduct, "id": fg["id"]})
                rem -= deduct

    lines_after = db.execute(text("SELECT quantity_sold, dispatched_qty FROM sales_order_items WHERE sales_order_id = :id"),
                             {"id": so_id}).mappings().all()
    all_done = all(r["dispatched_qty"] >= r["quantity_sold"] for r in lines_after)
    any_done = any(r["dispatched_qty"] > 0 for r in lines_after)
    new_status = po_row["dispatch_status"]
    if all_done:
        new_status = 4
    elif any_done:
        new_status = 3
    if new_status != po_row["dispatch_status"]:
        db.execute(text("UPDATE sales_orders SET dispatch_status = :st, updated_at = now() WHERE id = :id"),
                   {"st": new_status, "id": so_id})


def seed(db, batches, so_lines):
    db.execute(text("TRUNCATE sales_order_items, sales_orders, finished_goods RESTART IDENTITY CASCADE"))
    for name, qty, day in batches:
        db.execute(text("""INSERT INTO finished_goods (product_name, product_code, product_category,
                            quantity_in_stock, work_order_number, party_name, completion_date)
                           VALUES (:n,'PC','c',:q,'WO','P',DATE '2024-01-01' + :d)"""),
                   {"n": name, "q": qty, "d": day})
    so = db.execute(text("""INSERT INTO sales_orders (invoice_number, company_name, company_location,
                             company_contact, sales_date, total_amount, status, payment_status,
                             dispatch_status, delivery_status, gst_rate)
                            VALUES ('INV-D','Acme','','',CURRENT_DATE,0,1,1,1,'in_process',18) RETURNING id""")).scalar()
    for pname, qty, fgid, disp in so_lines:
        db.execute(text("""INSERT INTO sales_order_items (sales_order_id, finished_good_id, product_name,
                            product_code, quantity_sold, unit_price, total_price, dispatched_qty)
                           VALUES (:s,:f,:p,'PC',:q,10,:t,:d)"""),
                   {"s": so, "f": fgid, "p": pname, "q": qty, "t": qty * 10, "d": disp})
    db.commit()
    return so


def snap(db):
    fg = db.execute(text("SELECT product_name, quantity_in_stock, completion_date FROM finished_goods "
                         "ORDER BY completion_date, product_name, id")).all()
    it = db.execute(text("SELECT product_name, quantity_sold, dispatched_qty FROM sales_order_items ORDER BY id")).all()
    so = db.execute(text("SELECT dispatch_status FROM sales_orders ORDER BY id")).all()
    return ([(a, round(float(b), 6), str(c)) for a, b, c in fg],
            [(a, round(float(b), 6), round(float(c), 6)) for a, b, c in it],
            [s[0] for s in so])


def run(label, batches, so_lines, items):
    out, counts, errs = {}, {}, {}
    for variant in ("original", "patched"):
        db = SessionLocal()
        so = seed(db, batches, so_lines)
        body = DispatchCreate(items=[{"line_id": lid, "dispatch_qty": q} for lid, q in items])
        Q["n"] = 0
        try:
            if variant == "original":
                original_dispatch(db, so, body.items)
            else:
                dispatch_so(so, body, db, {"role": "admin"})
            db.commit()
            errs[variant] = None
        except HTTPException as e:
            db.rollback()
            errs[variant] = f"{e.status_code}:{e.detail}"
        counts[variant] = Q["n"]
        out[variant] = snap(db)
        db.close()

    same = out["original"] == out["patched"] and errs["original"] == errs["patched"]
    print(f"{label:<26} q_orig={counts['original']:<4} q_new={counts['patched']:<3} "
          f"match={'OK' if same else 'FAIL'}  {str(errs['original'] or 'ok')[:46]}")
    if not same:
        print("   orig:", errs["original"], str(out["original"])[:260])
        print("   new :", errs["patched"], str(out["patched"])[:260])
        raise SystemExit("MISMATCH")


def main():
    # line_id numbering starts at 1 after truncate
    run("by name, single", [("W", 100, 0)], [("W", 10, None, 0)], [(1, 4.0)])
    run("fifo across batches", [("W", 5, 0), ("W", 5, 1), ("W", 5, 2)], [("W", 20, None, 0)], [(1, 12.0)])
    run("explicit fgid", [("W", 50, 0)], [("W", 10, 1, 0)], [(1, 7.0)])
    run("two lines same product", [("W", 20, 0)], [("W", 10, None, 0), ("W", 10, None, 0)],
        [(1, 6.0), (2, 7.0)])
    run("partial already disp", [("W", 50, 0)], [("W", 10, None, 4)], [(1, 6.0)])
    run("over max for line", [("W", 50, 0)], [("W", 10, None, 8)], [(1, 5.0)])
    run("insufficient stock", [("W", 3, 0)], [("W", 10, None, 0)], [(1, 9.0)])
    run("invalid line", [("W", 10, 0)], [("W", 10, None, 0)], [(99, 1.0)])
    run("zero qty skipped", [("W", 10, 0)], [("W", 10, None, 0)], [(1, 0.0)])
    run("full dispatch -> status 4", [("W", 50, 0)], [("W", 10, None, 0)], [(1, 10.0)])
    # (a line pointing at a deleted finished good is prevented by the FK, so the
    #  "no longer exists in stock" branch is defensive and cannot be seeded)
    run("many items", [("W", 1000, 0)], [("W", 10, None, 0) for _ in range(15)],
        [(i + 1, 2.0) for i in range(15)])
    print("\ndispatch_so equivalent on all cases")


if __name__ == "__main__":
    main()
