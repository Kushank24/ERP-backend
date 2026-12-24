"""Tests for Proforma Invoice generation on accepted offers."""

from __future__ import annotations

import io
import pathlib
from datetime import date
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from app import db as db_module, deps as deps_module
from app.main import app
from app.pdf_service import (
    PDFGenerationService,
    compute_pi_totals,
    resolve_pi_item_description,
)
from app.routers.offers import _indian_fy_label, _suggest_pi_number

BACKEND = pathlib.Path(__file__).resolve().parent.parent
MIGRATION = (BACKEND / "migrations" / "019_offer_proforma_invoice.sql").read_text()


def _authed_client(monkeypatch):
    monkeypatch.setattr("app.main.email_campaigns.ensure_tables_once", lambda _db: None)
    app.dependency_overrides[deps_module.get_current_user] = lambda: {
        "id": 1,
        "username": "admin",
        "role": "admin",
        "allowed_modules": ["offers"],
    }
    return TestClient(app)


def _sample_offer(status: str = "accepted", items=None):
    return {
        "id": 101,
        "offer_number": "OFF-2026-0101",
        "offer_date": date(2026, 12, 1),
        "status": status,
        "currency": "INR",
        "packing_charges_pct": 3.0,
        "freight_charges": 0.0,
        "gst_pct": 18.0,
        "company_name": "Superb Bearing Stores",
        "company_address": "Main Road Tali, Waidhan Singrauli\n(M.P) 486886",
        "company_gstin": "27ASCPR2868K2Z5",
        "terms_conditions": "Transportation: Extra to be paid by Buyer",
        "items": items if items is not None else [
            {
                "id": 1,
                "description": "ES- SAFEHAND SAFETY TOOL",
                "quantity": 20,
                "unit": "No.",
                "unit_price": 9950.0,
                "total_price": 199000.0,
                "accepted": True,
            },
            {
                "id": 2,
                "description": "J-Hook with D Handle Grip",
                "quantity": 20,
                "unit": "No.",
                "unit_price": 6750.0,
                "total_price": 135000.0,
                "accepted": True,
            },
        ],
    }


# ---------------------------------------------------------------------------
# Migration & numbering
# ---------------------------------------------------------------------------


def test_migration_adds_proforma_invoice_columns():
    for col in (
        "pi_number",
        "pi_date",
        "pi_po_number",
        "pi_po_date",
        "pi_dispatch_date",
        "pi_payment_terms",
        "pi_generated_at",
    ):
        assert col in MIGRATION


def test_indian_fy_label_handles_april_boundary():
    assert _indian_fy_label(date(2026, 4, 1)) == "2026-27"
    assert _indian_fy_label(date(2026, 12, 24)) == "2026-27"
    assert _indian_fy_label(date(2026, 3, 31)) == "2025-26"


def test_suggest_pi_number_increments_from_existing_max():
    db = MagicMock()
    db.execute.return_value.scalars.return_value.all.return_value = [
        "ES/2026-27/PI/0167",
        "ES/2026-27/PI/0171",
    ]
    assert _suggest_pi_number(db, date(2026, 12, 24)) == "ES/2026-27/PI/0172"


def test_suggest_pi_number_starts_at_0001_when_none_exist():
    db = MagicMock()
    db.execute.return_value.scalars.return_value.all.return_value = []
    assert _suggest_pi_number(db, date(2026, 12, 24)) == "ES/2026-27/PI/0001"


# ---------------------------------------------------------------------------
# PDF generation
# ---------------------------------------------------------------------------


def test_generate_proforma_invoice_pdf_produces_valid_pdf_with_and_without_po():
    svc = PDFGenerationService()
    buf_with_po = svc.generate_proforma_invoice_pdf(
        _sample_offer(),
        {
            "pi_number": "ES/2026-27/PI/0167",
            "pi_date": date(2026, 12, 7),
            "po_number": "SBS/PO/26270512",
            "po_date": date(2026, 12, 5),
            "dispatch_date": date(2026, 12, 22),
            "payment_terms": None,
        },
    )
    raw1 = buf_with_po.getvalue()
    assert raw1.startswith(b"%PDF-")
    assert b"%%EOF" in raw1[-128:]

    offer_no_pack = _sample_offer()
    offer_no_pack["packing_charges_pct"] = 0
    buf_without_po = svc.generate_proforma_invoice_pdf(
        offer_no_pack,
        {
            "pi_number": "ES/2026-27/PI/0171",
            "pi_date": date(2026, 12, 10),
            "po_number": None,
            "po_date": None,
            "dispatch_date": date(2027, 1, 10),
            "payment_terms": "100% Payment against Performa Invoice",
        },
    )
    raw2 = buf_without_po.getvalue()
    assert raw2.startswith(b"%PDF-")
    assert b"%%EOF" in raw2[-128:]


