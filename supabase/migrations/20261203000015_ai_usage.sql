-- =====================================================
-- AI cost controls: a persistent daily budget, and which model each
-- optimization used
-- =====================================================
-- Backend only (service_role). No resume content is stored here.
-- Safe to push before or after the backend that uses it: until it exists,
-- the backend falls back to counting in memory and skips the log.

-- -----------------------------------------------------
-- ai_daily_usage: daily counters (UTC day), e.g. fresher classification
-- -----------------------------------------------------

create table public.ai_daily_usage (
  day   date not null,
  kind  text not null check (char_length(kind) <= 40),
  used  integer not null default 0 check (used >= 0),
  primary key (day, kind)
);

alter table public.ai_daily_usage enable row level security;
revoke all on table public.ai_daily_usage from anon, authenticated;
grant all on table public.ai_daily_usage to service_role;

-- Takes up to p_amount from today's budget of p_limit; returns how many were
-- granted. Atomic: two servers at once can't both take the last ones.
create or replace function public.take_ai_budget(p_kind text, p_amount integer, p_limit integer)
returns integer
language plpgsql
security definer
set search_path = ''
as $$
declare
  v_day  date := (now() at time zone 'utc')::date;
  v_used integer;
  v_take integer;
begin
  insert into public.ai_daily_usage (day, kind, used)
  values (v_day, p_kind, 0)
  on conflict (day, kind) do nothing;

  select used into v_used
  from public.ai_daily_usage
  where day = v_day and kind = p_kind
  for update;

  v_take := greatest(0, least(greatest(p_amount, 0), p_limit - v_used));

  update public.ai_daily_usage
  set used = used + v_take
  where day = v_day and kind = p_kind;

  return v_take;
end;
$$;

revoke execute on function public.take_ai_budget(text, integer, integer) from public, anon, authenticated;
grant execute on function public.take_ai_budget(text, integer, integer) to service_role;


-- -----------------------------------------------------
-- optimization_log: one row per new optimization (cost tracking)
-- -----------------------------------------------------
-- plan and model are decided on the server from the verified entitlement.
-- A deleted account's rows stay, without the user id.

create table public.optimization_log (
  id               bigint generated always as identity primary key,
  created_at       timestamptz not null default now(),
  user_id          uuid references auth.users (id) on delete set null,
  plan             text not null check (plan in ('guest', 'free', 'premium')),
  model            text not null check (char_length(model) <= 60),
  passes           smallint not null default 0 check (passes >= 0),
  rewrite_skipped  boolean not null default false
);

create index optimization_log_created_at_idx on public.optimization_log (created_at);

alter table public.optimization_log enable row level security;
revoke all on table public.optimization_log from anon, authenticated;
grant all on table public.optimization_log to service_role;
