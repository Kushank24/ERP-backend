"""Verify the patched _compute_materials matches the original, and time both.

Compares the live (patched) function against a pinned copy of the pre-fix code.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
import time

assert "127.0.0.1:5543" in os.environ.get("DATABASE_URL", ""), \
    "refusing to run outside the local bench DB"

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from sqlalchemy import event, text  # noqa: E402

from app.db import SessionLocal, engine  # noqa: E402
from app.routers.work_orders import _compute_materials as patched  # noqa: E402

QUERIES = {"n": 0}


@event.listens_for(engine, "before_cursor_execute")
def _count(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
    QUERIES["n"] += 1


def original(db, products: list) -> list:
    """Pinned copy of the pre-fix implementation."""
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
    return {(m["name"], m["section_size"], m["unit"], m["quantity_per_unit"]): round(m["total_required"], 4)
            for m in mats}


def main() -> None:
    repeats = int(os.environ.get("BENCH_REPEATS", "5"))
    db = SessionLocal()
    all_ids = [r[0] for r in db.execute(text("SELECT id FROM products ORDER BY id"))]

    print(f"{'lines':>6} {'match':>6} {'orig q':>7} {'new q':>6} {'orig ms':>9} {'new ms':>8}")
    for n in (1, 5, 20, 40, 100):
        products = [{"product_id": i, "quantity": 1 + (i % 5)} for i in all_ids[:n]]

        a, b = original(db, products), patched(db, products)
        match = norm(a) == norm(b)

        timings = {}
        counts = {}
        for label, fn in (("o", original), ("p", patched)):
            QUERIES["n"] = 0
            t0 = time.perf_counter()
            for _ in range(repeats):
                fn(db, products)
            timings[label] = (time.perf_counter() - t0) / repeats * 1000
            counts[label] = QUERIES["n"] // repeats

        flag = "OK" if match else "FAIL"
        print(f"{n:>6} {flag:>6} {counts['o']:>7} {counts['p']:>6} {timings['o']:>9.1f} {timings['p']:>8.1f}")
        if not match:
            raise SystemExit(f"MISMATCH at {n} products")

    print("\nall sizes equivalent")
    db.close()


if __name__ == "__main__":
    main()
