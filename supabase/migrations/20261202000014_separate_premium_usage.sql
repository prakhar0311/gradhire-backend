-- =====================================================
-- Free and Premium optimizations counted separately
-- =====================================================
-- monthly_usage.optimizations_used is now the FREE-plan count only;
-- premium_used counts optimizations made while Premium (fair use). So
-- optimizations made on Premium never use up the free allowance after a
-- subscription or the free week ends.
--
-- Push this BEFORE deploying the backend that calls
-- consume_plan_optimization. The old consume/refund functions stay until
-- that backend is live (the running one still calls them).

alter table public.monthly_usage
  add column premium_used integer not null default 0 check (premium_used >= 0);

-- This month so far: people who are Premium now (subscribed or in their free
-- week) used Premium optimizations; everyone else's count stays free usage
update public.monthly_usage
set premium_used = optimizations_used,
    optimizations_used = 0
where month = public.usage_month()
  and public.current_plan(user_id) = 'premium';

-- Uses one optimization on the given plan if the user is under p_limit this
-- month. Atomic: two requests at once can't both take the last one.
create or replace function public.consume_plan_optimization(p_user uuid, p_limit integer, p_premium boolean)
returns table (allowed boolean, used_count integer, period_month date)
language plpgsql
security definer
set search_path = ''
as $$
declare
  v_month date := public.usage_month();
  v_free  integer := case when p_premium then 0 else 1 end;
  v_prem  integer := case when p_premium then 1 else 0 end;
  v_used  integer;
begin
  insert into public.monthly_usage as u (user_id, month, optimizations_used, premium_used)
  values (p_user, v_month, v_free, v_prem)
  on conflict (user_id, month) do update
    set optimizations_used = u.optimizations_used + v_free,
        premium_used       = u.premium_used + v_prem
    where (case when p_premium then u.premium_used else u.optimizations_used end) < p_limit
  returning case when p_premium then u.premium_used else u.optimizations_used end into v_used;

  if v_used is not null and v_used <= p_limit then
    return query select true, v_used, v_month;
    return;
  end if;

  -- A first insert can exceed a limit of 0; undo it
  if v_used is not null then
    update public.monthly_usage
    set optimizations_used = optimizations_used - v_free,
        premium_used       = premium_used - v_prem
    where user_id = p_user and monthly_usage.month = v_month;
  end if;

  select case when p_premium then premium_used else optimizations_used end into v_used
  from public.monthly_usage
  where user_id = p_user and monthly_usage.month = v_month;

  return query select false, coalesce(v_used, 0), v_month;
end;
$$;

-- Gives one back to the plan it was counted on (the AI call failed, or the
-- app left before the result)
create or replace function public.refund_plan_optimization(p_user uuid, p_month date, p_premium boolean)
returns void
language sql
security definer
set search_path = ''
as $$
  update public.monthly_usage
  set optimizations_used = case when p_premium then optimizations_used else greatest(optimizations_used - 1, 0) end,
      premium_used       = case when p_premium then greatest(premium_used - 1, 0) else premium_used end
  where user_id = p_user and month = p_month;
$$;

revoke execute on function
  public.consume_plan_optimization(uuid, integer, boolean),
  public.refund_plan_optimization(uuid, date, boolean)
from public, anon, authenticated;

grant execute on function
  public.consume_plan_optimization(uuid, integer, boolean),
  public.refund_plan_optimization(uuid, date, boolean)
to service_role;
