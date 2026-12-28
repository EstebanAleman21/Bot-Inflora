-- Check-in / check-out records for floristas and drivers. Backend (secret key) only.

create table public.stores (
  id       bigint generated always as identity primary key,
  name     text not null,
  lat      double precision not null check (lat between -90 and 90),
  lng      double precision not null check (lng between -180 and 180),
  radius_m integer not null default 150 check (radius_m > 0),
  active   boolean not null default true
);

create table public.attendance (
  id                   uuid primary key default gen_random_uuid(),
  user_id              uuid not null references public.profiles (id) on delete restrict,

  check_in_at          timestamptz not null default now(),
  check_in_lat         double precision,
  check_in_lng         double precision,
  check_in_accuracy_m  double precision,
  check_in_distance_m  integer,
  check_in_store       text,            -- nearest store's name at the time
  check_in_flags       text[] not null default '{}',

  check_out_at         timestamptz,
  check_out_lat        double precision,
  check_out_lng        double precision,
  check_out_accuracy_m double precision,
  check_out_distance_m integer,
  check_out_store      text,
  check_out_flags      text[] not null default '{}',

  check (check_out_at is null or check_out_at >= check_in_at)
);

-- One open shift per person: they can only check out until they do.
create unique index attendance_one_open on public.attendance (user_id) where check_out_at is null;
create index attendance_by_time on public.attendance (check_in_at desc);

-- Every correction an admin makes, with the values before and after.
create table public.attendance_edits (
  id            bigint generated always as identity primary key,
  attendance_id uuid not null references public.attendance (id) on delete restrict,
  edited_by     uuid not null references public.profiles (id) on delete restrict,
  edited_at     timestamptz not null default now(),
  reason        text not null check (length(trim(reason)) > 0),
  before        jsonb not null,
  after         jsonb not null
);

alter table public.stores enable row level security;
alter table public.attendance enable row level security;
alter table public.attendance_edits enable row level security;
revoke all on public.stores, public.attendance, public.attendance_edits from anon, authenticated;
grant select, insert, update, delete on public.stores, public.attendance to service_role;
grant select, insert on public.attendance_edits to service_role;

-- Changes the times and writes the history row in one transaction. Returns false if not found.
create function public.correct_attendance(
  p_id uuid, p_editor uuid, p_check_in timestamptz, p_check_out timestamptz, p_reason text
) returns boolean
language plpgsql
set search_path = ''
as $$
declare
  v_old public.attendance%rowtype;
begin
  select * into v_old from public.attendance where id = p_id for update;
  if not found then
    return false;
  end if;
  update public.attendance set check_in_at = p_check_in, check_out_at = p_check_out where id = p_id;
  insert into public.attendance_edits (attendance_id, edited_by, reason, before, after)
  values (p_id, p_editor, p_reason,
          jsonb_build_object('check_in_at', v_old.check_in_at, 'check_out_at', v_old.check_out_at),
          jsonb_build_object('check_in_at', p_check_in, 'check_out_at', p_check_out));
  return true;
end;
$$;

revoke execute on function public.correct_attendance(uuid, uuid, timestamptz, timestamptz, text) from public, anon, authenticated;
grant execute on function public.correct_attendance(uuid, uuid, timestamptz, timestamptz, text) to service_role;
