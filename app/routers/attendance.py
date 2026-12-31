from __future__ import annotations

import calendar
import re
from collections import OrderedDict
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..cache import cache_bust, cache_get, cache_set
from ..db import get_db
from ..deps import get_current_user, require_module
from ..pdf_service import PDFGenerationService

router = APIRouter(prefix="/attendance", tags=["attendance"])

# The status key printed on the attendance sheets. Mirrored by the CHECK
# constraint in migration 018 — keep the two in step.
STATUSES = ("P", "A", "S", "H", "SL", "LW")

_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")

DEFAULT_GROUP = "E-Safe Enterprises"


def _parse_month(month: Optional[str]) -> tuple[int, int]:
    """Validate a YYYY-MM string, defaulting to the current month."""
    if not month:
        today = date.today()
        return today.year, today.month
    if not _MONTH_RE.match(month):
        raise HTTPException(422, "month must be in YYYY-MM form")
    year, mon = month.split("-")
    return int(year), int(mon)


class EmployeeCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    employee_group: str = Field(default=DEFAULT_GROUP, min_length=1, max_length=120)
    notes: Optional[str] = None


class EmployeeUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    employee_group: Optional[str] = Field(default=None, min_length=1, max_length=120)
    active: Optional[bool] = None
    notes: Optional[str] = None


class MarkBody(BaseModel):
    employee_id: int
    attendance_date: date
    # None clears the mark, which is how a cell cycles back to blank.
    status: Optional[str] = None


class BulkMarkBody(BaseModel):
    marks: list[MarkBody] = Field(min_length=1, max_length=2000)


def _validate_status(status: Optional[str]) -> Optional[str]:
    if status is None:
        return None
    s = status.strip().upper()
    if s not in STATUSES:
        raise HTTPException(422, f"status must be one of {', '.join(STATUSES)}")
    return s


