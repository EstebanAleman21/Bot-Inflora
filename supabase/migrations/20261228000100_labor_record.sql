-- Data required for the electronic working-time record (LFT art. 132 XXXIV).

alter table public.profiles
  add column employee_number integer unique,
  add column nss   text,
  add column rfc   text,
  add column curp  text,
  add column cp    text,
  add column position text,                                   -- puesto / categoría
  add column daily_hours numeric(4,2) not null default 8 check (daily_hours > 0 and daily_hours <= 12);

-- The employer (a single row).
create table public.employer (
  id                    boolean primary key default true check (id),
  legal_name            text not null,
  rfc                   text not null default '',
  registro_patronal     text not null default '',
  breaks_count_as_work  boolean not null default false        -- true if staff may not leave during breaks
);

create table public.attendance_breaks (
  id            bigint generated always as identity primary key,
  attendance_id uuid not null references public.attendance (id) on delete cascade,
  start_at      timestamptz not null default now(),
  end_at        timestamptz,
  check (end_at is null or end_at >= start_at)
);
create unique index attendance_one_open_break on public.attendance_breaks (attendance_id) where end_at is null;
create index attendance_breaks_record on public.attendance_breaks (attendance_id);

-- Incidents are append-only: a wrong one is answered by another, never edited.
create table public.incidents (
  id         bigint generated always as identity primary key,
  user_id    uuid not null references public.profiles (id) on delete restrict,
  day        date not null,
  type       text not null check (type in ('retardo','falta','permiso','incapacidad','vacaciones','olvido','falla_sistema','otro')),
  note       text not null default '',
  created_by uuid not null references public.profiles (id) on delete restrict,
  created_at timestamptz not null default now()
);
create index incidents_day on public.incidents (day);

alter table public.employer enable row level security;
alter table public.attendance_breaks enable row level security;
alter table public.incidents enable row level security;
revoke all on public.employer, public.attendance_breaks, public.incidents from anon, authenticated;
grant select, insert, update on public.employer, public.attendance_breaks to service_role;
grant select, insert on public.incidents to service_role;

-- A record an admin enters by hand (system failure, forgotten check-in), logged like a correction.
create function public.manual_attendance(
  p_user uuid, p_editor uuid, p_check_in timestamptz, p_check_out timestamptz, p_reason text
) returns uuid
language plpgsql
set search_path = ''
as $$
declare
  v_id uuid;
begin
  insert into public.attendance (user_id, check_in_at, check_out_at)
  values (p_user, p_check_in, p_check_out) returning id into v_id;
  insert into public.attendance_edits (attendance_id, edited_by, reason, before, after)
  values (v_id, p_editor, p_reason, '{}'::jsonb,
          jsonb_build_object('check_in_at', p_check_in, 'check_out_at', p_check_out));
  return v_id;
end;
$$;
revoke execute on function public.manual_attendance(uuid, uuid, timestamptz, timestamptz, text) from public, anon, authenticated;
grant execute on function public.manual_attendance(uuid, uuid, timestamptz, timestamptz, text) to service_role;
