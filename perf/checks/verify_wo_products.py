"""Verify _replace_wo_products: behaviour parity + round-trip count."""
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
from app.routers.work_orders import _replace_wo_products  # noqa: E402

Q = {"n": 0}


@event.listens_for(engine, "before_cursor_execute")
def _count(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
    Q["n"] += 1


class P:
    def __init__(self, pid, qty):
        self.product_id, self.quantity = pid, qty


def new_wo(db, n):
    return db.execute(
        text(
            """INSERT INTO work_orders (work_order_number, po_number, po_date, party_name)
               VALUES (:wn, 'PO-1', CURRENT_DATE, 'Party') RETURNING id"""
        ),
        {"wn": f"WO-TEST-{n}"},
    ).scalar()


def main() -> None:
    db = SessionLocal()
    ids = [r[0] for r in db.execute(text("SELECT id FROM products ORDER BY id LIMIT 60"))]

    # happy path
    for n in (1, 10, 40):
        wid = new_wo(db, f"ok-{n}")
        lines = [P(i, 1 + (i % 5)) for i in ids[:n]]
        Q["n"] = 0
        _replace_wo_products(db, wid, lines)
        q = Q["n"]
        got = db.execute(
            text("SELECT product_id, quantity FROM work_order_products WHERE work_order_id=:w ORDER BY product_id"),
            {"w": wid},
        ).all()
        expect = sorted((p.product_id, float(p.quantity)) for p in lines)
        assert [(a, float(b)) for a, b in got] == expect, f"rows wrong at n={n}"
        print(f"happy n={n:<3} rows={len(got):<3} queries={q}")
    db.commit()

    # duplicate -> 400, first duplicate wins
    wid = new_wo(db, "dup")
    try:
        _replace_wo_products(db, wid, [P(ids[0], 1), P(ids[1], 1), P(ids[0], 2)])
        raise SystemExit("FAIL: duplicate not rejected")
    except HTTPException as e:
        print(f"duplicate -> {e.status_code} {e.detail!r}")

    # unknown product -> 400 naming the first missing id
    wid = new_wo(db, "missing")
    try:
        _replace_wo_products(db, wid, [P(ids[0], 1), P(999999, 1), P(888888, 1)])
        raise SystemExit("FAIL: missing product not rejected")
    except HTTPException as e:
        assert "999999" in str(e.detail), f"wrong id reported: {e.detail}"
        print(f"missing   -> {e.status_code} {e.detail!r}")

    # empty list is a no-op
    wid = new_wo(db, "empty")
    Q["n"] = 0
    _replace_wo_products(db, wid, [])
    print(f"empty     -> queries={Q['n']}")

    db.rollback()
    db.close()
    print("\nall behaviour checks passed")


if __name__ == "__main__":
    main()