# ─────────────────────────────────────────────────────────────────────────────
# ROSTER
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/employees")
def list_employees(
    include_inactive: bool = Query(default=False),
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    _ = user
    where = "" if include_inactive else "WHERE active"
    rows = db.execute(text(f"""
        SELECT id, name, employee_group, sort_order, active, notes
        FROM employees
        {where}
        ORDER BY employee_group, sort_order, LOWER(name)
    """)).mappings().all()
    return [dict(r) for r in rows]


@router.get("/groups")
def list_groups(db: Session = Depends(get_db), user: dict = Depends(get_current_user)):
    """Distinct group names, so the add-employee form can offer the existing ones."""
    _ = user
    rows = db.execute(text(
        "SELECT DISTINCT employee_group FROM employees ORDER BY employee_group"
    )).scalars().all()
    return list(rows) or [DEFAULT_GROUP]


@router.post("/employees", status_code=201)
def create_employee(
    body: EmployeeCreate,
    db: Session = Depends(get_db),
    user: dict = Depends(require_module("attendance")),
):
    _ = user
    name = body.name.strip()
    group = body.employee_group.strip()
    # The unique index is case-insensitive, so report the clash as a conflict
    # rather than letting a 500 surface from the constraint.
    existing = db.execute(text("""
        SELECT id, name, employee_group, active FROM employees
        WHERE LOWER(TRIM(name)) = LOWER(:name) AND LOWER(TRIM(employee_group)) = LOWER(:grp)
    """), {"name": name, "grp": group}).mappings().first()
    if existing:
        # Report the stored spelling, not what was typed, so the caller can see
        # which roster entry it collided with.
        hint = "" if existing["active"] else " (currently inactive — reactivate that entry instead)"
        raise HTTPException(
            409,
            f"{existing['name']} is already on the {existing['employee_group']} roster{hint}",
        )

    next_order = db.execute(text("""
        SELECT COALESCE(MAX(sort_order), 0) + 1 FROM employees WHERE employee_group = :grp
    """), {"grp": group}).scalar_one()

    row = db.execute(text("""
        INSERT INTO employees (name, employee_group, sort_order, notes)
        VALUES (:name, :grp, :ord, :notes)
        RETURNING id, name, employee_group, sort_order, active, notes
    """), {"name": name, "grp": group, "ord": next_order, "notes": body.notes}).mappings().first()
    db.commit()
    cache_bust("attendance")
    return dict(row)


@router.patch("/employees/{employee_id}")
def update_employee(
    employee_id: int,
    body: EmployeeUpdate,
    db: Session = Depends(get_db),
    user: dict = Depends(require_module("attendance")),
):
    _ = user
    sets, params = [], {"id": employee_id}
    if body.name is not None:
        sets.append("name = :name")
        params["name"] = body.name.strip()
    if body.employee_group is not None:
        sets.append("employee_group = :grp")
        params["grp"] = body.employee_group.strip()
    if body.active is not None:
        sets.append("active = :active")
        params["active"] = body.active
    if body.notes is not None:
        sets.append("notes = :notes")
        params["notes"] = body.notes
    if not sets:
        raise HTTPException(422, "No fields to update")
    sets.append("updated_at = now()")

    row = db.execute(text(f"""
        UPDATE employees SET {', '.join(sets)}
        WHERE id = :id
        RETURNING id, name, employee_group, sort_order, active, notes
    """), params).mappings().first()
    if not row:
        raise HTTPException(404, "Employee not found")
    db.commit()
    cache_bust("attendance")
    return dict(row)


# ─────────────────────────────────────────────────────────────────────────────
# MONTH GRID
# ─────────────────────────────────────────────────────────────────────────────

def _build_month_grid(db: Session, year: int, mon: int, include_inactive: bool) -> dict:
    """One row per employee with that month's marks and per-status totals.

    Shared by the JSON grid and the printable PDF so the sheet on screen and
    the sheet on paper can never disagree.
    """
    days_in_month = calendar.monthrange(year, mon)[1]
    days = []
    for d in range(1, days_in_month + 1):
        dt = date(year, mon, d)
        days.append({
            "day":       d,
            "date":      dt.isoformat(),
            "weekday":   dt.strftime("%a"),
            # Sundays are the sheet's pre-filled 'S' column; the UI offers to
            # fill them, it does not assume them.
            "is_sunday": dt.weekday() == 6,
        })

    where = "" if include_inactive else "WHERE e.active"
    rows = db.execute(text(f"""
        SELECT e.id, e.name, e.employee_group, e.sort_order, e.active,
               a.attendance_date, a.status
        FROM employees e
        LEFT JOIN attendance a
               ON a.employee_id = e.id
              AND a.attendance_date >= make_date(:y, :m, 1)
              AND a.attendance_date <  (make_date(:y, :m, 1) + INTERVAL '1 month')
        {where}
        ORDER BY e.employee_group, e.sort_order, LOWER(e.name), a.attendance_date
    """), {"y": year, "m": mon}).mappings().all()

    # Group rows into employees, preserving the ordering the query established.
    employees: dict[int, dict] = {}
    for r in rows:
        emp = employees.get(r["id"])
        if emp is None:
            emp = employees[r["id"]] = {
                "id":             r["id"],
                "name":           r["name"],
                "employee_group": r["employee_group"],
                "active":         r["active"],
                "marks":          {},
                "totals":         {s: 0 for s in STATUSES},
            }
        if r["status"]:
            emp["marks"][str(r["attendance_date"].day)] = r["status"]
            emp["totals"][r["status"]] += 1

    groups: list[dict] = []
    for emp in employees.values():
        if not groups or groups[-1]["group"] != emp["employee_group"]:
            groups.append({"group": emp["employee_group"], "employees": []})
        groups[-1]["employees"].append(emp)

    return {
        "month":         f"{year}-{mon:02d}",
        "days":          days,
        "statuses":      list(STATUSES),
        "groups":        groups,
        "employee_count": len(employees),
    }


@router.get("")
def month_grid(
    month: Optional[str] = Query(default=None, description="YYYY-MM; defaults to the current month"),
    include_inactive: bool = Query(default=False),
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    """One row per employee with that month's marks and per-status totals."""
    _ = user
    year, mon = _parse_month(month)
    key = f"attendance:grid:{year}-{mon:02d}:{include_inactive}"
    cached = cache_get(key)
    if cached is not None:
        return cached

    result = _build_month_grid(db, year, mon, include_inactive)
    cache_set(key, result, ttl=120)
    return result


@router.get("/pdf")
def month_grid_pdf(
    month: Optional[str] = Query(default=None, description="YYYY-MM; defaults to the current month"),
    include_inactive: bool = Query(default=False),
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    """The same month grid as a printable landscape sheet."""
    _ = user
    year, mon = _parse_month(month)
    grid = _build_month_grid(db, year, mon, include_inactive)

    buf = PDFGenerationService().generate_attendance_pdf(grid)
    filename = f"Attendance-{year}-{mon:02d}.pdf"
    return StreamingResponse(
        buf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ─────────────────────────────────────────────────────────────────────────────
# MARKING
# ─────────────────────────────────────────────────────────────────────────────

def _apply_marks(db: Session, marks: list[MarkBody]) -> dict:
    """Apply a batch of attendance marks in two statements.

    This used to issue one DELETE or UPSERT per mark, a DB round trip each
    (~300 ms to the Supabase pooler) — marking a month for a team of 50 meant
    ~1500 round trips. The per-mark counts are unchanged, and a day marked more
    than once in the same request still resolves to its last value, which is
    also what the per-row upsert would reject if sent as one statement.
    """
    written = cleared = 0
    final: "OrderedDict[tuple, Optional[str]]" = OrderedDict()

    for m in marks:
        status = _validate_status(m.status)
        if status is None:
            cleared += 1
        else:
            written += 1
        # Last mark for a given employee/date wins, as it did when each mark
        # was applied in turn.
        final[(m.employee_id, m.attendance_date)] = status

    to_clear = [k for k, v in final.items() if v is None]
    to_write = [(k[0], k[1], v) for k, v in final.items() if v is not None]

    if to_clear:
        db.execute(
            text(
                """
                DELETE FROM attendance a
                USING unnest(CAST(:eids AS bigint[]), CAST(:dts AS date[])) AS t(eid, dt)
                WHERE a.employee_id = t.eid AND a.attendance_date = t.dt
                """
            ),
            {"eids": [e for e, _ in to_clear], "dts": [d for _, d in to_clear]},
        )

    if to_write:
        db.execute(
            text(
                """
                INSERT INTO attendance (employee_id, attendance_date, status)
                SELECT eid, dt, status
                FROM unnest(CAST(:eids AS bigint[]), CAST(:dts AS date[]),
                            CAST(:statuses AS text[])) AS t(eid, dt, status)
                ON CONFLICT (employee_id, attendance_date)
                DO UPDATE SET status = EXCLUDED.status, updated_at = now()
                """
            ),
            {
                "eids": [e for e, _, _ in to_write],
                "dts": [d for _, d, _ in to_write],
                "statuses": [s for _, _, s in to_write],
            },
        )

    db.commit()
    cache_bust("attendance")
    return {"marked": written, "cleared": cleared}


@router.put("/mark")
def mark_one(
    body: MarkBody,
    db: Session = Depends(get_db),
    user: dict = Depends(require_module("attendance")),
):
    _ = user
    return _apply_marks(db, [body])


@router.put("/mark/bulk")
def mark_bulk(
    body: BulkMarkBody,
    db: Session = Depends(get_db),
    user: dict = Depends(require_module("attendance")),
):
    """Used by 'mark the rest present', its undo, and 'fill Sundays' on the month grid."""
    _ = user
    return _apply_marks(db, body.marks)


# ─────────────────────────────────────────────────────────────────────────────
# ANALYTICS
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/analytics/{employee_id}")
def employee_analytics(
    employee_id: int,
    from_date: Optional[date] = Query(default=None),
    to_date: Optional[date] = Query(default=None),
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    """
    How many days this employee came vs didn't, over a date range.

    Defaults to year-to-date. ``working_days`` excludes Sundays and holidays
    (S/H) from the range — those were never days the employee was expected
    in, so they're kept out of the attendance percentage rather than counted
    against it.
    """
    _ = user
    today = date.today()
    to_date = to_date or today
    from_date = from_date or date(to_date.year, 1, 1)
    if from_date > to_date:
        raise HTTPException(422, "from_date must not be after to_date")

    emp = db.execute(text(
        "SELECT id, name, employee_group, active FROM employees WHERE id = :id"
    ), {"id": employee_id}).mappings().first()
    if not emp:
        raise HTTPException(404, "Employee not found")

    rows = db.execute(text("""
        SELECT status, COUNT(*) AS cnt
        FROM attendance
        WHERE employee_id = :id AND attendance_date BETWEEN :from AND :to
        GROUP BY status
    """), {"id": employee_id, "from": from_date, "to": to_date}).mappings().all()
    counts = {s: 0 for s in STATUSES}
    for r in rows:
        counts[r["status"]] = r["cnt"]

    total_days = (to_date - from_date).days + 1
    working_days = total_days - counts["S"] - counts["H"]
    marked_working = counts["P"] + counts["A"] + counts["SL"] + counts["LW"]
    unmarked_days = max(0, working_days - marked_working)
    # Any working day the employee wasn't marked Present counts as a day they
    # didn't come — absence, leave, or simply never marked.
    not_came_days = working_days - counts["P"]

    return {
        "employee": dict(emp),
        "from_date": from_date.isoformat(),
        "to_date": to_date.isoformat(),
        "total_days": total_days,
        "working_days": working_days,
        "present_days": counts["P"],
        "absent_days": counts["A"],
        "sick_leave_days": counts["SL"],
        "leave_with_pay_days": counts["LW"],
        "sunday_days": counts["S"],
        "holiday_days": counts["H"],
        "unmarked_days": unmarked_days,
        "not_came_days": not_came_days,
        "attendance_pct": round(counts["P"] / working_days * 100, 1) if working_days else 0.0,
    }
