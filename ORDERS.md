# INFLORA Pedidos — Orders Board API

Backend for the kitchen-screen order board. Lives alongside the WhatsApp chatbot
in the same Vercel deployment (`api/orders.py` → mounted into `api/webhook.py`).

---

## New environment variables

| Variable | Required | Default | Description |
|---|---|---|---|
| `SHOPIFY_WEBHOOK_SECRET` | Yes (prod) | — | HMAC-SHA256 signing secret from Shopify webhook config |
| `ORDERS_API_KEY` | No | *(empty = disabled)* | Shared secret for `X-API-Key` header auth |
| `ORDERS_CORS_ORIGINS` | No | `http://localhost:5173` | Comma-separated allowed CORS origins |
| `ORDERS_WINDOW_DAYS` | No | `30` | Days of order history to fetch/serve |
| `SHOPIFY_DEFAULT_COUNTRY` | No | `MX` | ISO country code sent to Shopify on `shippingAddress` updates |

All existing Shopify vars (`SHOPIFY_STORE_DOMAIN`, `SHOPIFY_API_VERSION`,
`SHOPIFY_CLIENT_ID`, `SHOPIFY_CLIENT_SECRET`, `SHOPIFY_ADMIN_TOKEN`) are reused.

---

## Running locally

```bash
# Install production deps
pip install -r requirements.txt

# Install test deps
pip install -r requirements-dev.txt

# Copy and fill in env vars
cp .env.example .env

# Start the dev server (Uvicorn reads api.webhook:app from pyproject.toml)
uvicorn api.webhook:app --reload --port 8000
```

The board API is now available at `http://localhost:8000/orders`.

---

## Running tests

```bash
pytest tests/test_orders.py -v
```

No real Redis or Shopify calls are made. All external I/O is mocked.

---

## Registering Shopify webhooks

Go to **Shopify Admin → Settings → Notifications → Webhooks** (or use the Admin API).

Create three webhooks pointing to your deployed backend:

| Event | URL |
|---|---|
| `orders/create` | `https://<your-backend>/webhooks/shopify/orders` |
| `orders/updated` | `https://<your-backend>/webhooks/shopify/orders` |
| `orders/cancelled` | `https://<your-backend>/webhooks/shopify/orders` |

Format: **JSON**. After saving, copy the **Signing secret** shown in the UI and
set it as `SHOPIFY_WEBHOOK_SECRET` in your Vercel environment variables.

### Via Shopify Admin API (scripted)

```bash
curl -X POST "https://<store>.myshopify.com/admin/api/2025-01/webhooks.json" \
  -H "X-Shopify-Access-Token: <token>" \
  -H "Content-Type: application/json" \
  -d '{
    "webhook": {
      "topic": "orders/create",
      "address": "https://<your-backend>/webhooks/shopify/orders",
      "format": "json"
    }
  }'
```

Repeat for `orders/updated` and `orders/cancelled`.

---

## Backfill

On first deploy the Redis store is empty. Trigger a backfill:

```bash
curl -X POST "https://<your-backend>/orders/backfill?force=true" \
  -H "X-API-Key: <ORDERS_API_KEY>"   # omit header if ORDERS_API_KEY is unset
```

Subsequent cold starts auto-backfill at most once every 30 minutes (Redis lock).
Use `?force=true` to bypass the cooldown at any time.

---

## Enabling auth on the frontend

Currently the frontend sends no credentials. When you're ready to lock down the API:

1. Set `ORDERS_API_KEY=<random secret>` in Vercel environment variables.
2. Set the same value as `VITE_API_KEY=<same secret>` in the frontend.
3. The frontend must add `X-API-Key: <value>` to every `GET /orders` and
   `PATCH /orders/{id}` request (one header, e.g. in a shared `fetch` wrapper).

---

## curl examples

Replace `BASE=https://<your-backend>` and `KEY=<ORDERS_API_KEY>` as needed.
Omit `-H "X-API-Key: ..."` if `ORDERS_API_KEY` is not set.

### GET /orders

```bash
curl "$BASE/orders" \
  -H "X-API-Key: $KEY"
```

Returns a JSON array of `Order` objects, newest first.

### PATCH /orders/{id} — change status

