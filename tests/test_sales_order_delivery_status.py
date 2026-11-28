"""Tests for sales_orders.delivery_status ('in_process' | 'delivered')."""

from __future__ import annotations

import pathlib
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from app import db as db_module, deps as deps_module
from app.main import app

BACKEND = pathlib.Path(__file__).resolve().parent.parent
SO_SRC = (BACKEND / "app" / "routers" / "sales_orders.py").read_text()
MIGRATION = (BACKEND / "migrations" / "017_sales_order_delivery_status.sql").read_text()


def _authed_client(monkeypatch):
    monkeypatch.setattr("app.main.email_campaigns.ensure_tables_once", lambda _db: None)
    app.dependency_overrides[deps_module.get_current_user] = lambda: {
        "id": 1,
        "username": "admin",
        "role": "admin",
        "allowed_modules": ["sales_orders"],
    }
    return TestClient(app)


# ---------------------------------------------------------------------------
# Migration and router contract
# ---------------------------------------------------------------------------


def test_migration_adds_constrained_delivery_status_column():
    assert "ADD COLUMN IF NOT EXISTS delivery_status TEXT NOT NULL DEFAULT 'in_process'" in MIGRATION
    assert "sales_orders_delivery_status_chk" in MIGRATION
    assert "CHECK (delivery_status IN ('in_process', 'delivered'))" in MIGRATION
    assert "idx_sales_orders_delivery_status" in MIGRATION


def test_sales_orders_queries_include_delivery_status():
    assert "payment_status, dispatch_status, delivery_status" in SO_SRC
    assert "'in_process'" in SO_SRC


# ---------------------------------------------------------------------------
# PATCH /api/v1/sales-orders/{so_id}/delivery
# ---------------------------------------------------------------------------


@patch("app.routers.sales_orders.cache_bust")
@patch("app.routers.sales_orders._serialize_so")
def test_patch_delivery_status_marks_delivered(mock_serialize, mock_bust, monkeypatch):
    executed: list[tuple[str, dict]] = []

    def fake_get_db():
        session = MagicMock()

        def fake_execute(stmt, params=None):
            sql = str(stmt)
            executed.append((sql, params or {}))
            res = MagicMock()
            if "SELECT id FROM sales_orders" in sql:
                res.first.return_value = (42,)
            return res

        session.execute.side_effect = fake_execute
        yield session

    mock_serialize.return_value = {"id": 42, "delivery_status": "delivered"}
    app.dependency_overrides[db_module.get_db] = fake_get_db
    client = _authed_client(monkeypatch)
    try:
        resp = client.patch(
            "/api/v1/sales-orders/42/delivery",
            json={"delivery_status": "delivered"},
        )
        assert resp.status_code == 200
        assert resp.json() == {"id": 42, "delivery_status": "delivered"}
        update_sql, update_params = executed[1]
        assert "SET delivery_status = :st" in update_sql
        assert "actual_delivery_date = COALESCE(actual_delivery_date, CURRENT_DATE)" in update_sql
        assert update_params == {"st": "delivered", "id": 42}
        mock_bust.assert_called_once_with("so")
    finally:
        app.dependency_overrides.clear()


@patch("app.routers.sales_orders.cache_bust")
@patch("app.routers.sales_orders._serialize_so")
def test_patch_delivery_status_marks_in_process(mock_serialize, mock_bust, monkeypatch):
    executed: list[tuple[str, dict]] = []

    def fake_get_db():
        session = MagicMock()

        def fake_execute(stmt, params=None):
            sql = str(stmt)
            executed.append((sql, params or {}))
            res = MagicMock()
            if "SELECT id FROM sales_orders" in sql:
                res.first.return_value = (42,)
            return res

        session.execute.side_effect = fake_execute
        yield session

    mock_serialize.return_value = {"id": 42, "delivery_status": "in_process"}
    app.dependency_overrides[db_module.get_db] = fake_get_db
    client = _authed_client(monkeypatch)
    try:
        resp = client.patch(
            "/api/v1/sales-orders/42/delivery",
            json={"delivery_status": "in_process"},
        )
        assert resp.status_code == 200
        assert resp.json() == {"id": 42, "delivery_status": "in_process"}
        update_sql, update_params = executed[1]
        assert "SET delivery_status = :st" in update_sql
        assert "actual_delivery_date = NULL" in update_sql
        assert update_params == {"st": "in_process", "id": 42}
        mock_bust.assert_called_once_with("so")
    finally:
        app.dependency_overrides.clear()


def test_patch_delivery_status_rejects_unknown_value(monkeypatch):
    client = _authed_client(monkeypatch)
    try:
        resp = client.patch(
            "/api/v1/sales-orders/42/delivery",
            json={"delivery_status": "cancelled"},
        )
        assert resp.status_code == 422
    finally:
        app.dependency_overrides.clear()


def test_patch_delivery_status_returns_404_when_missing(monkeypatch):
    def fake_get_db():
        session = MagicMock()
        session.execute.return_value.first.return_value = None
        yield session

    app.dependency_overrides[db_module.get_db] = fake_get_db
    client = _authed_client(monkeypatch)
    try:
        resp = client.patch(
            "/api/v1/sales-orders/999/delivery",
            json={"delivery_status": "delivered"},
        )
        assert resp.status_code == 404
    finally:
        app.dependency_overrides.clear()
