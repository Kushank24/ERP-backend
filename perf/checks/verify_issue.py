"""Equivalence check for issue_products: rows written + rejection behaviour."""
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
from app.routers.work_orders import ProductIssueBody, issue_products  # noqa: E402

Q = {"n": 0}


@event.listens_for(engine, "before_cursor_execute")
def _c(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
    Q["n"] += 1


def reset(db):
    db.execute(text("TRUNCATE finished_goods, work_order_product_issues, work_order_products, work_orders RESTART IDENTITY CASCADE"))
    db.commit()


def build(db, n):
    wid = db.execute(
        text("""INSERT INTO work_orders (work_order_number, po_number, po_date, party_name, status)
                VALUES ('WO-ISS','PO','2024-01-01','Party','in-progress') RETURNING id""")
    ).scalar()
    ids = [r[0] for r in db.execute(text("SELECT id FROM products ORDER BY id LIMIT :n"), {"n": n})]
    for i in ids:
        db.execute(
            text("INSERT INTO work_order_products (work_order_id, product_id, quantity) VALUES (:w,:p,10)"),
            {"w": wid, "p": i},
        )
    db.commit()
    return wid, ids


def main() -> None:
    db = SessionLocal()

    for n in (1, 10, 40):
        reset(db)
        wid, ids = build(db, n)
        body = ProductIssueBody(items=[
            {"product_id": i, "product_name": f"Product {i}", "quantity": 2.0, "notes": None} for i in ids
        ])
        Q["n"] = 0
        issue_products(wid, body, db, {"role": "admin"})
        q = Q["n"]
        iss = db.execute(text("SELECT count(*) FROM work_order_product_issues WHERE work_order_id=:w"), {"w": wid}).scalar()
        fg = db.execute(text("SELECT count(*), coalesce(sum(quantity_in_stock),0) FROM finished_goods WHERE work_order_id=:w"), {"w": wid}).first()
        assert iss == n and fg[0] == n and abs(float(fg[1]) - 2.0 * n) < 1e-9, f"bad rows at n={n}: {iss},{fg}"
        print(f"issue n={n:<3} issues={iss:<3} fg={fg[0]:<3} fg_qty={float(fg[1]):<6.1f} queries={q}")

    # over-issue is rejected and writes nothing
    reset(db)
    wid, ids = build(db, 3)
    bad = ProductIssueBody(items=[
        {"product_id": ids[0], "product_name": "ok", "quantity": 2.0, "notes": None},
        {"product_id": ids[1], "product_name": "too much", "quantity": 999.0, "notes": None},
    ])
    try:
        issue_products(wid, bad, db, {"role": "admin"})
        raise SystemExit("FAIL: over-issue accepted")
    except HTTPException as e:
        db.rollback()
        left = db.execute(text("SELECT count(*) FROM work_order_product_issues WHERE work_order_id=:w"), {"w": wid}).scalar()
        assert left == 0, f"partial write left {left} rows"
        print(f"over-issue -> {e.status_code} {str(e.detail)[:60]!r}, rows written={left}")

    # product not on the work order
    reset(db)
    wid, ids = build(db, 2)
    try:
        issue_products(wid, ProductIssueBody(items=[{"product_id": 999999, "product_name": "x", "quantity": 1.0}]), db, {"role": "admin"})
        raise SystemExit("FAIL: foreign product accepted")
    except HTTPException as e:
        db.rollback()
        print(f"not-in-wo  -> {e.status_code} {str(e.detail)[:60]!r}")

    db.close()
    print("\nissue_products behaviour preserved")


if __name__ == "__main__":
    main()