```bash
# URL-encode the GID slashes
ORDER_ID="gid%3A%2F%2Fshopify%2FOrder%2F105100000"

curl -X PATCH "$BASE/orders/$ORDER_ID" \
  -H "X-API-Key: $KEY" \
  -H "Content-Type: application/json" \
  -d '{"board": {"status": "preparando"}}'
```

Returns the full updated `Order`. The status change is appended to `board.history`.

### PATCH /orders/{id} — dismiss an order

```bash
curl -X PATCH "$BASE/orders/$ORDER_ID" \
  -H "X-API-Key: $KEY" \
  -H "Content-Type: application/json" \
  -d '{"board": {"dismissed": true}}'
```

### PATCH /orders/{id} — update delivery address (also writes to Shopify)

```bash
curl -X PATCH "$BASE/orders/$ORDER_ID" \
  -H "X-API-Key: $KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "shipping_address": {
      "name": "Carlos López",
      "address1": "Carrera 50 #80-10",
      "address2": "Apto 301",
      "city": "Medellín",
      "province": "Antioquia",
      "phone": "+573001234567"
    }
  }'
```

### PATCH /orders/{id} — update note_attributes (delivery details)

```bash
curl -X PATCH "$BASE/orders/$ORDER_ID" \
  -H "X-API-Key: $KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "note_attributes": [
      {"name": "Fecha de entrega", "value": "2024-12-25"},
      {"name": "Franja horaria",   "value": "10:00-12:00"},
      {"name": "Mensaje de tarjeta", "value": "Feliz Navidad"}
    ]
  }'
```

### POST /orders/backfill

```bash
curl -X POST "$BASE/orders/backfill?force=true" \
  -H "X-API-Key: $KEY"
# → {"upserted": 47}
```

---

## Order shape (TypeScript reference)

```ts
type BoardStatus = 'nuevo'|'preparando'|'listo'|'en_camino'|'entregado'|'cancelado'

interface Order {
  id: string                 // Shopify GID "gid://shopify/Order/..."
  name: string               // "#1042"
  created_at: string         // ISO 8601
  financial_status: 'paid'|'pending'|'refunded'
  total_price: number        // unit: store currency (not string)
  currency: string           // "COP"
  note?: string
  tags: string[]
  customer: { first_name: string; last_name: string; email: string; phone: string }
  shipping_address: {
    name: string; address1: string; address2?: string
    city: string; province: string; phone: string
  }
  line_items: {
    id: string; title: string; variant_title?: string
    quantity: number; price: number; sku?: string; image_url?: string
  }[]
  note_attributes: { name: string; value: string }[]
  board: {
    status: BoardStatus
    dismissed: boolean
    internal_notes: string
    updated_at: string        // ISO 8601, always set to now on every PATCH
    history: { status: BoardStatus; at: string }[]
  }
}
```

### note_attributes key names (exact — do not rename)

| Key | Format | Example |
|---|---|---|
| `Fecha de entrega` | `YYYY-MM-DD` | `2024-12-25` |
| `Franja horaria` | `HH:MM-HH:MM` | `14:00-16:00` |
| `Mensaje de tarjeta` | free text | `Feliz cumpleaños` |

---

## Redis key layout

| Key | Type | Description |
|---|---|---|
| `board:order:{gid}` | string (JSON) | Full `Order` including `board` state |
| `board:orders` | sorted set | Score = `created_at` Unix timestamp, member = GID |
| `board:backfill:lock` | string | TTL 1800 s — prevents repeated cold-start backfills |
| `shopify:token` | string | Shared Shopify access token cache (also used by chatbot) |

---

## San Valentín mode

A board-wide switch (set from the web app's Ajustes) that counts the work per product.

| Method | Path | Body | Response |
|---|---|---|---|
| GET / PUT | `/board/settings` | `{ valentine_mode }` | `{ valentine_mode, updated_at, updated_by, now }` |
| GET | `/board/changes?since=<unix s>` | – | `{ cursor, valentine_mode, orders }` |
| POST | `/board/production` | `{ delta: 1 \| -1, candidates: [{ order_id, line_item_id }] }` | `{ order, line_item_id, stale }` |

Units made are kept per line item in `board.items[id].made`; a line with all its units is `listo`.
Every order write takes a short per-order Redis lock. Each open screen polls `/board/changes` every 8 s while the mode is on.
