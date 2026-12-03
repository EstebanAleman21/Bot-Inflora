"""
INFLORA Pedidos — Orders Board API
====================================
Standalone FastAPI router for the kitchen-screen orders board.
Completely independent from the WhatsApp chatbot in webhook.py.
Only the FastAPI app instance (defined in webhook.py) is shared.

Endpoints
---------
  GET  /orders                     List recent orders (reads Redis only, never Shopify)
  PATCH /orders/{id}               Partial update; saved locally only (never written to Shopify)
  POST /webhooks/shopify/orders    Shopify webhook (orders/create, updated, cancelled)
  POST /orders/backfill            On-demand / startup Shopify → Redis sync

New environment variables (also listed in .env.example):
  SHOPIFY_WEBHOOK_SECRET   HMAC-SHA256 secret set in Shopify webhook config
  ORDERS_API_KEY           Optional X-API-Key header secret (auth disabled if unset)
  ORDERS_CORS_ORIGINS      Comma-separated allowed CORS origins (added in webhook.py)
  ORDERS_WINDOW_DAYS       Days of history to fetch/serve (default 30)
"""
from __future__ import annotations

import asyncio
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

ORDERS_API_KEY: str = os.getenv("ORDERS_API_KEY", "")
ORDERS_WINDOW_DAYS: int = int(os.getenv("ORDERS_WINDOW_DAYS", "30"))
# How far back to look in Shopify when backfilling — intentionally wider than the
# display window so orders created weeks ago but scheduled for today are found.
ORDERS_BACKFILL_DAYS: int = int(os.getenv("ORDERS_BACKFILL_DAYS", "30"))

SHOPIFY_GQL_URL = f"https://{SHOPIFY_DOMAIN}/admin/api/{SHOPIFY_VERSION}/graphql.json"

_STATUS_FLOW = ["nuevo", "preparando", "listo", "en_camino", "entregado"]  # least → most advanced

VALID_STATUSES: frozenset[str] = frozenset(
    {"nuevo", "preparando", "listo", "en_camino", "entregado", "cancelado"}
)

# Redis keys
_ORDERS_ZSET = "board:orders"       # sorted set: score = created_at unix ts, member = GID
_ORDER_PREFIX = "board:order:"      # + GID  →  full Order JSON
_BACKFILL_LOCK = "board:backfill:lock"
_BACKFILL_LOCK_TTL = 1800           # 30 min
_LIST_CACHE = "board:orders:list"   # serialised list; invalidated on any write
_LIST_CACHE_TTL = 120               # seconds — no frontend polling, 2 min is plenty

# ---------------------------------------------------------------------------
# Redis singleton  (fully independent from webhook.py's _redis)
# ---------------------------------------------------------------------------

_redis: Redis | None = None


