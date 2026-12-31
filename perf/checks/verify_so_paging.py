"""Paging contract for GET /sales-orders.

Checks that `total` is independent of the window, that walking the pages covers
every row exactly once, and that ties on created_at do not duplicate or skip
rows between pages.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

assert "127.0.0.1:5543" in os.environ.get("DATABASE_URL", ""), \
    "refusing to run outside the local bench DB"

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from sqlalchemy import text  # noqa: E402

from app.db import SessionLocal  # noqa: E402
from app.routers.sales_orders import list_so  # noqa: E402

USER = {"role": "admin"}
N = 57  # deliberately not a multiple of the page size


def seed(db, tied: int = 0) -> None:
    """`tied` rows share one created_at, to exercise the ORDER BY tiebreak."""
    db.execute(text("TRUNCATE sales_order_items, sales_orders RESTART IDENTITY CASCADE"))
    for i in range(N):
        # Newest first by created_at, except the tied block which shares a value.
        created = "2024-01-01 00:00:00+00" if i < tied else f"2024-03-{(i % 28) + 1:02d} 12:00:00+00"
        db.execute(
            text("""INSERT INTO sales_orders (invoice_number, company_name, company_location,
                     company_contact, sales_date, total_amount, status, payment_status,
                     dispatch_status, delivery_status, gst_rate, created_at)
                    VALUES (:inv,'Acme','','','2024-03-01',100,1,1,1,'in_process',18,
                            CAST(:created AS timestamptz))"""),
            {"inv": f"INV-{i:04d}", "created": created},
        )
    db.commit()


def main() -> None:
    db = SessionLocal()

    # ── unbounded: every row, and total agrees ──────────────────────────────
    seed(db)
    res = list_so(None, None, None, 0, db, USER)
    assert isinstance(res, dict) and set(res) == {"data", "total"}, f"bad envelope: {list(res)}"
    assert res["total"] == N, f"total {res['total']} != {N}"
    assert len(res["data"]) == N, f"unbounded returned {len(res['data'])} rows"
    print(f"unbounded            rows={len(res['data']):<3} total={res['total']}")

    # ── paging covers every row exactly once ────────────────────────────────
    for page_size in (10, 25, 50, N):
        seen: list = []
        offset = 0
        while True:
            r = list_so(None, None, page_size, offset, db, USER)
            assert r["total"] == N, f"total changed with window: {r['total']}"
            if not r["data"]:
                break
            seen.extend(row["id"] for row in r["data"])
            offset += page_size
            if offset > N + page_size:
                raise SystemExit("paging did not terminate")
        assert len(seen) == N, f"page_size={page_size}: walked {len(seen)} rows, expected {N}"
        assert len(set(seen)) == N, f"page_size={page_size}: {N - len(set(seen))} duplicate rows across pages"
        print(f"page size {page_size:<4}        walked={len(seen):<3} distinct={len(set(seen))}  no gaps/dupes")

    # ── ties on created_at must still page cleanly ──────────────────────────
    seed(db, tied=40)  # 40 of 57 rows share one created_at
    seen = []
    offset = 0
    while True:
        r = list_so(None, None, 10, offset, db, USER)
        if not r["data"]:
            break
        seen.extend(row["id"] for row in r["data"])
        offset += 10
    dupes = len(seen) - len(set(seen))
    assert dupes == 0, f"{dupes} rows appeared on more than one page despite the id tiebreak"
    assert len(seen) == N, f"walked {len(seen)} of {N} rows with tied timestamps"
    print(f"40 tied timestamps   walked={len(seen):<3} distinct={len(set(seen))}  no gaps/dupes")

    # ── offset with no limit ────────────────────────────────────────────────
    seed(db)
    r = list_so(None, None, None, 50, db, USER)
    assert len(r["data"]) == N - 50, f"offset-only returned {len(r['data'])}, expected {N - 50}"
    assert r["total"] == N
    print(f"offset-only (50)     rows={len(r['data']):<3} total={r['total']}")

    # ── total reflects the date filter, not the page ─────────────────────────
    r = list_so("2024-03-01", "2024-03-10", 5, 0, db, USER)
    filtered_total = r["total"]
    allrows = list_so("2024-03-01", "2024-03-10", None, 0, db, USER)
    assert filtered_total == len(allrows["data"]) == allrows["total"], \
        f"filtered total {filtered_total} != {len(allrows['data'])}"
    assert len(r["data"]) == min(5, filtered_total)
    print(f"date filter + page   page_rows={len(r['data']):<3} total={filtered_total} (matches unbounded)")

    db.close()
    print("\nsales-order paging contract holds")


if __name__ == "__main__":
    main()
