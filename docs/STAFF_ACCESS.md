# Staff login and roles

Logins live in Supabase Auth; the role lives in `public.profiles`. The backend checks both on every
request (`api/auth/deps.py`). There is no sign-up.

## One-time setup

1. Vercel (backend project): `SUPABASE_URL`, `SUPABASE_SECRET_KEY`.
2. Supabase → Authentication: turn **off** "Allow new users to sign up".
3. Schema: `supabase/migrations/`. The GitHub integration applies them when they reach its production
   branch (normally `main`). To try them earlier, run the files in order in the SQL editor, but then
   do not let the integration run them again (`supabase migration repair --status applied <version>`).

## Create a user

1. Supabase → Authentication → Users → Add user. Email `<username>@inflora.internal`, set a password,
   tick **Auto confirm user**.
2. SQL editor:

```sql
select set_staff_profile('maria', 'florista', 'María López');
```

Roles: `admin`, `manager`, `florista`, `conductor`. The person signs in with `maria` and the password.

To remove access: `update profiles set active = false where username = 'maria';`

## Requiring login (`AUTH_REQUIRED`)

`AUTH_REQUIRED=on` in Vercel (then redeploy) protects these routes. Turn it on only after the web app
with the login screen is live, and after an admin and a manager account work. To undo, set it to `off`.

| Routes | Who |
|---|---|
| `/orders`, `/orders/backfill` | admin, manager, or `X-API-Key: ORDERS_API_KEY` |
| `/api/promo/*` admin | admin, or `X-API-Key: PROMO_API_KEY` / `ORDERS_API_KEY` |
| `/api/debug/*` | admin |
| Shopify and WhatsApp webhooks, cron | unchanged (their own signatures and `CRON_SECRET`) |

With it on, changes made on the board record the username (`board.updated_by`, `board.history[].by`).
