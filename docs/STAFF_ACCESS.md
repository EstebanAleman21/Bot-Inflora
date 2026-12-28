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