# ---------------------------------------------------------------------------
# API endpoints
# ---------------------------------------------------------------------------


def test_get_next_pi_number_endpoint(monkeypatch):
    def fake_get_db():
        session = MagicMock()
        session.execute.return_value.scalars.return_value.all.return_value = ["ES/2026-27/PI/0171"]
        yield session

    app.dependency_overrides[db_module.get_db] = fake_get_db
    client = _authed_client(monkeypatch)
    try:
        resp = client.get("/api/v1/offers/proforma-invoice/next-number", params={"pi_date": "2026-12-24"})
        assert resp.status_code == 200
        assert resp.json() == {"pi_number": "ES/2026-27/PI/0172"}
    finally:
        app.dependency_overrides.clear()


@patch("app.routers.offers._serialize")
def test_proforma_invoice_rejects_non_accepted_offer(mock_serialize, monkeypatch):
    def fake_get_db():
        yield MagicMock()

    mock_serialize.return_value = _sample_offer(status="sent")
    app.dependency_overrides[db_module.get_db] = fake_get_db
    client = _authed_client(monkeypatch)
    try:
        resp = client.post(
            "/api/v1/offers/101/proforma-invoice",
            json={"pi_number": "ES/2026-27/PI/0172", "pi_date": "2026-12-24"},
        )
        assert resp.status_code == 400
    finally:
        app.dependency_overrides.clear()


@patch("app.routers.offers._serialize")
def test_proforma_invoice_rejects_partial_offer_with_no_accepted_items(mock_serialize, monkeypatch):
    def fake_get_db():
        yield MagicMock()

    items = [
        {"id": 1, "description": "Tool A", "quantity": 1, "unit": "PC", "unit_price": 100.0, "accepted": False}
    ]
    mock_serialize.return_value = _sample_offer(status="partial", items=items)
    app.dependency_overrides[db_module.get_db] = fake_get_db
    client = _authed_client(monkeypatch)
    try:
        resp = client.post(
            "/api/v1/offers/101/proforma-invoice",
            json={"pi_number": "ES/2026-27/PI/0172", "pi_date": "2026-12-24"},
        )
        assert resp.status_code == 400
    finally:
        app.dependency_overrides.clear()


@patch("app.routers.offers.cache_bust")
@patch("app.routers.offers._pdf_svc.generate_proforma_invoice_pdf")
@patch("app.routers.offers._serialize")
def test_proforma_invoice_accepted_saves_metadata_and_streams_pdf(
    mock_serialize, mock_pdf, mock_bust, monkeypatch
):
    executed: list[tuple[str, dict]] = []

    def fake_get_db():
        session = MagicMock()

        def fake_execute(stmt, params=None):
            executed.append((str(stmt), params or {}))
            return MagicMock()

        session.execute.side_effect = fake_execute
        yield session

    mock_serialize.return_value = _sample_offer(status="accepted")
    mock_pdf.return_value = io.BytesIO(b"%PDF-1.4\n%%EOF")
    app.dependency_overrides[db_module.get_db] = fake_get_db
    client = _authed_client(monkeypatch)
    try:
        resp = client.post(
            "/api/v1/offers/101/proforma-invoice",
            json={
                "pi_number": "ES/2026-27/PI/0167",
                "pi_date": "2026-12-07",
                "po_number": "SBS/PO/26270512",
                "po_date": "2026-12-05",
                "dispatch_date": "2026-12-22",
                "payment_terms": "100% Payment against Performa Invoice",
            },
        )
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "application/pdf"
        assert 'filename="PI-ES-2026-27-PI-0167.pdf"' in resp.headers["content-disposition"]
        assert resp.content.startswith(b"%PDF-")

        update_sql, update_params = executed[0]
        assert "UPDATE offers" in update_sql
        assert update_params["pi_number"] == "ES/2026-27/PI/0167"
        assert update_params["po_number"] == "SBS/PO/26270512"
        mock_bust.assert_called_once_with("offers")
        assert len(mock_pdf.call_args[0][0]["items"]) == 2
    finally:
        app.dependency_overrides.clear()


