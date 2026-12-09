-- Attendance module: employee roster + one mark per employee per day.
--
-- Mirrors the monthly attendance sheets kept in Excel (E-Safe Enterprises own
-- staff, and one sheet per labour contractor), including their status key:
--
--   P   Present          A   Absent
--   S   Sunday           H   Holiday
--   SL  Sick leave       LW  Leave with pay
--
-- `employee_group` is the sheet a person belongs to — 'E-Safe Enterprises' for
-- own staff, the contractor's name for contract labour. Kept as text rather
-- than its own table: the sheets are per-contractor and a contractor is not an
-- entity the ERP otherwise knows about.

CREATE TABLE IF NOT EXISTS employees (
    id             BIGSERIAL PRIMARY KEY,
    name           TEXT    NOT NULL,
    employee_group TEXT    NOT NULL DEFAULT 'E-Safe Enterprises',
    sort_order     INT     NOT NULL DEFAULT 0,
    active         BOOLEAN NOT NULL DEFAULT TRUE,
    notes          TEXT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Case-insensitive uniqueness within a group. `products.category` was free text
-- and accumulated 'Discharge Rod' / 'Discharge ROD' style splits that had to be
-- merged by hand; a roster typed in daily would go the same way without this.
CREATE UNIQUE INDEX IF NOT EXISTS idx_employees_name_group_ci
    ON employees (LOWER(TRIM(name)), LOWER(TRIM(employee_group)));

CREATE INDEX IF NOT EXISTS idx_employees_group ON employees (employee_group, sort_order);

CREATE TABLE IF NOT EXISTS attendance (
    id              BIGSERIAL PRIMARY KEY,
    employee_id     BIGINT NOT NULL REFERENCES employees (id) ON DELETE CASCADE,
    attendance_date DATE   NOT NULL,
    status          TEXT   NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT attendance_status_chk CHECK (status IN ('P', 'A', 'S', 'H', 'SL', 'LW')),
    -- One mark per person per day; the marking endpoint upserts on this.
    CONSTRAINT attendance_employee_date_uniq UNIQUE (employee_id, attendance_date)
);

-- The month grid reads a whole month at a time, so the date leads the index.
CREATE INDEX IF NOT EXISTS idx_attendance_date ON attendance (attendance_date, employee_id);