def _get_redis() -> Redis:
    global _redis
    if _redis is None:
        url = (
            os.getenv("UPSTASH_REDIS_BACKUP_URL")              # new backup database
            or os.getenv("UPSTASH_REDIS_REST_KV_REST_API_URL")
            or os.getenv("UPSTASH_REDIS_REST_URL", "")
        )
        token = (
            os.getenv("UPSTASH_REDIS_BACKUP_TOKEN")
            or os.getenv("UPSTASH_REDIS_REST_KV_REST_API_TOKEN")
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


class ItemState(BaseModel):
    """Per-product progress inside a multi-item order (keyed by line item id)."""
    status: BoardStatus
    line_pos: Optional[float] = None   # position of THIS item in the Fila


class ItemPatch(BaseModel):
    status: Optional[BoardStatus] = None
    line_pos: Optional[float] = None   # negative = take the item out of the line


class BoardState(BaseModel):
    status: BoardStatus
    dismissed: bool
    internal_notes: str
    updated_at: str
    history: list[HistoryEntry]
    line_pos: Optional[float] = None   # position in the "Fila" (next-up line); None = not in line, lower = sooner
    items: dict[str, ItemState] = {}   # per-item status/Fila; empty = every item follows the order status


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
    product_tags: list[str] = []   # Shopify product tags, e.g. 'tarjeta cuidado: orquidea'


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
    line_pos: Optional[float] = None   # send a negative number to take the order out of the line
    items: Optional[dict[str, ItemPatch]] = None   # per line item id; order status is re-derived (least advanced item)


class OrderPatch(BaseModel):
    board: Optional[BoardPatch] = None
    shipping_address: Optional[ShippingAddress] = None
    note_attributes: Optional[list[NoteAttribute]] = None
    note: Optional[str] = None
    tags: Optional[list[str]] = None   # full replacement (e.g. 'Ruta: 2', 'Entrega: 2026-11-30')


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
        # Prefer the VARIANT's own picture, then the line item's image, then the
        # product's featured ("general") image as a last resort.
        img = (
            variant.get("image")
            or li.get("image")
            or (variant.get("product") or {}).get("featuredImage")
            or {}
        )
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
                product_tags=list((variant.get("product") or {}).get("tags") or []),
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


def _delivery_ts(order: Order) -> float:
    """
    Return the delivery date as a Unix timestamp so the ZSET is indexed by when
    the order needs to be fulfilled, not when it was placed.

    Priority:
      1. note_attributes key 'DATE'  (set by the WhatsApp bot, format YYYY-MM-DD)
      2. tag starting with 'Entrega:'  (set by the board web app)
      3. created_at as a fallback
    """
    for attr in order.note_attributes:
        if attr.name == "DATE" and attr.value:
            try:
                return datetime.strptime(attr.value, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
            except ValueError:
                pass
    for tag in order.tags:
        if tag.strip().lower().startswith("entrega:"):
            date_str = tag.split(":", 1)[1].strip()
            try:
                return datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
            except ValueError:
                pass
    return _to_ts(order.created_at)


async def _save_order(order: Order) -> None:
    redis = _get_redis()
    await redis.set(_order_key(order.id), json.dumps(order.model_dump()))
    await redis.zadd(_ORDERS_ZSET, {order.id: _delivery_ts(order)})
    await redis.delete(_LIST_CACHE)  # invalidate list cache


async def _load_order(gid: str) -> Order | None:
    raw = await _get_redis().get(_order_key(gid))
    if not raw:
        return None
    data = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    return Order(**data)


async def _list_orders(window_days: int = ORDERS_WINDOW_DAYS) -> list[Order]:
    redis = _get_redis()

    # Cache hit: 1 GET instead of N+1
    cached = await redis.get(_LIST_CACHE)
    if cached:
        raw_list = json.loads(cached) if isinstance(cached, (str, bytes)) else cached
        return [Order(**o) for o in raw_list]

    min_ts = (datetime.now(timezone.utc) - timedelta(days=window_days)).timestamp()
    gids = await redis.zrangebyscore(_ORDERS_ZSET, min_ts, "+inf")
    if not gids:
        return []

    # Batch fetch: 1 MGET instead of N individual GETs
    keys = [_order_key(str(gid)) for gid in gids]
    raws = await redis.mget(*keys)

    orders: list[Order] = []
    for raw in raws:
        if not raw:
            continue
        data = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
        orders.append(Order(**data))

    orders.sort(key=lambda o: o.created_at, reverse=True)

    await redis.set(_LIST_CACHE, json.dumps([o.model_dump() for o in orders]), ex=_LIST_CACHE_TTL)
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
        cancelledAt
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
              variant { sku image { url } product { featuredImage { url } tags } }
            }
          }
        }
      }
    }
  }
}
"""


async def _upsert_node(node: dict) -> None:
    """Map a Shopify GQL order node, keep board state + local overrides, mark cancelled, save."""
    existing = await _load_order(node["id"])
    order = _shopify_node_to_order(
        node,
        existing_board=existing.board.model_dump() if existing else None,
    )
    order = _apply_overrides(order, await _load_overrides(order.id))

    # Shopify says it is cancelled but the board doesn't know yet (missed webhook).
    if node.get("cancelledAt") and order.board.status != "cancelado":
        now = datetime.now(timezone.utc).isoformat()
        order.board = BoardState(
            status="cancelado",
            dismissed=order.board.dismissed,
            internal_notes=order.board.internal_notes,
            updated_at=now,
            history=list(order.board.history) + [HistoryEntry(status="cancelado", at=now)],
            line_pos=order.board.line_pos,
            items=order.board.items,
        )
    await _save_order(order)


async def _fetch_and_upsert(shopify_query: str, max_pages: int = 20) -> int:
    """Page through Shopify orders matching `shopify_query` and upsert them. Returns the count."""
    cursor: str | None = None
    upserted = 0
    for _ in range(max_pages):
        variables: dict[str, Any] = {"query": shopify_query}
        if cursor:
            variables["cursor"] = cursor
        resp = await _gql(_ORDERS_GQL_QUERY, variables)
        if resp.get("errors"):   # GraphQL returns HTTP 200 even for a bad query/search
            raise RuntimeError(f"Shopify GraphQL errors: {resp['errors']}")
        orders_data = (resp.get("data") or {}).get("orders") or {}
        for edge in orders_data.get("edges") or []:
            await _upsert_node(edge["node"])
            upserted += 1
        page_info = orders_data.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            break
        cursor = page_info.get("endCursor")
    return upserted


async def _backfill_orders(force: bool = False) -> int:
    """
    Full sync of the whole window (default 30 days). Manual: POST /orders/backfill.
    Protected by a 30 min Redis lock unless force=True. Returns the number of orders upserted.
    """
    redis = _get_redis()

    if not force:
        lock = await redis.get(_BACKFILL_LOCK)
        if lock:
            log.info("orders backfill skipped — lock active")
            return 0

    cutoff = (datetime.now(timezone.utc) - timedelta(days=ORDERS_BACKFILL_DAYS)).strftime("%Y-%m-%d")
    try:
        upserted = await _fetch_and_upsert(f"created_at:>={cutoff}")
    except Exception as exc:
        log.error("orders backfill Shopify error: %s", exc)
        return 0

    await redis.set(_BACKFILL_LOCK, "1", ex=_BACKFILL_LOCK_TTL)
    await redis.set(_SYNC_AT, datetime.now(timezone.utc).isoformat())
    log.info("orders backfill complete — %d orders upserted", upserted)
    return upserted


_SYNC_LOCK = "board:sync:lock"   # at most one incremental sync per interval
_SYNC_AT = "board:sync:at"       # ISO time of the last successful sync
_SYNC_INTERVAL = 600             # 10 minutes — Shopify webhooks cover real-time; this is just a safety net
_SYNC_BUDGET = 8.0               # seconds; stay under the serverless time limit


async def _sync_recent(force: bool = False) -> int:
    """
    Incremental sync: only orders changed since the last successful sync (10 min overlap).
    Runs at most once per _SYNC_INTERVAL unless force=True. Never raises.
    """
    redis = _get_redis()
    try:
        if force:
            await redis.set(_SYNC_LOCK, "1", ex=_SYNC_INTERVAL)
        elif not await redis.set(_SYNC_LOCK, "1", ex=_SYNC_INTERVAL, nx=True):
            return 0   # someone synced in the last 5 minutes

        started = datetime.now(timezone.utc)
        last = await redis.get(_SYNC_AT)
        if last:
            since = datetime.fromisoformat(str(last)) - timedelta(minutes=10)
        else:
            since = started - timedelta(days=2)    # first ever run: keep it small
        since = max(since, started - timedelta(days=ORDERS_WINDOW_DAYS))

        n = await asyncio.wait_for(
            # Shopify search syntax: values containing ':' (timestamps) must be quoted.
            _fetch_and_upsert("updated_at:>='" + since.strftime("%Y-%m-%dT%H:%M:%SZ") + "'"),
            timeout=_SYNC_BUDGET,
        )
        await redis.set(_SYNC_AT, started.isoformat())
        log.info("orders sync — %d orders upserted", n)
        return n
    except Exception as exc:   # includes timeouts; the next sync repeats from the same point
        log.error("orders sync failed: %s", exc)
        return 0


# ---------------------------------------------------------------------------
# Local overrides  (edits made in the board web app)
# ---------------------------------------------------------------------------
# The board NEVER writes to Shopify. Edits made in the web app (address, note,
# delivery attributes, route / delivery tags) are stored here and re-applied on
# top of Shopify data every time an order is synced (webhook or backfill), so a
# later Shopify update can't wipe them.

_OVERRIDE_PREFIX = "board:override:"      # + GID -> JSON
_APP_TAG_PREFIXES = ("ruta:", "entrega:")  # tags the web app manages


def _is_app_tag(tag: str) -> bool:
    return tag.strip().lower().startswith(_APP_TAG_PREFIXES)


async def _load_overrides(gid: str) -> dict:
    raw = await _get_redis().get(f"{_OVERRIDE_PREFIX}{gid}")
    if not raw:
        return {}
    return json.loads(raw) if isinstance(raw, (str, bytes)) else dict(raw)


async def _save_overrides(gid: str, ov: dict) -> None:
    await _get_redis().set(f"{_OVERRIDE_PREFIX}{gid}", json.dumps(ov))


def _apply_overrides(order: Order, ov: dict) -> Order:
    """Layer web-app edits on top of a freshly synced Shopify order."""
    if not ov:
        return order
    if ov.get("shipping_address") is not None:
        order.shipping_address = ShippingAddress(**ov["shipping_address"])
    if "note" in ov:
        order.note = ov["note"]
    if ov.get("note_attributes"):
        attrs = {a.name: a.value for a in order.note_attributes}
        attrs.update(ov["note_attributes"])
        order.note_attributes = [NoteAttribute(name=k, value=v) for k, v in attrs.items()]
    if ov.get("app_tags") is not None:
        order.tags = [t for t in order.tags if not _is_app_tag(t)] + list(ov["app_tags"])
    return order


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
    sync: bool = False,
    x_api_key: str | None = Header(default=None),
) -> list[Order]:
    """
    Return all orders within the configured window (default 30 days), newest first.

    Served from Redis. Before answering, an incremental Shopify sync runs at most once
    every 5 minutes (so opening or polling the board catches orders a webhook missed).
    ?sync=true (the Refresh button) forces the sync right now.
    """
    _require_api_key(x_api_key)
    await _sync_recent(force=sync)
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
    shipping_address / note_attributes / note / tags → saved as local overrides
                   in Redis and re-applied on every Shopify sync. NOTHING is
                   written to Shopify from this endpoint.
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
        items = dict(order.board.items)
        new_status: BoardStatus = bp.status or order.board.status  # type: ignore[assignment]

        if bp.items:
            # Per-item change: materialize every item (they inherit the order status), merge,
            # then the order status becomes the least advanced item.
            for li in order.line_items:
                items.setdefault(li.id, ItemState(status=order.board.status))
            for iid, ip in bp.items.items():
                cur = items.get(iid)
                if cur is None:
                    continue
                items[iid] = ItemState(
                    status=ip.status or cur.status,
                    line_pos=(
                        (None if ip.line_pos < 0 else ip.line_pos)
                        if ip.line_pos is not None
                        else cur.line_pos
                    ),
                )
            if not bp.status and order.board.status != "cancelado":
                flow = [s_ for s_ in _STATUS_FLOW if any(i.status == s_ for i in items.values())]
                if flow:
                    new_status = flow[0]  # type: ignore[assignment]
        elif bp.status and items:
            # Order-level status change (edit modal): every item follows it.
            items = {k: ItemState(status=bp.status, line_pos=v.line_pos) for k, v in items.items()}

        new_history = list(order.board.history)
        if new_status != order.board.status:
            new_history.append(HistoryEntry(status=new_status, at=now))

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
            line_pos=(
                (None if bp.line_pos < 0 else bp.line_pos)
                if bp.line_pos is not None
                else order.board.line_pos
            ),
            items=items,
        )
    else:
        # spec: always set updated_at
        order.board = BoardState(
            status=order.board.status,
            dismissed=order.board.dismissed,
            internal_notes=order.board.internal_notes,
            updated_at=now,
            history=list(order.board.history),
            line_pos=order.board.line_pos,
            items=order.board.items,
        )

    # -- Delivery fields: saved locally only (never sent to Shopify) -------
    ov = await _load_overrides(order_id)
    changed = False
    if patch.shipping_address is not None:
        order.shipping_address = patch.shipping_address
        ov["shipping_address"] = patch.shipping_address.model_dump()
        changed = True
    if patch.note is not None:
        order.note = patch.note
        ov["note"] = patch.note
        changed = True
    if patch.note_attributes is not None:
        before = {a.name: a.value for a in order.note_attributes}
        diff = {a.name: a.value for a in patch.note_attributes if before.get(a.name) != a.value}
        order.note_attributes = patch.note_attributes
        if diff:
            ov["note_attributes"] = {**ov.get("note_attributes", {}), **diff}
            changed = True
    if patch.tags is not None:
        order.tags = patch.tags
        ov["app_tags"] = [t for t in patch.tags if _is_app_tag(t)]
        changed = True
    if changed:
        await _save_overrides(order_id, ov)

    await _save_order(order)
    return order


_LINE_IMAGES_QUERY = """
query LineImages($id: ID!) {
  order(id: $id) {
    lineItems(first: 50) {
      edges {
        node {
          id
          image { url }
          variant { image { url } product { featuredImage { url } tags } }
        }
      }
    }
  }
}
"""


async def _enrich_line_images(node: dict) -> None:
    """REST webhooks carry no images: look up variant images and merge them into the node."""
    try:
        resp = await _gql(_LINE_IMAGES_QUERY, {"id": node["id"]})
        edges = (((resp.get("data") or {}).get("order") or {}).get("lineItems") or {}).get("edges") or []
        by_id = {e["node"]["id"]: e["node"] for e in edges}
        for edge in node["lineItems"]["edges"]:
            li = edge["node"]
            found = by_id.get(li["id"])
            if found:
                li["image"] = found.get("image") or {}
                li["variant"] = {**(li.get("variant") or {}), **(found.get("variant") or {})}
    except Exception as exc:  # never fail the webhook over a picture
        log.warning("line image lookup failed for %s: %s", node.get("id"), exc)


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
    await _enrich_line_images(node)
    gid = node["id"]

    existing = await _load_order(gid)
    existing_board: dict | None = existing.board.model_dump() if existing else None

    order = _shopify_node_to_order(node, existing_board=existing_board)
    order = _apply_overrides(order, await _load_overrides(order.id))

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
            line_pos=order.board.line_pos,
            items=order.board.items,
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