@patch("app.routers.offers.cache_bust")
@patch("app.routers.offers._pdf_svc.generate_proforma_invoice_pdf")
@patch("app.routers.offers._serialize")
def test_proforma_invoice_partial_includes_only_accepted_items(
    mock_serialize, mock_pdf, mock_bust, monkeypatch
):
    def fake_get_db():
        yield MagicMock()

    items = [
        {"id": 1, "description": "Accepted Tool", "quantity": 2, "unit": "PC", "unit_price": 500.0, "accepted": True},
        {"id": 2, "description": "Declined Tool", "quantity": 3, "unit": "PC", "unit_price": 900.0, "accepted": False},
    ]
    mock_serialize.return_value = _sample_offer(status="partial", items=items)
    mock_pdf.return_value = io.BytesIO(b"%PDF-1.4\n%%EOF")
    app.dependency_overrides[db_module.get_db] = fake_get_db
    client = _authed_client(monkeypatch)
    try:
        resp = client.post(
            "/api/v1/offers/101/proforma-invoice",
            json={"pi_number": "ES/2026-27/PI/0172", "pi_date": "2026-12-24"},
        )
        assert resp.status_code == 200
        passed_items = mock_pdf.call_args[0][0]["items"]
        assert [it["description"] for it in passed_items] == ["Accepted Tool"]
    finally:
        app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# Height placeholder substitution & round-off up
# ---------------------------------------------------------------------------


def test_resolve_pi_item_description_replaces_height_placeholder():
    item_star = {
        "description": "E-Safe Fibre Glass Single Step Ladder ES-SSL-H*",
        "specifications": [
            {"spec_name": "Side Rails", "value": "FRP Channel"},
            {"spec_name": "Height", "value": "6 Feet"},
        ],
    }
    assert (
        resolve_pi_item_description(item_star)
        == "E-Safe Fibre Glass Single Step Ladder ES-SSL-6 Feet"
    )

    item_no_star = {
        "description": "ES-FL-H",
        "specifications": [{"spec_name": "Total Height", "value": "8 ft"}],
    }
    assert resolve_pi_item_description(item_no_star) == "ES-FL-8 ft"

    item_no_height_spec = {
        "description": "E-Safe Fibre Glass Single Step Ladder ES-SSL-H*",
        "specifications": [{"spec_name": "Shoes", "value": "Anti-skid"}],
    }
    assert (
        resolve_pi_item_description(item_no_height_spec)
        == "E-Safe Fibre Glass Single Step Ladder ES-SSL-H*"
    )


def test_compute_pi_totals_rounds_up_to_next_rupee():
    offer = {"packing_charges_pct": 3.0, "freight_charges": 0.0, "gst_pct": 18.0}
    items = [
        {"quantity": 1, "unit_price": 4590.0, "total_price": 4590.0},
        {"quantity": 1, "unit_price": 6120.0, "total_price": 6120.0},
    ]
    totals = compute_pi_totals(offer, items)
    assert totals["subtotal"] == 10710.00
    assert totals["packing_amt"] == 321.30
    assert totals["assessable"] == 11031.30
    assert totals["gst_amt"] == 1985.63
    assert totals["raw_total"] == 13016.93
    assert totals["round_off"] == 0.07
    assert totals["grand_total"] == 13017.00


def test_compute_pi_totals_has_zero_round_off_when_already_whole():
    offer = {"packing_charges_pct": 0.0, "freight_charges": 0.0, "gst_pct": 18.0}
    items = [{"quantity": 1, "unit_price": 1000.0, "total_price": 1000.0}]
    totals = compute_pi_totals(offer, items)
    assert totals["raw_total"] == 1180.00
    assert totals["round_off"] == 0.0
    assert totals["grand_total"] == 1180.00
