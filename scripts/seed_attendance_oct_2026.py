"""Seed the attendance roster and October 2026 marks from the Excel sheets.

Source: Monthly-Attendance-Sheet-OCT.pdf (E-Safe Enterprises own staff) and
Ramuram-Contractor-OCT.pdf (contract labour), both for Oct-26.

Each row below is transcribed from the sheet, with that row's printed totals
kept alongside it as a checksum: the script asserts the marks it is about to
write reproduce the totals the sheet printed, so a transcription slip fails
here rather than quietly entering the database.

Idempotent — employees upsert on (name, group) and marks upsert on
(employee_id, date), so re-running corrects rather than duplicates.

Run:  PYTHONPATH=. .venv/bin/python scripts/seed_attendance_oct_2026.py [--dry-run]
"""

from __future__ import annotations

import sys
from collections import Counter

from dotenv import load_dotenv

load_dotenv()

from sqlalchemy import text  # noqa: E402

from app.db import SessionLocal  # noqa: E402

MONTH = "2026-10"
DAYS_IN_MONTH = 31

# name -> (marks for days 1..31, printed totals as (P, A, S, H, LW, SL))
ESAFE_STAFF: list[tuple[str, str, tuple[int, int, int, int, int, int]]] = [
    ("Hema Ram Gehlot",        "PAPSPPPPPPSPPPPPPSPPPPPPSPPPAAP", (24,  3, 4, 0, 0, 0)),
    ("Rahul Purohit",          "PPPSPPPPPPSPPPPPPSPPPPPPSPPPPPP", (27,  0, 4, 0, 0, 0)),
    ("Kanwaraj Singh",         "PPPSPPPPPPSPPPPPPSPPPPPPSPPPAAA", (24,  3, 4, 0, 0, 0)),
    ("Mihir Ranjan Samal",     "PPPSPPPPPPSPPPPPPSPPPPPPSPPPPPP", (27,  0, 4, 0, 0, 0)),
    ("Sharwan Singh",          "PPPSPPPPPPSPPPPPPSPPPPPPSPPPPPP", (27,  0, 4, 0, 0, 0)),
    ("Gourav Kansara",         "PPPSPPPPPPSPPPPPPSPPPPPPSPPPPPP", (27,  0, 4, 0, 0, 0)),
    ("Rajendra Singh Sisodia", "PPPSPPPPAPSPPPPPPSAPPPPPSPPPPPP", (25,  2, 4, 0, 0, 0)),
    ("Deva Ram",               "AAASPPPPPPSPPPPPPSPPPPPASPPPPPP", (23,  4, 4, 0, 0, 0)),
    ("Kheta Ram",              "PPPSPPPPPPSPPPPPPSPPAAPPSPPPPPP", (25,  2, 4, 0, 0, 0)),
    ("Kailash",                "PPPSPPAAAASAAAAAASPPPPPPSPPPPAA", (15, 12, 4, 0, 0, 0)),
]

