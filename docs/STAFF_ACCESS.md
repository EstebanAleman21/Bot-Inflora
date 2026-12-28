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

## Stores and check-in

Add each store once (SQL editor). `radius_m` is how far from the point still counts as being there.

```sql
insert into stores (name, lat, lng, radius_m) values ('Sucursal Centro', 25.6866, -100.3161, 150);
```

Check-ins are never refused. They are flagged `outside_store`, `no_location` (denied or unavailable)
or `low_accuracy`. Without stores, positions are saved with no distance. Phone location can be faked:
treat it as evidence, not proof. The attendance API always requires a login.

## Working-time record (LFT art. 132 XXXIV)

Set the employer once (SQL editor):

```sql
insert into employer (legal_name, rfc, registro_patronal) values ('...', '...', '...');
```

Worker data (employee number, NSS, RFC, CURP, puesto) lives in `profiles`. Never commit it to the repo.

Overtime = hours over 48 in a week (Monday to Sunday). Breaks are not tracked. It is a record, not a
payroll calculation. (`profiles.daily_hours`, `employer.breaks_count_as_work` and `attendance_breaks` are unused.)

Records must be kept for the employment relationship plus one year: never delete them, and take backups.

## Admin dashboard

`/dashboard` (admins only) reads copies kept in Supabase (`order_facts`, `promo_messages`, `promo_statuses`).

- Orders come from Shopify. Without the `read_all_orders` scope the first copy reaches back 60 days; history
  grows from then on.
- The copy runs when the dashboard is opened and with the daily `/api/promo/cron/pull` (needs `CRON_SECRET`).
- Only live promo sends are counted. A purchase is attributed when the same customer or phone paid an order
  within 7 days of the message, so it includes people who would have bought anyway.
- On-time and stage times come from the board's status changes, so they are only as good as the tapping.
