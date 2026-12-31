"""Functional checks for batched update_so line handling."""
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
from app.routers.sales_orders import SalesOrderUpdate, update_so  # noqa: E402

Q = {"n": 0}


@event.listens_for(engine, "before_cursor_execute")
def _c(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
    Q["n"] += 1


USER = {"role": "admin"}


def seed(db, so_lines):
    db.execute(text("TRUNCATE sales_order_items, sales_orders, finished_goods RESTART IDENTITY CASCADE"))
    so = db.execute(text("""INSERT INTO sales_orders (invoice_number, company_name, company_location,
                             company_contact, sales_date, total_amount, status, payment_status,
                             dispatch_status, delivery_status, gst_rate)
                            VALUES ('INV-U','Acme','','',CURRENT_DATE,0,1,1,1,'in_process',18) RETURNING id""")).scalar()
    for pname, qty, disp in so_lines:
        db.execute(text("""INSERT INTO sales_order_items (sales_order_id, finished_good_id, product_name,
                            product_code, quantity_sold, unit_price, total_price, dispatched_qty)
                           VALUES (:s,NULL,:p,'PC',:q,10,:t,:d)"""),
                   {"s": so, "p": pname, "q": qty, "t": qty * 10, "d": disp})
    db.commit()
    return so


def rows(db, so):
    return db.execute(text("SELECT product_name, quantity_sold, unit_price, total_price, notes "
                           "FROM sales_order_items WHERE sales_order_id=:s ORDER BY id"), {"s": so}).all()


def line(pn, qty, up=10.0, pc="PC", notes=None, lid=None):
    d = {"product_name": pn, "product_code": pc, "quantity_sold": qty, "unit_price": up, "notes": notes}
    if lid is not None:
        d["id"] = lid
    return d


def main():
    db = SessionLocal()

    # modify + drop + add
    so = seed(db, [("A", 5, 0), ("B", 5, 0), ("C", 5, 0)])
    ids = [r[0] for r in db.execute(text("SELECT id FROM sales_order_items ORDER BY id"))]
    Q["n"] = 0
    update_so(so, SalesOrderUpdate(
        company_name="Acme", sales_date="2024-02-01", gst_rate=18.0,
        lines=[line("A2", 7.0, 11.0, "PC", "note", lid=ids[0]),
               line("C", 5.0, 10.0, "PC", None, lid=ids[2]),
               line("NEW", 2.0, 3.0)],
    ), db, USER)
    q = Q["n"]
    got = rows(db, so)
    names = sorted(r[0] for r in got)
    assert names == ["A2", "C", "NEW"], f"unexpected: {names}"
    a2 = [r for r in got if r[0] == "A2"][0]
    assert float(a2[1]) == 7.0 and float(a2[2]) == 11.0 and float(a2[3]) == 77.0 and a2[4] == "note"
    print(f"mod/drop/add    rows={len(got)} queries={q}  names={names}")

    # many lines
    so = seed(db, [(f"P{i}", 1, 0) for i in range(20)])
    ids = [r[0] for r in db.execute(text("SELECT id FROM sales_order_items ORDER BY id"))]
    Q["n"] = 0
    update_so(so, SalesOrderUpdate(
        company_name="Acme", sales_date="2024-02-01", gst_rate=18.0,
        lines=[line(f"P{i}x", 2.0, 5.0, "PC", None, lid=ids[i]) for i in range(20)],
    ), db, USER)
    print(f"20 line update  rows={len(rows(db, so))} queries={Q['n']}")

    # below dispatched -> rejected, nothing changed
    so = seed(db, [("A", 10, 6)])
    lid = db.execute(text("SELECT id FROM sales_order_items")).scalar()
    before = rows(db, so)
    try:
        update_so(so, SalesOrderUpdate(
            company_name="Acme", sales_date="2024-02-01", gst_rate=18.0,
            lines=[line("A", 3.0, 10.0, "PC", None, lid=lid)],
        ), db, USER)
        raise SystemExit("FAIL: below-dispatched accepted")
    except HTTPException as e:
        db.rollback()
        assert rows(db, so) == before, "rejected edit changed rows"
        print(f"below dispatched -> {e.status_code} {str(e.detail)[:55]!r}, rows unchanged")

    # removing a dispatched line -> rejected
    so = seed(db, [("A", 10, 4), ("B", 5, 0)])
    try:
        update_so(so, SalesOrderUpdate(
            company_name="Acme", sales_date="2024-02-01", gst_rate=18.0,
            lines=[line("B", 5.0)],
        ), db, USER)
        raise SystemExit("FAIL: removing dispatched line accepted")
    except HTTPException as e:
        db.rollback()
        print(f"remove dispatched -> {e.status_code} {str(e.detail)[:55]!r}")

    db.close()
    print("\nupdate_so line handling behaves correctly")


if __name__ == "__main__":
    main()
