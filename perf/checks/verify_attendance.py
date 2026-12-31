"""Equivalence for batched attendance marking."""
from __future__ import annotations

import os
import sys
from pathlib import Path
from datetime import date, timedelta

assert "127.0.0.1:5543" in os.environ.get("DATABASE_URL", ""), \
    "refusing to run outside the local bench DB"
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from sqlalchemy import event, text  # noqa: E402

from app.db import SessionLocal, engine  # noqa: E402
from app.routers.attendance import MarkBody, _apply_marks, _validate_status  # noqa: E402

Q = {"n": 0}


@event.listens_for(engine, "before_cursor_execute")
def _c(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
    Q["n"] += 1


def original_apply(db, marks):
    written = cleared = 0
    for m in marks:
        status = _validate_status(m.status)
        if status is None:
            db.execute(text("DELETE FROM attendance WHERE employee_id = :eid AND attendance_date = :dt"),
                       {"eid": m.employee_id, "dt": m.attendance_date})
            cleared += 1
            continue
        db.execute(text("""INSERT INTO attendance (employee_id, attendance_date, status)
                           VALUES (:eid, :dt, :status)
                           ON CONFLICT (employee_id, attendance_date)
                           DO UPDATE SET status = EXCLUDED.status, updated_at = now()"""),
                   {"eid": m.employee_id, "dt": m.attendance_date, "status": status})
        written += 1
    db.commit()
    return {"marked": written, "cleared": cleared}


def seed(db, preset):
    db.execute(text("TRUNCATE attendance, employees RESTART IDENTITY CASCADE"))
    db.execute(text("""INSERT INTO employees (name, employee_group, sort_order, active)
                       SELECT 'Emp ' || g, 'staff', g, true FROM generate_series(1, 20) g"""))
    for eid, d, s in preset:
        db.execute(text("INSERT INTO attendance (employee_id, attendance_date, status) VALUES (:e,:d,:s)"),
                   {"e": eid, "d": d, "s": s})
    db.commit()


def snap(db):
    return db.execute(text("SELECT employee_id, attendance_date, status FROM attendance "
                           "ORDER BY employee_id, attendance_date")).all()


D0 = date(2024, 3, 1)


def run(label, preset, marks):
    out, counts, res = {}, {}, {}
    for variant in ("original", "patched"):
        db = SessionLocal()
        seed(db, preset)
        body = [MarkBody(employee_id=e, attendance_date=d, status=s) for e, d, s in marks]
        Q["n"] = 0
        res[variant] = original_apply(db, body) if variant == "original" else _apply_marks(db, body)
        counts[variant] = Q["n"]
        out[variant] = snap(db)
        db.close()

    same = out["original"] == out["patched"] and res["original"] == res["patched"]
    print(f"{label:<28} q_orig={counts['original']:<5} q_new={counts['patched']:<3} "
          f"match={'OK' if same else 'FAIL'}  {res['original']}")
    if not same:
        print("   orig:", res["original"], out["original"])
        print("   new :", res["patched"], out["patched"])
        raise SystemExit("MISMATCH")


def main():
    run("single present", [], [(1, D0, "P")])
    run("overwrite existing", [(1, D0, "A")], [(1, D0, "P")])
    run("clear existing", [(1, D0, "P")], [(1, D0, None)])
    run("clear missing", [], [(1, D0, None)])
    run("same cell twice, last wins", [], [(1, D0, "P"), (1, D0, "A")])
    run("write then clear", [], [(1, D0, "P"), (1, D0, None)])
    run("clear then write", [(1, D0, "A")], [(1, D0, None), (1, D0, "P")])
    run("mixed clear and write", [(2, D0, "P")],
        [(1, D0, "P"), (2, D0, None), (3, D0, "A")])
    run("month for 10 employees", [],
        [(e, D0 + timedelta(days=d), "P") for e in range(1, 11) for d in range(28)])
    print("\nattendance marking equivalent on all cases")


if __name__ == "__main__":
    main()
