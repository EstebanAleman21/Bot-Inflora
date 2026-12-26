"""
Tests for api/orders.py
========================
Covers the five areas required by the spec:
  1. Status-change history
  2. Shallow board merge
  3. Wholesale replacement of shipping_address and note_attributes
  4. Shopify webhook HMAC verification
  5. Shopify GraphQL node → Order mapping

No real Redis or Shopify calls are made — all external I/O is mocked.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.orders import (
    BoardState,
    HistoryEntry,
    LineItem,
    NoteAttribute,
    Order,
    OrderPatch,
    ShippingAddress,
    _map_financial_status,
    _rest_webhook_to_gql_node,
    _shopify_node_to_order,
    router,
)

# ---------------------------------------------------------------------------
# Test app (isolated from webhook.py's chatbot routes)
# ---------------------------------------------------------------------------

test_app = FastAPI()
test_app.include_router(router)
client = TestClient(test_app, raise_server_exceptions=True)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_CREATED_AT = "2024-11-01T10:00:00+00:00"
_GID = "gid://shopify/Order/105100000"


def _make_board(**overrides) -> dict:
    base = {
        "status": "nuevo",
        "dismissed": False,
        "internal_notes": "",
        "updated_at": _CREATED_AT,
        "history": [{"status": "nuevo", "at": _CREATED_AT}],
    }
    base.update(overrides)
    return base


def _make_order(**overrides) -> Order:
    data: dict[str, Any] = {
        "id": _GID,
        "name": "#1001",
        "created_at": _CREATED_AT,
        "financial_status": "paid",
        "total_price": 150000.0,
        "currency": "COP",
        "note": None,
        "tags": [],
        "customer": {
            "first_name": "Ana",
            "last_name": "García",
            "email": "ana@example.com",
            "phone": "+525551234567",
        },
        "shipping_address": {
            "name": "Luis Pérez",
            "address1": "Calle 10 #20-30",
            "address2": None,
            "city": "Bogotá",
            "province": "Cundinamarca",
            "phone": "",
        },
        "line_items": [
            {
                "id": "gid://shopify/LineItem/1",
                "title": "Ramo de Rosas",
                "variant_title": "Rojo",
                "quantity": 1,
                "price": 150000.0,
                "sku": "ROSAS-R-001",
                "image_url": "https://cdn.shopify.com/img.jpg",
            }
        ],
        "note_attributes": [
            {"name": "Fecha de entrega", "value": "2024-11-05"},
            {"name": "Franja horaria", "value": "14:00-16:00"},
        ],
        "board": _make_board(),
    }
    data.update(overrides)
    return Order(**data)


def _make_gql_node(**overrides) -> dict:
    node: dict[str, Any] = {
        "id": _GID,
        "name": "#1001",
        "createdAt": _CREATED_AT,
        "displayFinancialStatus": "paid",
        "totalPriceSet": {
            "shopMoney": {"amount": "150000.00", "currencyCode": "COP"}
        },
        "note": None,
        "tags": ["web", "promo"],
        "customer": {
            "firstName": "Ana",
            "lastName": "García",
            "email": "ana@example.com",
            "phone": "+525551234567",
        },
        "shippingAddress": {
            "name": "Luis Pérez",
            "firstName": "Luis",
            "lastName": "Pérez",
            "address1": "Calle 10 #20-30",
            "address2": None,
            "city": "Bogotá",
            "province": "Cundinamarca",
            "phone": "",
        },
        "customAttributes": [
            {"key": "Fecha de entrega", "value": "2024-11-05"},
            {"key": "Franja horaria", "value": "14:00-16:00"},
        ],
        "lineItems": {
            "edges": [
                {
                    "node": {
                        "id": "gid://shopify/LineItem/1",
                        "title": "Ramo de Rosas",
                        "variantTitle": "Rojo",
                        "quantity": 1,
                        "originalUnitPriceSet": {
                            "shopMoney": {"amount": "150000.00"}
                        },
                        "image": {"url": "https://cdn.shopify.com/img.jpg"},
                        "variant": {"sku": "ROSAS-R-001", "image": {}},
                    }
                }
            ]
        },
    }
    node.update(overrides)
    return node


# ===========================================================================
# 5. Shopify → Order mapping
# ===========================================================================


class TestShopifyMapping:
    def test_basic_fields(self):
        order = _shopify_node_to_order(_make_gql_node())
        assert order.id == _GID
        assert order.name == "#1001"
        assert order.financial_status == "paid"
        assert order.total_price == 150000.0
        assert order.currency == "COP"
        assert order.tags == ["web", "promo"]

    def test_new_order_gets_nuevo_board(self):
        order = _shopify_node_to_order(_make_gql_node())
        assert order.board.status == "nuevo"
        assert order.board.dismissed is False
        assert order.board.internal_notes == ""
        assert len(order.board.history) == 1
        assert order.board.history[0].status == "nuevo"

    def test_existing_board_preserved(self):
        existing = _make_board(status="preparando", dismissed=True, internal_notes="rush")
        order = _shopify_node_to_order(_make_gql_node(), existing_board=existing)
        assert order.board.status == "preparando"
        assert order.board.dismissed is True
        assert order.board.internal_notes == "rush"

    def test_note_attributes_mapped(self):
        order = _shopify_node_to_order(_make_gql_node())
        names = {na.name for na in order.note_attributes}
        assert "Fecha de entrega" in names
        assert "Franja horaria" in names

    def test_line_item_price_is_float(self):
        order = _shopify_node_to_order(_make_gql_node())
        assert isinstance(order.line_items[0].price, float)
        assert order.line_items[0].price == 150000.0

    def test_line_item_image_url(self):
        order = _shopify_node_to_order(_make_gql_node())
        assert order.line_items[0].image_url == "https://cdn.shopify.com/img.jpg"

    def test_shipping_phone_never_null(self):
        node = _make_gql_node()
        node["shippingAddress"]["phone"] = None
        order = _shopify_node_to_order(node)
        assert order.shipping_address.phone == ""

    def test_total_price_is_float(self):
        order = _shopify_node_to_order(_make_gql_node())
        assert isinstance(order.total_price, float)

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("paid", "paid"),
            ("PAID", "paid"),
            ("refunded", "refunded"),
            ("partially_refunded", "refunded"),
            ("pending", "pending"),
            ("authorized", "pending"),
            ("partially_paid", "pending"),
            ("voided", "pending"),
            ("unknown_state", "pending"),
        ],
    )
    def test_financial_status_mapping(self, raw, expected):
        assert _map_financial_status(raw) == expected

    def test_tags_string_split(self):
        node = _make_gql_node(tags="roses, promo, web")
        order = _shopify_node_to_order(node)
        assert "roses" in order.tags
        assert "promo" in order.tags

    def test_rest_webhook_node_adapter(self):
        """_rest_webhook_to_gql_node must produce a node _shopify_node_to_order accepts."""
        payload = {
            "id": 105100000,
            "name": "#1001",
            "created_at": _CREATED_AT,
            "financial_status": "paid",
            "total_price": "150000.00",
            "currency": "COP",
            "note": None,
            "tags": "roses, promo",
            "customer": {
                "first_name": "Ana",
                "last_name": "García",
                "email": "ana@example.com",
                "phone": "",
            },
            "shipping_address": {
                "name": "Luis Pérez",
                "first_name": "Luis",
                "last_name": "Pérez",
                "address1": "Calle 10 #20-30",
                "address2": None,
                "city": "Bogotá",
                "province": "Cundinamarca",
                "phone": "",
            },
            "note_attributes": [
                {"name": "Fecha de entrega", "value": "2024-11-05"},
            ],
            "line_items": [
                {
                    "id": 1,
                    "title": "Ramo de Rosas",
                    "variant_title": "Rojo",
                    "quantity": 1,
                    "price": "150000.00",
                    "sku": "ROSAS-R-001",
                    "image": {},
                }
            ],
        }
        node = _rest_webhook_to_gql_node(payload)
        order = _shopify_node_to_order(node)
        assert order.id == _GID
        assert order.financial_status == "paid"
        assert order.tags == ["roses", "promo"]
        assert order.note_attributes[0].name == "Fecha de entrega"


# ===========================================================================
# 1. Status-change history
# ===========================================================================


class TestStatusHistory:
    def _patch_order(self, order: Order, patch_body: dict) -> dict:
        """Call PATCH /orders/{id} with mocked Redis."""
        with (
            patch("api.orders._load_order", new=AsyncMock(return_value=order)),
            patch("api.orders._save_order", new=AsyncMock()),
            patch("api.orders._load_overrides", new=AsyncMock(return_value={})),
            patch("api.orders._save_overrides", new=AsyncMock()),
        ):
            resp = client.patch(
                f"/orders/{order.id}",
                json=patch_body,
            )
        assert resp.status_code == 200, resp.text
        return resp.json()

    def test_status_change_appends_history_entry(self):
        order = _make_order()
        assert order.board.status == "nuevo"
        result = self._patch_order(order, {"board": {"status": "preparando"}})
        history = result["board"]["history"]
        statuses = [h["status"] for h in history]
        assert statuses == ["nuevo", "preparando"]

    def test_same_status_does_not_append_history(self):
        order = _make_order()
        result = self._patch_order(order, {"board": {"status": "nuevo"}})
        assert len(result["board"]["history"]) == 1

    def test_multiple_status_changes_all_recorded(self):
        order = _make_order(
            board=_make_board(
                status="preparando",
                history=[
                    {"status": "nuevo", "at": _CREATED_AT},
                    {"status": "preparando", "at": _CREATED_AT},
                ],
            )
        )
        result = self._patch_order(order, {"board": {"status": "listo"}})
        statuses = [h["status"] for h in result["board"]["history"]]
        assert statuses == ["nuevo", "preparando", "listo"]

    def test_updated_at_always_set_to_now(self):
        order = _make_order()
        old_updated = order.board.updated_at
        result = self._patch_order(order, {"board": {"dismissed": True}})
        assert result["board"]["updated_at"] != old_updated

    def test_updated_at_set_even_when_only_shipping_changes(self):
        order = _make_order()
        old_updated = order.board.updated_at
        result = self._patch_order(
            order,
            {
                "shipping_address": {
                    "name": "New Name",
                    "address1": "Av 1",
                    "city": "Medellín",
                    "province": "Antioquia",
                    "phone": "",
                }
            },
        )
        assert result["board"]["updated_at"] != old_updated

    def test_invalid_status_returns_422(self):
        order = _make_order()
        with (
            patch("api.orders._load_order", new=AsyncMock(return_value=order)),
            patch("api.orders._save_order", new=AsyncMock()),
        ):
            resp = client.patch(f"/orders/{order.id}", json={"board": {"status": "invalido"}})
        assert resp.status_code == 422

    def test_unknown_order_returns_404(self):
        with patch("api.orders._load_order", new=AsyncMock(return_value=None)):
            resp = client.patch("/orders/gid://shopify/Order/999", json={})
        assert resp.status_code == 404


# ===========================================================================
# 2. Shallow board merge
# ===========================================================================


class TestShallowBoardMerge:
    def _patch_order(self, order: Order, patch_body: dict) -> dict:
        with (
            patch("api.orders._load_order", new=AsyncMock(return_value=order)),
            patch("api.orders._save_order", new=AsyncMock()),
            patch("api.orders._load_overrides", new=AsyncMock(return_value={})),
            patch("api.orders._save_overrides", new=AsyncMock()),
        ):
            resp = client.patch(f"/orders/{order.id}", json=patch_body)
        assert resp.status_code == 200, resp.text
        return resp.json()

    def test_dismissed_updated_other_fields_preserved(self):
        order = _make_order(
            board=_make_board(status="preparando", internal_notes="fragile")
        )
        result = self._patch_order(order, {"board": {"dismissed": True}})
        assert result["board"]["dismissed"] is True
        assert result["board"]["status"] == "preparando"
        assert result["board"]["internal_notes"] == "fragile"

    def test_internal_notes_updated_status_preserved(self):
        order = _make_order(board=_make_board(status="listo"))
        result = self._patch_order(order, {"board": {"internal_notes": "call first"}})
        assert result["board"]["internal_notes"] == "call first"
        assert result["board"]["status"] == "listo"

    def test_empty_board_patch_only_updates_updated_at(self):
        order = _make_order(board=_make_board(status="en_camino", dismissed=True))
        result = self._patch_order(order, {"board": {}})
        assert result["board"]["status"] == "en_camino"
        assert result["board"]["dismissed"] is True

    def _patch_printed(self, order: Order, patch_body: dict) -> dict:
        with (
            patch("api.orders._load_order", new=AsyncMock(return_value=order)),
            patch("api.orders._save_order", new=AsyncMock()),
            patch("api.orders._load_overrides", new=AsyncMock(return_value={})),
            patch("api.orders._save_overrides", new=AsyncMock()),
        ):
            resp = client.patch(f"/orders/{order.id}", json=patch_body)
        assert resp.status_code == 200, resp.text
        return resp.json()

    def test_card_printed_at_set_and_preserved(self):
        order = _make_order(board=_make_board(status="listo"))
        result = self._patch_printed(order, {"board": {"card_printed_at": "2026-12-03T20:00:00+00:00"}})
        assert result["board"]["card_printed_at"] == "2026-12-03T20:00:00+00:00"
        assert result["board"]["status"] == "listo"

    def test_card_printed_at_kept_on_other_board_changes(self):
        order = _make_order(board=_make_board(status="listo", card_printed_at="2026-12-03T20:00:00+00:00"))
        result = self._patch_printed(order, {"board": {"status": "en_camino"}})
        assert result["board"]["card_printed_at"] == "2026-12-03T20:00:00+00:00"
        result = self._patch_printed(order, {"note": "x"})
        assert result["board"]["card_printed_at"] == "2026-12-03T20:00:00+00:00"

    def test_card_printed_at_empty_string_clears(self):
        order = _make_order(board=_make_board(card_printed_at="2026-12-03T20:00:00+00:00"))
        result = self._patch_printed(order, {"board": {"card_printed_at": ""}})
        assert result["board"]["card_printed_at"] is None


# ===========================================================================
# 3. Wholesale replacement of shipping_address and note_attributes
# ===========================================================================


class TestWholesaleReplacement:
    def _patch_order(self, order: Order, patch_body: dict) -> dict:
        with (
            patch("api.orders._load_order", new=AsyncMock(return_value=order)),
            patch("api.orders._save_order", new=AsyncMock()),
            patch("api.orders._load_overrides", new=AsyncMock(return_value={})),
            patch("api.orders._save_overrides", new=AsyncMock()),
        ):
            resp = client.patch(f"/orders/{order.id}", json=patch_body)
        assert resp.status_code == 200, resp.text
        return resp.json()

    def test_shipping_address_replaced_wholesale(self):
        order = _make_order()
        new_addr = {
            "name": "Carlos López",
            "address1": "Carrera 50 #80-10",
            "address2": "Apto 301",
            "city": "Medellín",
            "province": "Antioquia",
            "phone": "+573001234567",
        }
        result = self._patch_order(order, {"shipping_address": new_addr})
        sa = result["shipping_address"]
        assert sa["name"] == "Carlos López"
        assert sa["address1"] == "Carrera 50 #80-10"
        assert sa["address2"] == "Apto 301"
        assert sa["city"] == "Medellín"
        assert sa["phone"] == "+573001234567"

    def test_note_attributes_replaced_wholesale(self):
        order = _make_order()
        # Original had 2 attributes; we send a completely different set
        new_attrs = [
            {"name": "Fecha de entrega", "value": "2024-12-25"},
            {"name": "Mensaje de tarjeta", "value": "Feliz Navidad"},
        ]
        result = self._patch_order(order, {"note_attributes": new_attrs})
        returned = {a["name"]: a["value"] for a in result["note_attributes"]}
        assert returned["Fecha de entrega"] == "2024-12-25"
        assert returned["Mensaje de tarjeta"] == "Feliz Navidad"
        # Old "Franja horaria" must be gone (wholesale, not merge)
        assert "Franja horaria" not in returned

    def test_note_attributes_replaced_with_empty_list(self):
        order = _make_order()
        result = self._patch_order(order, {"note_attributes": []})
        assert result["note_attributes"] == []

    def test_note_replaced(self):
        order = _make_order(note="old note")
        result = self._patch_order(order, {"note": "new customer note"})
        assert result["note"] == "new customer note"

    def _saved_overrides(self, body: dict) -> AsyncMock:
        order = _make_order()
        save = AsyncMock()
        with (
            patch("api.orders._load_order", new=AsyncMock(return_value=order)),
            patch("api.orders._save_order", new=AsyncMock()),
            patch("api.orders._load_overrides", new=AsyncMock(return_value={})),
            patch("api.orders._save_overrides", new=save),
        ):
            assert client.patch(f"/orders/{order.id}", json=body).status_code == 200
        return save

    def test_shipping_change_is_saved_as_a_local_override(self):
        address = {"name": "X", "address1": "Y", "city": "Z", "province": "W", "phone": ""}
        save = self._saved_overrides({"shipping_address": address})
        save.assert_called_once()
        assert save.call_args.args[1]["shipping_address"]["address1"] == "Y"

    def test_board_only_change_saves_no_override(self):
        self._saved_overrides({"board": {"status": "preparando"}}).assert_not_called()


# ===========================================================================
# 4. Shopify webhook HMAC verification
# ===========================================================================


class TestWebhookHmac:
    _SECRET = "test_webhook_secret_abc123"

    def _sign(self, body: bytes) -> str:
        return base64.b64encode(
            hmac.digest(self._SECRET.encode(), body, hashlib.sha256)
        ).decode()

    def _post_webhook(self, payload: dict, signature: str, topic: str = "orders/create"):
        body = json.dumps(payload).encode()
        with (
            patch("api.orders.SHOPIFY_WEBHOOK_SECRET", self._SECRET),
            patch("api.orders._load_order", new=AsyncMock(return_value=None)),
            patch("api.orders._save_order", new=AsyncMock()),
            patch("api.orders._load_overrides", new=AsyncMock(return_value={})),
            patch("api.orders._enrich_line_images", new=AsyncMock()),
        ):
            return client.post(
                "/webhooks/shopify/orders",
                content=body,
                headers={
                    "Content-Type": "application/json",
                    "X-Shopify-Hmac-Sha256": signature,
                    "X-Shopify-Topic": topic,
                },
            )

    def _minimal_payload(self) -> dict:
        return {
            "id": 999,
            "name": "#9999",
            "created_at": _CREATED_AT,
            "financial_status": "paid",
            "total_price": "50000.00",
            "currency": "COP",
            "tags": "",
            "note": None,
            "note_attributes": [],
            "line_items": [],
            "customer": {},
            "shipping_address": {},
        }

    def test_valid_hmac_accepted(self):
        payload = self._minimal_payload()
        body = json.dumps(payload).encode()
        resp = self._post_webhook(payload, self._sign(body))
        assert resp.status_code == 200

    def test_invalid_hmac_rejected(self):
        payload = self._minimal_payload()
        resp = self._post_webhook(payload, "invalidsignature==")
        assert resp.status_code == 401

    def test_tampered_body_rejected(self):
        payload = self._minimal_payload()
        original_body = json.dumps(payload).encode()
        correct_sig = self._sign(original_body)
        # Tamper with the payload AFTER signing
        payload["total_price"] = "0.00"
        resp = self._post_webhook(payload, correct_sig)
        assert resp.status_code == 401

    def test_no_secret_configured_skips_check(self):
        """When SHOPIFY_WEBHOOK_SECRET is empty, any (or no) signature is accepted."""
        payload = self._minimal_payload()
        body = json.dumps(payload).encode()
        with (
            patch("api.orders.SHOPIFY_WEBHOOK_SECRET", ""),
            patch("api.orders._load_order", new=AsyncMock(return_value=None)),
            patch("api.orders._save_order", new=AsyncMock()),
            patch("api.orders._load_overrides", new=AsyncMock(return_value={})),
            patch("api.orders._enrich_line_images", new=AsyncMock()),
        ):
            resp = client.post(
                "/webhooks/shopify/orders",
                content=body,
                headers={
                    "Content-Type": "application/json",
                    "X-Shopify-Topic": "orders/create",
                },
            )
        assert resp.status_code == 200

    def test_cancelled_webhook_sets_cancelado_status(self):
        payload = self._minimal_payload()
        body = json.dumps(payload).encode()
        with (
            patch("api.orders.SHOPIFY_WEBHOOK_SECRET", self._SECRET),
            patch("api.orders._load_order", new=AsyncMock(return_value=None)),
            patch("api.orders._save_order", new=AsyncMock()) as mock_save,
            patch("api.orders._load_overrides", new=AsyncMock(return_value={})),
            patch("api.orders._enrich_line_images", new=AsyncMock()),
        ):
            resp = client.post(
                "/webhooks/shopify/orders",
                content=body,
                headers={
                    "Content-Type": "application/json",
                    "X-Shopify-Hmac-Sha256": self._sign(body),
                    "X-Shopify-Topic": "orders/cancelled",
                },
            )
        assert resp.status_code == 200
        saved_order: Order = mock_save.call_args[0][0]
        assert saved_order.board.status == "cancelado"

    def test_cancelled_existing_order_appends_history(self):
        """Cancelling an existing preparando order should append a cancelado entry."""
        existing = _make_order(
            board=_make_board(
                status="preparando",
                history=[
                    {"status": "nuevo", "at": _CREATED_AT},
                    {"status": "preparando", "at": _CREATED_AT},
                ],
            )
        )
        payload = self._minimal_payload()
        payload["id"] = 105100000  # same as _GID
        body = json.dumps(payload).encode()
        with (
            patch("api.orders.SHOPIFY_WEBHOOK_SECRET", self._SECRET),
            patch("api.orders._load_order", new=AsyncMock(return_value=existing)),
            patch("api.orders._save_order", new=AsyncMock()) as mock_save,
            patch("api.orders._load_overrides", new=AsyncMock(return_value={})),
            patch("api.orders._enrich_line_images", new=AsyncMock()),
        ):
            resp = client.post(
                "/webhooks/shopify/orders",
                content=body,
                headers={
                    "Content-Type": "application/json",
                    "X-Shopify-Hmac-Sha256": self._sign(body),
                    "X-Shopify-Topic": "orders/cancelled",
                },
            )
        assert resp.status_code == 200
        saved: Order = mock_save.call_args[0][0]
        assert saved.board.status == "cancelado"
        statuses = [h.status for h in saved.board.history]
        assert statuses[-1] == "cancelado"
        assert "preparando" in statuses


# ===========================================================================
# GET /orders and POST /orders/backfill — basic smoke tests
# ===========================================================================


class TestEndpointSmoke:
    def test_list_orders_returns_array(self):
        order = _make_order()
        with patch("api.orders._list_orders", new=AsyncMock(return_value=[order])):
            resp = client.get("/orders")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, list)
        assert data[0]["id"] == _GID

    def test_list_orders_empty(self):
        with patch("api.orders._list_orders", new=AsyncMock(return_value=[])):
            resp = client.get("/orders")
        assert resp.status_code == 200
        assert resp.json() == []

    def test_backfill_returns_upserted_count(self):
        with patch("api.orders._backfill_orders", new=AsyncMock(return_value=12)):
            resp = client.post("/orders/backfill")
        assert resp.status_code == 200
        assert resp.json() == {"upserted": 12}

    def test_api_key_enforced_when_set(self):
        with (
            patch("api.orders.ORDERS_API_KEY", "secret123"),
            patch("api.orders._list_orders", new=AsyncMock(return_value=[])),
        ):
            # No key → 401
            resp = client.get("/orders")
            assert resp.status_code == 401
            # Wrong key → 401
            resp = client.get("/orders", headers={"X-API-Key": "wrong"})
            assert resp.status_code == 401
            # Correct key → 200
            resp = client.get("/orders", headers={"X-API-Key": "secret123"})
            assert resp.status_code == 200

    def test_api_key_not_enforced_when_unset(self):
        with (
            patch("api.orders.ORDERS_API_KEY", ""),
            patch("api.orders._list_orders", new=AsyncMock(return_value=[])),
        ):
            resp = client.get("/orders")
            assert resp.status_code == 200
