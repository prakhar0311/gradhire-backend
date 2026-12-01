-- =====================================================
-- Subscriptions: plans, entitlements, monthly usage
-- =====================================================
-- resume_limits becomes the ONE place for every plan limit (saved resumes
-- and optimizations). Change a number here (Supabase dashboard > Table
-- editor) and the backend and the app follow, with no deploy or app update.
--
--   plan     max_originals  max_versions  optimizations  period
--   free     3 (1 at release) 10 (3)      5              month
--   premium  3              10            100 (fair use) month
--   guest    0              0             1              session
--
-- The free saved-resume limits stay at today's 3/10 here, because the app
-- version in the App Store reads them and can't offer Premium yet. The
-- next migration (20261201000013_free_plan_limits.sql) lowers them to 1/3;
-- push it when the Premium app version is released.
--
-- entitlements: who is premium. Written only by the backend, from the
-- RevenueCat webhook and the app's post-purchase sync. Also holds the
-- one-time 7-day grace period for accounts that existed before this
-- migration (grace_eligible), so reinstalling can't repeat it.
--
-- monthly_usage: optimizations used per user per month. The month is the
-- calendar month in IST (resets at 00:00 IST on the 1st). Written only by
-- the backend through consume_optimization / refund_optimization.
--
-- revenuecat_events: webhook event ids already processed (idempotency).


-- -----------------------------------------------------
-- Plan limits (one place)
-- -----------------------------------------------------

alter table public.resume_limits
  add column optimizations smallint not null default 5 check (optimizations >= 0),
  add column optimization_period text not null default 'month'
    check (optimization_period in ('month', 'session')),
  -- The app shows "Unlimited" instead of the number (fair-use cap)
  add column show_unlimited boolean not null default false;

update public.resume_limits
set optimizations = 5, optimization_period = 'month', show_unlimited = false
where plan = 'free';

insert into public.resume_limits (plan, max_originals, max_versions, optimizations, optimization_period, show_unlimited)
values
  ('premium', 3, 10, 100, 'month', true),
  ('guest',   0, 0,  1,   'session', false)
on conflict (plan) do update set
  max_originals = excluded.max_originals,
  max_versions = excluded.max_versions,
  optimizations = excluded.optimizations,
  optimization_period = excluded.optimization_period,
  show_unlimited = excluded.show_unlimited;

-- Guests read the guest row before signing in
grant select on table public.resume_limits to anon;

create policy "resume_limits: anon select all"
  on public.resume_limits for select to anon
  using (true);


-- -----------------------------------------------------
-- entitlements
-- -----------------------------------------------------

create table public.entitlements (
  user_id               uuid primary key references auth.users (id) on delete cascade,
  is_premium            boolean not null default false,
  product_id            text check (char_length(product_id) <= 200),
  -- null while premium = no expiry known (e.g. lifetime); otherwise the
  -- end of the current paid or trial period
  expires_at            timestamptz,
  will_renew            boolean,
  period_type           text check (char_length(period_type) <= 20),
  store                 text check (char_length(store) <= 40),
  environment           text check (environment in ('PRODUCTION', 'SANDBOX')),
  -- RevenueCat's state as of this time; older updates are ignored
  synced_at             timestamptz,

  grace_eligible        boolean not null default false,
  grace_started_at      timestamptz,
  grace_ends_at         timestamptz,
  grace_notice_shown_at timestamptz,

  created_at            timestamptz not null default now(),
  updated_at            timestamptz not null default now()
);

create trigger entitlements_set_updated_at
  before update on public.entitlements
  for each row execute function public.set_updated_at();

alter table public.entitlements enable row level security;

revoke all on table public.entitlements from anon, authenticated;
grant select on table public.entitlements to authenticated;
grant all on table public.entitlements to service_role;

create policy "entitlements: select own"
  on public.entitlements for select to authenticated
  using ((select auth.uid()) = user_id);

-- Every account that exists now gets the one-time grace period; it starts
-- the first time the updated app asks for the user's plan
insert into public.entitlements (user_id, grace_eligible)
select id, true from auth.users
on conflict (user_id) do update set grace_eligible = true;


-- -----------------------------------------------------
-- monthly_usage
-- -----------------------------------------------------

create table public.monthly_usage (
  user_id            uuid not null references auth.users (id) on delete cascade,
  -- First day of the month, in IST
  month              date not null check (extract(day from month) = 1),
  optimizations_used integer not null default 0 check (optimizations_used >= 0),
  updated_at         timestamptz not null default now(),

  primary key (user_id, month)
);

create trigger monthly_usage_set_updated_at
  before update on public.monthly_usage
  for each row execute function public.set_updated_at();

alter table public.monthly_usage enable row level security;

revoke all on table public.monthly_usage from anon, authenticated;
grant select on table public.monthly_usage to authenticated;
grant all on table public.monthly_usage to service_role;

create policy "monthly_usage: select own"
  on public.monthly_usage for select to authenticated
  using ((select auth.uid()) = user_id);


-- -----------------------------------------------------
-- revenuecat_events (backend only)
-- -----------------------------------------------------

