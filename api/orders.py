"""
INFLORA Pedidos — Orders Board API
====================================
Standalone FastAPI router for the kitchen-screen orders board.
Completely independent from the WhatsApp chatbot in webhook.py.
Only the FastAPI app instance (defined in webhook.py) is shared.

Endpoints
---------
  GET  /orders                     List recent orders (reads Redis only, never Shopify)
  PATCH /orders/{id}               Partial update; writes delivery fields back to Shopify
  POST /webhooks/shopify/orders    Shopify webhook (orders/create, updated, cancelled)
  POST /orders/backfill            On-demand / startup Shopify → Redis sync

New environment variables (also listed in .env.example):
  SHOPIFY_WEBHOOK_SECRET   HMAC-SHA256 secret set in Shopify webhook config
  ORDERS_API_KEY           Optional X-API-Key header secret (auth disabled if unset)
  ORDERS_CORS_ORIGINS      Comma-separated allowed CORS origins (added in webhook.py)
  ORDERS_WINDOW_DAYS       Days of history to fetch/serve (default 30)
  SHOPIFY_DEFAULT_COUNTRY  2-letter country code used when writing shippingAddress back
                           to Shopify (default MX — change to CO for Colombia, etc.)
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, Optional

import httpx
from fastapi import APIRouter, Header, HTTPException, Request, Response
from pydantic import BaseModel
from upstash_redis.asyncio import Redis

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Config  (reads same env vars as webhook.py for Shopify; adds its own)
# ---------------------------------------------------------------------------

SHOPIFY_DOMAIN: str = os.getenv("SHOPIFY_STORE_DOMAIN", "")
SHOPIFY_VERSION: str = os.getenv("SHOPIFY_API_VERSION", "2025-01")
SHOPIFY_CLIENT_ID: str = os.getenv("SHOPIFY_CLIENT_ID", "")
SHOPIFY_CLIENT_SECRET: str = os.getenv("SHOPIFY_CLIENT_SECRET", "")
SHOPIFY_STATIC_TOKEN: str = os.getenv("SHOPIFY_ADMIN_TOKEN", "")
SHOPIFY_WEBHOOK_SECRET: str = os.getenv("SHOPIFY_WEBHOOK_SECRET", "")
SHOPIFY_DEFAULT_COUNTRY: str = os.getenv("SHOPIFY_DEFAULT_COUNTRY", "MX")

ORDERS_API_KEY: str = os.getenv("ORDERS_API_KEY", "")
ORDERS_WINDOW_DAYS: int = int(os.getenv("ORDERS_WINDOW_DAYS", "30"))

SHOPIFY_GQL_URL = f"https://{SHOPIFY_DOMAIN}/admin/api/{SHOPIFY_VERSION}/graphql.json"

VALID_STATUSES: frozenset[str] = frozenset(
    {"nuevo", "preparando", "listo", "en_camino", "entregado", "cancelado"}
)

# Redis keys
_ORDERS_ZSET = "board:orders"       # sorted set: score = created_at unix ts, member = GID
_ORDER_PREFIX = "board:order:"      # + GID  →  full Order JSON
_BACKFILL_LOCK = "board:backfill:lock"
_BACKFILL_LOCK_TTL = 1800           # 30 min

# ---------------------------------------------------------------------------
# Redis singleton  (fully independent from webhook.py's _redis)
# ---------------------------------------------------------------------------

_redis: Redis | None = None


def _get_redis() -> Redis:
    global _redis
    if _redis is None:
        url = (
            os.getenv("UPSTASH_REDIS_REST_KV_REST_API_URL")
            or os.getenv("UPSTASH_REDIS_REST_URL", "")
        )
        token = (
            os.getenv("UPSTASH_REDIS_REST_KV_REST_API_TOKEN")
            or os.getenv("UPSTASH_REDIS_REST_TOKEN", "")
        )
        _redis = Redis(url=url, token=token)
    return _redis


# ---------------------------------------------------------------------------
# Shopify GQL client  (independent from webhook.py's _shopify_gql)
# Shares the "shopify:token" Redis cache key so both modules reuse the same
# access token without fighting over refresh.
# ---------------------------------------------------------------------------

async def _shopify_token() -> str:
    """Return a valid Shopify Admin API access token."""
    if SHOPIFY_STATIC_TOKEN:
        return SHOPIFY_STATIC_TOKEN

    redis = _get_redis()
    cached = await redis.get("shopify:token")   # shared cache with webhook.py
    if cached:
        return str(cached)

    token_url = f"https://{SHOPIFY_DOMAIN}/admin/oauth/access_token"
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(
            token_url,
            data={
                "client_id": SHOPIFY_CLIENT_ID,
                "client_secret": SHOPIFY_CLIENT_SECRET,
                "grant_type": "client_credentials",
            },
        )
        resp.raise_for_status()
        data = resp.json()

    token: str = data["access_token"]
    ttl = int(data.get("expires_in", 86400)) - 60
    await redis.set("shopify:token", token, ex=ttl)
    return token


async def _gql(query: str, variables: dict[str, Any] | None = None) -> dict:
    """Execute a Shopify Admin GraphQL request."""
    token = await _shopify_token()
    payload: dict[str, Any] = {"query": query}
    if variables:
        payload["variables"] = variables

    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            SHOPIFY_GQL_URL,
            json=payload,
            headers={
                "X-Shopify-Access-Token": token,
                "Content-Type": "application/json",
            },
        )
        resp.raise_for_status()
        return resp.json()


# ---------------------------------------------------------------------------
# Pydantic models  (Order shape the frontend expects — snake_case throughout)
# ---------------------------------------------------------------------------

BoardStatus = Literal["nuevo", "preparando", "listo", "en_camino", "entregado", "cancelado"]


class HistoryEntry(BaseModel):
    status: BoardStatus
    at: str


class BoardState(BaseModel):
    status: BoardStatus
    dismissed: bool
    internal_notes: str
    updated_at: str
    history: list[HistoryEntry]


class Customer(BaseModel):
    first_name: str
    last_name: str
    email: str
    phone: str


class ShippingAddress(BaseModel):
    name: str
    address1: str
    address2: Optional[str] = None
    city: str
    province: str
    phone: str


class LineItem(BaseModel):
    id: str
    title: str
    variant_title: Optional[str] = None
    quantity: int
    price: float          # unit price
    sku: Optional[str] = None
    image_url: Optional[str] = None


class NoteAttribute(BaseModel):
    name: str
    value: str


class Order(BaseModel):
    id: str               # Shopify GID e.g. "gid://shopify/Order/105100000"
    name: str             # "#1042"
    created_at: str       # ISO 8601
    financial_status: Literal["paid", "pending", "refunded"]
    total_price: float
    currency: str
    note: Optional[str] = None
    tags: list[str]
    customer: Customer
    shipping_address: ShippingAddress
    line_items: list[LineItem]
    note_attributes: list[NoteAttribute]
    board: BoardState


# PATCH request bodies
class BoardPatch(BaseModel):
    status: Optional[BoardStatus] = None
    dismissed: Optional[bool] = None
    internal_notes: Optional[str] = None


class OrderPatch(BaseModel):
    board: Optional[BoardPatch] = None
    shipping_address: Optional[ShippingAddress] = None
    note_attributes: Optional[list[NoteAttribute]] = None
    note: Optional[str] = None


# ---------------------------------------------------------------------------
# Shopify → Order mapping
# ---------------------------------------------------------------------------

_FINANCIAL_STATUS_MAP: dict[str, Literal["paid", "pending", "refunded"]] = {
    "paid": "paid",
    "refunded": "refunded",
    "partially_refunded": "refunded",
    "pending": "pending",
    "authorized": "pending",
    "partially_paid": "pending",
    "voided": "pending",
}


def _map_financial_status(raw: str) -> Literal["paid", "pending", "refunded"]:
    return _FINANCIAL_STATUS_MAP.get((raw or "").lower(), "pending")


def _shopify_node_to_order(node: dict, existing_board: dict | None = None) -> Order:
    """
    Map a Shopify GraphQL order node to our Order shape.

    Pass existing_board (as a plain dict) to preserve board state on upserts.
    Leave it None for brand-new orders; they get board.status = 'nuevo'.
    """
    gid: str = node["id"]
    created_at: str = node.get("createdAt") or datetime.now(timezone.utc).isoformat()

    # Board ----------------------------------------------------------------
    if existing_board:
        board = BoardState(**existing_board)
    else:
        board = BoardState(
            status="nuevo",
            dismissed=False,
            internal_notes="",
            updated_at=created_at,
            history=[HistoryEntry(status="nuevo", at=created_at)],
        )

    # Customer -------------------------------------------------------------
    cust = node.get("customer") or {}
    customer = Customer(
        first_name=cust.get("firstName") or "",
        last_name=cust.get("lastName") or "",
        email=cust.get("email") or "",
        phone=cust.get("phone") or "",
    )

    # Shipping address -----------------------------------------------------
    sa = node.get("shippingAddress") or {}
    first = sa.get("firstName") or ""
    last = sa.get("lastName") or ""
    shipping_address = ShippingAddress(
        name=sa.get("name") or f"{first} {last}".strip(),
        address1=sa.get("address1") or "",
        address2=sa.get("address2") or None,
        city=sa.get("city") or "",
        province=sa.get("province") or "",
        phone=sa.get("phone") or "",   # never null — spec requires ""
    )

    # Line items -----------------------------------------------------------
    line_items: list[LineItem] = []
    for edge in (node.get("lineItems") or {}).get("edges", []):
        li = edge["node"]
        variant = li.get("variant") or {}
        # Prefer the line-item level image, fall back to variant image
        img = li.get("image") or variant.get("image") or {}
        line_items.append(
            LineItem(
                id=li["id"],
                title=li.get("title") or "",
                variant_title=li.get("variantTitle") or None,
                quantity=int(li.get("quantity") or 1),
                price=float(
                    (li.get("originalUnitPriceSet") or {})
                    .get("shopMoney", {})
                    .get("amount", "0")
                    or "0"
                ),
                sku=variant.get("sku") or None,
                image_url=img.get("url") or img.get("src") or None,
            )
        )

    # note_attributes (customAttributes in GQL) ----------------------------
    note_attributes = [
        NoteAttribute(name=a["key"], value=a.get("value") or "")
        for a in (node.get("customAttributes") or [])
    ]

    # Tags -----------------------------------------------------------------
    tags_raw = node.get("tags") or []
    if isinstance(tags_raw, str):
        tags: list[str] = [t.strip() for t in tags_raw.split(",") if t.strip()]
    else:
        tags = list(tags_raw)

    # Total price / currency -----------------------------------------------
    price_set = (node.get("totalPriceSet") or {}).get("shopMoney") or {}
    total_price = float(price_set.get("amount", "0") or "0")
    currency = price_set.get("currencyCode") or "COP"

    return Order(
        id=gid,
        name=node.get("name") or "",
        created_at=created_at,
        financial_status=_map_financial_status(
            node.get("displayFinancialStatus") or node.get("financialStatus") or "pending"
        ),
        total_price=total_price,
        currency=currency,
        note=node.get("note") or None,
        tags=tags,
        customer=customer,
        shipping_address=shipping_address,
        line_items=line_items,
        note_attributes=note_attributes,
        board=board,
    )


# ---------------------------------------------------------------------------
# Redis storage helpers
# ---------------------------------------------------------------------------

def _order_key(gid: str) -> str:
    return f"{_ORDER_PREFIX}{gid}"


def _to_ts(iso: str) -> float:
    """ISO 8601 → Unix timestamp (float). Falls back to 0 on error."""
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return 0.0


async def _save_order(order: Order) -> None:
    redis = _get_redis()
    await redis.set(_order_key(order.id), json.dumps(order.model_dump()))
    await redis.zadd(_ORDERS_ZSET, {order.id: _to_ts(order.created_at)})


async def _load_order(gid: str) -> Order | None:
    raw = await _get_redis().get(_order_key(gid))
    if not raw:
        return None
    data = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    return Order(**data)


async def _list_orders(window_days: int = ORDERS_WINDOW_DAYS) -> list[Order]:
    redis = _get_redis()
    min_ts = (datetime.now(timezone.utc) - timedelta(days=window_days)).timestamp()
    gids = await redis.zrangebyscore(_ORDERS_ZSET, min_ts, "+inf")
    if not gids:
        return []

    orders: list[Order] = []
    for gid in gids:
        order = await _load_order(str(gid))
        if order:
            orders.append(order)

    orders.sort(key=lambda o: o.created_at, reverse=True)
    return orders


# ---------------------------------------------------------------------------
# Shopify backfill  (paginated, cold-start + on-demand)
# ---------------------------------------------------------------------------

_ORDERS_GQL_QUERY = """
query FetchOrders($query: String!, $cursor: String) {
  orders(
    first: 50
    query: $query
    after: $cursor
    sortKey: CREATED_AT
    reverse: true
  ) {
    pageInfo { hasNextPage endCursor }
    edges {
      node {
        id
        name
        createdAt
        note
        tags
        displayFinancialStatus
        totalPriceSet { shopMoney { amount currencyCode } }
        customer { firstName lastName email phone }
        shippingAddress {
          name firstName lastName
          address1 address2
          city province phone
        }
        customAttributes { key value }
        lineItems(first: 20) {
          edges {
            node {
              id
              title
              variantTitle
              quantity
              originalUnitPriceSet { shopMoney { amount } }
              image { url }
              variant { sku image { url } }
            }
          }
        }
      }
    }
  }
}
"""


async def _backfill_orders(force: bool = False) -> int:
    """
    Fetch recent orders from Shopify Admin GQL API and upsert them into Redis.

    Protected by a Redis lock (TTL 30 min) to avoid hammering Shopify on every
    Vercel cold start. Pass force=True to bypass the lock (POST /orders/backfill).
    Returns the number of orders upserted.
    """
    redis = _get_redis()

    if not force:
        lock = await redis.get(_BACKFILL_LOCK)
        if lock:
            log.info("orders backfill skipped — lock active")
            return 0

    cutoff = (
        datetime.now(timezone.utc) - timedelta(days=ORDERS_WINDOW_DAYS)
    ).strftime("%Y-%m-%d")
    shopify_query = f"created_at:>={cutoff}"

    cursor: str | None = None
    upserted = 0

    while True:
        variables: dict[str, Any] = {"query": shopify_query}
        if cursor:
            variables["cursor"] = cursor

        try:
            resp = await _gql(_ORDERS_GQL_QUERY, variables)
        except Exception as exc:
            log.error("orders backfill Shopify error: %s", exc)
            break

        orders_data = (resp.get("data") or {}).get("orders") or {}
        for edge in orders_data.get("edges") or []:
            node = edge["node"]
            existing = await _load_order(node["id"])
            order = _shopify_node_to_order(
                node,
                existing_board=existing.board.model_dump() if existing else None,
            )
            await _save_order(order)
            upserted += 1

        page_info = orders_data.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            break
        cursor = page_info.get("endCursor")

    await redis.set(_BACKFILL_LOCK, "1", ex=_BACKFILL_LOCK_TTL)
    log.info("orders backfill complete — %d orders upserted", upserted)
    return upserted


# ---------------------------------------------------------------------------
# Shopify orderUpdate mutation  (writes delivery fields back to Shopify)
# ---------------------------------------------------------------------------

_ORDER_UPDATE_MUTATION = """
mutation orderUpdate($input: OrderInput!) {
  orderUpdate(input: $input) {
    order { id name }
    userErrors { field message }
  }
}
"""


async def _push_to_shopify(
    gid: str,
    shipping_address: ShippingAddress | None,
    note_attributes: list[NoteAttribute] | None,
    note: str | None,
) -> None:
    """
    Write delivery fields back to Shopify via orderUpdate.
    board state is intentionally NOT written to Shopify.
    Raises ValueError if Shopify returns userErrors.
    """
    inp: dict[str, Any] = {"id": gid}

    if shipping_address is not None:
        name_parts = (shipping_address.name or "").split(" ", 1)
        inp["shippingAddress"] = {
            "firstName": name_parts[0],
            "lastName": name_parts[1] if len(name_parts) > 1 else "",
            "address1": shipping_address.address1,
            "address2": shipping_address.address2 or "",
            "city": shipping_address.city,
            "province": shipping_address.province,
            "phone": shipping_address.phone,
            "country": SHOPIFY_DEFAULT_COUNTRY,
        }

    if note_attributes is not None:
        inp["customAttributes"] = [
            {"key": na.name, "value": na.value} for na in note_attributes
        ]

    if note is not None:
        inp["note"] = note

    if len(inp) == 1:   # only "id" — nothing to push
        return

    result = await _gql(_ORDER_UPDATE_MUTATION, {"input": inp})
    errors = (
        (result.get("data") or {})
        .get("orderUpdate", {})
        .get("userErrors") or []
    )
    if errors:
        raise ValueError(f"Shopify orderUpdate errors: {errors}")


# ---------------------------------------------------------------------------
# Auth helper
# ---------------------------------------------------------------------------

def _require_api_key(x_api_key: str | None) -> None:
    """Raise 401 if ORDERS_API_KEY is set and the header does not match."""
    if ORDERS_API_KEY and x_api_key != ORDERS_API_KEY:
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key")


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------

router = APIRouter(tags=["orders-board"])


@router.get("/orders", response_model=list[Order])
async def list_orders(
    x_api_key: str | None = Header(default=None),
) -> list[Order]:
    """
    Return all orders within the configured window (default 30 days), newest first.
    Reads from Redis only — never calls Shopify inline. Safe to poll every 20 s.
    """
    _require_api_key(x_api_key)
    return await _list_orders()


@router.patch("/orders/{order_id:path}", response_model=Order)
async def patch_order(
    order_id: str,
    patch: OrderPatch,
    x_api_key: str | None = Header(default=None),
) -> Order:
    """
    Partially update an order.

    board          → shallow merge; status change appends a history entry.
    shipping_address / note_attributes / note → wholesale replacement, also
                   written back to Shopify via orderUpdate so Shopify stays
                   the source of truth for delivery details.
    board.updated_at is always set to now.
    """
    _require_api_key(x_api_key)

    if patch.board and patch.board.status and patch.board.status not in VALID_STATUSES:
        raise HTTPException(status_code=422, detail=f"Invalid status: {patch.board.status!r}")

    order = await _load_order(order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="Order not found")

    now = datetime.now(timezone.utc).isoformat()

    # -- Board: shallow merge + history -----------------------------------
    if patch.board is not None:
        bp = patch.board
        new_status: BoardStatus = bp.status or order.board.status  # type: ignore[assignment]
        new_history = list(order.board.history)
        if bp.status and bp.status != order.board.status:
            new_history.append(HistoryEntry(status=bp.status, at=now))

        order.board = BoardState(
            status=new_status,
            dismissed=bp.dismissed if bp.dismissed is not None else order.board.dismissed,
            internal_notes=(
                bp.internal_notes
                if bp.internal_notes is not None
                else order.board.internal_notes
            ),
            updated_at=now,
            history=new_history,
        )
    else:
        # spec: always set updated_at
        order.board = BoardState(
            status=order.board.status,
            dismissed=order.board.dismissed,
            internal_notes=order.board.internal_notes,
            updated_at=now,
            history=list(order.board.history),
        )

    # -- Wholesale replacement of delivery fields -------------------------
    if patch.shipping_address is not None:
        order.shipping_address = patch.shipping_address
    if patch.note_attributes is not None:
        order.note_attributes = patch.note_attributes
    if patch.note is not None:
        order.note = patch.note

    # -- Write delivery fields back to Shopify ----------------------------
    if any(
        f is not None
        for f in (patch.shipping_address, patch.note_attributes, patch.note)
    ):
        try:
            await _push_to_shopify(
                order_id,
                patch.shipping_address,
                patch.note_attributes,
                patch.note,
            )
        except Exception as exc:
            # Log but don't fail: board state is saved regardless.
            # The delivery edit can be retried; we don't want the board to
            # appear broken just because Shopify was momentarily slow.
            log.error("Shopify orderUpdate failed for %s: %s", order_id, exc)

    await _save_order(order)
    return order


@router.post("/webhooks/shopify/orders", status_code=200)
async def shopify_order_webhook(request: Request) -> Response:
    """
    Receive Shopify orders/create, orders/updated, orders/cancelled webhooks.

    HMAC-SHA256 verification is enforced when SHOPIFY_WEBHOOK_SECRET is set.
    Returns 200 regardless (Shopify retries on non-2xx).
    """
    body = await request.body()

    # -- HMAC verification ------------------------------------------------
    if SHOPIFY_WEBHOOK_SECRET:
        hmac_header = request.headers.get("X-Shopify-Hmac-Sha256", "")
        computed = base64.b64encode(
            hmac.digest(SHOPIFY_WEBHOOK_SECRET.encode(), body, hashlib.sha256)
        ).decode()
        if not hmac.compare_digest(computed, hmac_header):
            log.warning("Shopify webhook HMAC mismatch")
            raise HTTPException(status_code=401, detail="Invalid HMAC signature")

    topic = request.headers.get("X-Shopify-Topic", "")
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    # -- Map REST webhook payload → GQL-shaped node -----------------------
    node = _rest_webhook_to_gql_node(payload)
    gid = node["id"]

    existing = await _load_order(gid)
    existing_board: dict | None = existing.board.model_dump() if existing else None

    order = _shopify_node_to_order(node, existing_board=existing_board)

    # -- Force cancelado on cancellation ----------------------------------
    if topic == "orders/cancelled" and order.board.status != "cancelado":
        now = datetime.now(timezone.utc).isoformat()
        new_history = list(order.board.history) + [
            HistoryEntry(status="cancelado", at=now)
        ]
        order.board = BoardState(
            status="cancelado",
            dismissed=order.board.dismissed,
            internal_notes=order.board.internal_notes,
            updated_at=now,
            history=new_history,
        )

    await _save_order(order)
    log.info("Shopify webhook %s processed — order %s", topic, order.name)
    return Response(status_code=200)


@router.post("/orders/backfill")
async def trigger_backfill(
    force: bool = False,
    x_api_key: str | None = Header(default=None),
) -> dict[str, int]:
    """
    Trigger a Shopify → Redis sync manually.
    Use ?force=true to bypass the 30-min cooldown lock.
    """
    _require_api_key(x_api_key)
    upserted = await _backfill_orders(force=force)
    return {"upserted": upserted}


# ---------------------------------------------------------------------------
# Shopify REST webhook payload → GQL-node adapter
# ---------------------------------------------------------------------------
# Shopify REST webhooks use snake_case and differ from GQL field names.
# We normalise here so _shopify_node_to_order() only needs one code path.

def _rest_webhook_to_gql_node(payload: dict) -> dict:
    numeric_id = payload.get("id", "")
    gid = f"gid://shopify/Order/{numeric_id}"

    # Shipping address
    sa = payload.get("shipping_address") or {}
    sa_name = sa.get("name") or (
        f"{sa.get('first_name', '')} {sa.get('last_name', '')}".strip()
    )

    # Line items
    line_item_edges = []
    for li in payload.get("line_items") or []:
        img = li.get("image") or {}
        line_item_edges.append({
            "node": {
                "id": f"gid://shopify/LineItem/{li.get('id', '')}",
                "title": li.get("title") or "",
                "variantTitle": li.get("variant_title") or None,
                "quantity": li.get("quantity") or 1,
                "originalUnitPriceSet": {
                    "shopMoney": {"amount": str(li.get("price") or "0")}
                },
                "image": {"url": img.get("src") or img.get("url") or ""},
                "variant": {
                    "sku": li.get("sku") or None,
                    "image": {},
                },
            }
        })

    # note_attributes → customAttributes
    custom_attrs = [
        {"key": a["name"], "value": a.get("value") or ""}
        for a in (payload.get("note_attributes") or [])
    ]

    # tags (REST = comma-separated string)
    tags_raw = payload.get("tags") or ""
    tags = (
        [t.strip() for t in tags_raw.split(",") if t.strip()]
        if isinstance(tags_raw, str)
        else tags_raw
    )

    # customer
    cust = payload.get("customer") or {}

    return {
        "id": gid,
        "name": payload.get("name") or "",
        "createdAt": payload.get("created_at") or datetime.now(timezone.utc).isoformat(),
        "displayFinancialStatus": payload.get("financial_status") or "pending",
        "totalPriceSet": {
            "shopMoney": {
                "amount": str(payload.get("total_price") or "0"),
                "currencyCode": payload.get("currency") or "COP",
            }
        },
        "note": payload.get("note") or None,
        "tags": tags,
        "customer": {
            "firstName": cust.get("first_name") or "",
            "lastName": cust.get("last_name") or "",
            "email": cust.get("email") or "",
            "phone": cust.get("phone") or "",
        },
        "shippingAddress": {
            "name": sa_name,
            "firstName": sa.get("first_name") or "",
            "lastName": sa.get("last_name") or "",
            "address1": sa.get("address1") or "",
            "address2": sa.get("address2") or None,
            "city": sa.get("city") or "",
            "province": sa.get("province") or "",
            "phone": sa.get("phone") or "",
        },
        "customAttributes": custom_attrs,
        "lineItems": {"edges": line_item_edges},
    }
