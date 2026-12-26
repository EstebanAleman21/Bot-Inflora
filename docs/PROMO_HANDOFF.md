# Promo WhatsApp bot: handoff

Owner: INFLORA (flower shop, Monterrey). Backend: this repo (`Bot-Inflora`, FastAPI on Vercel, state in Upstash Redis).
The kitchen order board (`Inflora-Mcpedidos`, React) was **not touched**.
Written 2026-12-26, after PRs #2 to #13 were merged to `main`.

## 1. What it is, and where it stands

A **separate WhatsApp number** (marketing) sends occasion reminders to past buyers:
for orders tagged `ocasion: cumpleaños` or `ocasion: aniversario`, the **buyer** (never the recipient) gets a marketing
template **3 days before the first anniversary of the delivery date**, with their first name as `{{1}}`.
Customers opt out with the template's **"Dejar de recibir mensajes"** button or by writing BAJA/STOP; that also
unsubscribes them from SMS marketing in Shopify.

| Piece | State |
|---|---|
| Consent, BAJA write-back, schedule (pull/preview), send job, cron, delivery statuses, redirect reply | built, merged, deployed |
| Meta side: number registered, app Live and subscribed, 11 templates + images approved | done |
| Test mode (sends to the owner's test numbers) | working; messages delivered with image |
| **Live sending** | **OFF** (`PROMO_SENDING_ENABLED` unset). Nothing can reach a customer until it is `on` |
| Delivery to customers | untested at scale; see section 9 |

## 2. Code map (`api/`)

| File | Purpose |
|---|---|
| `common/{config,redis_client,whatsapp,shopify}.py` | shared helpers (extracted from `webhook.py`/`orders.py`, which re-export the old names). `whatsapp.send_template` sends a template with optional header image |
| `promo/config.py` | env: `PROMO_WHATSAPP_*`, `PREFIX="promo:"`, `consent_mode()`, `free_text_mode()`, `orders_phone()` |
| `promo/optin.py` | `normalize_phone` (Mexican `81…`/`5281…`/`52181…` collapse to `52`+10 digits), `parse_keyword`, consent records |
| `promo/consent.py` | `decide(shop, local)`: newest explicit event wins; default **opt-out model** (no BAJA = sendable) |
| `promo/writeback.py` | BAJA -> Shopify `customerSmsMarketingConsentUpdate` (UNSUBSCRIBED) + retry queue |
| `promo/shopify_sync.py` | optional import of Shopify SMS consent (dry run by default) |
| `promo/occasions.py` | tag normalisation (`cumpleaños`=`cumpleanos`), delivery date, send date, clean first names |
| `promo/schedule.py` | Shopify order fetch, `build` (preview), `pull` (store), dedupe, phone choice, `phone_audit` |
| `promo/sender.py` | **send job** (test/live/dry), templates, images, cap, retries, status/log |
| `promo/delivery.py` | records Meta delivery statuses, joins them to orders |
| `promo/router.py` | `/api/promo/webhook` (verify + inbound), public image route `/promo/<file>` |
| `promo/admin.py` | admin API (below) + cron endpoints |
| `promo/order_lookup.py` | read-only order inspection (phone masked) |

Tests: `tests/test_promo_*.py` (fictional data only). **Baseline: 18 tests in `tests/test_orders.py` fail on `main`**
(they patch the nonexistent `api.orders._push_to_shopify`). Not caused by promo work. Compare failure lists before and after changes.

## 3. How it works

1. **Pull** (`schedule.pull`, daily 14:00 UTC / 08:00 Monterrey): searches Shopify orders (created_at window +
   tags), keeps those with a recognised occasion whose **send date** falls in the next 35 days, stores them as
   `scheduled` in Redis (`promo:sched:{order}`). Idempotent; never overwrites sent/cancelled; sends nothing.
2. **Who / which date**
   - Buyer = order's customer. **Phone**: customer profile phone, else the order's contact phone (`PROMO_PHONE_FALLBACK`, default on).
     **Billing and shipping phones are never used** (billing was the recipient's in 113 of 120 comparable orders in the November audit; shipping is the recipient's by definition).
   - Delivery date: `DATE` custom attribute, else `Entrega: YYYY-MM-DD` tag, else `created_at` (less reliable).
     Send date = delivery date + 1 year - 3 days (Feb 29 -> Feb 28).
   - One reminder per buyer (customer profile **or** phone) per occasion within 30 days.
   - Order with several `ocasion:` tags: first recognised one wins. Unknown occasions (`otro`, `condolencia`, ...) are ignored.
3. **Send** (`sender.run`, daily 16:00 UTC / 10:00 Monterrey, or `POST /api/promo/send/run`): for each due reminder:
   re-check consent (BAJA/Shopify) **fail-closed** -> pick template (stable by order number) -> claim key (no double send) ->
   `send_template` with name `{{1}}` and header image -> mark `sent`. Failures retry up to 3 times, then `failed`; reminders later than
   `PROMO_MAX_LATE_DAYS` become `missed`.
4. **Webhook** (`/api/promo/webhook`): BAJA/STOP/"dejar de recibir…" (text or template button) -> opt-out + Shopify write-back + confirmation;
   ALTA -> opt-in; anything else -> one reply a day pointing to the orders number; Meta delivery **statuses** are stored (`/send/statuses`).

## 4. The three modes (one pipeline; only the recipient differs)

| `PROMO_SENDING_ENABLED` | `PROMO_TEST_PHONES` | Mode | Effect |
|---|---|---|---|
| `on` | ignored | **live** | each reminder goes to its buyer, marked `sent` |
| off/unset | numbers | **test** | same reminders go to the test numbers, one promo per number; reminders stay `scheduled`; each run moves to new ones (`repeat_test=true` starts over); upcoming reminders are included so any day works |
| off/unset | empty | **dry run** | nothing sent, reports `would_send` |

**Going live = set `PROMO_SENDING_ENABLED=on` and redeploy. Nothing else changes.**

## 5. Environment variables (Vercel, Production; redeploy after any change)

| Variable | Notes |
|---|---|
| `PROMO_WHATSAPP_PHONE_NUMBER_ID` | `1579025135285384` (the marketing number). **The Phone Number ID, not the account ID** |
| `PROMO_WHATSAPP_TOKEN` | system-user token, never expires, scopes `whatsapp_business_messaging` + `whatsapp_business_management` |
| `PROMO_WHATSAPP_VERIFY_TOKEN` | any string; must equal the one in the Meta webhook settings |
| `PROMO_API_KEY` | protects admin endpoints (`X-API-Key`). Long and random. Do **not** set `ORDERS_API_KEY` for this (it would break the order board) |
| `CRON_SECRET` | enables the cron endpoints; Vercel sends it automatically. Must be long and random |
| `PROMO_SENDING_ENABLED` | live switch; leave unset until go-live |
| `PROMO_TEST_PHONES` | comma-separated, country code (e.g. `5218100000000,5218100000001`) |
| `PROMO_TEMPLATES_CUMPLEANOS` / `PROMO_TEMPLATES_ANIVERSARIO` | approved template names, comma-separated; `:novar` = template without `{{1}}` (cumpleanos v6); `:noimg` = no image header |
| `PROMO_IMAGE_BASE_URL` | `https://bot-inflora.vercel.app/promo/` -> link = base + template name + `.jpg` (`PROMO_IMAGE_EXT`). Overrides: `PROMO_IMAGE_<TEMPLATE>`, `PROMO_HEADER_IMAGE_<OCCASION>`, `PROMO_HEADER_IMAGE_URL` |
| `PROMO_TEMPLATE_LANG` | default `es_MX` |
| `PROMO_DAILY_CAP` | default 50 (test and live counted separately) |
| `PROMO_MAX_LATE_DAYS` | default 2 |
| `PROMO_FREE_TEXT_REPLY` / `PROMO_ORDERS_PHONE` | `redirect` (default) / `silent` / `help`; orders number `528133877444` |
| `PROMO_CONSENT_MODE` | `opt_out` (default) or `opt_in` |
| `PROMO_PHONE_FALLBACK` | `on` (default) / `off` |
| `WHATSAPP_API_VERSION` | default `v21.0` |

## 6. Endpoints (all `X-API-Key: $PROMO_API_KEY` unless noted)

`GET /api/promo/webhook` (Meta verify), `POST /api/promo/webhook` (Meta events; no key).
`GET /api/promo/cron/pull`, `GET /api/promo/cron/send` (Bearer `CRON_SECRET`; 503 until it is set).
Schedule: `GET /schedule/preview`, `POST /schedule/pull`, `GET /schedule?status=`, `POST /schedule/cancel?order=`, `GET /schedule/phone-audit?month=YYYY-MM`.
Sending: `GET /send/status` (mode, test numbers last 4, templates, image check, **warnings: read this first**), `POST /send/run?dry_run=&include_upcoming=&limit=&repeat_test=`, `GET /send/log?day=`, `GET /send/statuses?day=&only_failed=true` (Meta's delivered/failed + error code per order).
Consent: `GET /consent?order=|customer_id=|phone=`, `GET/POST /optins`, `POST /optins/sync-shopify` (dry run default), `POST /optins/retry-writeback`.
Inspection: `GET /customers`, `GET /order?order=%23123`. Public: `GET /promo/<template>.jpg`.

## 7. Meta setup (facts, not secrets)

- Marketing number **+52 1 81 3387 7446**, display name "Regala Inflora" (approved). Phone Number ID `1579025135285384`.
- WhatsApp Business Account ID `1699149831593869` (shown as "cuenta de mensajes"). **Do not confuse with** `1705637707616893` (an `asset_id` in the WhatsApp Manager URL, a different object that rejects API calls).
- Meta app "Promocion inflora" (ID `1526050702779995`), **Live**. Separate from the orders app, so its webhook points straight at `/api/promo/webhook` and the orders bot is untouched.
- The app is subscribed to the account (`POST /{WABA}/subscribed_apps`) and the number was **registered** (`POST /{PHONE_ID}/register` with a PIN). Status "CONNECTED" alone was not enough: before registering, messages were accepted but never delivered.
- Webhook field subscribed: `messages` (carries inbound messages **and** delivery statuses).
- Templates: Marketing, Español (MEX), image header, body from the owner's PDF **exactly as written** (do not edit copy or occasion assignment: it passed the owner's marketing review).
  `recordatorio_cumpleanos_v1..v6` (PDF messages 1-6; v6 has no name variable) and `recordatorio_aniversario_v7..v11` (messages 7-11).
  Quick-reply button **"Dejar de recibir mensajes"**. Meta does not allow renaming a template: a new name means a new template and a new approval.
  Meta does not allow direct `wa.me` links in template buttons.
- Images: `public/promo/<template name>.jpg`, **under 5 MB** (13 MB failed with error 131053). Check `ls -lh public/promo`.
- Registered via the Graph API, version `v21.0`. Errors seen: `10` (token/asset permissions), `132012` (image header sent without image), `131053` (image too large), `131049` (see section 9).

## 8. Runbook

**Test everything (safe; messages go only to test numbers)**
```bash
export BASE=https://bot-inflora.vercel.app
curl -s "$BASE/api/promo/send/status" -H "X-API-Key: $PROMO_API_KEY"                        # warnings must be empty
curl -s -X POST "$BASE/api/promo/schedule/pull" -H "X-API-Key: $PROMO_API_KEY"
curl -s -X POST "$BASE/api/promo/send/run?dry_run=true" -H "X-API-Key: $PROMO_API_KEY"
curl -s -X POST "$BASE/api/promo/send/run" -H "X-API-Key: $PROMO_API_KEY"
curl -s "$BASE/api/promo/send/statuses" -H "X-API-Key: $PROMO_API_KEY"                      # delivered or failed + why
```
Do not send many templates in a burst to one test number (it triggered Meta's 131049 for that number).

**Go live, carefully**
1. Revoke old tokens and confirm `CRON_SECRET`/`PROMO_API_KEY` are random (section 10).
2. Set `PROMO_DAILY_CAP=20`, then `PROMO_SENDING_ENABLED=on`, redeploy.
3. A few hours later: `GET /send/statuses?only_failed=true`, compare with the 20 sent. Raise the cap only if delivery is acceptable.
4. Watch the number's quality rating in WhatsApp Manager (blocks and reports lower it and cut the sending limit).

**Stop everything immediately:** unset `PROMO_SENDING_ENABLED` and redeploy (or `POST /schedule/cancel?order=` for one reminder).

## 9. Known limits and open items

- **Reach is small.** Only ~1/3 of orders have a phone on the customer profile; in the last preview 23 reminders qualified out of 234 orders (148 had no usable phone). Making phone required at checkout (Shopify setting) is the real fix.
- **Meta error 131049** ("not delivered to maintain healthy ecosystem engagement"): Meta decides per recipient. One test number that never messaged the marketing number and received 11 templates in 15 seconds failed; numbers that had chatted with it delivered fine. Real delivery rate is **unmeasured**: use the small first batch. Failed deliveries are not billed, and are shown in `/send/statuses`, **but the reminder is still marked `sent`** (the owner declined an "undelivered" status for now).
- **US numbers (+1)**: Meta does not deliver marketing templates to US users. They are **not skipped** (owner declined for now); they will count as sent and fail.
- **Consent is opt-out based** (owner's decision): anyone with a number who has not sent BAJA is sendable, independent of Shopify's SMS state (only ~11% of customers are SMS-subscribed). Risk is Meta quality rating; mitigations are the in-message opt-out and small batches.
- **BAJA -> Shopify write-back** needs the `write_customers` scope; the result is not independently confirmed (the customer showed UNSUBSCRIBED, but may already have been). Verify once on a test customer in Shopify admin. **ALTA does not re-subscribe in Shopify** (only the local record).
- Some delivery dates come from `created_at` (about 6 of 23 in an early preview), so those reminders may land on the wrong day.
- Offered, not built: `/send/status` checking each template's image link (exists, under 5 MB) before sending.
- Opening a message window: customers who never wrote to the marketing number have lower engagement; no workaround implemented.
- Messages 7 and 9 say "tu aniversario" although the buyer may have sent flowers for someone else (copy is final; just be aware).

## 10. Security follow-ups (the owner must confirm these)

- An access token was pasted into a chat during setup: **revoke all tokens of the system user** (Business Settings -> System users -> Revoke tokens) and use a freshly generated one.
- The number's registration PIN was a trivial one: change it to a random 6-digit PIN and keep it somewhere safe.
- `CRON_SECRET` was first set to a guessable word: it must be long and random (`openssl rand -hex 24`). Anyone who guesses it can trigger the send job once live.
- Never paste tokens, secrets or customer data in chat, code, tests or commits.

## 11. Decisions already made (don't reopen without the owner)

- No `ALLOWED_STAFF_PHONES` enforcement and no Meta webhook **signature verification** (explicitly declined).
- Consent: opt-out model, "sendable = we have a phone and no BAJA".
- Reminder goes to the buyer, never the recipient; no phone = no message; no billing/shipping phone fallback.
- Copy, template-to-occasion assignment and template names are fixed. Opt-out is a button plus BAJA keywords.
- Free-text replies: redirect to the orders number (`528133877444`), once a day per person.
- Tag normalisation: `cumpleaños`/`cumpleanos` accent-insensitive.

## 12. Working conventions

- Customer PII never goes into code, tests, commits or PRs: tests use fictional data (`+5255000055xx`, made-up names, order `#1001`).
- One feature per PR, one self-contained commit where possible; commit messages end with the Co-Authored-By and Claude-Session trailers; PR bodies end with the "Generated with Claude Code" line. Create PRs only when asked.
- Run `python -m pytest -q tests` and compare failures with the 18-test baseline before pushing.
- Admin endpoints return phone numbers masked to the last 4 digits; keep it that way.

## 13. PR history

#2 shared helpers + opt-in · #3 Shopify consent import, live check, BAJA write-back · #4 customer list · #5 "sendable" = has phone and no BAJA ·
#6 order inspection · #7 occasion schedule (pull/preview) · #8 multi-tag orders, names, phone dedupe · #9 stop using billing phone ·
#10 send job (test/dry/live, cap, cron) · #11 header images per template · #12 delivery statuses + template-button fix ·
#13 redirect reply + opt-out button text fix.