create table public.revenuecat_events (
  id          text primary key check (char_length(id) <= 200),
  type        text check (char_length(type) <= 60),
  received_at timestamptz not null default now()
);

alter table public.revenuecat_events enable row level security;

revoke all on table public.revenuecat_events from anon, authenticated;
grant all on table public.revenuecat_events to service_role;


-- -----------------------------------------------------
-- Functions
-- -----------------------------------------------------

-- 'premium' while a subscription or the grace period is active, else 'free'.
-- An existing account whose free week hasn't started yet (they haven't
-- opened the Premium app version) also counts as premium, so nobody loses
-- saved-resume room before they've even seen the update.
create or replace function public.current_plan(p_user uuid)
returns text
language sql
stable
security definer
set search_path = ''
as $$
  select case when exists (
    select 1
    from public.entitlements e
    where e.user_id = p_user
      and (
        (e.is_premium and (e.expires_at is null or e.expires_at > now()))
        or (e.grace_ends_at is not null and e.grace_ends_at > now())
        or (e.grace_eligible and e.grace_started_at is null)
      )
  ) then 'premium' else 'free' end;
$$;

-- The first day of the current month in IST
create or replace function public.usage_month()
returns date
language sql
stable
set search_path = ''
as $$
  select date_trunc('month', now() at time zone 'Asia/Kolkata')::date;
$$;

-- Uses one optimization if the user is under p_limit this month. Atomic:
-- two requests at once can't both take the last one.
create or replace function public.consume_optimization(p_user uuid, p_limit integer)
returns table (allowed boolean, used_count integer, period_month date)
language plpgsql
security definer
set search_path = ''
as $$
declare
  v_month date := public.usage_month();
  v_used  integer;
begin
  insert into public.monthly_usage as u (user_id, month, optimizations_used)
  values (p_user, v_month, 1)
  on conflict (user_id, month) do update
    set optimizations_used = u.optimizations_used + 1
    where u.optimizations_used < p_limit
  returning u.optimizations_used into v_used;

  if v_used is not null and v_used <= p_limit then
    return query select true, v_used, v_month;
    return;
  end if;

  -- A first insert can exceed a limit of 0; undo it
  if v_used is not null then
    update public.monthly_usage
    set optimizations_used = optimizations_used - 1
    where user_id = p_user and monthly_usage.month = v_month;
  end if;

  select optimizations_used into v_used
  from public.monthly_usage
  where user_id = p_user and monthly_usage.month = v_month;

  return query select false, coalesce(v_used, 0), v_month;
end;
$$;

-- Gives one back when the AI call failed after it was counted
create or replace function public.refund_optimization(p_user uuid, p_month date)
returns void
language sql
security definer
set search_path = ''
as $$
  update public.monthly_usage
  set optimizations_used = greatest(optimizations_used - 1, 0)
  where user_id = p_user and month = p_month;
$$;

revoke execute on function
  public.current_plan(uuid),
  public.consume_optimization(uuid, integer),
  public.refund_optimization(uuid, date)
from public, anon, authenticated;

grant execute on function
  public.current_plan(uuid),
  public.usage_month(),
  public.consume_optimization(uuid, integer),
  public.refund_optimization(uuid, date)
to service_role;


-- -----------------------------------------------------
-- Saved-resume limits: free vs premium
-- -----------------------------------------------------
-- Same rules as before, but the limits come from the user's plan. Resumes
-- already saved are never removed: over the limit (e.g. after premium
-- ends) they stay, and only new saves are refused.

create or replace function public.enforce_resume_limit()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
declare
  v_limits public.resume_limits%rowtype;
  v_count  integer;
begin
  if tg_op = 'UPDATE'
     and new.kind = old.kind
     and new.user_id = old.user_id then
    return new;
  end if;

  -- Two saves at the same moment are counted one after the other
  perform pg_advisory_xact_lock(hashtextextended('resume_limit:' || new.user_id::text, 0));

  select * into v_limits from public.resume_limits where plan = public.current_plan(new.user_id);
  if not found then
    select * into v_limits from public.resume_limits where plan = 'free';
    if not found then
      return new;
    end if;
  end if;

  if new.kind = 'original' then
    select count(*) into v_count
    from public.resumes
    where user_id = new.user_id
      and kind = 'original'
      and id <> new.id;

    if v_count >= v_limits.max_originals then
      raise exception using
        errcode = 'P0001',
        message = 'RESUME_LIMIT_ORIGINAL',
        detail  = format('You can save up to %s resumes.', v_limits.max_originals);
    end if;
  else
    select count(*) into v_count
    from public.resumes
    where user_id = new.user_id
      and kind in ('optimized', 'tailored')
      and id <> new.id;

    if v_count >= v_limits.max_versions then
      raise exception using
        errcode = 'P0001',
        message = 'RESUME_LIMIT_VERSION',
        detail  = format('You can save up to %s tailored versions.', v_limits.max_versions);
    end if;
  end if;

  return new;
end;
$$;

revoke execute on function public.enforce_resume_limit() from public, anon, authenticated;
