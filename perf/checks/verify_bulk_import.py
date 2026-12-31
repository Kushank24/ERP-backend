"""Smoke test for the batched products bulk CSV import."""
from __future__ import annotations

import asyncio
import io
import os
import sys
from pathlib import Path

assert "127.0.0.1:5543" in os.environ.get("DATABASE_URL", ""), \
    "refusing to run outside the local bench DB"
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from fastapi import UploadFile  # noqa: E402
from sqlalchemy import event, text  # noqa: E402

from app.db import SessionLocal, engine  # noqa: E402
from app.routers.products import bulk_upload_products  # noqa: E402

Q = {"n": 0}


@event.listens_for(engine, "before_cursor_execute")
def _c(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
    Q["n"] += 1


def csv_for(n_products, n_lines):
    out = ["name,product_code,category,default_unit_price,material_name,section_size,units,quantity"]
    for p in range(n_products):
        for l in range(n_lines):
            out.append(f"Prod{p},PC{p},cat,100,Mat{l},{l % 3},kg,{1 + l}")
    return "\n".join(out).encode()


def upload(data, name="products.csv"):
    return UploadFile(filename=name, file=io.BytesIO(data))


def main():
    db = SessionLocal()
    db.execute(text("TRUNCATE product_specifications, product_bill_of_quantity_relations, "
                    "bill_of_quantities, products RESTART IDENTITY CASCADE"))
    db.commit()

    n_products, n_lines = 20, 10
    Q["n"] = 0
    res = asyncio.run(bulk_upload_products(upload(csv_for(n_products, n_lines)), db, {"role": "admin"}))
    q = Q["n"]
    print(f"import {n_products}x{n_lines}: created={res['created']} skipped={res['skipped']} "
          f"errors={len(res['errors'])} queries={q}")
    assert res["created"] == n_products, res
    prods = db.execute(text("SELECT count(*) FROM products")).scalar()
    rels = db.execute(text("SELECT count(*) FROM product_bill_of_quantity_relations")).scalar()
    boqs = db.execute(text("SELECT count(*) FROM bill_of_quantities")).scalar()
    assert prods == n_products and rels == n_products * n_lines and boqs == n_products * n_lines, \
        f"rows wrong: products={prods} rels={rels} boqs={boqs}"
    print(f"  rows: products={prods} boq={boqs} relations={rels}")

    # re-import the same file -> everything skipped, nothing duplicated
    Q["n"] = 0
    res2 = asyncio.run(bulk_upload_products(upload(csv_for(n_products, n_lines)), db, {"role": "admin"}))
    print(f"re-import: created={res2['created']} skipped={res2['skipped']} queries={Q['n']}")
    assert res2["created"] == 0 and res2["skipped"] == n_products, res2
    assert db.execute(text("SELECT count(*) FROM products")).scalar() == n_products
    assert db.execute(text("SELECT count(*) FROM bill_of_quantities")).scalar() == n_products * n_lines

    # per-product BOQ linkage is correct (no cross-linking)
    bad = db.execute(text("""
        SELECT r.product_id, count(*) FROM product_bill_of_quantity_relations r
        GROUP BY r.product_id HAVING count(*) <> :n
    """), {"n": n_lines}).all()
    assert not bad, f"products with wrong BOQ count: {bad}"
    print(f"  every product linked to exactly {n_lines} BOQ lines")

    db.close()
    print("\nbulk import behaves correctly")


if __name__ == "__main__":
    main()
