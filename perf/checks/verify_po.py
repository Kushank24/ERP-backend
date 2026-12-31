"""Equivalence for the purchase-order receipt path (patch_po_status -> status 4)."""
from __future__ import annotations

import os
import sys
from pathlib import Path

assert "127.0.0.1:5543" in os.environ.get("DATABASE_URL", ""), \
    "refusing to run outside the local bench DB"
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from sqlalchemy import event, text  # noqa: E402

from app.db import SessionLocal, engine  # noqa: E402
from app.routers.purchase_orders import PoStatusBody, _receipt_qty, patch_po_status  # noqa: E402

Q = {"n": 0}


@event.listens_for(engine, "before_cursor_execute")
def _c(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
    Q["n"] += 1


def original_receive(db, po_id: int) -> list:
    unit_warnings: list = []
    po_lines = db.execute(
        text("SELECT id, material_name, length_weight_nos, delivered_qty, unit, per_unit_cost "
             "FROM purchase_order_lines WHERE purchase_order_id = :id"),
        {"id": po_id},
    ).mappings().all()
    for line in po_lines:
        mat_name = line["material_name"].strip()
        total_qty = float(line["length_weight_nos"])
        pending_qty = total_qty - float(line["delivered_qty"] or 0)
        if pending_qty > 0:
            po_unit = (line["unit"] or "").strip()
            existing_mat = db.execute(
                text("SELECT id, unit FROM materials WHERE LOWER(TRIM(name)) = LOWER(TRIM(:name)) LIMIT 1"),
                {"name": mat_name},
            ).mappings().first()
            if existing_mat:
                inv_unit = (existing_mat["unit"] or "").strip()
                add_qty = _receipt_qty(pending_qty, po_unit, inv_unit, mat_name, unit_warnings)
                db.execute(
                    text("UPDATE materials SET length_weight_nos = length_weight_nos + :qty, "
                         "per_unit_cost = :cost, updated_at = now() WHERE id = :mid"),
                    {"qty": add_qty, "cost": float(line["per_unit_cost"]), "mid": existing_mat["id"]},
                )
            else:
                db.execute(
                    text("INSERT INTO materials (name, length_weight_nos, unit, per_unit_cost) "
                         "VALUES (:name, :qty, :unit, :cost)"),
                    {"name": mat_name, "qty": pending_qty, "unit": po_unit or "",
                     "cost": float(line["per_unit_cost"])},
                )
            db.execute(
                text("UPDATE purchase_order_lines SET delivered_qty = :qty WHERE id = :line_id"),
                {"qty": total_qty, "line_id": line["id"]},
            )
    db.execute(text("UPDATE purchase_orders SET status = 4, updated_at = now() WHERE id = :id"), {"id": po_id})
    return unit_warnings


def seed(db, materials, lines):
    db.execute(text("TRUNCATE purchase_order_lines, purchase_orders, materials RESTART IDENTITY CASCADE"))
    for name, qty, unit, cost in materials:
        db.execute(
            text("INSERT INTO materials (name, length_weight_nos, unit, per_unit_cost) VALUES (:n,:q,:u,:c)"),
            {"n": name, "q": qty, "u": unit, "c": cost},
        )
    po = db.execute(
        text("""INSERT INTO purchase_orders (purchase_number, purchase_date, total_amount, status, gst_rate)
                VALUES ('PO-1', CURRENT_DATE, 0, 1, 18) RETURNING id""")
    ).scalar()
    for name, qty, unit, cost, delivered in lines:
        db.execute(
            text("""INSERT INTO purchase_order_lines (purchase_order_id, material_name, length_weight_nos,
                     per_unit_cost, unit, delivered_qty) VALUES (:p,:n,:q,:c,:u,:d)"""),
            {"p": po, "n": name, "q": qty, "c": cost, "u": unit, "d": delivered},
        )
    db.commit()
    return po


def snap(db):
    mats = db.execute(text("SELECT name, length_weight_nos, unit, per_unit_cost FROM materials ORDER BY name, id")).all()
    pl = db.execute(text("SELECT material_name, delivered_qty FROM purchase_order_lines ORDER BY id")).all()
    st = db.execute(text("SELECT status FROM purchase_orders ORDER BY id")).all()
    return ([(a, round(float(b), 6), c, round(float(d), 6)) for a, b, c, d in mats],
            [(a, round(float(b), 6)) for a, b in pl], [s[0] for s in st])


def run(label, materials, lines):
    out, counts, warns = {}, {}, {}
    for variant in ("original", "patched"):
        db = SessionLocal()
        po = seed(db, materials, lines)
        Q["n"] = 0
        if variant == "original":
            warns[variant] = original_receive(db, po)
        else:
            res = patch_po_status(po, PoStatusBody(status=4), db, {"role": "admin"})
            warns[variant] = res.get("unit_warnings", [])
        counts[variant] = Q["n"]
        db.commit()
        out[variant] = snap(db)
        db.close()

    same = out["original"] == out["patched"]
    same_w = [ (w.get("material"), w.get("po_unit"), w.get("inventory_unit")) for w in warns["original"] ] == \
             [ (w.get("material"), w.get("po_unit"), w.get("inventory_unit")) for w in warns["patched"] ]
    print(f"{label:<28} q_orig={counts['original']:<4} q_new={counts['patched']:<3} "
          f"rows={'OK' if same else 'FAIL'} warns={'OK' if same_w else 'FAIL'} ({len(warns['original'])})")
    if not (same and same_w):
        print("   orig:", str(out["original"])[:300], warns["original"])
        print("   new :", str(out["patched"])[:300], warns["patched"])
        raise SystemExit("MISMATCH")


def main():
    run("existing material", [("Steel", 100, "kg", 5)], [("Steel", 40, "kg", 6, 0)])
    run("new material", [], [("Copper", 25, "kg", 9, 0)])
    run("duplicate name same PO", [], [("Brass", 10, "kg", 3, 0), ("Brass", 15, "kg", 4, 0)])
    run("dup name, existing row", [("Brass", 5, "kg", 1)], [("Brass", 10, "kg", 3, 0), ("Brass", 15, "kg", 4, 0)])
    run("partial delivered", [("Steel", 100, "kg", 5)], [("Steel", 40, "kg", 6, 15)])
    run("nothing pending", [("Steel", 100, "kg", 5)], [("Steel", 40, "kg", 6, 40)])
    run("unit mismatch warns", [("Steel", 100, "Kg", 5)], [("Steel", 10, "Meter", 6, 0)])
    run("case-insensitive match", [("steel  ", 100, "kg", 5)], [("  STEEL", 10, "kg", 6, 0)])
    run("many lines", [("Steel", 100, "kg", 5)],
        [(f"Mat{i}", 10 + i, "kg", 2 + i, 0) for i in range(25)])
    print("\nPO receipt path equivalent on all cases")


if __name__ == "__main__":
    main()
