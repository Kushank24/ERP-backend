"""Functional checks for batched create_po / update_po line handling."""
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
from app.routers.purchase_orders import (  # noqa: E402
    PurchaseOrderCreate, PurchaseOrderUpdate, create_po, update_po,
)

Q = {"n": 0}


@event.listens_for(engine, "before_cursor_execute")
def _c(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
    Q["n"] += 1


USER = {"role": "admin"}


def line(mn, lwn, cost=5.0, unit="kg", comment=None, lid=None):
    d = {"material_name": mn, "length_weight_nos": lwn, "per_unit_cost": cost,
         "unit": unit, "comment": comment}
    if lid is not None:
        d["id"] = lid
    return d


def rows(db, po_id):
    return db.execute(
        text("SELECT material_name, length_weight_nos, per_unit_cost, unit, comment "
             "FROM purchase_order_lines WHERE purchase_order_id=:p ORDER BY id"),
        {"p": po_id},
    ).all()


def reset(db):
    db.execute(text("TRUNCATE purchase_order_lines, purchase_orders, suppliers, materials RESTART IDENTITY CASCADE"))
    db.commit()


def main():
    db = SessionLocal()

    # create with many lines
    reset(db)
    n = 25
    Q["n"] = 0
    po = create_po(PurchaseOrderCreate(
        purchase_number="PO-A", supplier_name="Acme",
        lines=[line(f"Mat{i}", 10 + i, 2 + i) for i in range(n)],
    ), db, USER)
    qc = Q["n"]
    got = rows(db, po["id"])
    assert len(got) == n, f"expected {n} lines, got {len(got)}"
    assert got[0][0] == "Mat0" and float(got[0][1]) == 10.0
    assert got[-1][0] == f"Mat{n-1}"
    print(f"create {n} lines       rows={len(got):<3} queries={qc}")

    # update: modify line 1, drop line 2, add a new one
    ids = [r[0] for r in db.execute(
        text("SELECT id FROM purchase_order_lines WHERE purchase_order_id=:p ORDER BY id"), {"p": po["id"]})]
    Q["n"] = 0
    update_po(po["id"], PurchaseOrderUpdate(
        supplier_name="Acme",
        lines=[line("Mat0-renamed", 99.0, 7.0, "kg", "note", lid=ids[0]),
               line("Mat2", 12.0, 4.0, "kg", None, lid=ids[2]),
               line("BrandNew", 3.0, 1.0)],
    ), db, USER)
    qu = Q["n"]
    got = rows(db, po["id"])
    names = sorted(r[0] for r in got)
    assert names == ["BrandNew", "Mat0-renamed", "Mat2"], f"unexpected lines: {names}"
    renamed = [r for r in got if r[0] == "Mat0-renamed"][0]
    assert float(renamed[1]) == 99.0 and float(renamed[2]) == 7.0 and renamed[4] == "note"
    print(f"update mod/drop/add   rows={len(got):<3} queries={qu}  names={names}")

    # validation: cannot reduce below delivered
    db.execute(text("UPDATE purchase_order_lines SET delivered_qty = 50 WHERE material_name='Mat0-renamed'"))
    db.commit()
    lid = db.execute(text("SELECT id FROM purchase_order_lines WHERE material_name='Mat0-renamed'")).scalar()
    before = rows(db, po["id"])
    try:
        update_po(po["id"], PurchaseOrderUpdate(
            supplier_name="Acme",
            lines=[line("Mat0-renamed", 10.0, 7.0, "kg", "note", lid=lid)],
        ), db, USER)
        raise SystemExit("FAIL: reduction below delivered accepted")
    except HTTPException as e:
        db.rollback()
        assert rows(db, po["id"]) == before, "rejected edit still changed lines"
        print(f"below-delivered       -> {e.status_code} {str(e.detail)[:58]!r}, lines unchanged")

    # removing a received line is refused
    try:
        update_po(po["id"], PurchaseOrderUpdate(
            supplier_name="Acme", lines=[line("BrandNew", 3.0, 1.0)],
        ), db, USER)
        raise SystemExit("FAIL: removing a received line accepted")
    except HTTPException as e:
        db.rollback()
        print(f"remove received line  -> {e.status_code} {str(e.detail)[:58]!r}")

    db.close()
    print("\nPO line handling behaves correctly")


if __name__ == "__main__":
    main()
