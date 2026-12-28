-- Staff accounts. The login itself lives in Supabase Auth; this table holds the role.
-- Only the backend (secret key) may read or write it.

create table public.profiles (
  id         uuid primary key references auth.users (id) on delete cascade,
  username   text not null unique,
  full_name  text not null default '',
  role       text not null check (role in ('admin', 'manager', 'florista', 'conductor')),
  active     boolean not null default true,
  created_at timestamptz not null default now()
);

alter table public.profiles enable row level security;   -- no policies: clients get nothing
revoke all on public.profiles from anon, authenticated;
grant select, insert, update, delete on public.profiles to service_role;

-- Run from the SQL editor after adding the user in Authentication > Users with the email
-- <username>@inflora.internal. Calling it again changes the role or name.
create function public.set_staff_profile(p_username text, p_role text, p_full_name text default '')
returns void
language plpgsql
set search_path = ''
as $$
declare
  v_username text := lower(trim(p_username));
  v_id uuid;
begin
  select u.id into v_id from auth.users u where lower(u.email) = v_username || '@inflora.internal';
  if v_id is null then
    raise exception 'No auth user with email %@inflora.internal. Add it in Authentication > Users first.', v_username;
  end if;
  insert into public.profiles (id, username, full_name, role)
  values (v_id, v_username, p_full_name, p_role)
  on conflict (id) do update
    set username = excluded.username, full_name = excluded.full_name, role = excluded.role, active = true;
end;
$$;

-- Functions in public are callable through the API unless revoked.
revoke execute on function public.set_staff_profile(text, text, text) from public, anon, authenticated;