RAMURAM_CONTRACTOR: list[tuple[str, str, tuple[int, int, int, int, int, int]]] = [
    ("Sharwan Ram",        "PPPSPPPPPPSPPPPPASPPPPPASPPPPPP", (25,  2, 4, 0, 0, 0)),
    ("Mahendra",           "PPPSPPPPPPSPPPPPASPPPPPPSPPPPAA", (24,  3, 4, 0, 0, 0)),
    # Day 20 is marked S on the sheet although 20 Oct 2026 is a Tuesday — the
    # sheet's own total column counts 5 Sundays for this row, so the mark is
    # transcribed as printed rather than silently corrected.
    ("Gopal",              "PPASPPPPPPSPAPPPPSASPPPPSPPPPPP", (23,  3, 5, 0, 0, 0)),
    ("Ramesh",             "PPPSPAAAAASAAAAAASAAAAAASAAAAAA", ( 4, 23, 4, 0, 0, 0)),
    ("Mada Ram",           "PPPSPPPPPPSPPPPPPSPPPPPASPPPPPP", (26,  1, 4, 0, 0, 0)),
    ("Vijay",              "AAASAAAAAASPAPPPASPAPPPPSPPAPPP", (14, 13, 4, 0, 0, 0)),
    ("Pukhraj",            "AAASAAAAAASAAAAAASAAAAAASAAAAAA", ( 0, 27, 4, 0, 0, 0)),
    ("Sajiwan",            "AAASAAAAAASPPPPPPSPPAPPPSPPPPAP", (16, 11, 4, 0, 0, 0)),
    ("Ashok Gadiya Lohar", "PPASPPPPPASPPPPPASPPPPPASAPPPPP", (22,  5, 4, 0, 0, 0)),
    ("Dharma Ram",         "PPPSPPPPPPSPPPPPPSPPPPPPSPPPPPP", (27,  0, 4, 0, 0, 0)),
    ("Rajesh Kumar",       "PPPSPPPPPPSPPPPPPSPPPPPPSPPPPPP", (27,  0, 4, 0, 0, 0)),
    ("Suresh Loohar",      "PPPSPPPPPPSPPPPPPSPPPPPPSPPPPPP", (27,  0, 4, 0, 0, 0)),
    ("Rajendra",           "APPSAPPPPPSPAAAPASAPPPAASPPPPPA", (17, 10, 4, 0, 0, 0)),
    ("Puna Ram",           "AAASPPPPPPSPPPPPPSPPPPPPSPPAAAA", (20,  7, 4, 0, 0, 0)),
    ("Shakil Akhtar",      "AAASAAAAAASAAAAAASAAAAAASAAAAAA", ( 0, 27, 4, 0, 0, 0)),
]

GROUPS = [
    ("E-Safe Enterprises", ESAFE_STAFF),
    ("Ramuram Contractor", RAMURAM_CONTRACTOR),
]


def check(group: str, name: str, marks: str, totals: tuple[int, ...]) -> None:
    """Fail loudly if a transcribed row does not reproduce its printed totals."""
    if len(marks) != DAYS_IN_MONTH:
        raise SystemExit(f"{group} / {name}: {len(marks)} marks, expected {DAYS_IN_MONTH}")
    counts = Counter(marks)
    got = (counts["P"], counts["A"], counts["S"], counts["H"], counts["LW"], counts["SL"])
    if got != totals:
        raise SystemExit(
            f"{group} / {name}: marks give P/A/S/H/LW/SL={got} "
            f"but the sheet prints {totals}"
        )


def main() -> None:
    dry_run = "--dry-run" in sys.argv

    for group, roster in GROUPS:
        for name, marks, totals in roster:
            check(group, name, marks, totals)
    print(f"✓ all {sum(len(r) for _, r in GROUPS)} rows reproduce their printed totals")

    if dry_run:
        print("--dry-run: nothing written")
        return

    db = SessionLocal()
    try:
        employees = marks_written = 0
        for group, roster in GROUPS:
            for order, (name, marks, _totals) in enumerate(roster, start=1):
                emp_id = db.execute(text("""
                    INSERT INTO employees (name, employee_group, sort_order)
                    VALUES (:name, :grp, :ord)
                    ON CONFLICT (LOWER(TRIM(name)), LOWER(TRIM(employee_group)))
                    DO UPDATE SET sort_order = EXCLUDED.sort_order, updated_at = now()
                    RETURNING id
                """), {"name": name, "grp": group, "ord": order}).scalar_one()
                employees += 1

                for day, status in enumerate(marks, start=1):
                    db.execute(text("""
                        INSERT INTO attendance (employee_id, attendance_date, status)
                        VALUES (:eid, make_date(2026, 10, :day), :status)
                        ON CONFLICT (employee_id, attendance_date)
                        DO UPDATE SET status = EXCLUDED.status, updated_at = now()
                    """), {"eid": emp_id, "day": day, "status": status})
                    marks_written += 1
        db.commit()
        print(f"✓ {employees} employees, {marks_written} marks written for {MONTH}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
