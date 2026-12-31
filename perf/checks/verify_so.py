"""Equivalence for create_so stock allocation: pinned original vs patched."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

assert "127.0.0.1:5543" in os.environ.get("DATABASE_URL", ""), \
    "refusing to run outside the local bench DB"
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import event, text  # noqa: E402

from app.db import SessionLocal, engine  # noqa: E402
from app.routers.sales_orders import SalesOrderCreate, create_so  # noqa: E402

Q = {"n": 0}


@event.listens_for(engine, "before_cursor_execute")
def _c(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
    Q["n"] += 1


# ---------------------------------------------------------------- original
def original_create(db, body) -> int:
    dup = db.execute(text("SELECT id FROM sales_orders WHERE invoice_number = :n"),
                     {"n": body.invoice_number.strip()}).first()
    if dup:
        raise HTTPException(400, "Invoice number already exists")
    line_totals = [(float(l.quantity_sold) * float(l.unit_price), l.model_dump()) for l in body.lines]
    touched: set = set()
    subtotal = sum(t for t, _ in line_totals)
    total = subtotal + subtotal * (body.gst_rate / 100.0)
    so_id = db.execute(
        text("""INSERT INTO sales_orders (invoice_number, company_name, company_location, company_contact,
                 company_gstin, sales_date, delivery_date, total_amount, status, payment_status,
                 dispatch_status, delivery_status, gst_rate, delivery_details, notes)
                VALUES (:inv,:cname,'','',NULL,:sdate,NULL,:total,1,1,4,'in_process',:grate,
                        CAST(:details AS jsonb),NULL) RETURNING id"""),
        {"inv": body.invoice_number.strip(), "cname": body.company_name.strip(),
         "sdate": body.sales_date, "total": total, "grate": body.gst_rate,
         "details": json.dumps({})},
    ).scalar()

    for tp, ld in line_totals:
        qty_needed = float(ld["quantity_sold"])
        fgid = ld.get("finished_good_id")
        if fgid:
            fg = db.execute(
                text("SELECT id, product_name, quantity_in_stock FROM finished_goods WHERE id = :id FOR UPDATE"),
                {"id": fgid}).mappings().first()
            if not fg:
                raise HTTPException(400, f"Finished good id {fgid} not found")
            if float(fg["quantity_in_stock"]) < qty_needed:
                raise HTTPException(400, f"Insufficient stock for '{fg['product_name']}': available {float(fg['quantity_in_stock'])}, required {qty_needed}")
            db.execute(text("UPDATE finished_goods SET quantity_in_stock = quantity_in_stock - :qty WHERE id = :id"),
                       {"qty": qty_needed, "id": fgid})
            touched.add(int(fgid))
        else:
            pname = ld["product_name"].strip()
            fg_rows = db.execute(
                text("SELECT id, quantity_in_stock FROM finished_goods WHERE product_name = :pname "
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
                touched.add(int(fg["id"]))
                rem -= deduct
        db.execute(
            text("""INSERT INTO sales_order_items (sales_order_id, finished_good_id, product_name,
                     product_code, quantity_sold, unit_price, total_price, notes, dispatched_qty)
                    VALUES (:sid,:fgid,:pn,:pc,:qty,:up,:tp,:notes,:qty)"""),
            {"sid": so_id, "fgid": fgid, "pn": ld["product_name"].strip(), "pc": ld.get("product_code"),
             "qty": qty_needed, "up": ld["unit_price"], "tp": tp, "notes": ld.get("notes")},
        )

    if touched:
        ids = sorted(touched)
        db.execute(text("UPDATE sales_order_items SET finished_good_id = NULL WHERE finished_good_id = ANY(:ids) "
                        "AND finished_good_id IN (SELECT id FROM finished_goods WHERE quantity_in_stock <= 0)"),
                   {"ids": ids})
        db.execute(text("DELETE FROM finished_goods WHERE id = ANY(:ids) AND quantity_in_stock <= 0"), {"ids": ids})
    return so_id


# ---------------------------------------------------------------- harness
def seed(db, batches):
    db.execute(text("TRUNCATE sales_order_items, sales_orders, finished_goods RESTART IDENTITY CASCADE"))
    for name, qty, day in batches:
        db.execute(
            text("""INSERT INTO finished_goods (product_name, product_code, product_category,
                     quantity_in_stock, work_order_number, party_name, completion_date)
                    VALUES (:n,'PC','cat',:q,'WO','Party',DATE '2024-01-01' + :d)"""),
            {"n": name, "q": qty, "d": day},
        )
    db.commit()


def snap(db):
    fg = db.execute(text("SELECT product_name, quantity_in_stock, completion_date FROM finished_goods "
                         "ORDER BY completion_date, product_name, quantity_in_stock")).all()
    it = db.execute(text("SELECT product_name, quantity_sold, unit_price, total_price, dispatched_qty, "
                         "finished_good_id IS NULL AS fg_null FROM sales_order_items "
                         "ORDER BY product_name, quantity_sold")).all()
    return ([(a, round(float(b), 6), str(c)) for a, b, c in fg],
            [(a, round(float(b), 6), round(float(c), 6), round(float(d), 6), round(float(e), 6), f) for a, b, c, d, e, f in it])


def run(label, batches, lines, expect_error=False):
    out, counts, errs = {}, {}, {}
    for variant in ("original", "patched"):
        db = SessionLocal()
        seed(db, batches)
        body = SalesOrderCreate(invoice_number=f"INV-{label}-{variant}", company_name="Acme",
                                sales_date="2024-02-01", gst_rate=18.0, lines=lines)
        Q["n"] = 0
        try:
            if variant == "original":
                original_create(db, body)
            else:
                create_so(body, db, {"role": "admin"})
            db.commit()
            errs[variant] = None
        except HTTPException as e:
            db.rollback()
            errs[variant] = f"{e.status_code}:{e.detail}"
        counts[variant] = Q["n"]
        out[variant] = snap(db)
        db.close()

    same = out["original"] == out["patched"] and errs["original"] == errs["patched"]
    note = errs["original"] or "ok"
    print(f"{label:<26} q_orig={counts['original']:<4} q_new={counts['patched']:<3} "
          f"match={'OK' if same else 'FAIL'}  {str(note)[:52]}")
    if not same:
        print("   orig err:", errs["original"], "\n   new  err:", errs["patched"])
        for a, b in zip(out["original"], out["patched"]):
            if a != b:
                print("   orig:", str(a)[:260])
                print("   new :", str(b)[:260])
        raise SystemExit("MISMATCH")


def main():
    L = lambda **k: {"product_name": "Widget", "product_code": "PC", "quantity_sold": 1.0,
                     "unit_price": 10.0, "notes": None, **k}

    # single name-based line, one batch
    run("single by name", [("Widget", 100, 0)], [L(quantity_sold=5.0)])

    # FIFO across batches
    run("fifo across batches", [("Widget", 10, 0), ("Widget", 10, 1), ("Widget", 10, 2)],
        [L(quantity_sold=25.0)])

    # two lines draining the same product sequentially
    run("sequential drain", [("Widget", 10, 0), ("Widget", 10, 1)],
        [L(quantity_sold=8.0), L(quantity_sold=9.0)])

    # exact drain to zero -> row deleted
    run("drain to zero", [("Widget", 10, 0)], [L(quantity_sold=10.0)])

    # explicit finished_good_id
    run("explicit fgid", [("Widget", 50, 0)], [L(finished_good_id=1, quantity_sold=20.0)])

    # same fgid twice
    run("same fgid twice", [("Widget", 50, 0)],
        [L(finished_good_id=1, quantity_sold=20.0), L(finished_good_id=1, quantity_sold=20.0)])

    # insufficient by name
    run("short by name", [("Widget", 3, 0)], [L(quantity_sold=10.0)], expect_error=True)

    # insufficient by fgid
    run("short by fgid", [("Widget", 3, 0)], [L(finished_good_id=1, quantity_sold=10.0)], expect_error=True)

    # unknown fgid
    run("unknown fgid", [("Widget", 5, 0)], [L(finished_good_id=4242, quantity_sold=1.0)], expect_error=True)

    # second line short -> whole order rejected
    run("second line short", [("Widget", 10, 0)],
        [L(quantity_sold=6.0), L(quantity_sold=9.0)], expect_error=True)

    # mixed products and modes
    run("mixed", [("Widget", 20, 0), ("Gadget", 20, 0), ("Widget", 5, 1)],
        [L(quantity_sold=22.0), L(product_name="Gadget", quantity_sold=5.0),
         L(finished_good_id=2, quantity_sold=3.0)])

    # many lines (round-trip scaling)
    run("20 lines", [("Widget", 1000, 0)], [L(quantity_sold=1.0) for _ in range(20)])

    print("\ncreate_so allocation equivalent on all cases")


if __name__ == "__main__":
    main()
