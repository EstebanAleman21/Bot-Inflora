-- Admin dashboard history. Shopify only hands out the last 60 days and the promo logs in Redis
-- expire (sends 90 days, delivery statuses 30), so both are copied here.

create table public.order_facts (
  id          text primary key,              -- Shopify GID
  name        text not null default '',
  created_at  timestamptz not null,
  day         date not null,                 -- local (Monterrey) day of the order
  total       numeric(12,2) not null default 0,
  payment     text not null default 'pending' check (payment in ('paid','pending','refunded','other')),
  cancelled   boolean not null default false,
  occasion    text not null default '',
  zone        text not null default '',
  products    jsonb not null default '[]',   -- [{title, quantity}]
  customer_id text,
  is_returning boolean not null default false,
  phone_hash  text,
  synced_at   timestamptz not null default now()
);
create index order_facts_day on public.order_facts (day);

create table public.promo_messages (
  wamid       text primary key,
  order_name  text not null default '',
  occasion    text not null default '',
  template    text not null default '',
  sent_at     timestamptz not null,
  day         date not null,
  customer_id text,
  phone_hash  text
);
create index promo_messages_day on public.promo_messages (day);

create table public.promo_statuses (
  wamid  text not null,
  status text not null,
  at     timestamptz not null default now(),
  primary key (wamid, status)
);

create table public.dashboard_state (
  key   text primary key,
  value text not null
);

alter table public.order_facts enable row level security;
alter table public.promo_messages enable row level security;
alter table public.promo_statuses enable row level security;
alter table public.dashboard_state enable row level security;
revoke all on public.order_facts, public.promo_messages, public.promo_statuses, public.dashboard_state from anon, authenticated;
grant select, insert, update on public.order_facts, public.promo_messages, public.promo_statuses, public.dashboard_state to service_role;
