"""Functional checks for batched products BOQ / specifications writes."""
from __future__ import annotations

import os
import sys
from pathlib import Path

assert "127.0.0.1:5543" in os.environ.get("DATABASE_URL", ""), \
    "refusing to run outside the local bench DB"
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import event, text  # noqa: E402

from app.boq_math import total_quantity_consumed  # noqa: E402
from app.db import SessionLocal, engine  # noqa: E402
from app.routers.products import (  # noqa: E402
    ProductCreate, ProductSpecsUpdate, create_product, set_product_specifications,
)

Q = {"n": 0}


@event.listens_for(engine, "before_cursor_execute")
def _c(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
    Q["n"] += 1


USER = {"role": "admin"}


def reset(db):
    db.execute(text("TRUNCATE product_specifications, product_bill_of_quantity_relations, "
                    "bill_of_quantities, products RESTART IDENTITY CASCADE"))
    db.commit()


def boq_of(db, pid):
    return db.execute(
        text("""SELECT b.name, b.section_size, b.units, b.quantity, b.total_quantity_consumed
                FROM bill_of_quantities b
                JOIN product_bill_of_quantity_relations r ON r.bill_of_quantity_id = b.id
                WHERE r.product_id = :p ORDER BY b.name, b.section_size"""),
        {"p": pid},
    ).all()


def main():
    db = SessionLocal()

    # create a product with a 12-line BOQ
    reset(db)
    lines = [{"name": f"Mat{i}", "section_size": float(i % 4), "units": "kg",
              "quantity": float(1 + i)} for i in range(12)]
    Q["n"] = 0
    prod = create_product(ProductCreate(name="Scaffold", product_code="SC-1", category="cat",
                                       default_unit_price=100.0, boq_lines=lines), db, USER)
    q = Q["n"]
    got = boq_of(db, prod["id"])
    assert len(got) == 12, f"expected 12 BOQ rows, got {len(got)}"
    # total_quantity_consumed must match the shared BOQ rule for every line
    for name, ss, units, qty, tq in got:
        expected = total_quantity_consumed(float(ss), float(qty))
        assert abs(float(tq) - float(expected)) < 1e-9, f"{name}: tq {tq} != {expected}"
    print(f"create 12-line BOQ   rows={len(got)} queries={q}  tq rule OK")

    # duplicate BOQ line is rejected
    reset(db)
    dup = [{"name": "M", "section_size": 2.0, "units": "kg", "quantity": 1.0},
           {"name": "M", "section_size": 2.0, "units": "kg", "quantity": 3.0}]
    try:
        create_product(ProductCreate(name="Dup", product_code="D", category="c",
                                     default_unit_price=1.0, boq_lines=dup), db, USER)
        raise SystemExit("FAIL: duplicate BOQ accepted")
    except HTTPException as e:
        db.rollback()
        left = db.execute(text("SELECT count(*) FROM products")).scalar()
        print(f"duplicate BOQ line   -> {e.status_code} {str(e.detail)[:48]!r}, products={left}")

    # specifications ordering
    reset(db)
    prod = create_product(ProductCreate(name="SpecProd", product_code="SP", category="c",
                                        default_unit_price=1.0,
                                        boq_lines=[{"name": "M", "section_size": 0.0,
                                                    "units": "kg", "quantity": 1.0}]), db, USER)
    # Look the ids up instead of hardcoding them: specifications.name is UNIQUE
    # in production, so the seeded ids are not guaranteed to start at 1.
    spec = [r[0] for r in db.execute(text("SELECT id FROM specifications ORDER BY id LIMIT 10"))]
    assert len(spec) >= 9, f"seed did not create enough specifications (got {len(spec)})"
    sent = [spec[4], spec[1], spec[8], spec[1], spec[6]]  # spec[1] deliberately repeated
    want = [spec[4], spec[1], spec[8], spec[6]]

    Q["n"] = 0
    set_product_specifications(prod["id"], ProductSpecsUpdate(specification_ids=sent), db, USER)
    qs = Q["n"]
    rows = db.execute(
        text("SELECT specification_id, display_order FROM product_specifications "
             "WHERE product_id=:p ORDER BY display_order"),
        {"p": prod["id"]},
    ).all()
    assert [r[0] for r in rows] == want, f"order/dedupe wrong: {rows} (wanted {want})"
    assert [r[1] for r in rows] == [0, 1, 2, 3], f"display_order wrong: {rows}"
    print(f"specs order+dedupe   {[r[0] for r in rows]} orders={[r[1] for r in rows]} queries={qs}")

    # replacing specs clears the old set
    set_product_specifications(prod["id"], ProductSpecsUpdate(specification_ids=[spec[0]]), db, USER)
    rows = db.execute(text("SELECT specification_id FROM product_specifications WHERE product_id=:p"),
                      {"p": prod["id"]}).all()
    assert [r[0] for r in rows] == [spec[0]], f"replace failed: {rows}"
    print(f"specs replace        {[r[0] for r in rows]}")

    # empty spec list clears everything
    set_product_specifications(prod["id"], ProductSpecsUpdate(specification_ids=[]), db, USER)
    n = db.execute(text("SELECT count(*) FROM product_specifications WHERE product_id=:p"),
                   {"p": prod["id"]}).scalar()
    assert n == 0
    print(f"specs cleared        rows={n}")

    db.close()
    print("\nproducts BOQ/spec writes behave correctly")


if __name__ == "__main__":
    main()
